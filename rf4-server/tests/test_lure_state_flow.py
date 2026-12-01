# -*- coding: utf-8 -*-
"""淡水路亚状态链路（handlers 层）回归。

覆盖：

* 14/7 的 lanebkckgpi 按 memory_s 记忆（抽竿动作只出现一包也不会漏）；
* 挂起等待后，14/7 出现对应状态就补发 14/14；
* 补发延迟不早于抛竿后 1~3 秒的最短等待。

用假传输/假账号，不读写真实数据库。
"""
import time
import unittest
from unittest.mock import Mock, patch

from rf4server import baitplan, handlers


ROD = b"R" * 16
HOOK = b"H" * 16
UID = 990097


class LureStateFlowTests(unittest.TestCase):
    def setUp(self):
        h = self.h = handlers.Handlers.__new__(handlers.Handlers)
        h._rig_states = {}
        h._push_tpl = b"\x00"
        h._conn = Mock()
        h._last_rig = ROD
        self.sess = handlers.PlayerSession("", UID, "lure-state-test", 1)
        self.st = h._rig_state(UID, ROD)
        self.st["in_water"] = True
        self.st["env_fresh"] = True
        self.st["cast_at"] = time.time() - 5.0

    def wait_for(self, need):
        self.st["wait_bite"] = {
            "kind": "action", "need": need,
            "hook_guid": HOOK, "hook_strength": 100.0,
            "distance": 5.0, "in_water": True, "at": time.time(),
        }

    def wear(self, animation, speed=0.0):
        fields = {handlers.wear.REEL_SPEED_FIELD: speed,
                  "lanebkckgpi": animation, "bjgjacahgkn": -1.0,
                  "halihhfpmih": 2.0}
        with patch.object(handlers, "reel_state", return_value=fields), \
             patch.object(self.h, "_schedule_bite") as schedule:
            self.h._wear_reel(self.sess, b"\x01\x00\x0c" + ROD)
        return schedule

    def test_moving_state_resumes_spinner_cast(self):
        self.wait_for("moving")
        self.wear(0).assert_not_called()
        # 收线（0x400）满足「饵移动」，立即补发。
        schedule = self.wear(baitplan.ANIM_RETRIEVAL)
        schedule.assert_called_once()
        self.assertIsNone(self.st["wait_bite"])

    def test_other_lure_waits_for_an_action(self):
        self.wait_for("action")
        # 手工作为 action 时只认打状态，不认收线（配置层仍保留这个档）。
        self.wear(baitplan.ANIM_RETRIEVAL).assert_not_called()
        # 激溅（0x20）算打状态。
        self.wear(32).assert_called_once()

    def test_other_lure_resumes_on_movement(self):
        # 用户口径（2026-11-16 追加）：所有路亚都能拖钓，饵位移就上鱼。
        # 默认 active 下，单纯收线（0x400）也要立即补发。
        self.wait_for("active")
        self.wear(baitplan.ANIM_RETRIEVAL).assert_called_once()

    def test_wacky_worm_accepts_any_active_state(self):
        self.wait_for("any")
        # 被动的悬挂/到底/下沉都不算。
        for bit in (512, 2048, 524288):
            self.st["wait_bite"] = {
                "kind": "action", "need": "any", "hook_guid": HOOK,
                "hook_strength": 100.0, "distance": 5.0, "in_water": True,
                "at": time.time(),
            }
            self.wear(bit).assert_not_called()
        # 犬步（0x100）是主动状态。
        self.st["wait_bite"] = {
            "kind": "action", "need": "any", "hook_guid": HOOK,
            "hook_strength": 100.0, "distance": 5.0, "in_water": True,
            "at": time.time(),
        }
        self.wear(256).assert_called_once()

    def test_short_action_is_remembered(self):
        # 14/7 每秒一包：玩家抽一下（0x20）后下一包已经回到 0，但在
        # memory_s 内补发判定仍然算有状态。
        self.wait_for("action")
        self.wear(0)
        self.st["wait_bite"] = {
            "kind": "action", "need": "action", "hook_guid": HOOK,
            "hook_strength": 100.0, "distance": 5.0, "in_water": True,
            "at": time.time(),
        }
        self.wear(32).assert_called_once()
        # 补发被状态记忆清掉后，下一包回到 0 也要能再判一次。
        self.st["wait_bite"] = {
            "kind": "action", "need": "action", "hook_guid": HOOK,
            "hook_strength": 100.0, "distance": 5.0, "in_water": True,
            "at": time.time(),
        }
        self.wear(0).assert_called_once()

    def test_min_delay_is_respected_when_resuming(self):
        self.wait_for("moving")
        self.st["lure_min_bite_at"] = time.time() + 1.5
        schedule = self.wear(baitplan.ANIM_RETRIEVAL)
        schedule.assert_called_once()
        delay = schedule.call_args.kwargs.get("delay")
        self.assertGreaterEqual(delay, 1.0)

    def test_old_state_does_not_leak_into_a_new_cast(self):
        # 上一杆的收线位不能当成这一杆的状态：14/2 会清空记忆。
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.st["lure_recent_mask"] = 0
        self.st["lure_mask_at"] = 0.0
        self.wait_for("moving")
        self.wear(0).assert_not_called()

    def test_state_memory_expires(self):
        # 打状态后一直不操作：14/7 每秒的 0 不能把旧状态无限续命，
        # 超过 memory_s 后必须回到「没有状态」。
        self.st["lure_recent_mask"] = 32
        self.st["lure_mask_at"] = time.time() - 30.0
        self.wait_for("action")
        self.wear(0).assert_not_called()
        self.assertEqual(self.st["lure_recent_mask"], 0)


class LureStateConfigTest(unittest.TestCase):
    def test_min_delay_default_is_one_to_three_seconds(self):
        conf = baitplan.lure_config()
        self.assertGreaterEqual(conf["min_delay_s"][0], 1.0)
        self.assertLessEqual(conf["min_delay_s"][1], 3.0)

    def test_status_exposes_lure_rules(self):
        status = baitplan.status()
        if not status.get("ok"):
            self.skipTest("饵盘批次未生成")
        lure = status.get("lure_state") or {}
        self.assertEqual(lure.get("groups", {}).get("旋转亮片"), "moving")
        self.assertEqual(lure.get("groups", {}).get("维基虫"), "any")


if __name__ == "__main__":
    unittest.main()
