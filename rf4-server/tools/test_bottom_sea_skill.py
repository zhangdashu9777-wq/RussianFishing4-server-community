"""水底钓鱼（大类 3）与海洋钓鱼（大类 11）技能树的离线回归。

覆盖（全部走服务端真实代码路径，使用临时测试账号并清理）：

* 两个大类纳入账号托管、进度上限 200%、每条鱼 +0.1%；
* 进度 100%~120% 的体型曲线、120%~200% 的稀有概率曲线（与浮钓/纺车同口径）；
* 子技能按本地化描述的等级上限（水底 302/307/310/315/316 七级、
  313 五级、其余三级、312/332 零级；海洋 1001/1010/1015/1023 七级、
  1002/1008/1020 五级、其余三级、纯解锁项零级）；
* 子技能的数值加成（竿型抛投/可控、卷线器抛投、钓组技术稀有、渔获量、
  诱饵笼/探测组抛投）；
* 5/1 响应里大类 3/11 的进度、解锁状态与点数；
* handlers._skill_bonus 对底钓/海洋/浮钓/路亚的竿型判定与交叉不串用；
* 14/1 抛投距离按竿型取对应大类的子技能。

用法：
    python tools/test_bottom_sea_skill.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import dtomodel, items, skills
from rf4server.handlers import Handlers, PlayerSession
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
                 points: dict[int, int] | None = None,
                 category: int = skill_state.BOTTOM_CATEGORY) -> None:
    """把测试账号的某个大类设为指定进度/点数（另一个大类清空）。"""
    with skill_state.conn() as c:
        for cat in (skill_state.BOTTOM_CATEGORY, skill_state.SEA_CATEGORY):
            c.execute("DELETE FROM skill_state WHERE userid=? AND category=?",
                      (TEST_USER, cat))
            c.execute("DELETE FROM skill_points WHERE userid=? AND category=?",
                      (TEST_USER, cat))
        # 两个大类都写 100，保证另一个大类不会因默认值干扰断言。
        for cat in (skill_state.BOTTOM_CATEGORY, skill_state.SEA_CATEGORY):
            c.execute(
                "INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)",
                (TEST_USER, cat, float(progress if cat == category else 100.0)))
        for sid, n in (points or {}).items():
            c.execute(
                "INSERT INTO skill_points(userid,category,skill,points) "
                "VALUES(?,?,?,?)",
                (TEST_USER, category, int(sid), int(n)))


def decode_tree(h: Handlers, category: int) -> dict:
    """调用 5/1 构造，返回指定大类的进度/子技能状态。"""
    src = h.tpl.get("5/1")
    out = skills.build_world_state(src, items.layouts(), TEST_USER,
                                   reset_cost=500)
    assert out is not None and out[:5] == b"\x01\x37\x01\x00\x00", out[:8].hex()
    lay = items.layouts()
    tid = int.from_bytes(out[1:5], "little")
    fields, _end = dtomodel.decode_body(lay, tid, out, 5)
    tree: dict = {"spare": fields.get("ifieemgdomp"), "subs": {}}
    for cat in fields["fmnfmoeopif"]["items"]:
        cf = cat["fields"]
        if int(cf.get("ndnngghaelp") or 0) != category:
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


def test_constants() -> None:
    """两个大类都纳入托管，上限 200%。"""
    for cat in (skill_state.BOTTOM_CATEGORY, skill_state.SEA_CATEGORY):
        assert cat in skill_state.MANAGED_CATEGORIES, cat
        assert skill_state.max_progress(cat) == 200.0, cat
    assert skill_state.BOTTOM_CATEGORY == 3
    assert skill_state.SEA_CATEGORY == 11
    print("[OK] 大类 3/11 纳入 MANAGED_CATEGORIES，上限 200%")


def test_curve(category: int, bonus_fn, rig_type: int) -> None:
    """大类进度 100→120 体型、120→200 稀有概率的用户口径曲线。"""
    cases = (
        (100.0, 1.00, 0.000),
        (105.0, 1.05, 0.000),
        (110.0, 1.10, 0.000),
        (119.9, 1.199, 0.000),
        (120.0, 1.20, 0.000),
        (150.0, 1.20, 0.009),
        (200.0, 1.20, 0.024),
        (250.0, 1.20, 0.024),   # 超过上限按上限算
    )
    for progress, size, star in cases:
        skill_state.set_progress(TEST_USER, progress, category)
        bonus = bonus_fn(TEST_USER, rig_type)
        assert bonus is not None
        assert approx(bonus["size_mult"], size, 5e-4), (progress, bonus)
        assert approx(bonus["star_bonus"], star, 5e-4), (progress, bonus)
        assert approx(bonus["rare_weight_mult"],
                      1.0 + star * skill_state.RARE_WEIGHT_GAIN,
                      1e-6), (progress, bonus)
    assert skill_state.set_progress(TEST_USER, 999.0, category) == 200.0
    print("[OK] 大类 %d 曲线（100~120 体型 / 120~200 稀有率）与 200%% 上限"
          % category)


def test_progress_gain() -> None:
    """底钓/海洋每上一条鱼 +0.1%。"""
    reset_skills(100.0)
    assert approx(skill_state.bottom_progress(TEST_USER), 100.1)
    assert approx(skill_state.bottom_progress(TEST_USER), 100.2)
    assert approx(skill_state.sea_progress(TEST_USER), 100.1)
    assert approx(skill_state.get_progress(
        TEST_USER, skill_state.BOTTOM_CATEGORY), 100.2)
    assert approx(skill_state.get_progress(
        TEST_USER, skill_state.SEA_CATEGORY), 100.1)
    print("[OK] 底钓/海洋上鱼 +0.1%")


def test_skill_caps() -> None:
    """子技能等级上限按本地化描述的等级条数。"""
    for sid in (302, 307, 310, 315, 316):
        assert skill_state.max_level(3, sid) == 7, sid
    assert skill_state.max_level(3, 313) == 5, 313
    for sid in (301, 304, 305, 306, 308, 311, 317, 318, 319, 320, 321,
                322, 323, 324, 325, 326, 330, 331):
        assert skill_state.max_level(3, sid) == 3, sid
    for sid in (312, 332):
        assert skill_state.max_level(3, sid) == 0, sid
    assert skill_state.max_level(3) == 7

    for sid in (1001, 1010, 1015, 1023):
        assert skill_state.max_level(11, sid) == 7, sid
    for sid in (1002, 1008, 1020):
        assert skill_state.max_level(11, sid) == 5, sid
    for sid in (1003, 1004, 1005, 1009, 1011, 1012, 1013, 1018, 1019,
                1022):
        assert skill_state.max_level(11, sid) == 3, sid
    for sid in (1006, 1007, 1014, 1016, 1017, 1021, 1024):
        assert skill_state.max_level(11, sid) == 0, sid
    assert skill_state.max_level(11) == 7

    reset_skills(100.0, {302: 9})
    assert skill_state.capped_points(
        TEST_USER, skill_state.BOTTOM_CATEGORY) == {302: 7}
    reset_skills(100.0, {1001: 9}, skill_state.SEA_CATEGORY)
    assert skill_state.capped_points(
        TEST_USER, skill_state.SEA_CATEGORY) == {1001: 7}
    # 其它大类不受影响。
    assert skill_state.max_level(4) is None  # 其它大类服务端无上限
    print("[OK] 底钓 302/307/310/315/316=7、313=5、其余 3/0；"
          "海洋 1001/1010/1015/1023=7、1002/1008/1020=5、其余 3/0")


def test_bottom_bonus() -> None:
    """底钓子技能：竿型抛投/可控、轮子抛投、钓组技术/渔获量/诱饵笼抛投。"""
    # 302 飞德竿：7 级 → 抛投 +35%、可控 +21%。
    reset_skills(100.0, {302: 7})
    bonus = skill_state.bottom_fishing_bonus(TEST_USER, 12,
                                            "feeder_10048_FD390")
    assert approx(bonus["cast_mult"], 1.35), bonus
    assert approx(bonus["strength_mult"], 0.79), bonus
    # 派克竿用 307、鲤鱼竿用 310，互不串用。
    missing = skill_state.bottom_fishing_bonus(TEST_USER, 12,
                                               "picker_10052_P300-MH")
    assert approx(missing["cast_mult"], 1.00), missing
    reset_skills(100.0, {307: 7})
    picker = skill_state.bottom_fishing_bonus(TEST_USER, 12,
                                              "picker_10052_P300-MH")
    assert approx(picker["cast_mult"], 1.35), picker
    reset_skills(100.0, {310: 7})
    carp = skill_state.bottom_fishing_bonus(TEST_USER, 24, "carp_10046_360H")
    assert approx(carp["cast_mult"], 1.35), carp
    # 打窝竿/测深竿：只有抛投，没有可控性（描述里没写）。
    reset_skills(100.0, {315: 7})
    spod = skill_state.bottom_fishing_bonus(TEST_USER, 18, "spod_10132_3_5LB")
    assert approx(spod["cast_mult"], 1.35), spod
    assert approx(spod["strength_mult"], 1.00), spod
    reset_skills(100.0, {316: 7})
    mark = skill_state.bottom_fishing_bonus(TEST_USER, 23, "mark_10168_3LB")
    assert approx(mark["cast_mult"], 1.35), mark
    assert approx(mark["strength_mult"], 1.00), mark

    # 313 纺车轮：只认 spin_*，5 级 → 抛投 +25%。
    reset_skills(100.0, {313: 5})
    reel = skill_state.bottom_fishing_bonus(
        TEST_USER, 12, "feeder_10048_FD390", "spin_5274")
    assert approx(reel["cast_mult"], 1.25), reel

    # 钓组技术：rig 12 的 301（3 级 → 星率 +3%）。
    reset_skills(100.0, {301: 3})
    bonus = skill_state.bottom_fishing_bonus(TEST_USER, 12)
    assert approx(bonus["star_bonus"], 0.03), bonus
    # 别的钓组不串用。
    bonus = skill_state.bottom_fishing_bonus(TEST_USER, 13)
    assert approx(bonus["star_bonus"], 0.00), bonus

    # 渔获量：rig 24 的 318（3 级 → 体重 +6%）。
    reset_skills(100.0, {318: 3})
    bonus = skill_state.bottom_fishing_bonus(TEST_USER, 24)
    assert approx(bonus["catch_mult"], 1.06), bonus

    # 诱饵笼（rig 18 的 305）与探测组（rig 23 的 317）：钓组抛投 +10%/级。
    reset_skills(100.0, {305: 2})
    bonus = skill_state.bottom_fishing_bonus(TEST_USER, 18)
    assert approx(bonus["cast_mult"], 1.20), bonus
    reset_skills(100.0, {317: 3})
    bonus = skill_state.bottom_fishing_bonus(TEST_USER, 23)
    assert approx(bonus["cast_mult"], 1.30), bonus
    print("[OK] 底钓子技能加成（竿型/轮/技术/渔获量/诱饵笼）")


def test_sea_bonus() -> None:
    """海洋子技能：竿型、轮子、各钓组的稀有/奖杯。"""
    # 1001 柳叶亮片竿：7 级 → 抛投 +35%、可控 +21%。
    reset_skills(100.0, {1001: 7}, skill_state.SEA_CATEGORY)
    bonus = skill_state.sea_fishing_bonus(TEST_USER, 50,
                                          "pilkr_10208_f88")
    assert approx(bonus["cast_mult"], 1.35), bonus
    assert approx(bonus["strength_mult"], 0.79), bonus

    # 船竿：1010/1015/1023 三条线取最高等级，不累加。
    reset_skills(100.0, {1010: 2, 1015: 4, 1023: 3},
                 skill_state.SEA_CATEGORY)
    boat = skill_state.sea_fishing_bonus(TEST_USER, 55,
                                         "boatr_10213_012")
    assert approx(boat["cast_mult"], 1.20), boat
    assert approx(boat["strength_mult"], 0.88), boat

    # 轮子：1002 纺车轮 / 1008·1020 传统轮。
    reset_skills(100.0, {1002: 5}, skill_state.SEA_CATEGORY)
    reel = skill_state.sea_fishing_bonus(TEST_USER, 50, None, "spin_5274")
    assert approx(reel["cast_mult"], 1.25), reel
    reset_skills(100.0, {1008: 3}, skill_state.SEA_CATEGORY)
    conv = skill_state.sea_fishing_bonus(TEST_USER, 50, None, "conv_5142")
    assert approx(conv["cast_mult"], 1.15), conv
    reset_skills(100.0, {1020: 5}, skill_state.SEA_CATEGORY)
    conv = skill_state.sea_fishing_bonus(TEST_USER, 50, None, "conv_5142")
    assert approx(conv["cast_mult"], 1.25), conv

    # 钓组技术：50 柳叶亮片 1003、55 海洋底部 1009、56 带响珠 1013。
    reset_skills(100.0, {1003: 3}, skill_state.SEA_CATEGORY)
    bonus = skill_state.sea_fishing_bonus(TEST_USER, 50)
    assert approx(bonus["star_bonus"], 0.03), bonus
    reset_skills(100.0, {1009: 3}, skill_state.SEA_CATEGORY)
    bonus = skill_state.sea_fishing_bonus(TEST_USER, 55)
    assert approx(bonus["star_bonus"], 0.03), bonus
    # 别的钓组不串用。
    bonus = skill_state.sea_fishing_bonus(TEST_USER, 50)
    assert approx(bonus["star_bonus"], 0.00), bonus
    print("[OK] 海洋子技能加成（柳叶亮片/船竿/轮/稀有与奖杯）")


def test_world_state() -> None:
    """5/1 下发的大类 3/11：进度、解锁、点数。"""
    reset_skills(150.0, {302: 2})
    h = Handlers(Templates())
    tree = decode_tree(h, skill_state.BOTTOM_CATEGORY)
    assert approx(tree["progress"], 150.0), tree["progress"]
    assert tree["subs"][302][0] == 2, tree["subs"][302]
    # 302 阈值 0：dl 恒为阈值 0，加点后也不改成点数（官服口径）。
    assert tree["subs"][302][1] == 0.0, tree["subs"][302]
    assert tree["subs"][302][2] is True
    # 312 阈值 100：150% 时已解锁（但 0 级）。
    assert tree["subs"][312][1] == 100.0, tree["subs"][312]
    assert tree["subs"][312][2] is True
    reset_skills(95.0)
    tree = decode_tree(h, skill_state.BOTTOM_CATEGORY)
    assert tree["subs"][312][2] is False

    reset_skills(150.0, {1001: 3}, skill_state.SEA_CATEGORY)
    tree = decode_tree(h, skill_state.SEA_CATEGORY)
    assert approx(tree["progress"], 150.0), tree["progress"]
    assert tree["subs"][1001][0] == 3, tree["subs"][1001]
    assert tree["subs"][1024][0] == 0, tree["subs"][1024]
    assert tree["subs"][1024][1] == 35.0, tree["subs"][1024]
    assert tree["subs"][1024][2] is True
    print("[OK] 5/1 底钓/海洋大类进度/解锁/点数")


def test_skill_bonus_rig() -> None:
    """handlers._skill_bonus：技能归属看**竿型**，交叉不串用。"""
    h = Handlers(Templates())
    inventory.clear(TEST_USER)

    # 飞德竿 + rig_BottomSimple(12)：水底钓鱼大类。
    feeder, _ = inventory.add_purchase(TEST_USER, "feeder_10048_FD390", 0)
    reset_skills(120.0, {302: 2})
    rigs.save(TEST_USER, feeder,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, feeder)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.BOTTOM_CATEGORY], bonus
    assert approx(bonus["size_mult"], 1.20), bonus
    assert approx(bonus["cast_mult"], 1.10), bonus

    # 派克竿 + 鲤鱼竿也走大类 3。
    picker, _ = inventory.add_purchase(TEST_USER, "picker_10052_P300-MH", 0)
    reset_skills(100.0, {307: 1})
    rigs.save(TEST_USER, picker,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, picker)
    assert bonus is not None and bonus["categories"] == \
        [skill_state.BOTTOM_CATEGORY], bonus
    assert approx(bonus["cast_mult"], 1.05), bonus

    # 柳叶亮片竿 + rig_MarinePilker(50)：海洋钓鱼大类。
    pilker, _ = inventory.add_purchase(TEST_USER, "pilkr_10208_f88", 0)
    reset_skills(100.0, {1001: 2}, skill_state.SEA_CATEGORY)
    rigs.save(TEST_USER, pilker,
              {"type": 50, "name": "rig_MarinePilker", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, pilker)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.SEA_CATEGORY], bonus
    assert approx(bonus["cast_mult"], 1.10), bonus

    # 船竿 + 海洋底部钓组(55)：仍然吃海洋大类。
    boat, _ = inventory.add_purchase(TEST_USER, "boatr_10213_012", 0)
    reset_skills(100.0, {1015: 3}, skill_state.SEA_CATEGORY)
    rigs.save(TEST_USER, boat,
              {"type": 55, "name": "rig_MarineBottomClassic", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, boat)
    assert bonus is not None and bonus["categories"] == \
        [skill_state.SEA_CATEGORY], bonus
    assert approx(bonus["cast_mult"], 1.15), bonus

    # 交叉不串：飞德竿装了海洋钓组 → 仍只吃大类 3；
    # 柳叶亮片竿装了淡水底钓组 → 仍只吃大类 11。
    rigs.save(TEST_USER, feeder,
              {"type": 55, "name": "rig_MarineBottomClassic", "comps": [],
               "extra": {}})
    reset_skills(100.0, {302: 1})
    bonus = h._skill_bonus(TEST_USER, feeder)
    assert bonus is not None and bonus["categories"] == \
        [skill_state.BOTTOM_CATEGORY], bonus
    rigs.save(TEST_USER, pilker,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    reset_skills(100.0, {1001: 1}, skill_state.SEA_CATEGORY)
    bonus = h._skill_bonus(TEST_USER, pilker)
    assert bonus is not None and bonus["categories"] == \
        [skill_state.SEA_CATEGORY], bonus

    # 浮钓竿装底钓钓组 → 只吃浮钓大类，底钓不加。
    float_rod, _ = inventory.add_purchase(TEST_USER, "tele_10012_tl16", 0)
    rigs.save(TEST_USER, float_rod,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, float_rod)
    assert bonus is not None and bonus["categories"] == \
        [skill_state.FLOAT_CATEGORY], bonus

    # 竿型判不出（裸 guid、背包里查不到）：退回按钓组类型判断。
    bare = bytes(range(2, 18))
    rigs.save(TEST_USER, bare,
              {"type": 55, "name": "rig_MarineBottomClassic", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, bare)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.SEA_CATEGORY], bonus
    rigs.save(TEST_USER, bare,
              {"type": 24, "name": "rig_BottomHair", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, bare)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.BOTTOM_CATEGORY], bonus
    print("[OK] _skill_bonus 按竿型判定（飞德/派克→底钓，柳叶亮片/船竿→"
          "海洋，浮钓竿/裸 guid 不串用）")


def test_cast_distance() -> None:
    """14/1 抛投距离按**竿型**取子技能（底钓用 302，海洋用 1001）。"""
    h = Handlers(Templates())
    sess = PlayerSession("", TEST_USER, "", 1)
    inventory.clear(TEST_USER)

    feeder, _ = inventory.add_purchase(TEST_USER, "feeder_10048_FD390", 0)
    reset_skills(100.0, {302: 7})
    rigs.save(TEST_USER, feeder,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    assert approx(h._cast_target_m(sess), h.CAST_BASE_M * 1.35), \
        h._cast_target_m(sess)

    pilker, _ = inventory.add_purchase(TEST_USER, "pilkr_10208_f88", 0)
    reset_skills(100.0, {1001: 5}, skill_state.SEA_CATEGORY)
    rigs.save(TEST_USER, pilker,
              {"type": 50, "name": "rig_MarinePilker", "comps": [],
               "extra": {}})
    assert approx(h._cast_target_m(sess), h.CAST_BASE_M * 1.25), \
        h._cast_target_m(sess)
    print("[OK] 14/1 抛投距离按竿型取子技能（飞德 302 → ×1.35、"
          "柳叶亮片 1001 → ×1.25）")


def main() -> None:
    cleanup()
    try:
        test_constants()
        test_curve(skill_state.BOTTOM_CATEGORY,
                   skill_state.bottom_fishing_bonus, 12)
        test_curve(skill_state.SEA_CATEGORY,
                   skill_state.sea_fishing_bonus, 55)
        test_progress_gain()
        test_skill_caps()
        test_bottom_bonus()
        test_sea_bonus()
        test_world_state()
        test_skill_bonus_rig()
        test_cast_distance()
    finally:
        cleanup()
    print("\n全部通过")


if __name__ == "__main__":
    main()
