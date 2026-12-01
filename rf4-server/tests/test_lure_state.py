# -*- coding: utf-8 -*-
"""淡水路亚作动状态门槛回归（用户 2026-11-16 口径）。

规则：

* 旋转亮片 / 复合亮片：只要饵移动（轮子收线 0x400 / 拖钓 0x4000）就出鱼；
* 其他路亚饵：打状态（激溅 0x20、犬步 0x100、抽停等）才出鱼，单纯收线不算；
* 维基虫：任何状态（含收线/拖钓）都出鱼；
* 以上都没有对应状态时，只有抽中 20% 无状态签的杆次出鱼，其余挂起等状态；
* 饵在这张图不对口（池为空）时保持原行为，不进入等待。

这些用例都用真实饵盘目录/批次和假钓组上下文，不读写账号数据库。
"""
from __future__ import annotations

import random
import unittest
from unittest.mock import patch

from rf4server import baitplan


def _context(rig_type, foods, **extra):
    foods = [dict(food, slot=food.get("slot", 300), cls=food.get("cls", 27))
             for food in foods]
    base = {"rig_type": rig_type, "mount": 0, "foods": foods,
            "main": foods[0] if foods else None, "arms": []}
    base.update(extra)
    return base


def _lure_food(system_id):
    return {"id": system_id, "cls": 17, "slot": 300,
            "hook_guid": b"\x02" * 16}


class LureStateGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = baitplan.catalog()
        if not cls.cat.get("fish"):
            raise unittest.SkipTest("data/bait_catalog.json 未生成")
        cls.period = baitplan.period_for(1794614400.0)
        cls.plan = baitplan.build_plan(cls.cat, cls.period, seed=12345)

    def _dist(self, place, context, seed=0):
        with patch.object(baitplan, "load_plan", return_value=self.plan), \
             patch.object(baitplan, "catalog", return_value=self.cat):
            return baitplan.distribution(place, context,
                                         rng=random.Random(seed))

    def _find_lure(self, group):
        """找一枚属于本批某鱼小系列、且饵盘大系列为 ``group`` 的拟饵。"""
        for place, info in self.cat["maps"].items():
            if info.get("is_sea") or info.get("unrestricted"):
                continue
            families = set()
            for species in info.get("fish") or []:
                for lure in ((self.plan.get("fish") or {}).get(species)
                             or {}).get("lures") or []:
                    families.add(lure.get("family_id"))
            for sid, item in (self.cat.get("lure_items") or {}).items():
                if item.get("group") == group and item.get("family_id") in families:
                    return place, sid
        return None, None

    def _idle(self, item, **extra):
        extra.setdefault("animation", 0)
        return _context(5, [_lure_food(item)], **extra)

    def test_spinner_and_spinnerbait_need_movement(self):
        for group in ("旋转亮片", "复合亮片"):
            place, item = self._find_lure(group)
            if not item:
                self.skipTest("目录里没有可用的%s样本" % group)
            idle = self._dist(place, self._idle(item))
            self.assertFalse(idle.get("weights"), group)
            self.assertTrue(idle.get("wait_action"), group)
            # 只有打状态、没有移动：这两类不出鱼。Jig梯阶（0x80）同时属于
            # 「收线阶梯」，算移动，这里用不含 0x80 的纯抽竿动作。
            pure_action = 32 | 256 | baitplan.ANIM_LITTLE_JERK
            action = self._dist(place, self._idle(item, animation=pure_action))
            self.assertFalse(action.get("weights"), group)
            self.assertTrue(action.get("wait_action"), group)
            # 收线 / 拖钓：任意一种移动都出鱼。
            for bit in (baitplan.ANIM_RETRIEVAL, baitplan.ANIM_TROLLING):
                moving = self._dist(place, self._idle(item, animation=bit))
                self.assertTrue(moving.get("weights"), (group, bit))

    def test_other_lures_accept_movement_or_action(self):
        # 用户口径（2026-11-16 追加）：所有路亚都能拖钓，饵位移就上鱼；
        # 其他路亚饵额外认打状态。两者任一出现都出鱼。
        for group in ("软饵", "硬饵", "亮片"):
            place, item = self._find_lure(group)
            if not item:
                continue
            idle = self._dist(place, self._idle(item))
            self.assertFalse(idle.get("weights"), group)
            self.assertTrue(idle.get("wait_action"), group)
            # 单纯收线/拖钓（饵位移）就出鱼。
            for bit in (baitplan.ANIM_RETRIEVAL, baitplan.ANIM_TROLLING):
                moving = self._dist(place, self._idle(item, animation=bit))
                self.assertTrue(moving.get("weights"), (group, bit))
                self.assertFalse(moving.get("wait_action"), (group, bit))
            # 激溅 / 犬步 / 抽停（打状态）也出鱼。
            for bit in (32, 256, baitplan.ANIM_LITTLE_JERK):
                active = self._dist(place, self._idle(item, animation=bit))
                self.assertTrue(active.get("weights"), (group, bit))

    def test_wacky_worm_accepts_any_state(self):
        place, item = self._find_lure("维基虫")
        if not item:
            self.skipTest("目录里没有可用的维基虫样本")
        # 被动状态（悬挂/到底）不算玩家打出来的状态。
        for bit in (0, 512, 2048, 524288):
            idle = self._dist(place, self._idle(item, animation=bit))
            self.assertFalse(idle.get("weights"), bit)
            self.assertTrue(idle.get("wait_action"), bit)
        # 任何主动状态（收线、拖钓、激溅、犬步）都出鱼。
        for bit in (baitplan.ANIM_RETRIEVAL, baitplan.ANIM_TROLLING, 32, 256):
            active = self._dist(place, self._idle(item, animation=bit))
            self.assertTrue(active.get("weights"), bit)

    def test_no_state_chance_allows_a_cast(self):
        place, item = self._find_lure("软饵")
        if not item:
            self.skipTest("目录里没有可用的软饵样本")
        idle = self._dist(place, self._idle(item))
        self.assertTrue(idle.get("wait_action"))
        lucky = self._dist(place, self._idle(item, no_action_ok=True))
        self.assertTrue(lucky.get("weights"))
        self.assertFalse(lucky.get("wait_action"))

    def test_no_state_chance_is_for_other_lures_only(self):
        # 用户口径：20% 无状态只给「其他路亚饵」；旋转/复合亮片必须移动、
        # 维基虫必须有状态，即使这一杆抽中 20% 签也不出鱼。
        for group in ("旋转亮片", "复合亮片", "维基虫"):
            place, item = self._find_lure(group)
            if not item:
                continue
            lucky = self._dist(place, self._idle(item, no_action_ok=True))
            self.assertFalse(lucky.get("weights"), group)
            self.assertTrue(lucky.get("wait_action"), group)

    def test_unmatched_lure_still_has_no_fish(self):
        # 颜色珠没有淡水大系列：池子为空，保持原来的「这杆没鱼」，
        # 不应该挂起等玩家白白打状态。
        result = self._dist("level_001_lake",
                            _context(5, [_lure_food("color_bead_001")]))
        self.assertFalse(result.get("weights"))
        self.assertFalse(result.get("wait_action"))

    def test_non_lure_rig_is_not_gated(self):
        # 手竿/水底不受路亚状态规则影响：用一根手杆挂鱼饵。
        info = self.plan["fish"]["g_tench"]
        sid = info["baits"][0]["system_ids"][0]
        context = _context(1, [{"id": sid, "cls": 27, "slot": 350,
                                "hook_guid": b"\x01" * 16}],
                           bobber_depth_m=2.0, bait_depth_m=2.0, depth_m=3.0)
        result = self._dist("level_001_lake", context)
        self.assertIn("g_tench", result.get("weights") or {})

    def test_lure_state_config_defaults(self):
        conf = baitplan.lure_config()
        self.assertTrue(conf["enabled"])
        self.assertAlmostEqual(conf["no_state_chance"], 0.2)
        self.assertEqual(conf["min_delay_s"], (1.0, 3.0))
        self.assertEqual(conf["groups"]["旋转亮片"], "moving")
        self.assertEqual(conf["groups"]["复合亮片"], "moving")
        self.assertEqual(conf["groups"]["维基虫"], "any")
        # 其他路亚默认「移动或打状态都认」，20% 无状态签只给它。
        self.assertEqual(conf["default_need"], "active")
        self.assertIn("active", conf["no_state_needs"])

    def test_moving_and_action_bit_sets(self):
        # 抓包实测位：0x400 收线、0x4000 拖钓、0x20 激溅、0x100 犬步。
        self.assertTrue(baitplan.lure_state_ok("moving", 0x400))
        self.assertTrue(baitplan.lure_state_ok("moving", 0x4400))
        self.assertFalse(baitplan.lure_state_ok("moving", 0x20))
        self.assertTrue(baitplan.lure_state_ok("action", 0x20))
        self.assertTrue(baitplan.lure_state_ok("action", 0x100))
        self.assertFalse(baitplan.lure_state_ok("action", 0x400))
        # active / any 都认移动和动作。
        for need in ("active", "any"):
            self.assertTrue(baitplan.lure_state_ok(need, 0x400), need)
            self.assertTrue(baitplan.lure_state_ok(need, 0x20), need)
        self.assertFalse(baitplan.lure_state_ok("any", 0x200))
        self.assertFalse(baitplan.lure_state_ok("any", 0x80000))


if __name__ == "__main__":
    unittest.main()
