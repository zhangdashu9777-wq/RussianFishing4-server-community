"""海图「随时判断」回归：判空之后不能让整杆作废。

用户口径（2026-11-14）：海图是随时判断的，底层没鱼时玩家收线换到另一个
水层、继续打状态仍然会有鱼。服务端不能在 14/2/14/3 时判空一次就锁死整杆，
必须在 14/7 的饵深/作动/钓组变化后重新判定。

这些用例全部用假传输与假账号，不读写真实数据库。
"""
import time
import unittest
from unittest.mock import Mock, patch

from rf4server import baitplan, biterandom, handlers


ROD = b"R" * 16
HOOK = b"H" * 16
UID = 990096
PLACE = "level_012_north_sea"


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now

    def time(self):
        return self.now


class NotStartedThread:
    """不真正启动线程：_schedule_bite 同步算完 cfg 就够了。"""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    def start(self):
        return None


def sea_context(depth=102.0, animation=0x480000, bait="pilkerlures_2677"):
    return {
        "rig_type": 50, "mount": 0,
        "foods": [{"id": bait, "slot": 300, "cls": 17, "hook_guid": HOOK}],
        "main": {"id": bait, "slot": 300, "cls": 17, "hook_guid": HOOK},
        "arms": [],
        "bait_depth_m": depth, "depth_m": depth, "animation": animation,
        "sea_interface_ok": False, "bobber_depth_m": None,
    }


class SeaObserveScheduleTests(unittest.TestCase):
    def setUp(self):
        h = self.h = handlers.Handlers.__new__(handlers.Handlers)
        h._push_tpl = b"\x00"
        h._conn = Mock()
        h._bite_cfg = None
        h._rig_states = {}
        h._last_rig = ROD
        h._skill_bonus = Mock(return_value=None)
        h._rig_hook = Mock(return_value=(HOOK, 100.0))
        self.st = h._rig_state(UID, ROD)
        self.st["in_water"] = True
        self.st["env_fresh"] = True
        self.st["bait_depth_m"] = 102.0
        self.st["qualification_animation"] = 0x480000
        self.blocked = {"bait_blocked": True, "observe": True,
                        "reason": "这些饵在这张图钓不到鱼"}

    def schedule(self, context):
        with patch.object(handlers.places, "load", return_value=PLACE), \
             patch.object(self.h, "_bait_context", return_value=context), \
             patch.object(handlers.biterandom, "pick",
                          return_value=dict(self.blocked)), \
             patch.object(handlers.threading, "Thread", NotStartedThread):
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True)
        return self.st

    def test_sea_empty_pool_enters_observe_instead_of_dead_end(self):
        st = self.schedule(sea_context())
        self.assertEqual(st["wait_bite"]["kind"], "observe")
        # 空池不缓存：下一轮判定必须重新抽，不能复用空结果。
        self.assertIsNone(st["bite_pick"])
        self.assertIsNone(st["bite_pick_gen"])
        self.assertIsNone(st["fish"])

    def test_non_sea_blocked_keeps_old_behaviour(self):
        st = self.schedule(sea_context())
        st["wait_bite"] = None
        with patch.object(handlers.places, "load", return_value="level_001_lake"), \
             patch.object(self.h, "_bait_context",
                          return_value=sea_context()), \
             patch.object(handlers.biterandom, "pick",
                          return_value={"bait_blocked": True,
                                        "reason": "这些饵在这张图钓不到鱼"}), \
             patch.object(handlers.threading, "Thread", NotStartedThread):
            self.h._schedule_bite(ROD, UID, delay=0.0, hook_guid=HOOK,
                                  in_water=True)
        # 淡水没有 observe 标记：保持旧行为，不挂重判。
        self.assertIsNone(st["wait_bite"])


class SeaObserveRepickTests(unittest.TestCase):
    def setUp(self):
        h = self.h = handlers.Handlers.__new__(handlers.Handlers)
        h._rig_states = {}
        h._push_tpl = b"\x00"
        h._conn = Mock()
        h._last_rig = ROD
        self.st = h._rig_state(UID, ROD)
        self.st["in_water"] = True
        self.st["env_fresh"] = True
        self.st["bait_depth_m"] = 102.0
        self.st["qualification_animation"] = 0x480000
        # 与 _schedule_bite 挂起观察时一致：last 就是判定当时的重判键。
        self.st["wait_bite"] = {
            "kind": "observe", "last": h._bite_state_key(sea_context()),
            "at": time.time(),
            "hook_guid": HOOK, "hook_strength": 100.0,
            "distance": 5.0, "in_water": True,
        }
        self.ctx = sea_context()
        self.sess = handlers.PlayerSession("", UID, "sea-observe-test", 1)

    def wear(self, depth, animation=0x480000):
        self.ctx["bait_depth_m"] = depth
        self.ctx["depth_m"] = depth
        self.ctx["animation"] = animation
        fields = {handlers.wear.REEL_SPEED_FIELD: 0.0,
                  "lanebkckgpi": animation,
                  "bjgjacahgkn": -depth}
        with patch.object(handlers, "reel_state", return_value=fields), \
             patch.object(self.h, "_bait_context", return_value=self.ctx), \
             patch.object(self.h, "_schedule_bite") as schedule:
            self.h._wear_reel(self.sess, b"\x01\x00\x0c" + ROD)
        return schedule

    def test_first_report_only_anchors_the_state(self):
        # 第一次判定就是挂起时用的同一状态：不重复抽签。
        self.wear(102.0).assert_not_called()
        self.wear(102.0).assert_not_called()

    def test_reeling_to_another_layer_repicks(self):
        self.wear(102.0).assert_not_called()
        # 收线到 45 米（另一个水层）：必须重新判定。
        self.wear(45.0).assert_called_once()

    def test_changing_action_repicks(self):
        self.wear(102.0).assert_not_called()
        # 从底层运动切到轻抽（0x10000）：必须重新判定。
        self.wear(102.0, animation=0x850400).assert_called_once()

    def test_sub_meter_jitter_does_not_repick(self):
        self.wear(102.0).assert_not_called()
        self.wear(102.2).assert_not_called()

    def test_trolling_waits_until_jig_on_the_same_cast(self):
        self.st["wait_bite"]["kind"] = "action"
        for mask in (0x4000, 0x4400, 0x804000):
            self.wear(102.0, animation=mask).assert_not_called()
        self.wear(102.0, animation=0x4080).assert_called_once()

    def test_jig_step_change_repicks(self):
        self.wear(102.0).assert_not_called()
        # 切到 Jig梯阶（0x80）：这也是一种作动，必须重新判定。
        self.wear(102.0, animation=0x80).assert_called_once()


class SeaObserveDataTests(unittest.TestCase):
    def test_baitplan_marks_sea_empty_pool_as_observe(self):
        cat = baitplan.catalog()
        if "color_bead_001" not in (cat.get("lure_items") or {}):
            self.skipTest("目录里没有本用例的样本拟饵")
        # 颜色珠（形式=吸引成分）没有任何海图鱼吃，也没有可兜底的大类；
        # 11 米浅水 + 底层运动：池子为空，但海图只能观察，不能返回「这杆没鱼」。
        result = baitplan.distribution(
            PLACE, sea_context(depth=11.0, bait="color_bead_001"), None)
        self.assertFalse(result.get("weights"))
        self.assertTrue(result.get("observe"))

    def test_jig_step_counts_as_an_action(self):
        # 用户口径（2026-11-14）：Jig梯阶（0x80）同样会发鱼，不能当无动作。
        result = baitplan.distribution(
            PLACE, sea_context(depth=102.0, animation=0x80), None)
        self.assertTrue(result.get("weights"))

    def test_trolling_uses_the_same_idle_draw(self):
        for mask in (0x4000, 0x4400, 0x804000):
            for eligible in (False, True):
                with self.subTest(mask=mask, eligible=eligible):
                    ctx = sea_context(animation=mask)
                    ctx["sea_interface_ok"] = eligible
                    result = baitplan.distribution(PLACE, ctx)
                    self.assertEqual(bool(result["weights"]), eligible)
                    self.assertEqual(bool(result.get("wait_action")), not eligible)

    def test_trolling_keeps_the_idle_reschedule_key(self):
        idle = handlers.Handlers._bite_state_key(sea_context(animation=0x880000))
        for mask in (0x4000, 0x4400, 0x804000):
            self.assertEqual(idle, handlers.Handlers._bite_state_key(
                sea_context(animation=mask)))

    def test_plain_retrieval_still_waits(self):
        # 只有 UniformMotion(0x400) 不算作动：仍然挂起等手法。
        result = baitplan.distribution(
            PLACE, sea_context(depth=102.0, animation=0x400), None)
        self.assertFalse(result.get("weights"))
        self.assertTrue(result.get("wait_action"))

    def test_biterandom_forwards_observe_flag(self):
        policy = {"species": None, "weights": {}, "observe": True,
                  "reason": "这些饵在这张图钓不到鱼"}
        with patch.object(biterandom.baitplan, "pick", return_value=policy), \
             patch.object(biterandom, "load_config", return_value={"enabled": True}):
            cfg = biterandom.pick(PLACE, userid=UID, context=sea_context())
        self.assertTrue(cfg.get("bait_blocked"))
        self.assertTrue(cfg.get("observe"))


if __name__ == "__main__":
    unittest.main()
