"""浮子钓鱼（大类 1）技能树的离线回归。

覆盖（全部走服务端真实代码路径，使用临时测试账号并清理）：

* 大类纳入账号托管、进度上限 200%、浮钓每条鱼 +0.1%；
* 进度 100%~120% 的体型曲线、120%~200% 的稀有概率曲线；
* 子技能按本地化描述的等级上限（501/503/507 七级、514 五级、
  502/504/506/508/510/515/516/518/530/531 三级、纯解锁项 0 级）；
* 子技能的数值加成（抛投/可控/稀有/渔获量/纺车轮）；
* 5/1 响应里大类 1 的进度、解锁状态与点数；
* biterandom.pick 的星率、稀有鱼种权重、体型倍率接入；
* handlers._skill_bonus 的钓组类型判断（非浮钓/路亚时不参与浮钓加成）。

用法：
    python tools/test_float_skill.py
"""
from __future__ import annotations

import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import biterandom, dtomodel, items, skills
from rf4server.handlers import Handlers
from rf4server.templates import Templates
from rf4state import inventory, rigs
from rf4state import skills as skill_state

TEST_USER = 9999991


def cleanup() -> None:
    with skill_state.conn() as c:
        c.execute("DELETE FROM skill_state WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM skill_points WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM rod_rigs WHERE userid=?", (TEST_USER,))
    inventory.clear(TEST_USER)


def reset_skills(progress: float = 100.0,
                 points: dict[int, int] | None = None) -> None:
    """把测试账号的浮子钓鱼大类设为指定进度/点数。"""
    with skill_state.conn() as c:
        c.execute("DELETE FROM skill_state WHERE userid=? AND category=?",
                  (TEST_USER, skill_state.FLOAT_CATEGORY))
        c.execute("DELETE FROM skill_points WHERE userid=? AND category=?",
                  (TEST_USER, skill_state.FLOAT_CATEGORY))
        c.execute(
            "INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)",
            (TEST_USER, skill_state.FLOAT_CATEGORY, float(progress)))
        for sid, n in (points or {}).items():
            c.execute(
                "INSERT INTO skill_points(userid,category,skill,points) "
                "VALUES(?,?,?,?)",
                (TEST_USER, skill_state.FLOAT_CATEGORY, int(sid), int(n)))


def decode_tree(h: Handlers) -> dict:
    """调用 5/1 构造，返回大类 1 的进度/子技能状态。"""
    src = h.tpl.get("5/1")
    out = skills.build_world_state(src, items.layouts(), TEST_USER,
                                   reset_cost=500)
    assert out is not None and out[:5] == b"\x01\x37\x01\x00\x00", out[:8].hex()
    lay = items.layouts()
    tid = int.from_bytes(out[1:5], "little")
    fields, _end = dtomodel.decode_body(lay, tid, out, 5)
    tree: dict = {"spare": fields.get("ifieemgdomp"), "subs": {}}
    for category in fields["fmnfmoeopif"]["items"]:
        cf = category["fields"]
        if int(cf.get("ndnngghaelp") or 0) != skill_state.FLOAT_CATEGORY:
            continue
        tree["progress"] = float(cf.get("ggflehiachl") or 0.0)
        for sub in cf["hfahneklkcp"]["items"]:
            sf = sub["fields"]
            tree["subs"][int(sf.get("iiijkdapekg") or 0)] = (
                int(sf.get("dfmeofjoiio") or 0),
                float(sf.get("dlmaaeecbci") or 0.0),
                bool(sf.get("amfiahegdje")),
            )
    return tree


def approx(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


def test_curve() -> None:
    """大类进度 100→120 体型、120→200 稀有概率的用户口径曲线。"""
    assert skill_state.max_progress(skill_state.FLOAT_CATEGORY) == 200.0
    assert skill_state.FLOAT_CATEGORY in skill_state.MANAGED_CATEGORIES
    cases = (
        # 进度, 体型倍率, 星率绝对增量
        (100.0, 1.00, 0.000),
        (105.0, 1.05, 0.000),
        (110.0, 1.10, 0.000),
        (119.9, 1.199, 0.000),
        (120.0, 1.20, 0.000),
        (150.0, 1.20, 0.009),
        (180.0, 1.20, 0.018),
        (200.0, 1.20, 0.024),
        (250.0, 1.20, 0.024),   # 超过上限按上限算
    )
    for progress, size, star in cases:
        skill_state.set_progress(TEST_USER, progress,
                                 skill_state.FLOAT_CATEGORY)
        bonus = skill_state.float_fishing_bonus(TEST_USER, 1)
        assert bonus is not None
        assert approx(bonus["size_mult"], size, 5e-4), (progress, bonus)
        assert approx(bonus["star_bonus"], star, 5e-4), (progress, bonus)
        assert approx(bonus["rare_weight_mult"],
                      1.0 + star * skill_state.FLOAT_RARE_WEIGHT_GAIN,
                      1e-6), (progress, bonus)
    # 上限：set_progress 写 999 会被钳到 200。
    assert skill_state.set_progress(TEST_USER, 999.0,
                                    skill_state.FLOAT_CATEGORY) == 200.0
    print("[OK] 进度曲线（100~120 体型 / 120~200 稀有率）与 200% 上限")


def test_progress_gain() -> None:
    """浮钓每上一条鱼 +0.1%，浮钓以外不调用这个函数。"""
    reset_skills(100.0)
    assert approx(skill_state.float_progress(TEST_USER), 100.1)
    assert approx(skill_state.float_progress(TEST_USER), 100.2)
    assert approx(skill_state.get_progress(
        TEST_USER, skill_state.FLOAT_CATEGORY), 100.2)
    print("[OK] 浮钓上鱼 +0.1%")


def test_skill_caps() -> None:
    """子技能等级上限按本地化描述的等级条数。"""
    assert skill_state.max_level(1, 501) == 7
    assert skill_state.max_level(1, 503) == 7
    assert skill_state.max_level(1, 507) == 7
    assert skill_state.max_level(1, 514) == 5
    for sid in (502, 504, 506, 508, 510, 515, 516, 518, 530, 531):
        assert skill_state.max_level(1, sid) == 3, sid
    for sid in (509, 512, 517, 532):
        assert skill_state.max_level(1, sid) == 0, sid
    # 其它大类仍是统一 15 级。
    assert skill_state.max_level(4) is None  # 其它大类服务端无上限

    reset_skills(100.0)
    for _ in range(10):
        points = skill_state.add_point(TEST_USER, 501,
                                       skill_state.FLOAT_CATEGORY)
    assert points == 7, points          # 501 封顶 7
    assert skill_state.add_point(TEST_USER, 509,
                                 skill_state.FLOAT_CATEGORY) == 0
    print("[OK] 子技能等级上限（501/503/507=7，514=5，其余 3/0）")


def test_subskill_bonus() -> None:
    """子技能数值加成：抛投 5%/级、可控 3%/级、技术 1%/级、渔获 2%/级。"""
    reset_skills(100.0, {501: 7})
    bonus = skill_state.float_fishing_bonus(TEST_USER, 1)
    assert approx(bonus["cast_mult"], 1.35), bonus
    assert approx(bonus["strength_mult"], 0.79), bonus

    reset_skills(100.0, {502: 3})
    bonus = skill_state.float_fishing_bonus(TEST_USER, 1)
    assert approx(bonus["star_bonus"], 0.03), bonus

    reset_skills(100.0, {506: 3})
    bonus = skill_state.float_fishing_bonus(TEST_USER, 3)
    assert approx(bonus["catch_mult"], 1.06), bonus

    # 514 纺车轮：只有 spin_* 才生效（conv_* 传统轮不加抛投）。
    reset_skills(100.0, {514: 5})
    spin = skill_state.float_fishing_bonus(TEST_USER, 1, "spin_6041")
    conv = skill_state.float_fishing_bonus(TEST_USER, 1, "conv_1000")
    assert approx(spin["cast_mult"], 1.25), spin
    assert approx(conv["cast_mult"], 1.00), conv
    print("[OK] 子技能加成长度（抛投/可控/稀有/渔获量/纺车轮）")


def test_world_state() -> None:
    """5/1 下发的浮子钓鱼大类：进度、解锁、点数。"""
    reset_skills(150.0, {501: 3, 502: 2})
    h = Handlers(Templates())
    tree = decode_tree(h)
    assert approx(tree["progress"], 150.0), tree["progress"]
    # 501 已加 3 点，150% 时解锁。
    assert tree["subs"][501][0] == 3, tree["subs"][501]
    # 官服抓包真值：dlmaaeecbci 恒为解锁阈值，不随加点变成点数。
    assert tree["subs"][501][1] == 0.0, tree["subs"][501]
    assert tree["subs"][501][2] is True
    # 503 阈值 30：满 7 级时 dl 仍是 30.0（官服实证）。
    assert tree["subs"][503][1] == 30.0, tree["subs"][503]
    # 516 阈值 100，150% 也解锁；dl 同样保持阈值 100.0。
    assert tree["subs"][516][2] is True
    assert tree["subs"][516][0] == 0
    assert tree["subs"][516][1] == 100.0
    # 进度 90% 时 516（阈值 100）仍未解锁，dl 保持阈值。
    reset_skills(90.0)
    tree = decode_tree(h)
    assert tree["subs"][516][2] is False
    assert tree["subs"][516][1] == 100.0
    print("[OK] 5/1 浮子钓鱼大类进度/解锁/点数")


def test_biterandom_hooks() -> None:
    """biterandom.pick 应用体型、星率、稀有鱼种权重。"""
    # 关掉保底，避免强制档位干扰。
    old_plan = biterandom.pity_plan
    biterandom.pity_plan = lambda userid: None
    try:
        base = biterandom.pick("level_001_lake", rng=random.Random(2026))
        big = biterandom.pick(
            "level_001_lake", rng=random.Random(2026),
            bonus={"size_mult": 1.20, "catch_mult": 1.0,
                   "star_bonus": 0.0, "rare_weight_mult": 1.0,
                   "strength_mult": 1.0, "cast_mult": 1.0})
        assert base is not None and big is not None
        ratio = big["weight_g"] / base["weight_g"]
        assert abs(ratio - 1.20) < 0.01, (base["weight_g"],
                                          big["weight_g"], ratio)
        # 力量同样按可控性打折。
        weak = biterandom.pick(
            "level_001_lake", rng=random.Random(2026),
            bonus={"size_mult": 1.0, "catch_mult": 1.0, "star_bonus": 0.0,
                   "rare_weight_mult": 1.0, "strength_mult": 0.50,
                   "cast_mult": 1.0})
        assert weak is not None
        assert abs(weak["behaviour"]["odbiihjlfop"]
                   / base["behaviour"]["odbiihjlfop"] - 0.50) < 0.01
        assert big["cast_mult"] == 1.0

        # 星率：固定概率带 2%，加 8% 后应接近 10%（蓝冠另算）。
        rarity = {"under": (0.0, 0.0), "star": (0.02, 0.02),
                  "super_of_star": (0.01, 0.01)}
        rng = random.Random(7)
        hits = sum(1 for _ in range(20000)
                   if biterandom._pick_tier(rarity, rng, 0.0) >= 3)
        boosted = sum(1 for _ in range(20000)
                      if biterandom._pick_tier(rarity, rng, 0.08) >= 3)
        assert 0.015 < hits / 20000 < 0.03, hits
        assert 0.09 < boosted / 20000 < 0.12, boosted

        # 稀有鱼种权重按倍率放大，非稀有不变。
        old_row = biterandom._threshold_row
        biterandom._threshold_row = (
            lambda place, species: {"rarity": "稀有" if species == "a" else ""})
        try:
            pool = biterandom._boost_rare_pool({"a": 1.0, "b": 1.0},
                                               None, 2.0)
        finally:
            biterandom._threshold_row = old_row
        assert approx(pool["a"], 2.0) and approx(pool["b"], 1.0), pool
    finally:
        biterandom.pity_plan = old_plan
    print("[OK] biterandom 体型/力量/星率/稀有鱼种权重接入")


def test_float_bonus_rig() -> None:
    """handlers._skill_bonus：技能归属看竿型，判不出时看钓组类型。"""
    reset_skills(120.0, {501: 2})
    h = Handlers(Templates())
    rod = bytes(range(16))
    rigs.save(TEST_USER, rod,
              {"type": 1, "name": "rig_FloatSimple", "comps": [], "extra": {}})
    bonus = h._skill_bonus(TEST_USER, rod)
    assert bonus is not None and bonus["rig_type"] == 1, bonus
    assert approx(bonus["size_mult"], 1.20)

    rigs.save(TEST_USER, rod,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    # 竿型判不出（裸 guid）时按钓组类型落到水底钓鱼大类：底钓钓组
    # 不吃浮钓/纺车技能，但不是“无加成”（2026-11-02 新增大类 3）。
    bonus = h._skill_bonus(TEST_USER, rod)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.BOTTOM_CATEGORY], bonus

    # 514 + 纺车轮：装了 spin_* 才有抛投加成。
    # 2026-11-01 实测 bug：find_by_guid 返回 sqlite3.Row，用 .get 会抛
    # AttributeError 被兜底吞掉 → 514 永远不生效（日志“读取卷线器失败”）。
    reset_skills(100.0, {514: 5})
    reel_guid, _ = inventory.add_purchase(TEST_USER, "spin_5274", 0)
    rigs.save(TEST_USER, rod,
              {"type": 1, "name": "rig_FloatSimple", "comps": [],
               "extra": {}, "reel": reel_guid})
    bonus = h._skill_bonus(TEST_USER, rod)
    assert bonus is not None and approx(bonus["cast_mult"], 1.25), bonus

    # 竿型判定（用户口径）：手杆吃浮钓技能；纺车竿装同一个浮标钓组
    # 也只吃纺车技能（浮钓这里必须返回 None）。
    inventory.clear(TEST_USER)
    float_rod, _ = inventory.add_purchase(TEST_USER, "tele_10012_tl16", 0)
    reset_skills(120.0, {501: 3})
    rigs.save(TEST_USER, float_rod,
              {"type": 1, "name": "rig_FloatSimple", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, float_rod)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.FLOAT_CATEGORY], bonus
    # 501 是「竿型」子技能：手杆 3 级 → 抛投 ×1.15。
    assert approx(bonus["cast_mult"], 1.15), bonus

    spin_rod, _ = inventory.add_purchase(TEST_USER, "spin_10001_S60L", 0)
    rigs.save(TEST_USER, spin_rod,
              {"type": 1, "name": "rig_FloatSimple", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, spin_rod)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.SPIN_CATEGORY], bonus
    print("[OK] _skill_bonus 按竿型判定（手杆吃浮钓、纺车竿吃纺车；"
          "裸 guid 回落钓组类型，514+纺车轮抛投×1.25）")


def main() -> None:
    cleanup()
    try:
        test_curve()
        test_progress_gain()
        test_skill_caps()
        test_subskill_bonus()
        test_world_state()
        test_biterandom_hooks()
        test_float_bonus_rig()
    finally:
        cleanup()
    print("\n全部通过")


if __name__ == "__main__":
    main()
