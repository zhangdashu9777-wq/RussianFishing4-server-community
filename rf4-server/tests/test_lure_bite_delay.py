# -*- coding: utf-8 -*-
"""淡水路亚/海钓「动作后延迟」回归（用户 2026-11-16 口径）。

规则：

* 路亚普通：按抛竿距离线性换算，10 米内 3 秒、100 米及以上 15 秒；
* 路亚拖钓（船钓，14/7 的 lanebkckgpi 带 0x4000）：数据不变，随机 10~25 秒；
* 海钓：动作满足后随机 5~15 秒；
* 海钓快发鱼种（用户 2026-11-17 口径：大西洋鲱 / 大西洋鲭 / 沙丁鱼 /
  竹刀鱼）：有状态直接推 14/14，不吃海钓延迟，也不吃蹲星饵延迟；
* 手竿/水底不受影响；切竿补推（复用已经咬钩的那条鱼）不延迟。

用假传输/假账号与固定鱼配置，不读写真实数据库。
"""
import json
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

from rf4server import baitplan, handlers


DATA = Path(__file__).resolve().parents[1] / "data"
ROD = b"R" * 16
HOOK = b"H" * 16
UID = 990098


class LureBiteDelayTests(unittest.TestCase):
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
        h._conn = Mock()
        h._skill_bonus = Mock(return_value=None)
        h._rig_hook = Mock(return_value=(HOOK, 100))
        self.rig_type = 5           # 默认当路亚钓组，用例里按需改
        self.st = h._rig_state(UID, ROD)
        self.st["in_water"] = True
        self.patches = [
            patch.object(handlers.places, "load", return_value="level_001_lake"),
            patch.object(handlers.biterandom, "pick",
                         side_effect=lambda *a, **k: dict(self.cfg)),
            patch.object(handlers.biterandom, "describe", return_value="test fish"),
            patch.object(handlers.rigs, "load",
                         side_effect=lambda *a, **k: {"type": self.rig_type}),
            patch.object(handlers.namedfish, "apply_to_bite", return_value=None),
            patch.object(handlers.fish_market, "grade_code", return_value=None),
            patch.object(h, "_bait_context", return_value=None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def schedule(self, **kwargs):
        """调调度并把推送线程拦下来（只关心延迟，不真的推 14/14）。"""
        with patch.object(handlers.threading, "Thread") as thread:
            self.h._schedule_bite(ROD, UID, **kwargs)
        thread.assert_called_once()
        return thread

    def bite_left(self):
        return self.st["lure_bite_at"] - time.time()

    # ------------------------------------------------------------------
    # 配置与距离换算（纯函数）
    # ------------------------------------------------------------------
    def test_default_delay_config(self):
        conf = baitplan.lure_config()
        self.assertEqual(conf["trolling_delay_s"], (10.0, 25.0))
        self.assertEqual(conf["sea_bite_delay_s"], (5.0, 15.0))
        spec = conf["distance_delay_s"]
        self.assertEqual(spec["near_m"], 10.0)
        self.assertEqual(spec["far_m"], 100.0)
        self.assertEqual(spec["near_s"], 3.0)
        self.assertEqual(spec["far_s"], 15.0)

    def test_distance_delay_is_linear_and_clamped(self):
        conf = baitplan.lure_config()
        # 近/远两端与中点的线性插值。
        self.assertAlmostEqual(baitplan.distance_delay(0, conf), 3.0)
        self.assertAlmostEqual(baitplan.distance_delay(10, conf), 3.0)
        self.assertAlmostEqual(baitplan.distance_delay(55, conf), 9.0)
        self.assertAlmostEqual(baitplan.distance_delay(100, conf), 15.0)
        # 超出区间钳在 3~15 秒。
        self.assertAlmostEqual(baitplan.distance_delay(-5, conf), 3.0)
        self.assertAlmostEqual(baitplan.distance_delay(500, conf), 15.0)
        # 距离未知取中点（不会退回「立刻出鱼」）。
        self.assertAlmostEqual(baitplan.distance_delay(None, conf), 9.0)

    # ------------------------------------------------------------------
    # 调度层
    # ------------------------------------------------------------------
    def test_near_cast_waits_about_three_seconds(self):
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, hook_guid=HOOK, distance=5.0, in_water=True)
        self.assertAlmostEqual(self.bite_left(), 3.0, delta=0.3)

    def test_far_cast_waits_about_fifteen_seconds(self):
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, hook_guid=HOOK, distance=120.0, in_water=True)
        self.assertAlmostEqual(self.bite_left(), 15.0, delta=0.3)

    def test_trolling_keeps_ten_to_twenty_five_seconds(self):
        # 拖钓：0x4400 = 收线 + 拖钓。即使抛距很近也不按距离换算。
        self.st["lure_recent_mask"] = (baitplan.ANIM_RETRIEVAL
                                       | baitplan.ANIM_TROLLING)
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, hook_guid=HOOK, distance=5.0, in_water=True)
        left = self.bite_left()
        self.assertGreaterEqual(left, 9.5)
        self.assertLessEqual(left, 25.0)

    def test_sea_rig_waits_five_to_fifteen_seconds(self):
        self.rig_type = 50          # 海钓（>=50）
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, hook_guid=HOOK, distance=30.0, in_water=True)
        left = self.bite_left()
        self.assertGreaterEqual(left, 4.5)
        self.assertLessEqual(left, 15.0)

    def test_sea_fast_species_list(self):
        conf = baitplan.lure_config()
        for species in ("atl_herring", "makrel", "sardina_p", "s_saurus"):
            self.assertTrue(baitplan.sea_fast_species(species, conf), species)
        self.assertFalse(baitplan.sea_fast_species("c.carp", conf))
        self.assertFalse(baitplan.sea_fast_species(None, conf))

    def test_sea_fast_species_push_immediately(self):
        # 用户 2026-11-17 口径：这四种海钓小鱼有状态直接发，不设延迟。
        self.rig_type = 50
        for species in ("atl_herring", "makrel", "sardina_p", "s_saurus"):
            with self.subTest(species=species):
                self.cfg["species"] = species
                st = self.h._rig_state(UID, ROD)
                st["in_water"] = True
                st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
                st["lure_mask_at"] = time.time()
                self.schedule(delay=0, hook_guid=HOOK, distance=30.0,
                              in_water=True)
                self.assertEqual(st["lure_bite_at"], 0.0)

    def test_sea_fast_species_skips_star_bait_delay(self):
        # 蹲星饵的 30~90 秒延迟对快发鱼种同样不生效。
        self.rig_type = 50
        self.cfg["species"] = "makrel"
        self.cfg["bait_policy"] = {"bite_delay_s": 90.0,
                                   "bite_delay_multiplier": 1.0}
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, hook_guid=HOOK, distance=30.0, in_water=True)
        self.assertEqual(self.st["lure_bite_at"], 0.0)

    def test_non_lure_rig_is_not_delayed(self):
        self.rig_type = 3          # 手竿
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, hook_guid=HOOK, distance=30.0, in_water=True)
        self.assertEqual(self.st["lure_bite_at"], 0.0)

    def test_repush_reuses_fish_without_delay(self):
        guid = b"G" * 16
        self.st["fish_guid"] = guid
        self.st["lure_recent_mask"] = baitplan.ANIM_RETRIEVAL
        self.st["lure_mask_at"] = time.time()
        self.schedule(delay=0, cfg=dict(self.cfg, _bite_guid=guid),
                      distance=30.0, in_water=True)
        self.assertEqual(self.st["lure_bite_at"], 0.0)


if __name__ == "__main__":
    unittest.main()
