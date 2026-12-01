# -*- coding: utf-8 -*-
"""按饵盘发鱼的回归测试（2026-11-14 改版）。

覆盖：静态目录、7 天批次、水层门槛、海图状态、蹲星饵加成与延迟、
查询表格导出。测试用固定 seed 的批次，不依赖磁盘上当前那一批。
"""
from __future__ import annotations

import datetime
import json
import os
import random
import tempfile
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


def _bait_food(system_id):
    return {"id": system_id, "cls": 27, "slot": 350,
            "hook_guid": b"\x01" * 16}


def _lure_food(system_id):
    return {"id": system_id, "cls": 17, "slot": 300,
            "hook_guid": b"\x02" * 16}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.cat = baitplan.catalog()
        if not self.cat.get("fish"):
            self.skipTest("data/bait_catalog.json 未生成")

    def test_plate_covers_every_map_fish(self):
        self.assertEqual(len(self.cat["fish"]), 252)
        self.assertEqual(len(self.cat["maps"]), 20)
        for place, info in self.cat["maps"].items():
            self.assertFalse(info["probability_missing"],
                             "%s 有鱼种不在概率表里" % place)
            for sid in info["fish"]:
                self.assertIn(sid, self.cat["fish"])

    def test_water_kinds(self):
        self.assertEqual(self.cat["fish"]["g_tench"]["water"],
                         {"kind": "fresh", "surface_m": 1.2, "bottom_m": 1.0})
        crab = self.cat["fish"]["rk_crab"]["water"]
        self.assertEqual(crab["kind"], "sea")
        self.assertEqual((crab["min_m"], crab["max_m"]), (30.0, 500.0))
        self.assertTrue(crab["bottom_motion"])

    def test_only_north_sea_is_a_marine_map(self):
        seas = [place for place, info in self.cat["maps"].items()
                if info.get("is_sea")]
        self.assertEqual(seas, ["level_012_north_sea"])
        # 森林湖/惩戒池塘的鱼种表混有海图鱼，但两张图本身是「不限制」。
        for place in ("level_tutorial", "level_ban"):
            info = self.cat["maps"][place]
            self.assertFalse(info["is_sea"], place)
            self.assertTrue(info["unrestricted"], place)
            self.assertGreater(info["sea_fish_count"], 0, place)
        for place in ("level_001_lake", "level_009_ahtuba"):
            self.assertFalse(self.cat["maps"][place]["unrestricted"], place)

    def test_lure_family_ids_resolve_to_items(self):
        family = self.cat["lure_families"]["维基虫"][0]
        self.assertTrue(family["system_ids"])
        for sid in family["system_ids"][:5]:
            self.assertEqual(self.cat["lure_items"][sid]["family_id"],
                             family["family_id"])


class PeriodTest(unittest.TestCase):
    def test_period_is_monday_to_monday_beijing(self):
        # 2026-11-14 是周六；所在批次应从 11-09（周一）开始。
        moment = 1794614400.0     # 2026-11-14T08:00:00+08:00
        period = baitplan.period_for(moment)
        self.assertEqual(period["start"], "2026-11-09T00:00:00+08:00")
        self.assertEqual(period["end"], "2026-11-16T00:00:00+08:00")
        self.assertEqual(period["key"], "2026-W46")

    def test_boundary_between_periods(self):
        # 2026-11-16T00:00+08:00 正好进入下一批。
        moment = 1794758400.0
        period = baitplan.period_for(moment)
        self.assertEqual(period["start"], "2026-11-16T00:00:00+08:00")


class BuildPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = baitplan.catalog()
        if not cls.cat.get("fish"):
            raise unittest.SkipTest("data/bait_catalog.json 未生成")
        cls.period = baitplan.period_for(1794614400.0)
        cls.plan = baitplan.build_plan(cls.cat, cls.period,
                                       seed=baitplan._seed_for(cls.period, "test"))

    def test_same_seed_is_reproducible(self):
        again = baitplan.build_plan(self.cat, self.period,
                                    seed=self.plan["seed"])
        left = {k: v for k, v in self.plan.items() if k != "generated_at"}
        right = {k: v for k, v in again.items() if k != "generated_at"}
        self.assertEqual(json.dumps(left, sort_keys=True, ensure_ascii=False),
                         json.dumps(right, sort_keys=True, ensure_ascii=False))

    def test_three_baits_and_two_flavours_per_fish(self):
        for species, info in self.plan["fish"].items():
            source = self.cat["fish"][species]
            self.assertEqual(len(info["baits"]), min(3, len(source["baits"])),
                             species)
            self.assertEqual(len(info["flavours"]),
                             min(2, len(source["flavours"])), species)
            names = [b["name"] for b in info["baits"]]
            self.assertEqual(len(names), len(set(names)), species)

    def test_lure_counts_follow_the_plate(self):
        for species, info in self.plan["fish"].items():
            source = self.cat["fish"][species]
            wanted = {}
            for group in source["lure_groups"]:
                # 饵盘里同一大系列可能写成两段（如「旋转亮片（2）、…、
                # 旋转亮片（1）」），数量应累加。
                wanted[group["name"]] = wanted.get(group["name"], 0) + group["count"]
            got = {}
            for lure in info["lures"]:
                got[lure["group"]] = got.get(lure["group"], 0) + 1
            for group, count in wanted.items():
                self.assertEqual(got.get(group, 0), count, (species, group))

    def test_star_bait_is_one_of_the_assigned_foods(self):
        for species, info in self.plan["fish"].items():
            star = info.get("star_bait")
            if info["sea"]:
                self.assertIsNone(star, species)
                continue
            allowed = {sid for bait in info["baits"] for sid in bait["system_ids"]}
            allowed |= {sid for flavour in info["flavours"]
                        for sid in flavour["system_ids"]}
            if not allowed:
                self.assertIsNone(star, species)
                continue
            self.assertIn(star["system_id"], allowed, species)


class DistributionTest(unittest.TestCase):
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

    def test_float_bait_uses_bobber_depth(self):
        # 浮钓的饵深 = 17/12 的浮漂深度设置；没设置时才退回 14/7 的饵深。
        info = self.plan["fish"]["g_tench"]
        sid = info["baits"][0]["system_ids"][0]
        deep = _context(1, [_bait_food(sid)], bobber_depth_m=2.0,
                        bait_depth_m=0.5, depth_m=3.0)
        self.assertIn("g_tench", self._dist("level_001_lake", deep)["weights"])
        shallow = _context(1, [_bait_food(sid)], bobber_depth_m=0.5,
                           bait_depth_m=2.0, depth_m=3.0)
        self.assertNotIn("g_tench",
                         self._dist("level_001_lake", shallow)["weights"])
        # 17/12 没收到时退回 14/7 的饵深。
        fallback = _context(1, [_bait_food(sid)], bait_depth_m=2.0, depth_m=3.0)
        self.assertIn("g_tench",
                      self._dist("level_001_lake", fallback)["weights"])

    def test_bottom_bait_requires_water_depth(self):
        sid = self.plan["fish"]["g_tench"]["baits"][0]["system_ids"][0]
        deep = _context(12, [_bait_food(sid)], depth_m=5.0)
        self.assertIn("g_tench", self._dist("level_001_lake", deep)["weights"])
        shallow = _context(12, [_bait_food(sid)], depth_m=0.5)
        self.assertNotIn("g_tench", self._dist("level_001_lake", shallow)["weights"])

    def test_lure_family_matches_without_depth_limit(self):
        info = self.plan["fish"]["a.sleeper"]
        family = info["lures"][0]["family_id"]
        sid = self.cat["lure_items"]
        item = next(k for k, v in sid.items() if v["family_id"] == family)
        context = _context(5, [_lure_food(item)], bobber_depth_m=0.1,
                           depth_m=0.1, no_action_ok=True,
                           animation=baitplan.ANIM_LURE_ANY)
        self.assertIn("a.sleeper", self._dist("level_001_lake", context)["weights"])

    def test_unrelated_lure_catches_nothing(self):
        # 颜色珠没有淡水大系列（group=None），不参与兜底 → 依旧没鱼。
        context = _context(5, [_lure_food("color_bead_001")])
        result = self._dist("level_001_lake", context)
        self.assertFalse(result["weights"])

    def test_sea_bottom_motion_requires_animation_bit(self):
        info = self.plan["fish"]["halibut_w"]
        sid = info["lures"][0]["family_id"]
        item = next(k for k, v in self.cat["lure_items"].items()
                    if v["family_id"] == sid)
        moving = _context(50, [_lure_food(item)], bait_depth_m=100.0,
                          animation=baitplan.ANIM_BOTTOM_MOTION)
        self.assertIn("halibut_w",
                      self._dist("level_012_north_sea", moving)["weights"])
        idle = _context(50, [_lure_food(item)], bait_depth_m=100.0, animation=0)
        self.assertNotIn("halibut_w",
                         self._dist("level_012_north_sea", idle)["weights"])

    def test_sea_depth_out_of_range_catches_nothing(self):
        info = self.plan["fish"]["halibut_w"]
        sid = info["lures"][0]["family_id"]
        item = next(k for k, v in self.cat["lure_items"].items()
                    if v["family_id"] == sid)
        context = _context(50, [_lure_food(item)], bait_depth_m=10.0,
                           animation=baitplan.ANIM_BOTTOM_MOTION)
        self.assertNotIn("halibut_w",
                         self._dist("level_012_north_sea", context)["weights"])

    def test_bottom_motion_also_feeds_other_fish(self):
        # 底层运动算有效作动（2026-11-18 用户口径）：GummiMakk 这类自带钩
        # 软饵正常配合底层运动使用，它的对口鱼在鱼种表里 bottom_motion=false；
        # 以前底层运动只放行 bottom_motion 鱼，这些鱼全被排除。
        info = self.plan["fish"]["halibut_w"]
        item = next(k for k, v in self.cat["lure_items"].items()
                    if v["family_id"] == info["lures"][0]["family_id"])
        bottom_only = _context(50, [_lure_food(item)], bait_depth_m=100.0,
                               animation=baitplan.ANIM_BOTTOM_MOTION,
                               sea_interface_ok=False)
        result = self._dist("level_012_north_sea", bottom_only)
        self.assertIn("halibut_w", result["weights"])
        # 非底层运动鱼（吃同一系列）也要被底层运动带出来。
        self.assertTrue(any(
            not (self.plan["fish"][sid].get("water") or {}).get("bottom_motion")
            for sid in result["weights"]))
        with_luck = _context(50, [_lure_food(item)], bait_depth_m=100.0,
                             animation=baitplan.ANIM_BOTTOM_MOTION,
                             sea_interface_ok=True)
        self.assertTrue(self._dist("level_012_north_sea", with_luck)["weights"])

    def test_sea_interface_is_a_per_cast_flag(self):
        # 每杆抛竿时抽一次接口签（handlers 写入 context）。签中：
        # 没做抽停也给非底层鱼；签没中：挂起等动作，不判死。
        info = self.plan["fish"]["atl_cod"]
        lure = info["lures"][0]
        item = next(k for k, v in self.cat["lure_items"].items()
                    if v["family_id"] == lure["family_id"])
        idle = _context(50, [_lure_food(item)], bait_depth_m=100.0, animation=0,
                        sea_interface_ok=False)
        result = self._dist("level_012_north_sea", idle)
        self.assertFalse(result["weights"])
        self.assertTrue(result.get("wait_action"))
        luck = _context(50, [_lure_food(item)], bait_depth_m=100.0, animation=0,
                        sea_interface_ok=True)
        self.assertIn("atl_cod",
                      self._dist("level_012_north_sea", luck)["weights"])
        for action in (baitplan.ANIM_LITTLE_JERK, baitplan.ANIM_MEDIUM_JERK,
                       baitplan.ANIM_JIG_STEP, baitplan.ANIM_BOTTOM_MOTION):
            with self.subTest(action=action):
                active = dict(idle, animation=action | baitplan.ANIM_TROLLING)
                self.assertIn("atl_cod",
                              self._dist("level_012_north_sea", active)["weights"])

    def test_sea_unknown_depth_only_allows_shallow_fish(self):
        # 14/7 还没到时只放行表层鱼；50 米水层的庸鲽不能在浅水接口。
        info = self.plan["fish"]["halibut_w"]
        item = next(k for k, v in self.cat["lure_items"].items()
                    if v["family_id"] == info["lures"][0]["family_id"])
        context = _context(50, [_lure_food(item)], bait_depth_m=None,
                           animation=baitplan.ANIM_BOTTOM_MOTION)
        self.assertNotIn("halibut_w",
                         self._dist("level_012_north_sea", context)["weights"])
        # 刚好低于下界也不出。
        low = _context(50, [_lure_food(item)], bait_depth_m=49.9,
                       animation=baitplan.ANIM_BOTTOM_MOTION)
        self.assertNotIn("halibut_w",
                         self._dist("level_012_north_sea", low)["weights"])

    def test_unrestricted_maps_look_at_bait_not_depth(self):
        # 森林湖/惩戒池塘：只看饵（饵盘全量），不看水层（浮漂深度 0.01 /
        # 水深 0.01 也照样出吃这个饵的鱼）。
        food = _bait_food("worm_01")        # 蚯蚓：本批大概抽不到，但全量表有
        for place in ("level_tutorial", "level_ban"):
            result = self._dist(
                place, _context(1, [food], bobber_depth_m=0.01,
                                depth_m=0.01))
            self.assertEqual(result["mode"], "不限制")
            exact = {other for other in self.cat["maps"][place]["fish"]
                     if other in self.plan["fish"]
                     and baitplan._match_plate_any(
                         self.cat["fish"][other], food, self.cat)}
            self.assertTrue(exact, place)
            self.assertEqual(set(result["weights"]), exact, place)
            # 全量匹配不是「兜底」：不降体重。
            self.assertFalse(result["fallbacks"], place)

    def test_unrestricted_maps_do_not_feed_on_unrelated_bait(self):
        # 只看饵：没有对口鱼、也没有可兜底大类的饵，不能凭空出鱼。
        tutorial = self._dist(
            "level_tutorial",
            _context(1, [_lure_food("color_bead_001")],
                     bobber_depth_m=0.01, depth_m=0.01))
        self.assertFalse(tutorial["weights"])
        ban = self._dist(
            "level_ban",
            _context(1, [_bait_food("bait_dreissena")],
                     bobber_depth_m=0.01, depth_m=0.01))
        self.assertFalse(ban["weights"])

    def test_unrestricted_maps_match_lure_groups(self):
        # 森林湖混有海图鱼（竹刀鱼）。拿一个本批小系列都不吃、但大类是
        # 「柳叶亮片」的拟饵 → 按饵盘大类匹配，不惩罚体重。
        place = "level_tutorial"
        fish = [sid for sid in self.cat["maps"][place]["fish"]
                if sid in self.plan["fish"]]
        families = {lure["family_id"] for sid in fish
                    for lure in self.plan["fish"][sid]["lures"]}
        sid = next((sid for sid, item in self.cat["lure_items"].items()
                    if item.get("form") == "柳叶亮片"
                    and item["family_id"] not in families), None)
        if sid is None:
            self.skipTest("没有可用的柳叶亮片样本")
        result = self._dist(
            place, _context(5, [_lure_food(sid)], no_action_ok=True,
                            animation=baitplan.ANIM_LURE_ANY,
                            bobber_depth_m=0.01, depth_m=0.01))
        self.assertIn("s_saurus", result["weights"])
        self.assertFalse(result["fallbacks"])

    def test_star_bait_adds_bonus_and_delay(self):
        info = self.plan["fish"]["g_tench"]
        star = info["star_bait"]["system_id"]
        context = _context(12, [_bait_food(star)], depth_m=5.0)
        result = self._dist("level_001_lake", context)
        self.assertIn("g_tench", result["weights"])
        self.assertTrue(result["star_bait_active"])
        # 延迟不在 distribution 里预估，由 _finish_pick 按蹲星鱼随机。
        self.assertEqual(result["bite_delay_s"], 0.0)
        # 蹲星饵就是这条鱼唯一挂的饵 → 它被抽中时必然算蹲星口。
        # （同味型/同大类的别的鱼可能走兜底进池，所以直接把鱼种定死。）
        policy = baitplan._finish_pick(result, "g_tench", random.Random(3))
        self.assertTrue(policy["on_star_bait"])
        self.assertFalse(policy["fallback"])
        self.assertGreaterEqual(policy["bite_delay_s"],
                                baitplan.STAR_BAIT_DELAY_MIN_S)
        self.assertLessEqual(policy["bite_delay_s"],
                             baitplan.STAR_BAIT_DELAY_MAX_S)
        # 蹲星饵延迟是 30~90 秒随机，不是固定值。
        delays = {
            round(baitplan._finish_pick(result, "g_tench",
                                        random.Random(seed))["bite_delay_s"], 3)
            for seed in range(8)}
        self.assertGreater(len(delays), 1, "蹲星饵延迟应该是 30~90 秒随机")
        self.assertAlmostEqual(policy["star_bonus"], 0.001)
        self.assertAlmostEqual(policy["blue_bonus"], 0.001)

    def test_plain_bait_has_no_star_bonus(self):
        # 选一个不是蹲星饵的鱼饵。
        info = self.plan["fish"]["carp"]
        star = info["star_bait"]["system_id"]
        plain = next(sid for bait in info["baits"]
                     for sid in bait["system_ids"] if sid != star)
        context = _context(12, [_bait_food(plain)], depth_m=5.0)
        result = self._dist("level_001_lake", context)
        self.assertIn("carp", result["weights"])
        self.assertFalse(result["star_bait_active"])
        self.assertEqual(result["bite_delay_s"], 0.0)


class FallbackTest(unittest.TestCase):
    """饵型兜底（2026-11-15）：不对口小系列/鱼饵名/本批味型时，按更大的
    分类再兜一次——路亚大系列、底钓味型/颜色、海钓形式；只惩罚体重。"""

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

    def _pick(self, place, context, seed=0):
        with patch.object(baitplan, "load_plan", return_value=self.plan), \
             patch.object(baitplan, "catalog", return_value=self.cat):
            return baitplan.pick(place, context, rng=random.Random(seed))

    def _map_fish(self, place):
        return [sid for sid in self.cat["maps"][place]["fish"]
                if sid in self.plan["fish"]]

    def _unmatched_lure(self, place, kind, value):
        """找一个「kind 字段 = value、小系列不在该图本批」的拟饵。"""
        fish = self._map_fish(place)
        families = {lure["family_id"] for sid in fish
                    for lure in self.plan["fish"][sid]["lures"]}
        for sid, item in self.cat["lure_items"].items():
            if item.get(kind) == value and item["family_id"] not in families:
                return sid
        return None

    def test_lure_group_fallback_below_family(self):
        # 找一个本图有鱼吃的大系列，但选一个「小系列谁都不吃」的同系列拟饵。
        fish = self._map_fish("level_001_lake")
        group = next(
            group["name"] for sid in fish
            for group in self.cat["fish"][sid]["lure_groups"]
            if self._unmatched_lure("level_001_lake", "group", group["name"]))
        expected = {sid for sid in fish
                    if any(g["name"] == group
                           for g in self.cat["fish"][sid]["lure_groups"])}
        sid = self._unmatched_lure("level_001_lake", "group", group)
        result = self._dist("level_001_lake",
                            _context(5, [_lure_food(sid)], no_action_ok=True,
                                     animation=baitplan.ANIM_LURE_ANY))
        self.assertTrue(result["weights"])
        self.assertEqual(set(result["weights"]), expected)
        for species in expected:
            entry = result["fallbacks"][species]
            self.assertEqual(entry["kind"], "group")
            self.assertEqual(entry["value"], group)
            self.assertAlmostEqual(entry["penalty"],
                                   baitplan.FALLBACK_PENALTY_LURE)

    def test_intact_food_has_no_fallback(self):
        # 用户口径：「饵对口，对口鱼的占比就大」——只要还有任何一条鱼对口，
        # 兜底鱼就不参与。对口鱼 ≥2 条时仍会补池（2026-11-16 追加口径），
        # 但补池鱼不带 fallback 标记、不降体重。
        info = self.plan["fish"]["a.sleeper"]
        family = info["lures"][0]["family_id"]
        sid = next(sid for sid, item in self.cat["lure_items"].items()
                   if item["family_id"] == family)
        food = _lure_food(sid)
        result = self._dist("level_001_lake",
                            _context(5, [food], no_action_ok=True,
                                     animation=baitplan.ANIM_LURE_ANY))
        self.assertIn("a.sleeper", result["weights"])
        self.assertFalse(result["fallbacks"])
        exact = {species for species in self._map_fish("level_001_lake")
                 if baitplan._match_food(self.plan["fish"][species], food,
                                         self.cat, "路亚")}
        self.assertTrue(exact.issubset(set(result["weights"])))
        # 多出来的只能是补池鱼。
        self.assertTrue(set(result["weights"]) - exact
                        <= set(result.get("supplemented") or {}))
        policy = self._pick("level_001_lake",
                            _context(5, [food], no_action_ok=True,
                                     animation=baitplan.ANIM_LURE_ANY))
        self.assertFalse(policy["fallback"])
        self.assertEqual(policy["weight_penalty"], 1.0)

    def _floor_sample(self):
        """找一个「整张图没有任何鱼本批吃它」的底钓味型饵样本。"""
        place = "level_007_grass_lake"
        map_fish = self._map_fish(place)
        for sid, item in self.cat["flavour_by_item"].items():
            food = _bait_food(sid)
            if any(baitplan._match_food(self.plan["fish"][species], food,
                                        self.cat, "水底")
                   for species in map_fish):
                continue        # 这个饵在该图还有对口鱼，兜底不会启用
            hit = [species for species in map_fish
                   if baitplan._fallback_match(species, "flavour",
                                               item["name"], self.cat)]
            if len(hit) >= 2:
                return place, sid, item["name"], hit
        return None

    def test_floor_flavour_fallback_uses_full_plate(self):
        # 用户口径（2026-11-15）：底钓兜底按**饵盘.xlsx 的全量味型**匹配，
        # 不是本批抽中的 2 个。例：蜂蜜奶油不对口金丁鱥本批的味型，但金丁鱥
        # 的味型表里有蜂蜜奶油 → 上钩并打 9 折；无鳞鲤等同样进来。
        sample = self._floor_sample()
        self.assertIsNotNone(sample, "找不到整池都不对口的底钓味型样本")
        place, sid, flavour, hit = sample
        result = self._dist(place, _context(12, [_bait_food(sid)],
                                            depth_m=100.0))
        self.assertEqual(set(result["weights"]), set(hit))
        for species in hit:
            entry = result["fallbacks"][species]
            self.assertEqual(entry["kind"], "flavour")
            self.assertEqual(entry["value"], flavour)
            self.assertAlmostEqual(entry["penalty"],
                                   baitplan.FALLBACK_PENALTY_FLOOR)

    def test_fallback_has_no_extra_delay(self):
        # 用户口径（2026-11-16 晚）：蹲星饵只拖慢蹲星鱼，其他鱼（含饵型
        # 兜底咬口）快速推，不再有 1~2 分钟的额外延迟。
        sample = self._floor_sample()
        self.assertIsNotNone(sample)
        place, sid, _flavour, _hit = sample
        for seed in range(8):
            policy = self._pick(place, _context(12, [_bait_food(sid)],
                                                depth_m=100.0), seed=seed)
            self.assertTrue(policy["fallback"], seed)
            self.assertEqual(policy["mode"], "水底", seed)
            self.assertEqual(policy["bite_delay_s"], 0.0, seed)

    def test_lure_fallback_has_no_extra_delay(self):
        # 用户口径（2026-11-16）：路亚兜底没有时间限制，保持即时节奏。
        place = "level_001_lake"
        group = next(
            name for name in sorted({
                group["name"] for sid in self._map_fish(place)
                for group in self.cat["fish"][sid]["lure_groups"]})
            if self._unmatched_lure(place, "group", name))
        sid = self._unmatched_lure(place, "group", group)
        policy = self._pick(place, _context(5, [_lure_food(sid)],
                                            no_action_ok=True,
                                            animation=baitplan.ANIM_LURE_ANY))
        self.assertTrue(policy["fallback"])
        self.assertEqual(policy["fallback_kind"], "group")
        self.assertEqual(policy["mode"], "路亚")
        self.assertEqual(policy["bite_delay_s"], 0.0)

    def test_sea_form_fallback_penalty(self):
        place = "level_012_north_sea"
        fish = self._map_fish(place)
        form = next(
            group["name"] for sid in fish
            for group in self.cat["fish"][sid]["lure_groups"]
            if self._unmatched_lure(place, "form", group["name"]))
        sid = self._unmatched_lure(place, "form", form)
        result = self._dist(place, _context(
            50, [_lure_food(sid)], bait_depth_m=30.0,
            animation=baitplan.ANIM_LITTLE_JERK))
        self.assertTrue(result["weights"])
        plate_groups = baitplan._plate_lure_groups(self.cat)
        self.assertIn(form, plate_groups)
        for entry in result["fallbacks"].values():
            # 海钓兜底也看饵盘里的大类，不是海钓饵表的任意形式。
            self.assertEqual(entry["kind"], "group")
            self.assertEqual(entry["value"], form)
            self.assertIn(entry["value"], plate_groups)
            self.assertAlmostEqual(entry["penalty"],
                                   baitplan.FALLBACK_PENALTY_SEA)

    def test_plain_bait_has_no_fallback(self):
        # 普通鱼饵（没有味型/颜色标签）不参与兜底：用户口径「鱼饵不用」。
        result = self._dist("level_001_lake",
                            _context(12, [_bait_food("bait_dreissena")],
                                     depth_m=5.0))
        self.assertFalse(result["weights"])
        self.assertFalse(result.get("fallbacks"))

    def test_sea_fallback_still_respects_depth(self):
        # 海钓兜底只放宽「饵对不对口」：饵所在深度必须仍落在鱼的水层区间。
        place = "level_012_north_sea"
        fish = self._map_fish(place)
        form = next(
            group["name"] for sid in fish
            for group in self.cat["fish"][sid]["lure_groups"]
            if self._unmatched_lure(place, "form", group["name"]))
        sid = self._unmatched_lure(place, "form", form)
        for depth in (10.0, 30.0, 300.0):
            result = self._dist(place, _context(
                50, [_lure_food(sid)], bait_depth_m=depth,
                animation=baitplan.ANIM_LITTLE_JERK))
            self.assertTrue(result["weights"], depth)
            for species in result["weights"]:
                water = self.cat["fish"][species]["water"]
                self.assertLessEqual(water["min_m"], depth, species)
                self.assertGreaterEqual(water["max_m"], depth, species)
        deep = self._dist(place, _context(
            50, [_lure_food(sid)], bait_depth_m=300.0,
            animation=baitplan.ANIM_LITTLE_JERK))
        shallow = self._dist(place, _context(
            50, [_lure_food(sid)], bait_depth_m=10.0,
            animation=baitplan.ANIM_LITTLE_JERK))
        deep_only = {species for species in deep["weights"]
                     if self.cat["fish"][species]["water"]["min_m"] > 10.0}
        self.assertFalse(set(shallow["weights"]) & deep_only)

    def test_weight_penalty_scales_catch_weight(self):
        from rf4server import biterandom
        if not biterandom.enabled():
            self.skipTest("随机发鱼未启用")
        if biterandom._threshold_row("level_001_lake", "carp") is None:
            self.skipTest("carp 没有体重阈值")
        context = _context(12, [_bait_food("boil_x")], depth_m=5.0)
        base = {"species": "carp", "weights": {"carp": 1.0},
                "caught_food": {"id": "boil_x", "slot": 350,
                                "hook_guid": b""},
                "star_bonus": 0.0, "blue_bonus": 0.0, "bite_delay_s": 0.0,
                "mode": "水底", "fish": {}, "fallback": False,
                "weight_penalty": 1.0}
        with patch.object(biterandom.baitplan, "pick", return_value=base):
            plain = biterandom.pick("level_001_lake",
                                    rng=random.Random(7), context=context)
        fallback = dict(base, fallback=True, fallback_kind="flavour",
                        fallback_value="测试", weight_penalty=0.9,
                        bite_delay_s=75.0)
        with patch.object(biterandom.baitplan, "pick", return_value=fallback):
            discounted = biterandom.pick("level_001_lake",
                                         rng=random.Random(7),
                                         context=context)
        self.assertIsNotNone(plain)
        self.assertIsNotNone(discounted)
        self.assertEqual(discounted["weight_g"],
                         max(1, int(round(plain["weight_g"] * 0.9))))
        self.assertTrue(discounted["bait_policy"]["fallback"])
        self.assertAlmostEqual(
            discounted["bait_policy"]["weight_penalty"], 0.9)
        # handlers 用这个字段把 14/14 推后到 1~2 分钟。
        self.assertAlmostEqual(discounted["bait_policy"]["bite_delay_s"], 75.0)


class TableTest(unittest.TestCase):
    def test_write_tables_shows_star_bait(self):
        cat = baitplan.catalog()
        if not cat.get("fish"):
            self.skipTest("data/bait_catalog.json 未生成")
        period = baitplan.period_for(1794614400.0)
        plan = baitplan.build_plan(cat, period, seed=7)
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: None)   # Windows 上读句柄释放前不删临时目录
        path = os.path.join(tmp, "table.xlsx")
        self.assertTrue(baitplan.write_tables(plan, cat, path))
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True)
        self.assertEqual(wb.sheetnames,
                         ["查询表", "按地图", "路亚明细", "底钓味型", "说明"])
        sheets = {ws.title: ws for ws in wb.worksheets}
        bait_rows = list(sheets["查询表"].iter_rows(values_only=True))
        self.assertIn("蹲星饵", bait_rows[0])
        floor_rows = list(sheets["底钓味型"].iter_rows(values_only=True))
        self.assertIn("蹲星味型/颜色", floor_rows[0])
        # 蹲星饵是「鱼饵」或「味型」二选一：两张表都要能标出来。
        self.assertTrue(any(row[bait_rows[0].index("蹲星饵")] for row in bait_rows[1:]),
                        "鱼饵表应标出蹲星饵")
        self.assertTrue(any(row[5] for row in floor_rows[1:]),
                        "底钓味型表应标出蹲星味型/颜色")
        notes = "\n".join(
            str(row[0]) for row in sheets["说明"].iter_rows(values_only=True)
            if row and row[0] is not None)
        self.assertIn("蹲星饵", notes)
        wb.close()


class WeeklyQueryTableTests(unittest.TestCase):
    """每 7 天换批时「鱼饵查询表.xlsx」必须跟着重新生成。"""

    def setUp(self):
        self.cat = baitplan.catalog()
        if not self.cat.get("fish"):
            self.skipTest("data/bait_catalog.json 未生成")
        self.tmp = tempfile.mkdtemp(prefix="rf4-bait-week-")
        self.addCleanup(lambda: None)   # Windows 上读句柄释放前不删临时目录
        self.plan_path = os.path.join(self.tmp, "bait_plan.json")
        self.table_path = os.path.join(self.tmp, "鱼饵查询表.xlsx")
        for name, value in (("PLAN_PATH", self.plan_path),
                            ("TABLE_PATH", self.table_path)):
            p = patch.object(baitplan, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _noon(self, weeks=0):
        """当前批（或下一批）周一中午，避开换批瞬间的边界。"""
        start = datetime.datetime.fromisoformat(baitplan.period_for()["start"])
        return (start + datetime.timedelta(days=weeks * 7 + 0.5)).timestamp()

    def _notes(self):
        import openpyxl
        wb = openpyxl.load_workbook(self.table_path, read_only=True)
        text = "\n".join(str(row[0]) for row in wb["说明"].iter_rows(values_only=True)
                         if row and row[0] is not None)
        wb.close()
        return text

    def test_weekly_change_rewrites_query_table(self):
        first = baitplan.load_plan(now=self._noon())
        self.assertTrue(os.path.exists(self.table_path))
        self.assertIn("批次：%s" % first["period"]["start"], self._notes())
        # 同一周再读只复用批次，不重抽。
        again = baitplan.load_plan(now=self._noon())
        self.assertEqual(again["period"]["start"], first["period"]["start"])
        # 下一周：批次与查询表一起换新。
        second = baitplan.load_plan(now=self._noon(1))
        self.assertNotEqual(second["period"]["start"], first["period"]["start"])
        notes = self._notes()
        self.assertIn("批次：%s" % second["period"]["start"], notes)
        self.assertNotIn("批次：%s" % first["period"]["start"], notes)

    def test_pending_table_is_replaced_on_next_read(self):
        baitplan.load_plan(now=self._noon())
        pending = self.table_path + ".pending.xlsx"
        # 模拟换批时 Excel 占用：新表写成 pending，正式表还是旧的。
        os.replace(self.table_path, pending)
        with open(self.table_path, "wb") as fh:
            fh.write(b"old")
        baitplan.load_plan(now=self._noon())
        self.assertFalse(os.path.exists(pending))
        self.assertGreater(os.path.getsize(self.table_path), 1000)


if __name__ == "__main__":
    unittest.main()
