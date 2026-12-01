"""Regressions for overlapping bite pushes and delayed client fish events.

Use production packet handling with fake transport and mocked account lookups.
These tests do not load or modify the player's database.
"""
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from rf4server import handlers


DATA = Path(__file__).resolve().parents[1] / "data"
ROD = b"R" * 16
HOOK = b"H" * 16
FISH = b"F" * 16
OLD_FISH = b"O" * 16
UID = 990071
REAL_THREAD = threading.Thread


def event(fish_guid, state):
    return (b"\x03\x00\x0c" + ROD + b"\x0c" + fish_guid
            + b"\x01\x18\x00\x00\x00" + bytes((state,)) + bytes(12))


class FakeConnection:
    def __init__(self):
        self.pushes = []
        self.on_push = None

    def push(self, category, command, payload):
        self.pushes.append((category, command, payload))
        if self.on_push:
            self.on_push(payload)


class BiteLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((DATA / "bite_fish.json").read_text(encoding="utf-8"))
        self.cfg.update(species="c.carp", weight_g=1000, physical_weight_g=1000,
                        length_m=0.3, fish_size=1, randomized=True)
        h = self.h = handlers.Handlers.__new__(handlers.Handlers)
        h._push_tpl = bytes.fromhex(json.loads(
            (DATA / "templates" / "push.json").read_text(encoding="utf-8"))
            ["14/14"]["payload"])
        h._bite_cfg = None
        h._rig_states = {}
        h._fish_enabled = True
        h._last_rig = ROD
        h.stats = {}
        h.extra = {}
        h._conn = FakeConnection()
        h._skill_bonus = Mock(return_value=None)
        h._rig_hook = Mock(return_value=(HOOK, 100))
        h._reel_state = b"\x00"
        h._sanitize_rig_arrays = Mock(side_effect=lambda payload, session: payload)
        h._consume_pva = Mock()
        self.session = handlers.PlayerSession("", UID, "bite-lifecycle-test", 1)
        self.st = h._rig_state(UID, ROD)
        self.st["in_water"] = True
        self.threads = []
        self.patches = [
            patch.object(handlers.places, "load", return_value="level_001_lake"),
            patch.object(handlers.biterandom, "pick", side_effect=lambda *a, **k: dict(self.cfg)),
            patch.object(handlers.biterandom, "describe", return_value="test fish"),
            patch.object(handlers.rigs, "load", return_value={"type": 3}),
            patch.object(handlers, "BITE_ACK_WINDOW", 0.05),
            patch.object(handlers, "BITE_CAST_DELAY", 0.0),
            patch.object(handlers, "BITE_RETRY_GAP", 0.0),
            patch.object(handlers.threading, "Thread", side_effect=self.make_thread),
        ]
        for p in self.patches:
            p.start()

    def make_thread(self, *args, **kwargs):
        thread = REAL_THREAD(*args, **kwargs)
        self.threads.append(thread)
        return thread

    def join_pushes(self):
        for thread in self.threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive(), "bite worker failed to terminate")

    def tearDown(self):
        self.st["gen"] += 1
        for thread in self.threads:
            thread.join(timeout=2)
        for p in reversed(self.patches):
            p.stop()

    def active_fish(self):
        self.st.update(fish=self.cfg, fish_guid=FISH, push_cfg=self.cfg,
                       push_fish_guid=FISH, push_at=time.time(), gen=7,
                       accepted_fish=self.cfg, ack8_at=1.0,
                       fight_had_fish=True)

    def test_rod_return_during_ack_window_preserves_inflight_fish(self):
        self.active_fish()
        self.st.update(accepted_fish=None, ack8_at=None,
                       fight_count=0, fight_state=None)
        with patch.object(self.h, "_schedule_bite") as schedule:
            self.h.handle("14/3", b"\x02\x00\x0c" + ROD, self.session)
        schedule.assert_not_called()
        self.assertIs(self.st["fish"], self.cfg)
        self.assertIs(self.st["push_cfg"], self.cfg)
        self.assertEqual(self.st["fish_guid"], FISH)
        self.assertEqual(self.st["gen"], 7)

    def test_delayed_events_for_old_fish_do_not_change_current_bite(self):
        for state in (3, 6, 1, 5, 8):
            with self.subTest(state=state):
                self.active_fish()
                keys = ("fish", "fish_guid", "push_cfg", "accepted_fish", "gen",
                        "ack8_at", "acks", "ack3", "ack6", "rejected_at",
                        "fight_had_fish", "rehook_count")
                before = {key: self.st[key] for key in keys}
                with patch.object(self.h, "_maybe_rehook") as rehook:
                    self.h.handle("14/12", event(OLD_FISH, state), self.session)
                rehook.assert_not_called()
                self.assertEqual({key: self.st[key] for key in keys}, before)

    def test_rod_ready_after_explicit_rejection_can_schedule_a_bite(self):
        self.active_fish()
        self.st.update(accepted_fish=None, ack8_at=None,
                       fight_count=0, fight_state=None,
                       rejected_at=self.st["push_at"] + 1)
        # A long cast may become ready after all earlier attempts were
        # rejected. Retry that same fish when the rod reports readiness.
        with patch.object(self.h, "_schedule_bite") as schedule:
            self.h.handle("14/3", b"\x02\x00\x0c" + ROD, self.session)
        schedule.assert_called_once()
        self.assertIs(schedule.call_args.kwargs["cfg"], self.cfg)
        self.assertEqual(self.st["fish_guid"], FISH)
        self.assertIs(self.st["fish"], self.cfg)

    def test_matching_fish_acceptance_still_records_success(self):
        self.active_fish()
        self.st.update(accepted_fish=None, ack8_at=None)
        self.h.handle("14/12", event(FISH, 8), self.session)
        self.assertIs(self.st["accepted_fish"], self.cfg)
        self.assertIsNotNone(self.st["ack8_at"])

    def test_push_context_exists_before_immediate_client_callback(self):
        observed = []

        def on_push(payload):
            observed.append((self.st.get("push_cfg"),
                             self.st.get("push_fish_guid"),
                             self.st.get("fish_guid"), self.st.get("push_at")))
            self.h.handle("14/12", event(self.st["fish_guid"], 8), self.session)

        self.h._conn.on_push = on_push
        self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
        self.join_pushes()
        self.assertEqual(len(observed), 1)
        cfg, pushed_guid, fish_guid, pushed_at = observed[0]
        self.assertIsNotNone(cfg)
        self.assertEqual(pushed_guid, fish_guid)
        self.assertIsNotNone(pushed_at)
        self.assertIs(self.st["accepted_fish"], cfg)

    def test_collect_before_ack_timeout_cannot_resurrect_old_fish(self):
        def collect_while_push_returns(payload):
            self.h.handle("14/4", b"\x01\x00\x0c" + ROD, self.session)

        self.h._conn.on_push = collect_while_push_returns
        self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
        self.join_pushes()
        self.assertEqual(len(self.h._conn.pushes), 1)
        self.assertFalse(self.st["in_water"])
        self.assertIsNone(self.st["accepted_fish"])
        self.assertIsNone(self.st["fish"])
        self.assertIsNone(self.st["push_cfg"])

    def test_failed_send_does_not_block_later_rod_ready(self):
        self.h._conn.on_push = Mock(side_effect=OSError("test transport failure"))
        with self.assertLogs(handlers.log, level="ERROR"):
            self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
            self.join_pushes()
        self.assertIsNone(self.st["push_at"])
        self.assertIsNone(self.st["push_cfg"])
        self.assertIsNone(self.st["push_fish_guid"])
        with patch.object(self.h, "_schedule_bite") as schedule:
            self.h.handle("14/3", b"\x02\x00\x0c" + ROD, self.session)
        schedule.assert_called_once()

    def test_matching_not_ready_retries_same_fish_then_accepts(self):
        pushed_guids = []

        def reject_first_push(payload):
            pushed_guids.append(self.st["fish_guid"])
            state = 3 if len(pushed_guids) == 1 else 8
            self.h.handle("14/12", event(self.st["fish_guid"], state), self.session)

        self.h._conn.on_push = reject_first_push
        self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
        self.join_pushes()
        self.assertEqual(len(pushed_guids), 2)
        self.assertEqual(pushed_guids[0], pushed_guids[1])
        self.assertEqual(self.st["ack3"], 1)
        self.assertIsNotNone(self.st["accepted_fish"])
        self.assertIsNotNone(self.st["ack8_at"])

    def test_state_six_keeps_fish_as_success(self):
        """开源口径：6 = 鱼已在钓组里（等待刺鱼），按成功保留、不重推。"""
        pushed_guids = []

        def state_six(payload):
            pushed_guids.append(self.st["fish_guid"])
            self.h.handle("14/12", event(self.st["fish_guid"], 6), self.session)

        self.h._conn.on_push = state_six
        self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
        self.join_pushes()
        self.assertEqual(len(pushed_guids), 1)
        self.assertEqual(self.st["ack6"], 1)
        # 6 不能当成"没建鱼"：鱼身份要保留，14/4 结算靠它。
        self.assertIsNotNone(self.st["accepted_fish"])
        self.assertIsNotNone(self.st["ack8_at"])
        self.assertGreater(self.st["rejected_at"], 0)
        self.assertEqual(self.st["resume_at"], 0.0)
        original_cfg = self.st["accepted_fish"]

        # 切竿补推不会再塞第二条：状态 6 已经说明鱼在钓组里。
        self.assertFalse(self.h._maybe_repush_rod_bite(
            self.session, ROD, delay=0, allow_rebind=True))
        self.join_pushes()
        self.assertEqual(len(pushed_guids), 1)
        self.assertIs(self.st["accepted_fish"], original_cfg)

    def test_unhooked_leave_rearms_next_bite_without_loss(self):
        """未提竿时鱼游走（f0=1/5）：官方静默，作废这一尾并重排下一口。"""
        for state in (1, 5):
            with self.subTest(state=state):
                self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
                self.st["in_water"] = True
                self.h._conn.pushes.clear()
                reported = []

                def lose_fish_once(payload):
                    # 只让第一条推送触发离场；重排出来的下一口不要重复触发。
                    if reported:
                        return
                    reported.append(1)
                    self.h._conn.on_push = None
                    self.h.handle("14/12", event(self.st["fish_guid"], state),
                                  self.session)

                self.h._conn.on_push = lose_fish_once
                with patch.object(handlers, "BITE_REARM_MIN_S", 0.0), \
                        patch.object(handlers, "BITE_REARM_MAX_S", 0.0), \
                        patch.object(self.h, "_record_fish_loss") as record:
                    self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK,
                                          in_water=True)
                    self.join_pushes()
                # 未提竿不是脱钩：不记逃鱼，也不走脱钩补鱼。
                record.assert_not_called()
                self.assertTrue(self.st["in_water"])
                # 旧鱼已清空，且已经排了下一口（推送线程重新推了一条）。
                self.assertGreaterEqual(len(self.h._conn.pushes), 2)
                self.assertIsNotNone(self.st["fish_guid"])
                self.assertFalse(self.st["rehook_pending"])

    def test_hooked_leave_still_rehooks(self):
        """提过竿/搏过鱼后 f0=1/5 才算真脱钩，仍走脱钩补鱼。"""
        for state in (1, 5):
            with self.subTest(state=state):
                self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
                self.st.update(in_water=True, fish_guid=FISH,
                               push_fish_guid=FISH, fish=self.cfg,
                               push_cfg=self.cfg, accepted_fish=self.cfg,
                               ack8_at=time.time(), clicks=1, fight_count=1)
                with patch.object(self.h, "_maybe_rehook") as rehook:
                    self.h.handle("14/12", event(FISH, state), self.session)
                rehook.assert_called_once()
                self.assertTrue(rehook.call_args.kwargs["confirmed_loss"])

    def test_state_two_and_seven_are_fish_leave(self):
        """f0=2/7 也是离场路径：未提竿时同样清鱼并重排下一口。"""
        for state in (2, 7):
            with self.subTest(state=state):
                self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
                self.st.update(in_water=True, fish_guid=FISH,
                               push_fish_guid=FISH, fish=self.cfg,
                               push_cfg=self.cfg, accepted_fish=self.cfg,
                               ack8_at=time.time())
                with patch.object(self.h, "_forget_lost_fish",
                                  wraps=self.h._forget_lost_fish) as forget, \
                        patch.object(self.h, "_schedule_bite") as schedule:
                    self.h.handle("14/12", event(FISH, state), self.session)
                forget.assert_called_once()
                schedule.assert_called_once()

    def test_repeated_eight_after_interval_counts_as_leave(self):
        """同一尾鱼隔了几秒再回 8：按鱼离场处理（开源官服日志口径）。"""
        self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
        self.st.update(in_water=True, fish_guid=FISH, push_fish_guid=FISH,
                       fish=self.cfg, push_cfg=self.cfg, accepted_fish=self.cfg,
                       ack8_at=time.time() - 10)
        with patch.object(self.h, "_fish_left_rearm") as left:
            self.h.handle("14/12", event(FISH, 8), self.session)
        left.assert_called_once()
        self.assertEqual(left.call_args.args[-1], 8)

    def test_repeated_eight_within_interval_is_idempotent(self):
        """短时间内重复 8 是幂等重建：不能清掉刚建好的鱼。"""
        self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
        self.st.update(in_water=True, fish_guid=FISH, push_fish_guid=FISH,
                       fish=self.cfg, push_cfg=self.cfg, accepted_fish=self.cfg,
                       ack8_at=time.time())
        before = dict(self.st)
        with patch.object(self.h, "_fish_left_rearm") as left, \
                patch.object(self.h, "_forget_lost_fish") as forget:
            self.h.handle("14/12", event(FISH, 8), self.session)
        left.assert_not_called()
        forget.assert_not_called()
        for key in ("fish", "fish_guid", "push_cfg", "accepted_fish", "ack8_at"):
            self.assertEqual(self.st[key], before[key])

    def test_matching_late_ack_after_collection_does_not_restore_fish(self):
        self.active_fish()
        self.h.handle("14/4", b"\x01\x00\x0c" + ROD, self.session)
        self.assertFalse(self.st["in_water"])
        # Even if a retained old GUID were to match, this cast has ended.
        before = dict(self.st)
        self.h.handle("14/12", event(FISH, 8), self.session)
        self.assertIsNone(self.st["accepted_fish"])
        self.assertIsNone(self.st["ack8_at"])
        self.assertEqual(self.st["gen"], before["gen"])


    def test_silent_push_arms_resume_and_resends_same_fish(self):
        """底钓未就位且静默：登记续口，14/7 驱动时用同一条鱼重推。"""
        pushed = []

        def silent_first(payload):
            pushed.append(self.st["fish_guid"])
            # 第一轮故意不回 14/12：客户端静默。

        with patch.object(handlers.rigs, "load", return_value={"type": 12}), \
                patch.object(handlers, "BITE_FALL_PROTECT_S", 0.0), \
                patch.object(handlers, "BITE_SETTLE_TIMEOUT_S", 0.05):
            # 底钓且没有 0x800：就位守门超时后推，静默才登记续口。
            self.st["cast_at"] = time.time() - 10
            self.st["settled_at"] = 0.0
            self.h._conn.on_push = silent_first
            self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
            self.join_pushes()
        self.assertEqual(len(pushed), 1)
        # 静默接受只用于 14/4/重连，续口还要重推。
        self.assertTrue(self.st["accepted_silent"])
        self.assertIsNotNone(self.st["accepted_fish"])
        self.assertGreater(self.st["resume_at"], 0)

        def accept_on_second(payload):
            pushed.append(self.st["fish_guid"])
            self.h.handle("14/12", event(self.st["fish_guid"], 8), self.session)

        self.h._conn.on_push = accept_on_second
        self.st["resume_at"] = time.time() - 1
        self.assertTrue(self.h._maybe_resume_bite(self.session, self.st, ROD))
        self.join_pushes()
        self.assertEqual(len(pushed), 2)
        self.assertEqual(pushed[0], pushed[1])
        self.assertFalse(self.st["accepted_silent"])
        self.assertIsNotNone(self.st["ack8_at"])

    def test_settled_bottom_silent_marks_silent_accept(self):
        """底钓已就位时的静默：按静默接受保留，不再自动重推（切竿再补）。"""
        with patch.object(handlers.rigs, "load", return_value={"type": 12}), \
                patch.object(handlers, "BITE_FALL_PROTECT_S", 0.0):
            self.st["cast_at"] = time.time() - 10
            self.st["settled_at"] = time.time()
            self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
            self.join_pushes()
        self.assertEqual(len(self.h._conn.pushes), 1)
        self.assertIsNotNone(self.st["accepted_fish"])
        # 无回执不等于客户端确认：标记为静默接受，切竿时可补推。
        self.assertTrue(self.st["accepted_silent"])
        self.assertEqual(self.st["resume_at"], 0.0)

    def test_rejection_keeps_pushed_history_for_landing_lookup(self):
        """状态 3 不得删推送历史：客户端可能早已建鱼，只能靠重量反查。"""
        # 首推静默并按已建立保留，模拟"客户端建了鱼但回执丢了"。
        self.h._schedule_bite(ROD, UID, delay=0, hook_guid=HOOK, in_water=True)
        self.join_pushes()
        cfg = self.st["fish"]
        self.assertIsNotNone(cfg)
        self.assertEqual(len(self.st["pushed_fish"] or []), 1)
        # 续口重推同一条被状态 3 拒收：历史必须保留，供 14/4 按重量反查。
        self.h.handle("14/12", event(self.st["fish_guid"], 3), self.session)
        self.assertIsNone(self.st["accepted_fish"])
        self.assertEqual(len(self.st["pushed_fish"] or []), 1)
        landed = handlers.match_landed_fish(
            self.st["accepted_fish"], self.st["fish"], self.st["pushed_fish"],
            cfg.get("physical_weight_g", 0) / 1000.0)
        self.assertIs(landed, cfg)
        # 开源口径：状态 3 最多重推 2 次，用尽后放弃这尾、等重新抛竿。
        self.assertEqual(self.st["ack3_retries"], 1)
        self.assertGreater(self.st["resume_at"], 0)

    def test_rebind_resends_after_rod_pickup_without_fight(self):
        """只有静默接受（没回状态 8）：延迟重绑，别让该竿永久死杆。"""
        self.active_fish()
        self.st.update(ack8_at=None, clicks=0, fight_count=0, in_water=True)
        self.assertFalse(self.h._maybe_repush_rod_bite(
            self.session, ROD, allow_rebind=True))
        self.assertGreater(self.st["resume_at"], 0)
        self.assertEqual(self.st["resume_reason"], "rebind")
        # 到点后清掉假定接受，复用同一条鱼重推。
        original_guid = self.st["fish_guid"]
        self.st["resume_at"] = time.time() - 1
        self.assertTrue(self.h._maybe_resume_bite(self.session, self.st, ROD))
        self.join_pushes()
        self.assertEqual(len(self.h._conn.pushes), 1)
        self.assertEqual(self.st["push_fish_guid"], original_guid)

    def test_rebind_after_state8_is_limited(self):
        """状态 8 的鱼切竿可重推，但每轮最多 2 次，避免反复弹咬钩确认。"""
        self.active_fish()
        self.st.update(clicks=0, fight_count=0, in_water=True, rebind_count=0)
        for i in range(2):
            self.st["resume_at"] = 0.0
            self.assertFalse(self.h._maybe_repush_rod_bite(
                self.session, ROD, allow_rebind=True))
            self.assertGreater(self.st["resume_at"], 0)
            self.assertEqual(self.st["rebind_count"], i + 1)
        # 第 3 次不再重推（留给咬钩保持超时清鱼重排）。
        self.st["resume_at"] = 0.0
        self.assertFalse(self.h._maybe_repush_rod_bite(
            self.session, ROD, allow_rebind=True))
        self.assertEqual(self.st["resume_at"], 0.0)
        self.assertEqual(self.st["rebind_count"], 2)

    def test_hold_timeout_rearms_when_no_lift(self):
        """状态 8 后一直不提竿：咬钩保持到期，清鱼并重排下一口。"""
        self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
        self.st.update(in_water=True, fish_guid=FISH, push_fish_guid=FISH,
                       fish=self.cfg, push_cfg=self.cfg, accepted_fish=self.cfg,
                       ack8_at=time.time(), hold_deadline=time.time() - 1)
        self.h._conn.pushes.clear()
        with patch.object(handlers, "BITE_REARM_MIN_S", 0.0), \
                patch.object(handlers, "BITE_REARM_MAX_S", 0.0):
            self.assertTrue(self.h._maybe_hold_timeout(
                self.session, self.st, ROD))
            self.join_pushes()
        # 旧鱼的 deadline 已清掉；重排出来的新鱼会重新登记自己的 deadline。
        self.assertGreater(self.st["hold_deadline"], time.time() - 5)
        self.assertGreaterEqual(len(self.h._conn.pushes), 1)
        self.assertIsNotNone(self.st["fish_guid"])

    def test_hold_timeout_cancelled_by_lift(self):
        """玩家已经提竿：不按超时换鱼，只清掉 deadline。"""
        self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
        self.st.update(in_water=True, fish_guid=FISH, push_fish_guid=FISH,
                       fish=self.cfg, push_cfg=self.cfg, accepted_fish=self.cfg,
                       ack8_at=time.time(), hold_deadline=time.time() - 1,
                       clicks=1)
        with patch.object(self.h, "_fish_left_rearm") as left:
            self.assertFalse(self.h._maybe_hold_timeout(
                self.session, self.st, ROD))
        left.assert_not_called()
        self.assertEqual(self.st["hold_deadline"], 0.0)

    def test_timeout_keeps_lost_fish_for_landing_lookup(self):
        """超时清鱼后客户端仍咬着旧鱼：14/4 必须按快照重量认出旧鱼。"""
        old_cfg = dict(self.cfg, _bite_guid=b"O" * 16)
        self.st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
        self.st.update(in_water=True, fish_guid=b"O" * 16,
                       push_fish_guid=b"O" * 16, fish=old_cfg,
                       push_cfg=old_cfg, accepted_fish=old_cfg,
                       ack8_at=time.time(), hold_deadline=time.time() - 1)
        with patch.object(self.h, "_schedule_bite") as schedule:
            self.assertTrue(self.h._maybe_hold_timeout(
                self.session, self.st, ROD))
        schedule.assert_called_once()
        # 旧鱼必须留在推送历史里，不能随超时清掉。
        self.assertTrue(any(cfg is old_cfg
                            for cfg in (self.st["pushed_fish"] or ())))
        self.assertTrue(self.st["landed_prev_pending"])
        matched = handlers.match_landed_fish(
            self.st["accepted_fish"], self.st["fish"], self.st["pushed_fish"],
            old_cfg["physical_weight_g"] / 1000.0)
        self.assertIs(matched, old_cfg)

    def test_rebind_cancelled_when_player_lifts_rod(self):
        """重绑等待期间玩家提竿：鱼还在钩上，取消重推。"""
        self.active_fish()
        self.st.update(ack8_at=None, clicks=0, fight_count=0, in_water=True)
        self.h._maybe_repush_rod_bite(self.session, ROD, allow_rebind=True)
        self.assertGreater(self.st["resume_at"], 0)
        self.st["clicks"] = 1
        self.st["resume_at"] = time.time() - 1
        self.assertFalse(self.h._maybe_resume_bite(self.session, self.st, ROD))
        self.assertEqual(self.st["resume_at"], 0.0)
        self.assertEqual(len(self.h._conn.pushes), 0)

    def test_rebind_not_armed_without_allow_flag(self):
        """14/3 等普通补推路径不能把已接受的鱼当成丢鱼。"""
        self.active_fish()
        self.st.update(clicks=0, fight_count=0)
        self.assertFalse(self.h._maybe_repush_rod_bite(self.session, ROD))
        self.assertEqual(self.st["resume_at"], 0.0)

    def test_bottom_bite_waits_for_bottom_before_pick(self):
        """底钓抛竿后不抽鱼：等 14/7 报底部静止（0x800）后才抽鱼并推送。"""
        with patch.object(handlers.rigs, "load", return_value={"type": 12}), \
                patch.object(handlers, "BITE_FALL_PROTECT_S", 0.0):
            self.st["cast_at"] = time.time()
            self.st["env_fresh"] = True
            self.st["settled_now"] = False
            self.st["in_water"] = True
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True, wait_bottom=True)
            # 抛竿瞬间：只登记等待，不抽鱼、不推送。
            self.assertEqual(handlers.biterandom.pick.call_count, 0)
            self.assertEqual(len(self.h._conn.pushes), 0)
            self.assertIsNotNone(self.st["bottom_wait_token"])

            # 14/7 报底部静止：等待线程放过守门并抽鱼。
            self.st["settled_now"] = True
            self.join_pushes()
        self.assertEqual(handlers.biterandom.pick.call_count, 1)
        self.assertEqual(len(self.h._conn.pushes), 1)
        self.assertIsNone(self.st["bottom_wait_token"])

    def test_bottom_bite_timeout_falls_back_to_pick(self):
        """客户端一直不报 0x800：12 秒兜底放行，仍然只抽一次鱼。"""
        with patch.object(handlers.rigs, "load", return_value={"type": 12}), \
                patch.object(handlers, "BITE_FALL_PROTECT_S", 0.0), \
                patch.object(handlers, "BITE_SETTLE_TIMEOUT_S", 0.15):
            self.st["cast_at"] = time.time()
            self.st["env_fresh"] = True
            self.st["settled_now"] = False
            self.st["in_water"] = True
            started = time.time()
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True, wait_bottom=True)
            self.join_pushes()
            self.assertGreaterEqual(time.time() - started, 0.1)
        self.assertEqual(handlers.biterandom.pick.call_count, 1)
        self.assertEqual(len(self.h._conn.pushes), 1)

    def test_bottom_bite_duplicate_schedule_shares_one_wait(self):
        """14/2 兜底与 14/3 归位重复调度：同一次抛竿只抽一次鱼。"""
        with patch.object(handlers.rigs, "load", return_value={"type": 12}), \
                patch.object(handlers, "BITE_FALL_PROTECT_S", 0.0):
            self.st["cast_at"] = time.time()
            self.st["env_fresh"] = True
            self.st["settled_now"] = False
            self.st["in_water"] = True
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True, wait_bottom=True)
            token = self.st["bottom_wait_token"]
            # 14/3 的第二次调度：直接让位，不重置等待。
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True, wait_bottom=True)
            self.assertIs(self.st["bottom_wait_token"], token)
            self.st["settled_now"] = True
            self.join_pushes()
        self.assertEqual(handlers.biterandom.pick.call_count, 1)
        self.assertEqual(len(self.h._conn.pushes), 1)

    def test_non_bottom_rig_picks_immediately(self):
        """非底钓（手竿/路亚）不等待：调用时立即抽鱼并推送。"""
        with patch.object(handlers.rigs, "load", return_value={"type": 3}), \
                patch.object(handlers, "BITE_FALL_PROTECT_S", 0.0):
            self.st["cast_at"] = time.time()
            self.st["in_water"] = True
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True, wait_bottom=True)
            self.join_pushes()
        self.assertEqual(handlers.biterandom.pick.call_count, 1)
        self.assertEqual(len(self.h._conn.pushes), 1)


if __name__ == "__main__":
    unittest.main()
