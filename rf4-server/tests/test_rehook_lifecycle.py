"""A confirmed loss can schedule the next fish without starting a new cast.

Exercise real 14/12 handling and 14/14 encoding with a deterministic clock and
queued workers. All state databases point to a temporary directory.
"""
import importlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto.wire import RpcError
from rf4server import handlers
from rf4state import dbutil


DATA = Path(__file__).resolve().parents[1] / "data"
ROD = b"R" * 16
OTHER_ROD = b"S" * 16
HOOK = b"H" * 16
UID = 990079


def event(rod, fish, state):
    return (b"\x03\x00\x0c" + rod + b"\x0c" + fish
            + b"\x01\x18\x00\x00\x00" + bytes((state,)) + bytes(12))


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def time(self):
        return self.now

    def sleep(self, duration):
        self.now += max(0.0, float(duration))


class QueuedThread:
    def __init__(self, queue, *, target, args=(), kwargs=None, **unused):
        self.queue = queue
        self.target = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.queue.append(self.target)


class RehookLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-rehook-")
        self.patches = []
        db = str(Path(self.temp.name) / "accounts.db")
        for path in (DATA.parent / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.start_patch(patch.object(module, "DB", db))
        self.cfg = json.loads((DATA / "bite_fish.json").read_text(encoding="utf-8"))
        self.cfg.update(species="c.carp", weight_g=1000, physical_weight_g=1000,
                        length_m=.3, fish_size=1, randomized=True)
        self.clock = FakeClock()
        self.queue = []
        self.pushes = []
        self.h = h = handlers.Handlers.__new__(handlers.Handlers)
        h._push_tpl = bytes.fromhex(json.loads(
            (DATA / "templates" / "push.json").read_text(encoding="utf-8"))["14/14"]["payload"])
        h._bite_cfg = None
        h._rig_states = {}
        h._fish_enabled = True
        h._last_rig = ROD
        h._held_rod = ROD
        h.stats = {}
        h.extra = {}
        h._conn = Mock()
        h._conn.push.side_effect = self.accept_push
        h._skill_bonus = Mock(return_value=None)
        h._rig_hook = Mock(return_value=(HOOK, 100))
        h._assert_rig_usable = Mock()
        h._maintain_tours = Mock()
        h._throw_response = Mock(return_value=b"\x00")
        # This fixture has synthetic users; real event accounting is covered
        # by test_playerstats with authenticated temporary accounts.
        h._record_cast = Mock()
        h._record_fish_loss = Mock()
        h._reel_state = b"\x00"
        h._sanitize_rig_arrays = Mock(side_effect=lambda payload, session: payload)
        h._consume_pva = Mock()
        h._reset_snag_state = Mock()
        self.session = handlers.PlayerSession("", UID, "rehook-offline", 1)
        patches = [
            patch.object(handlers.places, "load", return_value="level_001_lake"),
            patch.object(handlers.biterandom, "pick", side_effect=lambda *a, **k: dict(self.cfg)),
            patch.object(handlers.biterandom, "describe", return_value="test fish"),
            patch.object(handlers.rigs, "load", return_value={"type": 3}),
            patch.object(handlers.progression, "activate_happy_hour"),
            patch.object(handlers, "BITE_ACK_WINDOW", .05),
            patch.object(handlers, "BITE_POLE_DELAY", .25),
            patch.object(handlers, "BITE_RETRY_GAP", 0.0),
            patch.object(handlers, "REHOOK_ENABLED", True),
            patch.object(handlers, "REHOOK_DELAY", .5),
            patch.object(handlers, "REHOOK_COOLDOWN_MIN", 2.0),
            patch.object(handlers, "REHOOK_COOLDOWN_MAX", 2.0),
            patch.object(handlers, "REHOOK_MAX_PER_CAST", 20),
            patch.object(handlers.time, "time", side_effect=self.clock.time),
            patch.object(handlers.time, "sleep", side_effect=self.clock.sleep),
            patch.object(handlers.threading, "Thread",
                         side_effect=lambda *a, **k: QueuedThread(self.queue, *a, **k)),
        ]
        for p in patches:
            self.start_patch(p)

    def start_patch(self, p):
        p.start()
        self.patches.append(p)

    def tearDown(self):
        self.queue.clear()
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def drain(self):
        count = 0
        while self.queue:
            count += 1
            self.assertLess(count, 20, "rehook workers scheduled an unbounded loop")
            self.queue.pop(0)()

    def state(self, rod=ROD):
        return self.h._rig_state(UID, rod)

    def accept_push(self, category, command, payload):
        self.assertEqual((category, command), (14, 14))
        start = payload.find(b"\x02\x00\x0c")
        self.assertGreaterEqual(start, 0)
        rod = payload[start + 3:start + 19]
        fish = self.state(rod)["fish_guid"]
        self.assertIn(fish, payload, "the actual 14/14 payload must carry the current fish GUID")
        self.pushes.append({"rod": rod, "fish": fish, "at": self.clock.now,
                            "payload": payload})
        self.h.handle("14/12", event(rod, fish, 8), self.session)

    def first_bite(self, rod=ROD, *, strike=True):
        st = self.state(rod)
        st.update(handlers.Handlers._RIG_STATE_DEFAULTS)
        st.update(in_water=True, cast_dist=25.0)
        self.h._schedule_bite(rod, UID, delay=0, hook_guid=HOOK, in_water=True)
        self.drain()
        self.assertIsNotNone(st["accepted_fish"])
        fish = st["fish_guid"]
        if strike:
            self.h.handle("14/11", b"\x04\x00\x0c" + rod + b"\x0c" + fish, self.session)
            self.assertGreater(st["clicks"], 0)
        return fish

    def loss(self, fish, state=1, rod=ROD):
        self.h.handle("14/12", event(rod, fish, state), self.session)

    def test_confirmed_loss_after_striking_sends_a_distinct_second_fish(self):
        for status in (1, 5):
            with self.subTest(status=status):
                self.pushes.clear()
                first = self.first_bite()
                self.loss(first, status)
                self.assertTrue(self.queue, "normal post-strike loss must queue another bite")
                self.drain()
                self.assertEqual(len(self.pushes), 2)
                self.assertNotEqual(self.pushes[-1]["fish"], first)
                self.assertEqual(self.pushes[-1]["rod"], ROD)
                self.assertTrue(self.state()["in_water"])
                self.assertIsNotNone(self.state()["accepted_fish"])
                self.assertEqual(self.state()["clicks"], 0)

    def test_loss_during_cooldown_waits_and_delivers_without_another_client_event(self):
        first = self.first_bite()
        deadline = self.clock.now + 8.0
        self.state()["rehook_until"] = deadline
        self.loss(first, 5)
        self.assertEqual(len(self.pushes), 1)
        self.assertTrue(self.queue, "cooldown must delay the confirmed loss, not drop it")
        self.drain()
        self.assertEqual(len(self.pushes), 2)
        self.assertGreaterEqual(self.pushes[-1]["at"], deadline)
        self.assertNotEqual(self.pushes[-1]["fish"], first)

    def test_duplicate_old_loss_before_and_after_delivery_does_not_spawn_extra_fish(self):
        first = self.first_bite()
        self.loss(first)
        self.loss(first, 5)
        self.drain()
        self.assertEqual(len(self.pushes), 2)
        second = self.pushes[-1]["fish"]
        self.loss(first)
        self.loss(first, 5)
        self.drain()
        self.assertEqual(len(self.pushes), 2)
        self.assertEqual(self.state()["fish_guid"], second)
        # A later *current* fish loss must still work during the cooldown.
        self.loss(second, 5)
        self.drain()
        self.assertEqual(len(self.pushes), 3)
        self.assertEqual(len({p["fish"] for p in self.pushes}), 3)

    def test_rod_ready_and_rod_switch_cannot_bypass_pending_rehook_cooldown(self):
        first = self.first_bite()
        deadline = self.clock.now + 8.0
        self.state()["rehook_until"] = deadline
        self.loss(first, 5)
        self.assertTrue(self.queue)
        pending_workers = len(self.queue)
        self.h.handle("14/3", b"\x02\x00\x0c" + ROD, self.session)
        self.assertFalse(self.h._maybe_repush_rod_bite(self.session, ROD, delay=0))
        self.assertEqual(len(self.queue), pending_workers)
        self.assertEqual(len(self.pushes), 1)
        self.drain()
        self.assertEqual(len(self.pushes), 2)
        self.assertGreaterEqual(self.pushes[-1]["at"], deadline)

    def test_retrieve_line_break_and_map_change_cancel_waiting_rehook(self):
        for cancellation in ("retrieve", "line_break", "map_change"):
            with self.subTest(cancellation=cancellation):
                self.pushes.clear()
                first = self.first_bite()
                self.state()["rehook_until"] = self.clock.now + 5.0
                self.loss(first)
                self.assertTrue(self.queue)
                if cancellation == "retrieve":
                    self.h.handle("14/4", b"\x01\x00\x0c" + ROD, self.session)
                elif cancellation == "line_break":
                    self.h._end_broken_cast(self.session, ROD)
                else:
                    self.h._reset_bite_state(self.session, "offline test map change")
                self.drain()
                self.assertEqual(len(self.pushes), 1)
                self.assertIsNone(self.state()["accepted_fish"])

    def test_new_cast_cancels_old_waiting_rehook_and_only_sends_its_own_fish(self):
        first = self.first_bite()
        self.state()["rehook_until"] = self.clock.now + 10.0
        self.loss(first)
        self.assertTrue(self.queue)
        args = (b"\x03\x00\x0c" + ROD + b"\x01\x13\x00\x00\x00"
                + struct.pack("<ff", 15.0, 0.0) + b"\x00")
        self.h.handle("14/2", args, self.session)
        self.drain()
        self.assertEqual(len(self.pushes), 2)
        self.assertNotEqual(self.pushes[-1]["fish"], first)
        self.assertEqual(self.state()["cast_dist"], 15.0)
        self.assertEqual(self.state()["rehook_count"], 0)

    def test_other_rod_retrieve_does_not_cancel_loss_on_this_rod(self):
        first = self.first_bite(ROD)
        self.first_bite(OTHER_ROD)
        self.h._last_rig = OTHER_ROD
        self.loss(first, rod=ROD)
        self.h.handle("14/4", b"\x01\x00\x0c" + OTHER_ROD, self.session)
        self.drain()
        self.assertEqual(len(self.pushes), 3)
        self.assertEqual([p["rod"] for p in self.pushes], [ROD, OTHER_ROD, ROD])
        self.assertIsNotNone(self.state(ROD)["accepted_fish"])
        self.assertIsNone(self.state(OTHER_ROD)["accepted_fish"])
        self.assertFalse(self.state(OTHER_ROD)["in_water"])

    def test_foreign_loss_and_still_hooked_fish_do_not_queue_replacement(self):
        first = self.first_bite(strike=False)
        for status in (1, 5):
            self.loss(b"X" * 16, status)
        self.assertFalse(self.h._maybe_rehook(self.session, rig=ROD))
        self.assertFalse(self.h._maybe_rehook(self.session, rig=ROD, snap=(30.0, 0.0, 1.0)))
        self.assertFalse(self.queue)
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(self.state()["fish_guid"], first)
        self.assertIsNotNone(self.state()["accepted_fish"])

    def test_missing_hook_or_broken_equipment_before_delivery_prevents_rehook(self):
        for missing in ("hook", "equipment"):
            with self.subTest(missing=missing):
                self.h._rig_hook.return_value = (HOOK, 100)
                self.h._assert_rig_usable.side_effect = None
                self.pushes.clear()
                first = self.first_bite()
                self.state()["rehook_until"] = self.clock.now + 5.0
                self.loss(first)
                self.assertTrue(self.queue)
                if missing == "hook":
                    self.h._rig_hook.return_value = (None, None)
                else:
                    self.h._assert_rig_usable.side_effect = RpcError("equipment damaged")
                self.drain()
                self.assertEqual(len(self.pushes), 1)

    def test_late_rod_ready_cannot_bypass_disabled_rehook_or_cast_limit(self):
        for restriction in ("disabled", "limit"):
            with self.subTest(restriction=restriction):
                self.pushes.clear()
                first = self.first_bite()
                count = handlers.REHOOK_MAX_PER_CAST if restriction == "limit" else 0
                self.state().update(rehook_count=count, fight_count=2)
                with patch.object(handlers, "REHOOK_ENABLED", restriction != "disabled"):
                    self.loss(first)
                    self.assertFalse(self.queue)
                    self.assertIsNone(self.state()["accepted_fish"])
                    self.assertIsNone(self.state()["fish"])
                    for _ in range(2):
                        self.h.handle("14/3", b"\x02\x00\x0c" + ROD, self.session)
                    self.assertFalse(self.h._maybe_repush_rod_bite(self.session, ROD))
                    self.assertFalse(self.queue, "late rod readiness must not reopen a lost bite")
                    self.assertEqual(self.state()["rehook_count"], count)
                    self.assertEqual(len(self.pushes), 1)
                    # The restriction belongs to this cast; an actual recast
                    # still gets its normal first fish, including RF4_REHOOK=0.
                    args = (b"\x03\x00\x0c" + ROD + b"\x01\x13\x00\x00\x00"
                            + struct.pack("<ff", 15.0, 0.0) + b"\x00")
                    self.h.handle("14/2", args, self.session)
                    self.drain()
                    self.assertEqual(len(self.pushes), 2)
                    self.assertNotEqual(self.pushes[-1]["fish"], first)
                    self.assertTrue(self.state()["in_water"])
                    self.assertIsNotNone(self.state()["accepted_fish"])
                    self.assertEqual(self.state()["rehook_count"], 0)

    def test_old_worker_gear_failure_cannot_cancel_a_new_cast(self):
        first = self.first_bite()
        self.loss(first)
        self.assertEqual(len(self.queue), 1)
        abandoned_fish = self.state()["fish_guid"]
        next_cast_fish = []

        def recast_during_old_validation(*unused):
            # Let the request thread complete a new cast while the old
            # worker's gear check is in progress, then finish that old check.
            self.h._assert_rig_usable.side_effect = None
            args = (b"\x03\x00\x0c" + ROD + b"\x01\x13\x00\x00\x00"
                    + struct.pack("<ff", 35.0, 0.0) + b"\x00")
            self.h.handle("14/2", args, self.session)
            next_cast_fish.append(self.state()["fish_guid"])
            raise RpcError("old cast gear check completed after recasting")

        self.h._assert_rig_usable.side_effect = recast_during_old_validation
        self.drain()
        self.assertEqual(len(next_cast_fish), 1)
        self.assertEqual(len(self.pushes), 2)
        self.assertEqual(self.pushes[-1]["fish"], next_cast_fish[0])
        self.assertNotIn(abandoned_fish, [p["fish"] for p in self.pushes])
        self.assertNotEqual(next_cast_fish[0], first)
        self.assertTrue(self.state()["in_water"])
        self.assertEqual(self.state()["cast_dist"], 35.0)
        self.assertIsNotNone(self.state()["accepted_fish"])
        self.assertFalse(self.state()["rehook_pending"])

    def test_changed_bait_during_rehook_refreshes_the_same_cast_once(self):
        first = self.first_bite()
        old = {"rig_type": 3, "foods": [{"id": "old", "hook_guid": HOOK}]}
        new = {"rig_type": 3, "foods": [{"id": "new", "hook_guid": HOOK}]}
        context = Mock(return_value=old)
        self.h._bait_context = context

        def pick(*args, context, **kwargs):
            policy = {"equipment": handlers.baitplan.fingerprint(context), "hook_guid": HOOK}
            return dict(self.cfg, bait_policy=policy)

        with patch.object(handlers.biterandom, "pick", side_effect=pick) as draw:
            self.loss(first)
            self.assertTrue(self.state()["rehook_pending"])
            context.return_value = new
            self.drain()
        self.assertEqual(draw.call_count, 2)
        self.assertEqual(len(self.pushes), 2)
        self.assertEqual(self.state()["rehook_count"], 1)
        self.assertFalse(self.state()["rehook_pending"])

    def test_blocked_rehook_does_not_leave_the_rod_waiting_on_a_worker(self):
        first = self.first_bite()
        with patch.object(handlers.biterandom, "pick", return_value={"bait_blocked": True}):
            self.loss(first)
        self.assertFalse(self.queue)
        self.assertFalse(self.state()["rehook_pending"])
        self.assertIsNone(self.state()["fish"])

    def test_stale_fight_during_cooldown_cannot_award_unsent_replacement(self):
        first = self.first_bite()
        self.state()["rehook_until"] = self.clock.now + 8.0
        self.loss(first)
        self.assertTrue(self.state()["rehook_pending"])
        args = (b"\x02\x00\x0c" + ROD + b"\x01\x15\x00\x00\x00"
                + struct.pack("<fff", 1.0, 1.0, 1.0))
        self.h.handle("14/8", args, self.session)
        self.assertIsNone(self.state()["fight_state"])
        self.assertEqual(self.state()["fight_count"], 0)
        with patch.object(handlers.progression, "award_catch",
                          side_effect=AssertionError("unsent fish must not be awarded")):
            self.h.handle("14/4", b"\x01\x00\x0c" + ROD, self.session)
        self.drain()
        self.assertEqual(len(self.pushes), 1)
        self.assertFalse(self.state()["in_water"])
        self.assertIsNone(self.state()["accepted_fish"])

    def test_zero_weight_fight_report_after_striking_waits_out_rehook_cooldown(self):
        first = self.first_bite()
        self.h.handle("14/9", b"\x01\x00\x0c" + ROD, self.session)
        self.assertGreater(self.state()["clicks"], 0)
        deadline = self.clock.now + 8.0
        self.state()["rehook_until"] = deadline

        def report(weight):
            args = (b"\x02\x00\x0c" + ROD + b"\x01\x15\x00\x00\x00"
                    + struct.pack("<fff", 10.0, 1.0, weight))
            self.h.handle("14/8", args, self.session)

        report(1.0)
        self.assertFalse(self.queue)
        self.assertEqual(self.state()["fish_guid"], first)
        self.assertTrue(self.state()["fight_had_fish"])
        report(0.0)
        self.assertEqual(len(self.queue), 1)
        self.assertTrue(self.state()["rehook_pending"])
        self.assertIsNone(self.state()["accepted_fish"])
        self.assertEqual(self.state()["clicks"], 0)
        report(0.0)
        self.assertEqual(len(self.queue), 1, "repeated empty snapshots must not duplicate the worker")
        self.drain()
        self.assertEqual(len(self.pushes), 2)
        self.assertGreaterEqual(self.pushes[-1]["at"], deadline)
        self.assertNotEqual(self.pushes[-1]["fish"], first)
        self.assertTrue(self.state()["in_water"])
        self.assertIsNotNone(self.state()["accepted_fish"])
        self.assertFalse(self.state()["rehook_pending"])


if __name__ == "__main__":
    unittest.main()
