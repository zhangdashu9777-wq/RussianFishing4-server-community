# -*- coding: utf-8 -*-
"""对口池补池回归测试（2026-11-16 用户口径）。

背景：对口饵只勾中一条鱼时，池内归一化后恒为 100%，「鱼类概率.xlsx」的
目标占比就失效了（例如廓里湖红点鲑目标占比 3.14%，挂只对它口的小系列
却条条都是它）。补池规则：

* 路亚：按拟饵大系列补本图其他鱼，**不看水层**；
* 海图：按海钓形式补，继续守饵深与作动位；
* 鱼饵：按饵盘.xlsx 里「其他鱼也吃这枚鱼饵」补，守水层；
* zig/pop/颗粒/人造玉米：按味型/颜色补，守水层；
* 补池鱼按概率表权重参抽，不按兜底处理（体重与咬口节奏都不变）。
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


def _food(system_id, cls):
    return {"id": system_id, "cls": cls, "slot": 300,
            "hook_guid": b"\x01" * 16}


class SupplementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = baitplan.catalog()
        if not cls.cat.get("fish"):
            raise unittest.SkipTest("data/bait_catalog.json 未生成")
        cls.period = baitplan.period_for(1794614400.0)
        cls.plan = baitplan.build_plan(cls.cat, cls.period, seed=12345)

    # ------------------------------------------------------------------
    # 数据探查辅助：从固定批次里找「只对口一条鱼」的饵，避免写死目录项
    # ------------------------------------------------------------------
    def _map_fish(self, place):
        return [sid for sid in self.cat["maps"][place]["fish"]
                if sid in self.plan["fish"]]

    def _single_family_lure(self, place):
        """返回 (family_id, system_id, 唯一对口鱼)；找不到返回 None。"""
        fam_fish: dict[str, set] = {}
        for species in self._map_fish(place):
            for lure in self.plan["fish"][species].get("lures") or []:
                fam_fish.setdefault(lure["family_id"], set()).add(species)
        for family, species_set in fam_fish.items():
            if len(species_set) != 1:
                continue
            for sid, item in (self.cat.get("lure_items") or {}).items():
                if item.get("family_id") != family:
                    continue
                if not (item.get("group") or item.get("form")):
                    continue
                return family, sid, next(iter(species_set))
        return None

    def _single_bait(self, place):
        """返回 (system_id, 唯一对口鱼)；只找普通鱼饵（有味型的不算）。"""
        bait_fish: dict[str, set] = {}
        for species in self._map_fish(place):
            for entry in self.plan["fish"][species].get("baits") or []:
                for sid in entry.get("system_ids") or []:
                    bait_fish.setdefault(sid, set()).add(species)
        for sid, species_set in bait_fish.items():
            if len(species_set) != 1:
                continue
            if (self.cat.get("flavour_by_item") or {}).get(sid):
                continue
            if (self.cat.get("bait_items") or {}).get(sid):
                return sid, next(iter(species_set))
        return None

    def _single_flavour(self, place):
        """返回 (system_id, 唯一对口鱼)；找不到返回 None。"""
        flavour_fish: dict[str, set] = {}
        for species in self._map_fish(place):
            for entry in self.plan["fish"][species].get("flavours") or []:
                for sid in entry.get("system_ids") or []:
                    flavour_fish.setdefault(sid, set()).add(species)
        for sid, species_set in flavour_fish.items():
            if len(species_set) == 1:
                return sid, next(iter(species_set))
        return None

    def _dist(self, place, context):
        with patch.object(baitplan, "load_plan", return_value=self.plan), \
             patch.object(baitplan, "catalog", return_value=self.cat):
            return baitplan.distribution(place, context,
                                         rng=random.Random(0))

    def _pick(self, place, context, seed=0):
        with patch.object(baitplan, "load_plan", return_value=self.plan), \
             patch.object(baitplan, "catalog", return_value=self.cat):
            return baitplan.pick(place, context, rng=random.Random(seed))

    # ------------------------------------------------------------------
    # 路亚：按大系列补池，且不看水层
    # ------------------------------------------------------------------
    def test_lure_single_pool_is_supplemented_by_group(self):
        place = "level_003_viiveri_lake"
        found = self._single_family_lure(place)
        self.assertIsNotNone(found, "该图没有单鱼对口的小系列")
        family, sid, species = found
        context = _context(5, [_food(sid, 17)], bait_depth_m=0.5, depth_m=0.5,
                           no_action_ok=True,
                           animation=baitplan.ANIM_LURE_ANY)
        result = self._dist(place, context)
        weights = result["weights"]
        self.assertIn(species, weights)
        self.assertGreater(len(weights), 1, "单鱼池没有补池")
        supplemented = result.get("supplemented") or {}
        self.assertTrue(supplemented, "补池名单为空")
        # 补进来的每条鱼都在饵盘里吃这个大系列。
        for other in supplemented:
            groups = [g.get("name") for g in
                      (self.cat["fish"].get(other) or {}).get("lure_groups") or []]
            self.assertIn(
                ((self.cat["lure_items"][sid] or {}).get("group")), groups, other)
        # 占比按概率表归一化，对口鱼不再是 100%（×70 下约 64%），但依然
        # 明显占优。
        total = sum(weights.values())
        self.assertLess(weights[species] / total, 1.0)
        self.assertGreater(weights[species] / total, 0.5)
        # 对口鱼：概率表权重 ×70；补池鱼不加。
        ratio_weight = (self.cat["maps"][place]["probability"]
                        .get(species) or {}).get("weight") or 0
        if ratio_weight > 0:
            self.assertAlmostEqual(
                weights[species],
                ratio_weight * baitplan.DIRECT_BAIT_WEIGHT_BONUS, places=6)
        other = next(iter(supplemented))
        other_weight = (self.cat["maps"][place]["probability"]
                        .get(other) or {}).get("weight") or 0
        if other_weight > 0:
            self.assertAlmostEqual(weights[other], other_weight, places=6)

    def test_lure_supplement_ignores_water_depth(self):
        # 路亚没有水深限制：补池鱼是深水鱼也照样补进来。
        place = "level_003_viiveri_lake"
        found = self._single_family_lure(place)
        self.assertIsNotNone(found)
        _, sid, _ = found
        shallow = self._dist(place, _context(5, [_food(sid, 17)],
                                             no_action_ok=True,
                                             animation=baitplan.ANIM_LURE_ANY,
                                             bait_depth_m=0.2, depth_m=0.2))
        self.assertGreater(len(shallow["weights"]), 1)

    # ------------------------------------------------------------------
    # 鱼饵：按饵盘全量「其他鱼也吃这枚饵」补，并守水层
    # ------------------------------------------------------------------
    def test_bait_single_pool_is_supplemented_by_bait_name(self):
        place = "level_001_lake"
        found = self._single_bait(place)
        self.assertIsNotNone(found, "该图没有单鱼对口的普通鱼饵")
        sid, species = found
        context = _context(1, [_food(sid, 27)], bobber_depth_m=3.0, depth_m=6.0)
        result = self._dist(place, context)
        weights = result["weights"]
        self.assertIn(species, weights)
        self.assertGreater(len(weights), 1, "鱼饵单鱼池没有补池")
        name = self.cat["bait_items"][sid]["name_zh"]
        for other in result["supplemented"]:
            baits = [b.get("name") for b in
                     (self.cat["fish"].get(other) or {}).get("baits") or []]
            self.assertIn(name, baits, other)

    def test_bait_supplement_respects_float_depth(self):
        """浅水浮钓只补水层够浅的鱼：深水鱼必须被水层门槛挡住。"""
        place = "level_001_lake"
        sid, species = self._single_bait(place)
        deep = self._dist(place, _context(1, [_food(sid, 27)],
                                          bobber_depth_m=20.0, depth_m=20.0))
        shallow = self._dist(place, _context(1, [_food(sid, 27)],
                                             bobber_depth_m=0.2, depth_m=20.0))
        # 深水浮钓池里至少有一条「浅水浮钓」进不来的鱼，说明门槛生效。
        self.assertTrue(set(deep["weights"]) - set(shallow["weights"]))

    def test_bait_supplement_respects_bottom_depth(self):
        place = "level_001_lake"
        sid, species = self._single_bait(place)
        deep = self._dist(place, _context(12, [_food(sid, 27)], depth_m=20.0))
        shallow = self._dist(place, _context(12, [_food(sid, 27)], depth_m=0.2))
        self.assertTrue(set(deep["weights"]) - set(shallow["weights"]))

    # ------------------------------------------------------------------
    # 味型/颜色：按饵盘味型表补，也守水层
    # ------------------------------------------------------------------
    def test_flavour_single_pool_is_supplemented(self):
        place = "level_001_lake"
        found = self._single_flavour(place)
        if found is None:
            self.skipTest("该图没有单鱼对口的味型")
        sid, species = found
        context = _context(12, [_food(sid, 27)], depth_m=20.0)
        result = self._dist(place, context)
        weights = result["weights"]
        self.assertIn(species, weights)
        self.assertGreater(len(weights), 1, "味型单鱼池没有补池")
        name = (self.cat["flavour_by_item"][sid])["name"]
        for other in result["supplemented"]:
            flavours = [f.get("name") for f in
                        (self.cat["fish"].get(other) or {}).get("flavours") or []]
            self.assertIn(name, flavours, other)

    # ------------------------------------------------------------------
    # 海图：按海钓形式补，守饵深与作动
    # ------------------------------------------------------------------
    def test_sea_single_pool_is_supplemented_and_depth_limited(self):
        place = "level_012_north_sea"
        found = self._single_family_lure(place)
        self.assertIsNotNone(found, "海图没有单鱼对口的小系列")
        _, sid, species = found
        item = self.cat["lure_items"][sid]
        water = (self.cat["fish"].get(species) or {}).get("water") or {}
        if not item.get("form") or not water.get("min_m"):
            self.skipTest("该小系列没有海钓形式/水层数据")
        depth = (float(water["min_m"]) + float(water["max_m"])) / 2.0
        context = _context(51, [_food(sid, 17)], bait_depth_m=depth,
                           depth_m=depth + 50.0, animation=0,
                           sea_interface_ok=True)
        result = self._dist(place, context)
        weights = result["weights"]
        self.assertIn(species, weights)
        self.assertGreater(len(weights), 1, "海图单鱼池没有补池")
        for other in result["supplemented"]:
            other_water = (self.cat["fish"].get(other) or {}).get("water") or {}
            self.assertLessEqual(float(other_water.get("min_m") or 0), depth, other)
            self.assertGreaterEqual(float(other_water.get("max_m") or 0), depth, other)
            self.assertFalse(other_water.get("bottom_motion"), other)

    def test_sea_supplement_bottom_motion_feeds_all_fish(self):
        place = "level_012_north_sea"
        found = self._single_family_lure(place)
        self.assertIsNotNone(found)
        _, sid, species = found
        item = self.cat["lure_items"][sid]
        water = (self.cat["fish"].get(species) or {}).get("water") or {}
        if not item.get("form") or not water.get("min_m"):
            self.skipTest("该小系列没有海钓形式/水层数据")
        depth = (float(water["min_m"]) + float(water["max_m"])) / 2.0
        no_motion = _context(51, [_food(sid, 17)], bait_depth_m=depth,
                             depth_m=depth + 50.0, animation=0,
                             sea_interface_ok=True)
        yes_motion = _context(51, [_food(sid, 17)], bait_depth_m=depth,
                              depth_m=depth + 50.0,
                              animation=baitplan.ANIM_BOTTOM_MOTION,
                              sea_interface_ok=False)
        left = self._dist(place, no_motion)["supplemented"]
        right = self._dist(place, yes_motion)["supplemented"]
        # 接口签（无动作）只补非底层运动鱼。
        for other in left:
            other_water = (self.cat["fish"].get(other) or {}).get("water") or {}
            self.assertFalse(other_water.get("bottom_motion"), other)
        # 底层运动算有效作动（2026-11-18 用户口径）：接口签能补进的鱼，
        # 底层运动时也要在池里，不再只补 bottom_motion 鱼。
        for other in left:
            self.assertIn(other, right, other)

    # ------------------------------------------------------------------
    # 其他行为
    # ------------------------------------------------------------------
    def test_two_species_pool_is_supplemented_and_boosted(self):
        """对口池有 2 条鱼时同样补池，两条对口鱼都 ×70（2026-11-16 口径）。"""
        place = "level_003_viiveri_lake"
        fam_fish: dict[str, set] = {}
        for species in self._map_fish(place):
            for lure in self.plan["fish"][species].get("lures") or []:
                fam_fish.setdefault(lure["family_id"], set()).add(species)
        family = next((f for f, s in fam_fish.items() if len(s) == 2), None)
        self.assertIsNotNone(family, "该图没有双鱼对口的小系列")
        direct = set(fam_fish[family])
        sid = next(k for k, v in self.cat["lure_items"].items()
                   if v.get("family_id") == family)
        result = self._dist(place, _context(5, [_food(sid, 17)],
                                            no_action_ok=True,
                                            animation=baitplan.ANIM_LURE_ANY,
                                            bait_depth_m=1.0, depth_m=3.0))
        weights = result["weights"]
        # 双鱼池也补池：出现对口鱼以外的鱼。
        self.assertTrue(set(weights) - direct, "双鱼池没有补池")
        self.assertTrue(result.get("supplemented"))
        # 两条对口鱼都按概率表 ×70，补池鱼保持原权重。
        probability = self.cat["maps"][place]["probability"]
        for species in direct:
            ratio = (probability.get(species) or {}).get("weight") or 0
            if ratio > 0:
                self.assertAlmostEqual(
                    weights[species],
                    float(ratio) * baitplan.DIRECT_BAIT_WEIGHT_BONUS,
                    places=6, msg=species)
        other = next(iter(result["supplemented"]))
        other_weight = (probability.get(other) or {}).get("weight") or 0
        if other_weight > 0:
            self.assertAlmostEqual(weights[other], float(other_weight), places=6)

    def test_supplement_fish_has_no_fallback_penalty(self):
        place = "level_003_viiveri_lake"
        found = self._single_family_lure(place)
        self.assertIsNotNone(found)
        family, sid, species = found
        context = _context(5, [_food(sid, 17)], no_action_ok=True,
                           animation=baitplan.ANIM_LURE_ANY,
                           bait_depth_m=1.0, depth_m=3.0)
        result = self._dist(place, context)
        other = next(iter(result["supplemented"]))
        # 直接按补池鱼结算一次：不按兜底打折、也不加咬口延迟。
        with patch.object(baitplan, "load_plan", return_value=self.plan), \
             patch.object(baitplan, "catalog", return_value=self.cat):
            policy = baitplan._finish_pick(result, other, random.Random(0))
        self.assertTrue(policy["supplemented"])
        self.assertFalse(policy["fallback"])
        self.assertEqual(policy["weight_penalty"], 1.0)
        self.assertEqual(policy["bite_delay_s"], 0.0)
        self.assertIn(other, baitplan.describe(policy))

    def test_unrestricted_maps_are_not_supplemented(self):
        # 森林湖/惩戒池塘按饵盘全量匹配，本来就不会出现「单鱼池」，补池不介入。
        place = "level_tutorial"
        species = self._map_fish(place)[0]
        sid = next((s for entry in self.plan["fish"][species].get("baits") or []
                    for s in entry.get("system_ids") or []), None)
        if sid is None:
            self.skipTest("教程图该鱼没有鱼饵")
        result = self._dist(place, _context(1, [_food(sid, 27)],
                                            bobber_depth_m=3.0))
        self.assertFalse(result.get("supplemented"))


if __name__ == "__main__":
    unittest.main()
