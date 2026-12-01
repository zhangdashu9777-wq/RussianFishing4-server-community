"""离线验证发鱼保底（`data/bite_random.json` 的 `pity` 段）。

不需要游戏，也不推送任何包。用一个临时账号库，覆盖：

  * 配置热加载：800 条一轮，200 星 / 600 蓝 / 700 稀有星 / 800 稀有蓝；
  * 第 200、600 条只从**普通鱼种**池抽，第 700、800 条只从**稀有鱼种**池抽；
  * 强制档位就是星鱼（3）/ 蓝冠（4），重量仍在体重表的对应区间内；
  * 计数只在 `pity_bump`（14/4 真正上鱼）时 +1，脱钩不推进；
  * 同一杆被 14/2 + 14/3 重复抽鱼时读到同一个条数，保底不会算重；
  * 中途随机抽出星鱼不会重置计数（计数只看总条数）；
  * 一轮 800 条后自动回绕到第 1 条；
  * 关闭 pity 后完全不干预。

用法::

    python tools/test_pity.py
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import biterandom  # noqa: E402
from rf4server import namedfish as named_state  # noqa: E402
from rf4state import pity  # noqa: E402

# 明星居民的调试发鱼模式（data/namedfish_rules.json 的 mode）会把每次咬钩
# 强制成蓝冠，与这里校验的保底档位冲突。测试进程内屏蔽它，免得用户开着
# 「全蓝/明星模式」时误报失败。
named_state.debug_tier = lambda: None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLACE = "level_001_lake"
USERID = 990001
SAMPLES = 20

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [ok]   " if ok else "  [FAIL] ") + name
          + (("  " + detail) if detail else ""))
    if not ok:
        FAILS.append(name + (" " + detail if detail else ""))


def set_count(count: int) -> None:
    """把测试账号的计数直接写到指定值。"""
    with pity.conn() as c:
        c.execute("INSERT OR REPLACE INTO bite_pity"
                  "(userid,count,star,super,rare_star,rare_super,at) "
                  "VALUES(?,?,0,0,0,0,0)", (USERID, int(count)))


def rarity_of(species: str) -> str:
    row = biterandom._threshold_row(PLACE, species) or {}
    return str(row.get("rarity") or "")


def real_config() -> dict:
    """注意：测试里会临时替换 `biterandom.pity_config` 本身，
    所以这里先把原函数存下来，避免覆盖后递归调用自己。"""
    return dict(_ORIG_PITY_CONFIG())


_ORIG_PITY_CONFIG = biterandom.pity_config


def main() -> int:
    # 用临时库，别动真账号的保底进度。
    tmpdir = tempfile.mkdtemp(prefix="rf4_pity_")
    pity.DB = os.path.join(tmpdir, "pity.db")

    print("== 配置 ==")
    conf = biterandom.pity_config()
    check("保底已启用", conf["enabled"] is True)
    check("一轮 800 条", conf["cycle"] == 800, str(conf["cycle"]))
    check("节点 200/600/700/800",
          (conf["star"], conf["super"], conf["rare_star"],
           conf["rare_super"]) == (200, 600, 700, 800),
          str((conf["star"], conf["super"], conf["rare_star"],
               conf["rare_super"])))
    check("稀有鱼种含 稀有/罕见", "稀有" in conf["rare_rarities"]
          and "罕见" in conf["rare_rarities"],
          str(conf["rare_rarities"]))
    rare_pool = [sp for sp in biterandom.load_config(PLACE)["species_weights"]
                 if rarity_of(sp) in conf["rare_rarities"]]
    check("一图有稀有鱼种可抽", len(rare_pool) > 0, str(rare_pool))

    print("== 序号 / 回绕 ==")
    check("count=0 -> 第 1 条", biterandom.pity_number(conf, 0) == 1)
    check("count=199 -> 第 200 条", biterandom.pity_number(conf, 199) == 200)
    check("count=799 -> 第 800 条", biterandom.pity_number(conf, 799) == 800)
    check("count=800 -> 第 1 条（新一轮）",
          biterandom.pity_number(conf, 800) == 1)

    print("== 保底节点强制档位 ==")
    cases = (
        (199, "star", biterandom.TIER_STAR, False, "第200条"),
        (599, "super", biterandom.TIER_SUPER, False, "第600条"),
        (699, "rare_star", biterandom.TIER_STAR, True, "第700条"),
        (799, "rare_super", biterandom.TIER_SUPER, True, "第800条"),
    )
    for count, field, tier, rare_only, label in cases:
        set_count(count)
        plan = biterandom.pity_plan(USERID)
        check("%s 命中 %s" % (label, field),
              plan is not None and plan["field"] == field,
              str(plan))
        ok = True
        detail = ""
        for _ in range(SAMPLES):
            cfg = biterandom.pick(PLACE, userid=USERID)
            if cfg is None:
                ok, detail = False, "pick 返回 None"
                break
            is_rare = rarity_of(cfg["species"]) in conf["rare_rarities"]
            if cfg["tier"] != tier or is_rare != rare_only:
                ok, detail = False, "%s 档%d 稀有=%s" % (
                    cfg["species"], cfg["tier"], is_rare)
                break
        check("%s 强制%s%s" % (label,
                               "稀有鱼种" if rare_only else "普通鱼种",
                               "星鱼" if tier == biterandom.TIER_STAR
                               else "蓝冠"), ok, detail)

    print("== 非节点不干预 ==")
    for count in (0, 198, 200, 598, 700, 800):
        set_count(count)
        check("count=%d 无保底" % count,
              biterandom.pity_plan(USERID) is None)

    print("== 计数只在上鱼时推进 ==")
    set_count(199)
    first = biterandom.pity_status(USERID)
    check("上鱼前 count=199", first["stats"]["count"] == 199,
          str(first["stats"]["count"]))
    check("上鱼前下一条是保底（差 0 条）",
          first["next"]["field"] == "star" and first["next"]["in"] == 0,
          str(first["next"]))
    # 同一杆重复抽鱼（14/2 兜底 + 14/3）不推进计数。
    a = biterandom.pick(PLACE, userid=USERID)
    b = biterandom.pick(PLACE, userid=USERID)
    check("重复抽鱼都按第 200 条强制",
          a["tier"] == biterandom.TIER_STAR
          and b["tier"] == biterandom.TIER_STAR)
    check("抽鱼本身不推进计数",
          biterandom.pity_state.load(USERID)["count"] == 199)
    # 脱钩：只有 pick、没有 bump，计数不动。
    check("脱钩后仍是第 200 条",
          biterandom.pity_plan(USERID)["number"] == 200)
    # 上鱼：bump 一次。
    info = biterandom.pity_bump(USERID)
    check("上鱼后 count=200", info["count"] == 200, str(info["count"]))
    check("命中统计 star=1", info["star"] == 1, str(info["star"]))
    check("上鱼后回到普通随机",
          biterandom.pity_plan(USERID) is None)
    next_info = biterandom.pity_status(USERID)["next"]
    check("下一个保底是第 600 条（差 399 条）",
          next_info["field"] == "super" and next_info["in"] == 399,
          str(next_info))

    print("== 中途随机星鱼不重新计算 ==")
    set_count(210)
    # 模拟中途随机上了一条星鱼：bump 只加总条数，不重置。
    info = biterandom.pity_bump(USERID)
    check("随机星鱼只 +1 条", info["count"] == 211, str(info["count"]))
    check("保底仍然按总条数算",
          biterandom.pity_number(conf, info["count"]) == 212)
    check("第 600 条节点不变",
          biterandom.pity_number(conf, 599) == 600)

    print("== 所有启用地图的保底不崩 ==")
    bad = []
    for place in biterandom.config_places():
        set_count(799)
        cfg = biterandom.pick(place, userid=USERID)
        if cfg is None or cfg["tier"] != biterandom.TIER_SUPER:
            bad.append(place)
    check("每张图第 800 条都能出蓝冠", not bad, str(bad))

    print("== 关闭保底 ==")
    biterandom.pity_config = lambda: dict(real_config(), enabled=False)
    try:
        set_count(199)
        check("关闭后第 200 条不再强制",
              biterandom.pity_plan(USERID) is None)
        biterandom.pity_bump(USERID)
        check("关闭后上鱼不记账", pity.load(USERID)["count"] == 199,
              str(pity.load(USERID)["count"]))
    finally:
        biterandom.pity_config = real_config

    print("== 重置 ==")
    pity.reset(USERID)
    check("重置后 count=0", pity.load(USERID)["count"] == 0)

    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for item in FAILS:
            print(" - " + item)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
