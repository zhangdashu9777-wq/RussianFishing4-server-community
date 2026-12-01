"""海钓多饵钓组：上鱼只磨损鱼咬中的那一组软饵/配件。"""
import importlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs, wear

ROOT = Path(__file__).resolve().parents[1]


class MarineBiteWearTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-marine-wear-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("Marine wear angler")
        self.sess = PlayerSession("marine-wear", self.uid, "Marine wear angler", 2)
        self.h = Handlers(Templates())
        self.h._schedule_rig_push = Mock()
        self.rod = inventory.add_purchase(self.uid, "tele_10112_4")[0]
        # 两组辅助钩串：1001 钩 + 1002/1003 饵，1005 钩 + 1006 饵。
        self.hook_a = inventory.add_purchase(self.uid, "orig_20008_14")[0]
        self.hook_b = inventory.add_purchase(self.uid, "orig_20008_14")[0]
        self.bead_a1 = inventory.add_purchase(self.uid, "color_bead_001")[0]
        self.bead_a2 = inventory.add_purchase(self.uid, "color_bead_002")[0]
        self.bead_b = inventory.add_purchase(self.uid, "color_bead_003")[0]
        rigs.save(self.uid, self.rod, {
            "type": 50, "name": "marine-multi-bait", "line": None,
            "reel": None, "tip": None,
            "comps": [
                [12, self.hook_a, 1001],
                [17, self.bead_a1, 1002],
                [17, self.bead_a2, 1003],
                [12, self.hook_b, 1005],
                [17, self.bead_b, 1006],
            ],
        })

    def tearDown(self) -> None:
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def used(self, guid, part):
        return wear.used(self.uid, guid, part)

    def test_only_bitten_arm_wears(self):
        """咬钩点在 arm 1：只磨 1001-1004 组的钩/软饵，arm 2 保持完好。"""
        cfg = {"bait_policy": {"food_arm": 1, "food_slot": 1002,
                               "hook_guid": self.hook_a,
                               "food_guid": self.bead_a1}}
        self.h._wear_fish(self.sess, self.rod, cfg)
        self.assertAlmostEqual(self.used(self.hook_a, "hook"), 1.0, places=6)
        self.assertAlmostEqual(self.used(self.bead_a1, "lure.body"), 1.0, places=6)
        self.assertAlmostEqual(self.used(self.bead_a2, "lure.body"), 1.0, places=6)
        # 另一组（1005/1006）完全没磨。
        self.assertEqual(self.used(self.hook_b, "hook"), 0.0)
        self.assertEqual(self.used(self.bead_b, "lure.body"), 0.0)

    def test_other_arm_bite_wears_only_that_arm(self):
        """咬钩点在 arm 2：反过来只磨 1005/1006，arm 1 不动。"""
        cfg = {"bait_policy": {"food_arm": 2, "food_slot": 1006,
                               "hook_guid": self.hook_b,
                               "food_guid": self.bead_b}}
        self.h._wear_fish(self.sess, self.rod, cfg)
        self.assertAlmostEqual(self.used(self.hook_b, "hook"), 1.0, places=6)
        self.assertAlmostEqual(self.used(self.bead_b, "lure.body"), 1.0, places=6)
        self.assertEqual(self.used(self.hook_a, "hook"), 0.0)
        self.assertEqual(self.used(self.bead_a1, "lure.body"), 0.0)
        self.assertEqual(self.used(self.bead_a2, "lure.body"), 0.0)

    def test_missing_bite_point_keeps_whole_rig_wear(self):
        """没有咬钩点信息（固定鱼/旧数据）时退回原来的整套扣减。"""
        self.h._wear_fish(self.sess, self.rod)
        for guid in (self.hook_a, self.hook_b):
            self.assertAlmostEqual(self.used(guid, "hook"), 1.0, places=6)
        for guid in (self.bead_a1, self.bead_a2, self.bead_b):
            self.assertAlmostEqual(self.used(guid, "lure.body"), 1.0, places=6)

    def test_main_rod_bite_does_not_touch_auxiliary_arms(self):
        """咬钩点在主轴（arm 0）：辅助钩串的软饵/钩不磨损。"""
        main_lure = inventory.add_purchase(self.uid, "color_bead_004")[0]
        state = rigs.load(self.uid, self.rod)
        state["comps"].append([17, main_lure, 300])
        rigs.save(self.uid, self.rod, state)
        cfg = {"bait_policy": {"food_arm": 0, "food_slot": 300,
                               "food_guid": main_lure}}
        self.h._wear_fish(self.sess, self.rod, cfg)
        self.assertAlmostEqual(self.used(main_lure, "lure.body"), 1.0, places=6)
        self.assertEqual(self.used(self.bead_a1, "lure.body"), 0.0)
        self.assertEqual(self.used(self.bead_b, "lure.body"), 0.0)
        self.assertEqual(self.used(self.hook_a, "hook"), 0.0)

    def test_other_main_slot_keeps_intact(self):
        """主轴有多个挂饵位置：咬 300 时 325 的饵与主钩之外的钩不磨。"""
        lure_300 = inventory.add_purchase(self.uid, "color_bead_004")[0]
        lure_325 = inventory.add_purchase(self.uid, "color_bead_005")[0]
        main_hook = inventory.add_purchase(self.uid, "orig_20008_14")[0]
        state = rigs.load(self.uid, self.rod)
        state["comps"] += [[17, lure_300, 300], [17, lure_325, 325],
                           [12, main_hook, 250]]
        rigs.save(self.uid, self.rod, state)
        cfg = {"bait_policy": {"food_arm": 0, "food_slot": 300,
                               "food_guid": lure_300}}
        self.h._wear_fish(self.sess, self.rod, cfg)
        self.assertAlmostEqual(self.used(lure_300, "lure.body"), 1.0, places=6)
        # 主钩是这个位置的一部分：一起磨。
        self.assertAlmostEqual(self.used(main_hook, "hook"), 1.0, places=6)
        # 同一主轴上的另一个饵槽保持完好。
        self.assertEqual(self.used(lure_325, "lure.body"), 0.0)


if __name__ == "__main__":
    unittest.main()
