"""纺车钓法（大类 2）技能树的离线回归。

覆盖（全部走服务端真实代码路径，使用临时测试账号并清理）：

* 大类纳入账号托管、进度上限 200%、路亚每条鱼 +0.1%；
* 进度 100%~120% 的体型曲线、120%~200% 的稀有概率曲线（与浮钓同口径）；
* 子技能按本地化描述的等级上限（702/708/715 七级、
  701/709/717/718/721 五级、其余三级、722 投掷力控制零级）；
* 子技能的数值加成（竿型抛投/可控、卷线器抛投、钓组技术稀有、渔获量）；
* 5/1 响应里大类 2 的进度、解锁状态与点数；
* handlers._skill_bonus 对路亚/浮钓/底杆/ sbirolino 的判定与合并。

用法：
    python tools/test_spin_skill.py
"""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import dtomodel, items, reeloil, skills
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory, rigs
from rf4state import skills as skill_state

TEST_USER = 9999992


def cleanup() -> None:
    with skill_state.conn() as c:
        c.execute("DELETE FROM skill_state WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM skill_points WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM rod_rigs WHERE userid=?", (TEST_USER,))
    inventory.clear(TEST_USER)


def reset_skills(progress: float = 100.0,
                 points: dict[int, int] | None = None) -> None:
    """把测试账号的纺车钓法大类设为指定进度/点数。"""
    with skill_state.conn() as c:
        c.execute("DELETE FROM skill_state WHERE userid=? AND category=?",
                  (TEST_USER, skill_state.SPIN_CATEGORY))
        c.execute("DELETE FROM skill_points WHERE userid=? AND category=?",
                  (TEST_USER, skill_state.SPIN_CATEGORY))
        c.execute(
            "INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)",
            (TEST_USER, skill_state.SPIN_CATEGORY, float(progress)))
        for sid, n in (points or {}).items():
            c.execute(
                "INSERT INTO skill_points(userid,category,skill,points) "
                "VALUES(?,?,?,?)",
                (TEST_USER, skill_state.SPIN_CATEGORY, int(sid), int(n)))


def decode_tree(h: Handlers) -> dict:
    """调用 5/1 构造，返回大类 2 的进度/子技能状态。"""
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
        if int(cf.get("ndnngghaelp") or 0) != skill_state.SPIN_CATEGORY:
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
    assert skill_state.max_progress(skill_state.SPIN_CATEGORY) == 200.0
    assert skill_state.SPIN_CATEGORY in skill_state.MANAGED_CATEGORIES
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
        skill_state.set_progress(TEST_USER, progress,
                                 skill_state.SPIN_CATEGORY)
        bonus = skill_state.spin_fishing_bonus(TEST_USER, 5)
        assert bonus is not None
        assert approx(bonus["size_mult"], size, 5e-4), (progress, bonus)
        assert approx(bonus["star_bonus"], star, 5e-4), (progress, bonus)
        assert approx(bonus["rare_weight_mult"],
                      1.0 + star * skill_state.RARE_WEIGHT_GAIN,
                      1e-6), (progress, bonus)
    assert skill_state.set_progress(TEST_USER, 999.0,
                                    skill_state.SPIN_CATEGORY) == 200.0
    print("[OK] 进度曲线（100~120 体型 / 120~200 稀有率）与 200% 上限")


def test_progress_gain() -> None:
    """路亚每上一条鱼 +0.1%。"""
    reset_skills(100.0)
    assert approx(skill_state.spin_progress(TEST_USER), 100.1)
    assert approx(skill_state.spin_progress(TEST_USER), 100.2)
    assert approx(skill_state.get_progress(
        TEST_USER, skill_state.SPIN_CATEGORY), 100.2)
    print("[OK] 路亚上鱼 +0.1%")


def test_skill_caps() -> None:
    """子技能等级上限按本地化描述的等级条数。"""
    for sid in (702, 708, 715):
        assert skill_state.max_level(2, sid) == 7, sid
    for sid in (701, 709, 717, 718, 721):
        assert skill_state.max_level(2, sid) == 5, sid
    for sid in (703, 704, 705, 706, 707, 710, 711, 712, 713, 714,
                716, 719, 720):
        assert skill_state.max_level(2, sid) == 3, sid
    assert skill_state.max_level(2, 722) == 0, 722
    assert skill_state.max_level(2) == 7
    # 其它大类不受影响。
    assert skill_state.max_level(4) is None  # 其它大类服务端无上限
    assert skill_state.max_level(1, 501) == 7

    reset_skills(100.0)
    for _ in range(10):
        points = skill_state.add_point(TEST_USER, 702,
                                       skill_state.SPIN_CATEGORY)
    assert points == 7, points          # 702 封顶 7
    assert skill_state.add_point(TEST_USER, 722,
                                 skill_state.SPIN_CATEGORY) == 0
    print("[OK] 子技能等级上限（702/708/715=7，701/709/717/718/721=5，"
          "其余 3/0）")


def test_subskill_bonus() -> None:
    """子技能数值加成：竿型抛投/可控、轮子抛投、技术稀有、渔获量。"""
    # 702 纺车竿：纺车竿（spin_*）抛投 +35%、可控 +21%。
    reset_skills(100.0, {702: 7})
    bonus = skill_state.spin_fishing_bonus(TEST_USER, 5, "spin_6041")
    assert approx(bonus["cast_mult"], 1.35), bonus
    assert approx(bonus["strength_mult"], 0.79), bonus
    # 枪柄竿用 708；抽停竿用 715，互不串用。
    missing = skill_state.spin_fishing_bonus(TEST_USER, 5, "cast_5001")
    assert approx(missing["cast_mult"], 1.00), missing
    reset_skills(100.0, {708: 7})
    cast = skill_state.spin_fishing_bonus(TEST_USER, 5, "cast_5001")
    assert approx(cast["cast_mult"], 1.35), cast
    assert approx(cast["strength_mult"], 0.79), cast
    reset_skills(100.0, {715: 7})
    jerk = skill_state.spin_fishing_bonus(TEST_USER, 22, "jerk_5001")
    assert approx(jerk["cast_mult"], 1.35), jerk

    # 卷线器：701 纺车轮只认 spin_*，709/718/721 认 conv_*，717 认水滴轮。
    reset_skills(100.0, {701: 5})
    spin = skill_state.spin_fishing_bonus(TEST_USER, 5, None, "spin_5274")
    conv = skill_state.spin_fishing_bonus(TEST_USER, 5, None, "conv_5142")
    assert approx(spin["cast_mult"], 1.25), spin
    assert approx(conv["cast_mult"], 1.00), conv
    reset_skills(100.0, {718: 3})
    conv = skill_state.spin_fishing_bonus(TEST_USER, 5, None, "conv_5142")
    assert approx(conv["cast_mult"], 1.15), conv
    reset_skills(100.0, {717: 5})
    bait = skill_state.spin_fishing_bonus(TEST_USER, 5, None, "bcr_5007")
    assert approx(bait["cast_mult"], 1.25), bait

    # 技术类子技能：rig 5 的 703~705/716 取最高等级（1%/级）。
    reset_skills(100.0, {703: 3})
    bonus = skill_state.spin_fishing_bonus(TEST_USER, 5)
    assert approx(bonus["star_bonus"], 0.03), bonus
    reset_skills(100.0, {710: 3})
    bonus = skill_state.spin_fishing_bonus(TEST_USER, 8)
    assert approx(bonus["star_bonus"], 0.03), bonus
    # 别的钓组不串用。
    bonus = skill_state.spin_fishing_bonus(TEST_USER, 5)
    assert approx(bonus["star_bonus"], 0.00), bonus

    # 渔获量：719 软饵 sbirolino（rig 20）、720 拟饵 sbirolino（rig 19）。
    reset_skills(100.0, {719: 3})
    soft = skill_state.spin_fishing_bonus(TEST_USER, 20)
    assert approx(soft["catch_mult"], 1.06), soft
    reset_skills(100.0, {720: 3})
    lure = skill_state.spin_fishing_bonus(TEST_USER, 19)
    assert approx(lure["catch_mult"], 1.06), lure

    # 旧数据兼容：大类 2 以前按统一 15 级放行，库里可能留着 10 点。
    # 加成与闲余点数都要按新上限（701=5 级）钳制。
    reset_skills(100.0, {701: 10})
    assert skill_state.capped_points(
        TEST_USER, skill_state.SPIN_CATEGORY) == {701: 5}
    spin = skill_state.spin_fishing_bonus(TEST_USER, 5, None, "spin_5274")
    assert approx(spin["cast_mult"], 1.25), spin
    # 闲余点数按库里实际值算（超限的点已经花掉了，不能凭空退还）。
    assert skill_state.total_points(TEST_USER) == 10
    print("[OK] 子技能加成长度（竿型/卷线器/技术/渔获量）与超限旧点数钳制")


def test_world_state() -> None:
    """5/1 下发的纺车钓法大类：进度、解锁、点数。"""
    reset_skills(150.0, {701: 3, 702: 2})
    h = Handlers(Templates())
    tree = decode_tree(h)
    assert approx(tree["progress"], 150.0), tree["progress"]
    assert tree["subs"][701][0] == 3, tree["subs"][701]
    # 701 阈值 0：dl 恒为阈值 0，加点后也不改成点数（官服口径）。
    assert tree["subs"][701][1] == 0.0, tree["subs"][701]
    assert tree["subs"][702][2] is True
    assert tree["subs"][719][1] == 100.0, tree["subs"][719]
    assert tree["subs"][719][2] is True
    # 90% 时 719（阈值 100）仍未解锁；722 阈值 90 已解锁（但 0 级）。
    reset_skills(90.0)
    tree = decode_tree(h)
    assert tree["subs"][719][2] is False
    assert tree["subs"][719][1] == 100.0
    assert tree["subs"][722][2] is True
    print("[OK] 5/1 纺车钓法大类进度/解锁/点数")


def test_skill_bonus_rig() -> None:
    """handlers._skill_bonus：技能归属看**竿型**，不看钓组类型。"""
    h = Handlers(Templates())
    inventory.clear(TEST_USER)
    # 竿型判定用竿的物品 id（真实场景里钓组的 rod_guid 就是背包物品 guid）。
    rod, _ = inventory.add_purchase(TEST_USER, "spin_10001_S60L", 0)

    # 路亚竿 + rig_Lure：纺车大类；702 两点 → 抛投 ×1.10。
    reset_skills(120.0, {702: 2})
    rigs.save(TEST_USER, rod,
              {"type": 5, "name": "rig_Lure", "comps": [], "extra": {}})
    bonus = h._skill_bonus(TEST_USER, rod)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.SPIN_CATEGORY], bonus
    assert approx(bonus["size_mult"], 1.20), bonus
    assert approx(bonus["cast_mult"], 1.10), bonus

    # 路亚竿装了别的钓组（底钓 rig 12）：仍然吃纺车技能——
    # 用户口径是「路亚竿 → 路亚钓鱼技能」，与钓组无关。
    rigs.save(TEST_USER, rod,
              {"type": 12, "name": "rig_BottomSimple", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, rod)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.SPIN_CATEGORY], bonus

    # 浮钓竿（手杆 tele）+ 同一个 rig_Lure：只吃浮钓技能，纺车不加。
    float_rod, _ = inventory.add_purchase(TEST_USER, "tele_10012_tl16", 0)
    rigs.save(TEST_USER, float_rod,
              {"type": 5, "name": "rig_Lure", "comps": [], "extra": {}})
    bonus = h._skill_bonus(TEST_USER, float_rod)
    assert bonus is not None, bonus
    assert bonus["categories"] == [skill_state.FLOAT_CATEGORY], bonus
    assert approx(bonus["cast_mult"], 1.00), bonus   # 纺车 702 的点不生效

    # 竿型判不出（裸 guid、背包里查不到）：退回按钓组类型判断，
    # 这时 sbirolino（rig 19）两个大类都算（旧行为）。
    bare = bytes(range(1, 17))
    rigs.save(TEST_USER, bare,
              {"type": 19, "name": "rig_SbirolinoLure", "comps": [],
               "extra": {}})
    bonus = h._skill_bonus(TEST_USER, bare)
    assert bonus is not None, bonus
    assert skill_state.FLOAT_CATEGORY in bonus["categories"], bonus
    assert skill_state.SPIN_CATEGORY in bonus["categories"], bonus
    print("[OK] _skill_bonus 按竿型判定（路亚竿→纺车、浮钓竿→浮钓、"
          "裸 guid 回落钓组类型）")


def test_cast_distance() -> None:
    """14/1 抛投距离按**竿型**取子技能（路亚用纺车技能、浮钓用浮钓技能）。"""
    h = Handlers(Templates())
    sess = PlayerSession("", TEST_USER, "", 1)
    assert h._cast_target_m(None) == h.CAST_BASE_M
    inventory.clear(TEST_USER)
    rod, _ = inventory.add_purchase(TEST_USER, "spin_10001_S60L", 0)
    reel, _ = inventory.add_purchase(TEST_USER, "spin_5274", 0)

    # 路亚竿：702 满 7 级 + 701 满 5 级 → 1 + 0.05×(7+5) = 1.60。
    reset_skills(100.0, {702: 7, 701: 5})
    rigs.save(TEST_USER, rod,
              {"type": 5, "name": "rig_Lure", "comps": [],
               "reel": reel})
    # 普通购轮也自带轮油：先验证真实装备技能×轮油，再隔离油验证技能本身。
    oil = h._rig_oil_id(sess, rod)
    assert approx(h._cast_target_m(sess),
                  h.CAST_BASE_M * 1.60 * reeloil.cast_factor(oil), 1e-6), \
        (oil, h._cast_target_m(sess))
    with patch.object(h, "_rig_oil_id", return_value=None):
        assert approx(h._cast_target_m(sess), h.CAST_BASE_M * 1.60, 1e-6)

    # 换成浮钓竿（手杆）：同一个 rig_Lure 也只看浮钓技能——这里浮钓
    # 一个点都没加，所以回到基础 50m，纺车的 12 点完全不参与。
    float_rod, _ = inventory.add_purchase(TEST_USER, "tele_10012_tl16", 0)
    rigs.save(TEST_USER, float_rod,
              {"type": 5, "name": "rig_Lure", "comps": [], "extra": {}})
    assert approx(h._cast_target_m(sess), h.CAST_BASE_M, 1e-6)

    # 给浮钓 501 加满 7 级 → 1.35。
    with skill_state.conn() as c:
        c.execute(
            "INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?) "
            "ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress",
            (TEST_USER, skill_state.FLOAT_CATEGORY, 100.0))
        c.execute(
            "INSERT INTO skill_points(userid,category,skill,points) "
            "VALUES(?,?,?,?)",
            (TEST_USER, skill_state.FLOAT_CATEGORY, 501, 7))
    assert approx(h._cast_target_m(sess), h.CAST_BASE_M * 1.35, 1e-6)
    print("[OK] 14/1 抛投距离按竿型取子技能（路亚 702+701 → ×1.60、"
          "手杆 501 → ×1.35）")


def main() -> None:
    cleanup()
    try:
        test_curve()
        test_progress_gain()
        test_skill_caps()
        test_subskill_bonus()
        test_world_state()
        test_skill_bonus_rig()
        test_cast_distance()
    finally:
        cleanup()
    print("\n全部通过")


if __name__ == "__main__":
    main()
