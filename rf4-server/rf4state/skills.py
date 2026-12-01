"""技能进度与加点（浮子钓鱼 / 纺车钓法 / 水底钓鱼 / 海洋钓鱼 /
捕获鱼饵 / 烹调术 / 制作拟饵 / 配置诱饵）。

数据来源（客户端逆向）：

* 5/1 的 DTO `hbhfmnncgfk`（网络类型 311）里，每个大类
  （`ficpllhkhbp`，网络类型 312，`ndnngghaelp` = 大类 id）带一组
  子技能（`bkedogkggfj`，网络类型 313，`iiijkdapekg` = 子技能 id）。
  子技能初始的 `dlmaaeecbci` 是**解锁所需的大类进度百分比**，
  `amfiahegdje` 是当前解锁状态；玩家加的点数记在 `dfmeofjoiio`。
  官服抓包确认 `dlmaaeecbci` 恒为阈值（加点后也不变）。
* 5/2（`bbpmdcodcee.gdbbicnhbop`）是加点请求，参数 (大类, 子技能)，
  响应重新下发整棵技能树（311）。
* 22/4（`bbpmdcodcee.okliaidmmdk`）是“使用工具”，参数 (systemId, guid)，
  铲子/长柄勺挖饵走这条；产出物品由服务端用 4/22 推送（同 800 的
  `iingicaldbk` 兜底）。

玩法（本服务端约定）：

* 大类进度范围 0..10000（百分比），每次挖饵 +5，100% 时全部解锁。
* 单个子技能产出 = 10 × (1 + 点数) + max(0, floor(进度) - 100)；
  也就是 0 点挖 10 条、加 1 点挖 20 条，进度超过 100% 后每多 1% 多 1 条。
* 未解锁的子技能不会产出对应鱼饵（服务器直接不发）。

所有 11 个大类都按账号实际进度下发；已实现增长的大类包括：

* 1 浮子钓鱼、2 纺车钓法、3 水底钓鱼、11 海洋钓鱼、4 捕获鱼饵、
  6 烹调术、7 配置诱饵、8 制作拟饵。
* 1（`skill_1`）的子技能：501~532 共 18 项，解锁阈值 0~100，全部取自
  5/1 官方模板的 `dlmaaeecbci`。大类进度上限 200%（用户口径），
  每浮钓上一条鱼 +0.1%；100%~120% 每 +1% 鱼的体型 +1%，120%~200%
  每 +1% 稀有鱼概率 +0.001（见 :func:`float_fishing_bonus`）。
* 2（`skill_2`，loc “纺车钓法”）的子技能：701~722 共 22 项，等级上限
  按本地化描述的等级条数（702/708/715 七级、701/709/717/718/721 五级、
  其余三级、722 投掷力控制零级），效果见 :func:`spin_fishing_bonus`。
  大类进度上限同样 200%，每路亚上一条鱼 +0.1%；体型/稀有概率曲线与
  大类 1 完全同口径。
* 3（`skill_3`，loc “水底钓鱼”）的子技能：301~332 共 26 项，等级上限
  按本地化描述（302/307/310/315/316 七级、313 五级、其余三级、
  312/332 零级）。飞德(feeder)/派克(picker)/鲤鱼(carp)/打窝(spod)/
  测深(mark) 竿上鱼 +0.1%，效果见 :func:`bottom_fishing_bonus`。
* 11（`skill_11`，loc “海洋钓鱼”）的子技能：1001~1024 共 24 项，
  等级上限按本地化描述（1001/1010/1015/1023 七级、1002/1008/1020
  五级、其余三级、1006/1007/1014/1016/1017/1021/1024 零级）。
  柳叶亮片(pilkr)/船竿(boatr) 上鱼 +0.1%，效果见
  :func:`sea_fishing_bonus`。
* 7（`skill_7`）的子技能：401 混合诱饵、403 PVA棒的制备、
  404~416 各级饵料成分，解锁阈值 0/0/15/30/40/50/60/70/75/80/85/90/95/100，
  直接取自 5/1 官方模板的 `dlmaaeecbci`。
"""

from __future__ import annotations
import json
import math
import os
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")

# 技能大类：1 = 浮子钓鱼（loc `skill_1`，18 个子技能 501..532）。
# 原版进度上限是 110%，用户要求改为 200%；浮钓每上一条鱼 +0.1%。
FLOAT_CATEGORY = 1
# 技能大类：2 = 纺车钓法（loc `skill_2`，22 个子技能 701..722）。
# 用户要求与浮子钓鱼同口径：上限 200%、每条路亚鱼 +0.1%。
SPIN_CATEGORY = 2
# 技能大类：3 = 水底钓鱼（loc `skill_3`，26 个子技能 301..332）。
# 飞德/派克/鲤鱼/打窝/测深竿的归属；上限 200%、每条底钓鱼 +0.1%。
BOTTOM_CATEGORY = 3
# 技能大类：11 = 海洋钓鱼（loc `skill_11`，24 个子技能 1001..1024）。
# 柳叶亮片(pilker)竿与船竿（海洋底部竿）的归属；上限 200%。
SEA_CATEGORY = 11
# 技能大类：4 = 捕获鱼饵（loc 里大类名取自客户端本地化表）。
BAIT_CATEGORY = 4
# 技能大类：6 = 烹调术（5/1 模板里含子技能 204「咖啡」等 29 项）。
COOK_CATEGORY = 6
# 技能大类：7 = 配置诱饵（loc skill_7；401 混合诱饵 / 403 PVA棒的制备 /
# 404~416 各级成分，共 15 个子技能）。
FEED_CATEGORY = 7
# 技能大类：8 = 制作拟饵（子技能 601..618，loc skill_8）。
LURE_CATEGORY = 8
# 全部类别都持久化显示；MANAGED_CATEGORIES 保留现有制作/钓鱼业务范围。
ALL_CATEGORIES = tuple(range(1, 12))
MANAGED_CATEGORIES = (FLOAT_CATEGORY, SPIN_CATEGORY, BOTTOM_CATEGORY,
                      SEA_CATEGORY, BAIT_CATEGORY, COOK_CATEGORY,
                      FEED_CATEGORY, LURE_CATEGORY)
# 进度上限：挖饵、制作拟饵、配置诱饵 10000%（用户要求）。
MAX_PROGRESS = 10000.0
# 烹调术上限：1000%（用户要求）。100% 以内基础产出 10 份，超过 100% 后
# 每多 1% 追加 10 份（见 cook_quantity）。
MAX_COOK_PROGRESS = 1000.0
# 浮子钓鱼上限：200%（用户要求，原版 110%）。
MAX_FLOAT_PROGRESS = 200.0
# 纺车钓法上限：200%（用户要求，与浮钓同口径）。
MAX_SPIN_PROGRESS = 200.0
# 水底钓鱼上限：200%（用户要求）。
MAX_BOTTOM_PROGRESS = 200.0
# 海洋钓鱼上限：200%（用户要求，与底钓同口径）。
MAX_SEA_PROGRESS = 200.0
# 每次使用铲子/长柄勺增加的进度。
GAIN_PER_DIG = 5.0
# 每次在篝火/炉子完成一次制作增加的烹调进度。
GAIN_PER_COOK = 5.0
# 每次制作一个拟饵增加的“制作拟饵”大类进度（上限与 MAX_PROGRESS 一致 10000%）。
GAIN_PER_LURE = 5.0
# 每次配置一次混合诱饵/PVA 棒增加的“配置诱饵”大类进度。
GAIN_PER_FEED = 5.0
# 浮钓每上一条鱼增加的“浮子钓鱼”大类进度（用户口径：每条鱼 +0.1）。
GAIN_PER_FLOAT_CATCH = 0.1
# 路亚每上一条鱼增加的“纺车钓法”大类进度（用户口径：每条鱼 +0.1）。
GAIN_PER_SPIN_CATCH = 0.1
# 底钓每上一条鱼增加的“水底钓鱼”大类进度（用户口径：每条鱼 +0.1）。
GAIN_PER_BOTTOM_CATCH = 0.1
# 海洋每上一条鱼增加的“海洋钓鱼”大类进度（用户口径：每条鱼 +0.1）。
GAIN_PER_SEA_CATCH = 0.1
# 缺少存档行时从零开始；只影响未初始化的大类，不改写已有账号的进度。
DEFAULT_PROGRESS = 0.0

# 挖饵技能 -> (物品 systemId, 初始解锁阈值, 中文名)。
# 阈值来自官服 5/1 模板里该子技能的 dlmaaeecbci（铲子 0/0/75/80/90/95/100、
# 长柄勺 45/45/55/70/80/100/100）。归属按客户端本地化描述判定：写着
# “用铁锹挖土”的归铲子，写着“使用长柄勺”的归长柄勺；其余子技能是
# 制备饵料/处理鱼获，不参与挖饵。
# 铲子 7 种、长柄勺 7 种，与捕获鱼饵技能（大类 4）里全部挖掘类子技能一一对应。
SHOVEL_SKILLS = {
    101: ("worm_01", 0.0, "捕获蠕虫"),
    125: ("muckworm", 0.0, "获得红蚯蚓"),
    114: ("vypolzok_01", 75.0, "地龙"),
    116: ("dorbeetle", 80.0, "捕获蜣螂"),
    118: ("maybug_larva", 90.0, "获得土蚕"),
    119: ("gryllotalpa", 95.0, "捕获蝼蛄"),
    122: ("unibeetle_larva", 100.0, "捕获犀角金龟幼虫"),
}
SCOOP_SKILLS = {
    108: ("bloodworm", 45.0, "捕获红虫"),
    127: ("watergrass", 45.0, "捕获藻类"),
    111: ("naiad", 55.0, "捕获蜉蝣幼虫"),
    109: ("caddisfly", 70.0, "获得毛翅目幼虫"),
    115: ("black_leech", 80.0, "捕获水蛭"),
    121: ("waterbug", 100.0, "捕获水生甲虫"),
    136: ("gammarus_fresh", 100.0, "捕捞淡水钩虾"),
}
# 工具 systemId -> 该工具能挖的技能表。2025 新年铲是铲子的换皮。
TOOL_SKILLS = {
    "tool_shovel": SHOVEL_SKILLS,
    "shovel_ny25": SHOVEL_SKILLS,
    "tool_scoop": SCOOP_SKILLS,
}


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS skill_state(
            userid INTEGER NOT NULL,
            category INTEGER NOT NULL,
            progress REAL NOT NULL DEFAULT 0,
            PRIMARY KEY(userid, category)
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS skill_points(
            userid INTEGER NOT NULL,
            category INTEGER NOT NULL,
            skill INTEGER NOT NULL,
            points INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(userid, category, skill)
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS catch_skill_awards(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            changes_json TEXT NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "skills", _init_conn)


def _category(userid: int, category: int) -> float:
    with conn() as c:
        row = c.execute(
            "SELECT progress FROM skill_state WHERE userid=? AND category=?",
            (userid, category),
        ).fetchone()
        if row is not None:
            return float(row["progress"])
        # 第一次访问：写入初始值，之后挖饵/加点都基于它。
        c.execute(
            "INSERT OR IGNORE INTO skill_state(userid, category, progress) VALUES(?,?,?)",
            (userid, category, DEFAULT_PROGRESS),
        )
        return float(c.execute(
            "SELECT progress FROM skill_state WHERE userid=? AND category=?",
            (userid, category),
        ).fetchone()["progress"])


def max_progress(category: int = BAIT_CATEGORY) -> float:
    """某个大类进度的上限（百分数）。"""
    if category == FLOAT_CATEGORY:
        return MAX_FLOAT_PROGRESS
    if category == SPIN_CATEGORY:
        return MAX_SPIN_PROGRESS
    if category == BOTTOM_CATEGORY:
        return MAX_BOTTOM_PROGRESS
    if category == SEA_CATEGORY:
        return MAX_SEA_PROGRESS
    if category == COOK_CATEGORY:
        return MAX_COOK_PROGRESS
    return MAX_PROGRESS


def get_progress(userid: int, category: int = BAIT_CATEGORY) -> float:
    return _category(userid, category)


def set_progress(userid: int, value: float, category: int = BAIT_CATEGORY) -> float:
    value = max(0.0, min(max_progress(category), float(value)))
    with conn() as c:
        c.execute(
            "INSERT INTO skill_state(userid, category, progress) VALUES(?,?,?) "
            "ON CONFLICT(userid, category) DO UPDATE SET progress=excluded.progress",
            (userid, category, value),
        )
    return value


def _positive_multiplier(value) -> float:
    if (not isinstance(value, (int, float)) or not math.isfinite(value)
            or value <= 0):
        raise ValueError("skill progress multiplier must be positive")
    return float(value)


def add_progress(userid: int, amount: float = GAIN_PER_DIG,
                 category: int = BAIT_CATEGORY, *,
                 multiplier: float = 1.0) -> float:
    multiplier = _positive_multiplier(multiplier)
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT progress FROM skill_state WHERE userid=? AND category=?",
            (userid, category),
        ).fetchone()
        current = float(row["progress"]) if row is not None else DEFAULT_PROGRESS
        gain = float(amount) * multiplier
        value = max(0.0, min(max_progress(category), current + gain))
        c.execute(
            "INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?) "
            "ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress",
            (userid, category, value),
        )
        return value


def _require_transaction(c: sqlite3.Connection) -> None:
    if not c.in_transaction:
        raise RuntimeError("catch skills require the caller's award transaction")


def award_catch_in_transaction(c: sqlite3.Connection, userid: int,
                               fish_guid: bytes, categories,
                               thresholds: dict | None = None, *,
                               award: bool = True,
                               multiplier: float = 1.0) -> list[dict]:
    """Advance fishing skills within the catch/XP transaction, without commit.

    ``thresholds`` maps category IDs to ``{skill_id: unlock_percentage}`` from
    the original 5/1 template. Units for before/after/gain are percentage
    points: one catch grants 0.1, capped at the category's existing limit.
    ``multiplier`` 是服务端会员/欢乐时光倍率（各 ×2，共 ×4），只放大单条
    鱼的进度，不影响上限。The receipt covers the whole fish, so replaying it
    with different rigs cannot grant another category. Pass ``award=False``
    when the XP ledger reports a replay; older catches without a skill receipt
    stay unawarded. Replays preserve their original before/after but return
    gain=0 and no unlock notifications. Read snapshot_in_transaction for
    current totals.
    """
    _require_transaction(c)
    if not isinstance(fish_guid, bytes) or len(fish_guid) != 16:
        raise ValueError("fish GUID must contain 16 bytes")
    if (not isinstance(multiplier, (int, float)) or not math.isfinite(multiplier)
            or multiplier <= 0):
        raise ValueError("skill progress multiplier must be positive")
    base_gains = {FLOAT_CATEGORY: GAIN_PER_FLOAT_CATCH,
                  SPIN_CATEGORY: GAIN_PER_SPIN_CATCH,
                  BOTTOM_CATEGORY: GAIN_PER_BOTTOM_CATCH,
                  SEA_CATEGORY: GAIN_PER_SEA_CATCH}
    gains = {category: amount * float(multiplier)
             for category, amount in base_gains.items()}
    selected = []
    for category in categories:
        if type(category) is not int or category not in gains:
            raise ValueError("unsupported fishing skill category")
        if category not in selected:
            selected.append(category)
    limits = {}
    for category in selected:
        limits[category] = {}
        for skill, threshold in (thresholds or {}).get(category, {}).items():
            if type(skill) is not int or not 0 < skill < 2**31:
                raise ValueError("invalid unlock skill ID")
            value = float(threshold)
            if not math.isfinite(value) or value < 0:
                raise ValueError("invalid unlock progress threshold")
            limits[category][skill] = value
    _init_conn(c)
    old = c.execute(
        "SELECT changes_json FROM catch_skill_awards WHERE userid=? AND guid=?",
        (userid, fish_guid),
    ).fetchone()
    if old is not None:
        return [{**change, "gain": 0.0, "unlocks": [], "awarded": False}
                for change in json.loads(old["changes_json"])]
    if not award:
        return []
    changes = []
    for category in selected:
        row = c.execute(
            "SELECT progress FROM skill_state WHERE userid=? AND category=?",
            (userid, category),
        ).fetchone()
        before = float(row["progress"]) if row is not None else DEFAULT_PROGRESS
        if not math.isfinite(before) or not 0 <= before <= max_progress(category):
            raise ValueError("invalid saved fishing skill progress")
        # Decimal tenths must cross exact template thresholds after repeated
        # catches (e.g. 14.9 + 0.1 unlocks 15), despite binary float rounding.
        after = round(min(max_progress(category), before + gains[category]), 10)
        change = {"category": category, "before": before, "after": after,
                  "gain": round(after - before, 10), "awarded": True,
                  "unlocks": sorted(skill for skill, threshold in limits[category].items()
                                    if before < threshold <= after)}
        c.execute(
            "INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?) "
            "ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress",
            (userid, category, after),
        )
        changes.append(change)
    c.execute(
        "INSERT INTO catch_skill_awards(userid,guid,changes_json) VALUES(?,?,?)",
        (userid, fish_guid, json.dumps(changes, sort_keys=True)),
    )
    return changes


def snapshot_in_transaction(c: sqlite3.Connection, userid: int) -> dict[int, dict]:
    """Read all 11 categories' 312 values on the award connection.

    Missing rows use existing defaults without creating an independent write
    transaction. Points match capped_points; no other connection is opened,
    and the caller owns commit/rollback of the complete catch response.
    """
    _require_transaction(c)
    _init_conn(c)
    progress = {int(row["category"]): float(row["progress"])
                for row in c.execute("SELECT category,progress FROM skill_state WHERE userid=?",
                                     (userid,))}
    snapshot = {category: {"progress": progress.get(category, DEFAULT_PROGRESS), "points": {}}
                for category in ALL_CATEGORIES}
    for row in c.execute("SELECT category,skill,points FROM skill_points WHERE userid=?", (userid,)):
        category, skill = int(row["category"]), int(row["skill"])
        if category not in snapshot:
            continue
        cap = max_level(category, skill)
        if cap is None:
            snapshot[category]["points"][skill] = int(row["points"])
        elif cap > 0:
            snapshot[category]["points"][skill] = min(int(row["points"]), cap)
    return snapshot


def get_points(userid: int, category: int = BAIT_CATEGORY) -> dict[int, int]:
    with conn() as c:
        rows = c.execute(
            "SELECT skill, points FROM skill_points WHERE userid=? AND category=?",
            (userid, category),
        ).fetchall()
    return {int(r["skill"]): int(r["points"]) for r in rows}


def total_points(userid: int) -> int:
    """所有技能大类已加的点数总和（闲余点数 = 总点数 - 这个值）。

    按库里的实际值统计（不钳到子技能上限）：超限的旧点数已经花掉了，
    这里再钳制会让闲余点数凭空回涨。超限只在 :func:`capped_points`
    里钳制（下发和算加成用），不产生超额效果。
    """
    with conn() as c:
        row = c.execute(
            "SELECT COALESCE(SUM(points),0) AS n FROM skill_points WHERE userid=?",
            (userid,),
        ).fetchone()
    return int(row["n"] or 0)


def capped_points(userid: int, category: int = BAIT_CATEGORY) -> dict[int, int]:
    """该大类的点数，逐项钳到子技能等级上限（下发给客户端和算加成用）。

    无上限的大类（见 :func:`max_level`）原样返回，旧超额点数保留。
    """
    out: dict[int, int] = {}
    for skill, points in get_points(userid, category).items():
        cap = max_level(category, skill)
        if cap is not None and cap <= 0:
            continue
        out[int(skill)] = (int(points) if cap is None
                           else min(int(points), cap))
    return out


# 子技能加点上限：
#   浮子钓鱼 / 纺车钓法 / 水底钓鱼 / 海洋钓鱼 按本地化描述的等级条数
#   （3/5/7 级，纯解锁项 0 级不可加点）；
#   其余大类（捕获鱼饵 / 技术技能 / 烹调术 / 配置诱饵 / 制作拟饵 /
#   制作辅助用品 / 大类 10）**服务端不设上限**（`None`），只受闲余点数
#   和账号预算限制（2026-11-11 用户口径：服务端无限制）。
#   客户端技能页的等级环仍按模板 `dgpphdckegl` 显示，超过节点数时数字
#   照常显示，只是环不再增长——这是客户端 UI 的限制，不影响数据。
SKILL_MAX_LEVEL: int | None = None
LURE_MAX_LEVEL: int | None = None

# 浮子钓鱼子技能的等级上限，按本地化描述里的等级条数设置：
#   501 用手竿 / 503 博洛尼亚竿 / 507 赛竿 = 7 级；
#   514 纺车轮 = 5 级；
#   502 固定浮标 / 504 博洛尼亚钓组 / 506 滑动钓组 / 508 竞赛钓组 /
#   510 饵鱼浮钓 / 515 软饵 sbirolino / 516 拟饵 sbirolino /
#   518 发丝鲤鱼钓组 / 530 弹弓 / 531 Cobra = 3 级；
#   509 三明治鱼饵 / 512 发光浮标 / 517 引线 / 532 控制投掷力 的描述里
#   没有等级条，是纯解锁项 → 0 级（不能加点）。
FLOAT_SKILL_MAX_LEVEL = {
    501: 7,
    502: 3,
    503: 7,
    504: 3,
    506: 3,
    507: 7,
    508: 3,
    510: 3,
    514: 5,
    515: 3,
    516: 3,
    518: 3,
    530: 3,
    531: 3,
}

# 纺车钓法（大类 2）子技能的等级上限，同样按本地化描述的等级条数：
#   702 用纺车竿 / 708 用枪柄竿 / 715 用抽停竿 = 7 级；
#   701 使用纺车轮 / 709 使用鼓轮 / 717 使用水滴轮 /
#   718 使用轻型动力辅助（鼓）轮 / 721 使用重型传统轮 = 5 级；
#   703 旋转亮片 / 704 鱼形硬饵 / 705 表水路亚 / 706 汲钩钓组 /
#   707 分支子线 / 710 倒钓钓组 / 711 德州钓组 / 712 卡罗莱纳钓组 /
#   713 维基钓组 / 714 抽停硬饵 / 716 勺子路亚 / 719 软饵 sbirolino /
#   720 拟饵 sbirolino = 3 级；
#   722 投掷力控制 的描述里没有等级条 → 0 级（不能加点）。
SPIN_SKILL_MAX_LEVEL = {
    701: 5,
    702: 7,
    703: 3,
    704: 3,
    705: 3,
    706: 3,
    707: 3,
    708: 7,
    709: 5,
    710: 3,
    711: 3,
    712: 3,
    713: 3,
    714: 3,
    715: 7,
    716: 3,
    717: 5,
    718: 5,
    719: 3,
    720: 3,
    721: 5,
}

# 水底钓鱼（大类 3）子技能的等级上限，按本地化描述的等级条数：
#   302 用飞德竿 / 307 用 PICKER 竿 / 310 用鲤鱼竿 /
#   315 用打窝竿(SPOD) / 316 用测竿 = 7 级；
#   313 使用带有纺车轮的鱼竿 = 5 级；
#   301 简易水底 / 304 链斗式 / 305 诱饵笼 / 306 直排 /
#   308 环型 / 311 饵鱼底部 / 317 探测组 / 318 传统发丝 /
#   319 雪人 / 320 传统 Pop-Up / 321 Hinged Stiff / 322 Chod /
#   323 蛆虫 / 324 传统方法 / 325 Pop-Up 方法 / 326 Zig /
#   330 饵料弹弓 / 331 眼镜蛇 = 3 级；
#   312 PVA 棒 / 332 控制投掷力 的描述里没有等级条 → 0 级。
BOTTOM_SKILL_MAX_LEVEL = {
    301: 3,
    302: 7,
    304: 3,
    305: 3,
    306: 3,
    307: 7,
    308: 3,
    310: 7,
    311: 3,
    312: 0,
    313: 5,
    315: 7,
    316: 7,
    317: 3,
    318: 3,
    319: 3,
    320: 3,
    321: 3,
    322: 3,
    323: 3,
    324: 3,
    325: 3,
    326: 3,
    330: 3,
    331: 3,
    332: 0,
}

# 海洋钓鱼（大类 11）子技能的等级上限，按本地化描述的等级条数：
#   1001 柳叶亮片竿 / 1010 轻型船竿 / 1015 中型船竿 /
#   1023 重型船竿 = 7 级；
#   1002 高速轮 / 1008 轻型动力辅助（鼓）轮 / 1020 重型传统轮 = 5 级；
#   1003 柳叶亮片钓组 / 1004 普通汲钩 / 1005 鱼肉汲钩 /
#   1009 海洋底部 / 1011 天平 / 1012 海洋链斗式 /
#   1013 带响珠底部 / 1018 巨型硅胶汲钩 / 1019 巨型死鱼汲钩 /
#   1022 死鱼底部 = 3 级；
#   1006/1007/1014 吸引成分与辅助钩、1016 倒钓臂、1017 Gummi Makk、
#   1021 第二根引线、1024 控制投掷力 的描述里没有等级条 → 0 级。
SEA_SKILL_MAX_LEVEL = {
    1001: 7,
    1002: 5,
    1003: 3,
    1004: 3,
    1005: 3,
    1006: 0,
    1007: 0,
    1008: 5,
    1009: 3,
    1010: 7,
    1011: 3,
    1012: 3,
    1013: 3,
    1014: 0,
    1015: 7,
    1016: 0,
    1017: 0,
    1018: 3,
    1019: 3,
    1020: 5,
    1021: 0,
    1022: 3,
    1023: 7,
    1024: 0,
}


def max_level(category: int, skill: int | None = None) -> int | None:
    """某个子技能能加到几级；``None`` 表示服务端不设上限。

    浮子钓鱼 / 纺车钓法 / 水底钓鱼 / 海洋钓鱼按本地化描述的等级条数
    （3/5/7 级；纯解锁项 0 级）。其它大类服务端不限制等级，只受闲余
    点数和账号预算约束（2026-11-11 用户口径）。``skill`` 为空时返回该
    类别的最大上限，无上限的大类返回 ``None``。
    """
    if category == FLOAT_CATEGORY:
        if skill is None:
            return max(FLOAT_SKILL_MAX_LEVEL.values())
        return int(FLOAT_SKILL_MAX_LEVEL.get(int(skill), 0))
    if category == SPIN_CATEGORY:
        if skill is None:
            return max(SPIN_SKILL_MAX_LEVEL.values())
        return int(SPIN_SKILL_MAX_LEVEL.get(int(skill), 0))
    if category == BOTTOM_CATEGORY:
        if skill is None:
            return max(BOTTOM_SKILL_MAX_LEVEL.values())
        return int(BOTTOM_SKILL_MAX_LEVEL.get(int(skill), 0))
    if category == SEA_CATEGORY:
        if skill is None:
            return max(SEA_SKILL_MAX_LEVEL.values())
        return int(SEA_SKILL_MAX_LEVEL.get(int(skill), 0))
    return SKILL_MAX_LEVEL


def add_point(userid: int, skill: int, category: int = BAIT_CATEGORY) -> int:
    """加一点技能点，返回加点后的点数（上限见 :func:`max_level`）。

    无上限的大类（``max_level`` 返回 ``None``）不钳等级；纯解锁项（0 级）
    仍然拒绝加点。
    """
    cap = max_level(category, skill)
    if cap is not None and cap <= 0:
        return 0
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT points FROM skill_points WHERE userid=? AND category=? AND skill=?",
            (userid, category, skill),
        ).fetchone()
        current = (int(row["points"]) if row else 0) + 1
        points = current if cap is None else min(cap, current)
        c.execute(
            "INSERT INTO skill_points(userid, category, skill, points) VALUES(?,?,?,?) "
            "ON CONFLICT(userid, category, skill) DO UPDATE SET points=excluded.points",
            (userid, category, skill, points),
        )
    return points


def reset_points(userid: int, category: int | None = None) -> int:
    """返还技能点：删除该大类（或全部大类）的加点，返回返还的点数总和。

    客户端“返点”按钮走 5/3（带大类 id），顶部的“返还”走 5/4（无参数）。
    """
    with dbutil.write_transaction(conn()) as c:
        if category is None:
            row = c.execute(
                "SELECT COALESCE(SUM(points),0) AS n FROM skill_points WHERE userid=?",
                (userid,),
            ).fetchone()
            c.execute("DELETE FROM skill_points WHERE userid=?", (userid,))
        else:
            row = c.execute(
                "SELECT COALESCE(SUM(points),0) AS n FROM skill_points "
                "WHERE userid=? AND category=?",
                (userid, category),
            ).fetchone()
            c.execute(
                "DELETE FROM skill_points WHERE userid=? AND category=?",
                (userid, category),
            )
    return int(row["n"] or 0)


def unlocked(progress: float, threshold: float) -> bool:
    """大类进度达到阈值即解锁；阈值 0 的技能一开始就有。"""
    return progress >= threshold


def bait_quantity(points: int, progress: float) -> int:
    """单个鱼饵的产出数量：10×(1+点数) + 超出 100% 的每 1% +1。"""
    base = 10 * (1 + max(0, int(points)))
    bonus = max(0, int(progress) - 100)
    return base + bonus


def cook_quantity(progress: float, base: int = 10,
                  bonus_per_percent: int = 10) -> int:
    """一次烹调的产出份数：基础 10 份 + 超出 100% 的每 1% 加 10 份。"""
    return base + bonus_per_percent * max(0, int(progress) - 100)


def cook_progress(userid: int, amount: float = GAIN_PER_COOK, *,
                  multiplier: float = 1.0) -> float:
    """完成一次制作：烹调进度 +5%（上限 1000%），返回新进度。"""
    return add_progress(userid, amount, COOK_CATEGORY, multiplier=multiplier)


def lure_progress(userid: int, amount: float = GAIN_PER_LURE, *,
                  multiplier: float = 1.0) -> float:
    """制作一个拟饵：制作拟饵大类进度 +5%（上限 10000%），返回新进度。"""
    return add_progress(userid, amount, LURE_CATEGORY, multiplier=multiplier)


def feed_progress(userid: int, amount: float = GAIN_PER_FEED, *,
                  multiplier: float = 1.0) -> float:
    """配置一次混合诱饵/PVA 棒：配置诱饵大类进度 +5%（上限 10000%）。"""
    return add_progress(userid, amount, FEED_CATEGORY, multiplier=multiplier)


def float_progress(userid: int, amount: float = GAIN_PER_FLOAT_CATCH, *,
                   multiplier: float = 1.0) -> float:
    """浮钓上一条鱼：浮子钓鱼大类进度 +0.1%（上限 200%）。"""
    return add_progress(userid, amount, FLOAT_CATEGORY, multiplier=multiplier)


def spin_progress(userid: int, amount: float = GAIN_PER_SPIN_CATCH, *,
                  multiplier: float = 1.0) -> float:
    """路亚上一条鱼：纺车钓法大类进度 +0.1%（上限 200%）。"""
    return add_progress(userid, amount, SPIN_CATEGORY, multiplier=multiplier)


def bottom_progress(userid: int,
                    amount: float = GAIN_PER_BOTTOM_CATCH, *,
                    multiplier: float = 1.0) -> float:
    """底钓上一条鱼：水底钓鱼大类进度 +0.1%（上限 200%）。"""
    return add_progress(userid, amount, BOTTOM_CATEGORY, multiplier=multiplier)


def sea_progress(userid: int, amount: float = GAIN_PER_SEA_CATCH, *,
                 multiplier: float = 1.0) -> float:
    """海洋上一条鱼：海洋钓鱼大类进度 +0.1%（上限 200%）。"""
    return add_progress(userid, amount, SEA_CATEGORY, multiplier=multiplier)


# 浮钓钓组类型（客户端 rig_* 枚举）：
#   1 固定浮标 / 2 博洛尼亚 / 3 滑动浮标 / 4 饵鱼浮钓 /
#   21 赛竿(waggler) / 30、31 鲤鱼发丝浮标；
#   19、20 是 sbirolino（助投器浮标），同属浮子钓鱼大类的子技能。
# 注意：**大类归属看竿型**（见 :func:`rod_fishing_style`），这张表只在
# 竿型判不出时兜底，以及用来选具体钓组的子技能（技术/渔获量）。
FLOAT_RIG_TYPES = frozenset({1, 2, 3, 4, 19, 20, 21, 30, 31})

# 每个浮钓钓组对应的子技能：
#   cast  = 抛投距离/准确性 +5%/级、鱼的可控性 +3%/级（501/503/507）；
#   rare  = 技术越高稀有鱼机会越大（502/504）；
#   catch = 技术越高渔获量越大，每级 +2% 体重（506/508/510/515/516/518）。
# 描述里没写百分比的项（技术/渔获量）按每级 1%/2% 落地，见下方常量。
FLOAT_RIG_SKILLS = {
    1: {"cast": 501, "rare": 502},
    2: {"cast": 503, "rare": 504},
    3: {"cast": 501, "catch": 506},
    4: {"cast": 501, "catch": 510},
    19: {"catch": 516},
    20: {"catch": 515},
    21: {"cast": 507, "catch": 508},
    30: {"cast": 501, "catch": 518},
    31: {"cast": 501, "catch": 518},
}

# 纺车轮子技能 514：描述是「使用纺车轮时抛投距离和准确性 +5%/级」，
# 只有装了纺车轮（item id 以 spin 开头）才生效。
SPINNING_REEL_SKILL = 514

# 子技能幅度（按本地化描述；描述没写数字的取保守值）。
FLOAT_CAST_PER_LEVEL = 0.05       # 抛投距离/准确性 +5%/级
FLOAT_CONTROL_PER_LEVEL = 0.03    # 鱼的可控性 +3%/级 → 鱼力量 -3%/级
FLOAT_TECH_RARE_PER_LEVEL = 0.01  # 技术 → 星鱼率 +1%/级
FLOAT_CATCH_PER_LEVEL = 0.02      # 渔获量 → 体重 +2%/级

# 大类进度本身的规则（用户口径，浮子钓鱼/纺车钓法共用同一套曲线）：
#   100% ~ 120%：每 +0.1% 进度，鱼的体型 +0.001（= 每 1% +1%，最多 +20%）；
#   120% ~ 200%：每 +1% 进度，稀有鱼概率 +0.0003（最多 +2.4%）。
#   2026-11-14 实机反馈星/蓝概率过高，从 +0.001/1%（+8% 封顶）下调。
SIZE_FROM = 100.0
SIZE_UNTIL = 120.0
SIZE_PER_POINT = 0.01
SIZE_MAX = 0.20
RARE_FROM = 120.0
RARE_PER_POINT = 0.0003
RARE_MAX = 0.024
# 稀有鱼种权重与「稀有鱼概率」同步放大：+2.4% 星鱼率时稀有鱼种权重 ×1.24。
RARE_WEIGHT_GAIN = 10.0
# 旧名字保留（README / tools/test_float_skill.py 里引用过）。
FLOAT_SIZE_FROM = SIZE_FROM
FLOAT_SIZE_UNTIL = SIZE_UNTIL
FLOAT_SIZE_PER_POINT = SIZE_PER_POINT
FLOAT_SIZE_MAX = SIZE_MAX
FLOAT_RARE_FROM = RARE_FROM
FLOAT_RARE_PER_POINT = RARE_PER_POINT
FLOAT_RARE_MAX = RARE_MAX
FLOAT_RARE_WEIGHT_GAIN = RARE_WEIGHT_GAIN


def progress_size_bonus(progress: float) -> float:
    """大类进度 → 体型加成（0..SIZE_MAX），100%~120% 每 +1% 加 1%。"""
    if progress <= SIZE_FROM:
        return 0.0
    return min(SIZE_MAX,
               (min(progress, SIZE_UNTIL) - SIZE_FROM) * SIZE_PER_POINT)


def progress_rare_bonus(progress: float) -> float:
    """大类进度 → 星鱼率绝对增量（0..RARE_MAX），120% 之后每 +1% 加 0.0003。"""
    return min(RARE_MAX, max(0.0, progress - RARE_FROM) * RARE_PER_POINT)


def is_float_rig(rig_type: int | None) -> bool:
    """这个钓组类型算不算“浮钓”（兜底判定，见 :func:`rod_fishing_style`）。"""
    try:
        return rig_type is not None and int(rig_type) in FLOAT_RIG_TYPES
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# 竿型 → 钓法大类（用户口径：技能归属看**竿**，不看钓组）
# ---------------------------------------------------------------------------
# 手杆(tele)/博洛尼亚(bolo)/赛杆(match) 是浮钓装备 → 吃浮子钓鱼技能；
# 纺车(spin)/枪柄(cast)/抽停(jerk) 是路亚装备 → 吃纺车钓法技能。
# pomor（波莫尔）/ rouba 是博洛尼亚类品牌竿、surv 是生存手杆，按同类处理。
# 前缀取值与 `items._ROD_RIG_BY_PREFIX`（客户端每种竿的出厂钓组）一致。
FLOAT_ROD_PREFIXES = frozenset({"tele", "bolo", "match", "pomor", "rouba",
                                "surv"})
SPIN_ROD_PREFIXES = frozenset({"spin", "cast", "jerk"})
# 底钓装备：飞德(feeder)/派克(picker)/鲤鱼(carp) 三类用户明确要求，
# 打窝竿(spod) 与测竿(mark) 在客户端技能树里也是大类 3 的子技能
# （315 打窝竿 / 316 测竿），所以一并算水底钓鱼。
BOTTOM_ROD_PREFIXES = frozenset({"feeder", "picker", "carp", "spod", "mark"})
# 海洋装备：柳叶亮片(pilkr) 竿与船竿(boatr，包含海洋底部竿 Poseidon 等)。
SEA_ROD_PREFIXES = frozenset({"pilkr", "boatr"})

# 浮钓的「竿型」子技能（描述：抛投距离/准确性 +5%/级、鱼的可控性 +3%/级）。
FLOAT_ROD_SKILLS = {
    "tele": 501,
    "surv": 501,
    "bolo": 503,
    "pomor": 503,
    "rouba": 503,
    "match": 507,
}


def _item_prefix(item_id: str | None) -> str:
    """物品 systemId 的前缀（`spin_6041` → `spin`；空值返回空串）。"""
    if not item_id:
        return ""
    return str(item_id).strip().lower().split("_", 1)[0]


def rod_fishing_style(rod_item_id: str | None) -> str | None:
    """按竿的物品 id 判断吃哪个大类的技能。

    返回 ``"float"``（浮钓竿）/ ``"spin"``（路亚竿）/
    ``"bottom"``（飞德/派克/鲤鱼/打窝/测深竿）/ ``"sea"``（柳叶亮片竿/
    船竿）/ ``None``（判不出，调用方退回按钓组类型判断，保证未知竿和
    测试里的裸 guid 不会掉加成）。
    """
    prefix = _item_prefix(rod_item_id)
    if not prefix:
        return None
    if prefix in FLOAT_ROD_PREFIXES:
        return "float"
    if prefix in SPIN_ROD_PREFIXES:
        return "spin"
    if prefix in BOTTOM_ROD_PREFIXES:
        return "bottom"
    if prefix in SEA_ROD_PREFIXES:
        return "sea"
    return None


# 浮钓钓组的中文名（日志用；数字来自客户端 rig_* 枚举）。
FLOAT_RIG_NAMES = {
    1: "固定浮标",
    2: "博洛尼亚",
    3: "滑动浮标",
    4: "饵鱼浮钓",
    19: "软饵 sbirolino",
    20: "拟饵 sbirolino",
    21: "赛竿(waggler)",
    30: "鲤鱼发丝浮标",
    31: "鲤鱼 Pop-Up 浮标",
}


def rig_type_name(rig_type: int | None) -> str:
    """浮钓钓组类型的中文名（不在表里时返回 rig#N）。"""
    try:
        return FLOAT_RIG_NAMES.get(int(rig_type), "rig#%s" % rig_type)
    except (TypeError, ValueError):
        return "rig#?"


def float_fishing_bonus(userid: int, rig_type: int | None,
                        reel_item_id: str | None = None,
                        rod_item_id: str | None = None) -> dict | None:
    """浮子钓鱼对一次咬钩/上鱼的全部加成；非浮钓竿返回 None。

    **大类归属看竿型**（用户口径）：手杆/博洛尼亚/赛杆才吃浮钓技能，
    路亚竿（纺车/枪柄/抽停）一律返回 None——即使它装了浮标钓组。
    竿判不出（`rod_item_id` 为空或前缀不认识）时退回按钓组类型判断。

    返回的倍率由调用方应用（``biterandom.pick`` 用 weight/star/力量/
    距离，``bitefish.rewrite_bite`` 只读 ``cast_mult``）：

    ``size_mult``
        大类进度带来的体型倍率（体重与长度一起放大），100%~120% 每 +1%
        加 1%，最多 ×1.20。
    ``catch_mult``
        渔获量子技能带来的体重倍率（506/508/510/515/516/518，每级 +2%）。
    ``star_bonus``
        星鱼概率的绝对增量（120%~200% 的大类规则 + 502/504 的子技能）。
        蓝冠率按原有「星率 × super_of_star」联动，因此同样会提高。
    ``rare_weight_mult``
        稀有鱼种（rarity = 稀有/罕见）的抽中权重倍率，与 ``star_bonus``
        里的进度规则同步（最多 ×1.8）。
    ``strength_mult``
        鱼的力量倍率（可控制性 +3%/级 → 力量 ×0.97^级数）。
    ``cast_mult``
        14/14 里鱼生成距离的倍率（抛投距离/准确性 +5%/级）。
    """
    style = rod_fishing_style(rod_item_id)
    if style is not None:
        if style != "float":
            return None
    elif not is_float_rig(rig_type):
        return None
    try:
        rig_type = int(rig_type or 0)
    except (TypeError, ValueError):
        rig_type = 0
    progress = get_progress(userid, FLOAT_CATEGORY)
    points = capped_points(userid, FLOAT_CATEGORY)
    skill_ids = FLOAT_RIG_SKILLS.get(rig_type, {})

    def level(skill_id: int | None) -> int:
        if not skill_id:
            return 0
        return max(0, int(points.get(int(skill_id), 0)))

    # 体型：100%~120% 每 +1% 加 1%，120% 之后封顶 +20%。
    size_bonus = progress_size_bonus(progress)
    # 稀有概率：120% 之后每 +1% 加 0.001，200% 封顶 +0.08。
    rare_bonus = progress_rare_bonus(progress)

    # 抛投/可控性属于「竿型」子技能：手杆 501、博洛尼亚 503、赛杆 507。
    # 竿型判不出时退回按钓组类型映射的 cast 子技能（旧行为）。
    cast_skill = FLOAT_ROD_SKILLS.get(_item_prefix(rod_item_id))
    if cast_skill is None:
        cast_skill = skill_ids.get("cast")
    cast_levels = level(cast_skill)
    if (reel_item_id
            and str(reel_item_id).lower().startswith("spin")):
        cast_levels += level(SPINNING_REEL_SKILL)
    control = FLOAT_CONTROL_PER_LEVEL * level(cast_skill)
    tech_rare = FLOAT_TECH_RARE_PER_LEVEL * level(skill_ids.get("rare"))
    catch = FLOAT_CATCH_PER_LEVEL * level(skill_ids.get("catch"))

    return {
        "category": FLOAT_CATEGORY,
        "categories": [FLOAT_CATEGORY],
        "rig_type": rig_type,
        "rod_style": style or "float",
        "progress": progress,
        "size_mult": 1.0 + size_bonus,
        "catch_mult": 1.0 + catch,
        "star_bonus": rare_bonus + tech_rare,
        "rare_weight_mult": 1.0 + rare_bonus * RARE_WEIGHT_GAIN,
        "strength_mult": max(0.5, 1.0 - control),
        "cast_mult": 1.0 + FLOAT_CAST_PER_LEVEL * cast_levels,
    }


def describe_float_bonus(bonus: dict | None) -> str:
    """日志用：浮钓加成的一句话摘要。"""
    if not bonus:
        return "非浮钓竿（浮子钓鱼无加成）"
    return ("浮钓加成 进度%.1f%% 体型×%.2f 渔获×%.2f 星率+%.1f%% "
            "稀有鱼种权重×%.2f 鱼力量×%.2f 抛投×%.2f"
            % (bonus["progress"], bonus["size_mult"], bonus["catch_mult"],
               bonus["star_bonus"] * 100.0, bonus["rare_weight_mult"],
               bonus["strength_mult"], bonus["cast_mult"]))


# ---------------------------------------------------------------------------
# 纺车钓法（大类 2）
# ---------------------------------------------------------------------------
# 路亚钓组类型（客户端 rig_* 枚举）：
#   5 rig_Lure（旋转亮片/鱼形硬饵/表水路亚/勺子都装在这个通用钓组上）、
#   6 汲钩 / 35 分支子线 / 7 德州 / 8 倒钓 / 9 卡罗莱纳 / 11 维基 /
#   22 抽停硬饵；
#   19、20 是 sbirolino（助投器），浮钓大类也有 515/516 两个同名字技能。
# 注意：**大类归属看竿型**（见 :func:`rod_fishing_style`），这张表只在
# 竿型判不出时兜底，以及用来选具体钓组的子技能（技术/渔获量）。
SPIN_RIG_TYPES = frozenset({5, 6, 7, 8, 9, 11, 19, 20, 22, 35})

# 竿型（物品 id 前缀）→ 子技能，描述都是「抛投距离/准确性 +5%/级，
# 鱼的可控性 +3%/级」（702 纺车竿 / 708 枪柄竿 / 715 抽停竿）。
SPIN_ROD_SKILLS = {
    "spin": 702,
    "cast": 708,
    "jerk": 715,
}

# 卷线器（物品 id 前缀）→ 子技能，描述都是「用这个轮子时抛投距离/
# 准确性 +5%/级」。conv（传统轮/鼓轮）在客户端按型号大小分成 709/718/721
# 三条线（10/20/30 号、40/50/60 号），但物品 id 里带不出型号，三个子技能
# 又都是同一个效果，所以按「已加点的最高等级」取一次，不累加。
SPIN_REEL_SKILLS = {
    "spin": (701,),          # 纺车轮（开线杯、绞肉机）
    "conv": (709, 718, 721),  # 鼓轮 / 轻型动力辅助轮 / 重型传统轮
    "bcr": (717,),           # 水滴轮
    "bclp": (717,),          # 水滴轮（低剖面）
}

# 每个路亚钓组对应的子技能：
#   rare  = 技术越高稀有鱼机会越大（703~707/710~714/716）；
#   catch = 技术越高渔获量越大，每级 +2% 体重（719 软饵/720 拟饵 sbirolino）。
# rig 5 上同时能装旋转亮片/鱼形硬饵/表水/勺子四种拟饵，但物品定义里没有
# 稳定可用的拟饵类型字段，四个子技能描述又完全一致，所以取「最高等级」。
SPIN_RIG_SKILLS = {
    5: {"rare": (703, 704, 705, 716)},
    6: {"rare": (706,)},
    7: {"rare": (711,)},
    8: {"rare": (710,)},
    9: {"rare": (712,)},
    11: {"rare": (713,)},
    22: {"rare": (714,)},
    35: {"rare": (707,)},
    19: {"catch": (720,)},
    20: {"catch": (719,)},
}

# 子技能幅度（按本地化描述；描述没写数字的取与浮钓相同的保守值）。
SPIN_CAST_PER_LEVEL = 0.05       # 抛投距离/准确性 +5%/级
SPIN_CONTROL_PER_LEVEL = 0.03    # 鱼的可控性 +3%/级 → 鱼力量 -3%/级
SPIN_TECH_RARE_PER_LEVEL = 0.01  # 技术 → 星鱼率 +1%/级
SPIN_CATCH_PER_LEVEL = 0.02      # 渔获量 → 体重 +2%/级

# 纺车钓组的中文名（日志用）。
SPIN_RIG_NAMES = {
    5: "路亚(rig_Lure)",
    6: "汲钩",
    7: "德州钓组",
    8: "倒钓钓组",
    9: "卡罗莱纳钓组",
    11: "维基钓组",
    19: "拟饵 sbirolino",
    20: "软饵 sbirolino",
    22: "抽停硬饵",
    35: "分支子线",
}


def is_spin_rig(rig_type: int | None) -> bool:
    """这个钓组类型算不算“纺车钓法/路亚”（决定是否给纺车加成）。"""
    try:
        return rig_type is not None and int(rig_type) in SPIN_RIG_TYPES
    except (TypeError, ValueError):
        return False


def spin_rig_name(rig_type: int | None) -> str:
    """纺车钓组类型的中文名（不在表里时返回 rig#N）。"""
    try:
        return SPIN_RIG_NAMES.get(int(rig_type), "rig#%s" % rig_type)
    except (TypeError, ValueError):
        return "rig#?"


def spin_fishing_bonus(userid: int, rig_type: int | None,
                       rod_item_id: str | None = None,
                       reel_item_id: str | None = None) -> dict | None:
    """纺车钓法对一次咬钩/上鱼的全部加成；非路亚竿返回 None。

    **大类归属看竿型**（用户口径）：纺车/枪柄/抽停竿才吃纺车技能，浮钓竿
    （手杆/博洛尼亚/赛杆）一律返回 None——即使它装了路亚钓组。竿判不出
    （`rod_item_id` 为空或前缀不认识）时退回按钓组类型判断。

    结构与 :func:`float_fishing_bonus` 完全一致（``biterandom.pick`` 直接
    复用），区别只在子技能：

    * 竿型技能 702/708/715 按竿 id 前缀（spin/cast/jerk）取，
      抛投 +5%/级、可控性 +3%/级；
    * 卷线器技能 701/709/717/718/721 按轮 id 前缀（spin/conv/bcr/bclp）取，
      抛投 +5%/级；
    * 钓组技能按 rig 类型取稀有率（3 级 × 1%）或渔获量（3 级 × 2%）；
    * 大类进度 100%~120% 体型 +1%/1%、120%~200% 星率 +0.0003/1%，
      与浮子钓鱼同口径。

    718/721 描述里的「搏鱼时的能量消耗减少 5%/级」没有服务端落点
    （搏鱼能量由客户端算），这里不实现。
    """
    style = rod_fishing_style(rod_item_id)
    if style is not None:
        if style != "spin":
            return None
    elif not is_spin_rig(rig_type):
        return None
    try:
        rig_type = int(rig_type or 0)
    except (TypeError, ValueError):
        rig_type = 0
    progress = get_progress(userid, SPIN_CATEGORY)
    points = capped_points(userid, SPIN_CATEGORY)

    def level(*skill_ids: int | None) -> int:
        return max((max(0, int(points.get(int(sid), 0)))
                    for sid in skill_ids if sid), default=0)

    rod_skill = SPIN_ROD_SKILLS.get(_item_prefix(rod_item_id))
    reel_skill = SPIN_REEL_SKILLS.get(_item_prefix(reel_item_id))
    rod_level = level(rod_skill)
    reel_level = level(*(reel_skill or ()))

    rig_skills = SPIN_RIG_SKILLS.get(rig_type, {})
    tech_rare = SPIN_TECH_RARE_PER_LEVEL * level(*rig_skills.get("rare", ()))
    catch = SPIN_CATCH_PER_LEVEL * level(*rig_skills.get("catch", ()))

    size_bonus = progress_size_bonus(progress)
    rare_bonus = progress_rare_bonus(progress)
    # 子技能「技术」与大类进度规则都提高星率，稀有鱼种权重只跟进度联动
    # （与浮钓一致：稀有鱼种是鱼种层面的，子技能只影响档位）。
    control = SPIN_CONTROL_PER_LEVEL * rod_level

    return {
        "category": SPIN_CATEGORY,
        "categories": [SPIN_CATEGORY],
        "rig_type": rig_type,
        "rod_style": style or "spin",
        "progress": progress,
        "size_mult": 1.0 + size_bonus,
        "catch_mult": 1.0 + catch,
        "star_bonus": rare_bonus + tech_rare,
        "rare_weight_mult": 1.0 + rare_bonus * RARE_WEIGHT_GAIN,
        "strength_mult": max(0.5, 1.0 - control),
        "cast_mult": 1.0 + SPIN_CAST_PER_LEVEL * (rod_level + reel_level),
    }


def describe_spin_bonus(bonus: dict | None) -> str:
    """日志用：纺车加成的摘要（浮钓也适用，只是标题不同）。"""
    if not bonus:
        return "非路亚竿（纺车钓法无加成）"
    return ("纺车加成 进度%.1f%% 体型×%.2f 渔获×%.2f 星率+%.1f%% "
            "稀有鱼种权重×%.2f 鱼力量×%.2f 抛投×%.2f"
            % (bonus["progress"], bonus["size_mult"], bonus["catch_mult"],
               bonus["star_bonus"] * 100.0, bonus["rare_weight_mult"],
               bonus["strength_mult"], bonus["cast_mult"]))


# 多个大类同时作用于一个钓组时（sbirolino 同时属于浮钓与纺车）的合并顺序。
_MULT_KEYS = ("size_mult", "catch_mult", "rare_weight_mult",
              "strength_mult", "cast_mult")


# ---------------------------------------------------------------------------
# 水底钓鱼（大类 3）与海洋钓鱼（大类 11）
# ---------------------------------------------------------------------------
# 大类归属同样看**竿型**（与浮钓/纺车一致）：
#   飞德(feeder)/派克(picker)/鲤鱼(carp)/打窝(spod)/测深(mark) → 大类 3；
#   柳叶亮片(pilkr)/船竿(boatr) → 大类 11。
# 钓组类型只用来选子技能；竿型判不出时退回按钓组类型判断。
#
# 水底钓鱼的钓组（客户端 rig_* 枚举）：
#   10 三叉 / 12 简易水底 / 13 链斗式 / 14 直排 / 15 环型 /
#   16 传统方法 / 17 饵鱼底部 / 18 诱饵笼 / 23 探测组 /
#   24 传统发丝 / 25 雪人 / 26 传统 Pop-Up / 27 Hinged Stiff /
#   28 Chod / 29 蛆虫 / 32 Pop-Up 方法 / 34 Zig（33 飞钓不属于底钓）。
BOTTOM_RIG_TYPES = frozenset({10, 12, 13, 14, 15, 16, 17, 18, 23, 24, 25,
                              26, 27, 28, 29, 32, 34})
# 海洋钓鱼的钓组：50 柳叶亮片 / 51 普通汲钩 / 52 鱼肉汲钩 /
#   53 巨型硅胶汲钩 / 54 巨型死鱼汲钩 / 55 海洋底部 /
#   56 带响珠底部 / 57 海洋链斗式 / 58 天平 / 59 死鱼底部 / 60 海洋倒钓。
SEA_RIG_TYPES = frozenset(range(50, 61))

# 竿型（物品 id 前缀）→ 竿型子技能。底钓 302/307/310/315/316 都是
# 「抛投距离/准确性 +5%/级」；302/307/310 还带「鱼的可控性 +3%/级」，
# 315/316 的描述里没有可控性，这里通过 CONTROL_SKILLS 区分。
BOTTOM_ROD_SKILLS = {
    "feeder": (302,),
    "picker": (307,),
    "carp": (310,),
    "spod": (315,),
    "mark": (316,),
}
BOTTOM_CONTROL_SKILLS = frozenset({302, 307, 310})
# 海洋 1001/1010/1015/1023 都是「抛投 +5%、可控 +3%」；船竿按型号拆成
# 轻/中/重三条线（1010/1015/1023），物品 id 里带不出型号、描述又完全
# 一致，所以取已加点的最高等级，不累加。
SEA_ROD_SKILLS = {
    "pilkr": (1001,),
    "boatr": (1010, 1015, 1023),
}

# 卷线器（物品 id 前缀）→ 子技能，描述都是「抛投距离/准确性 +5%/级」。
# 底钓只有 313（纺车轮）；海洋 1002 纺车轮、1008/1020 传统轮按型号
# 分两条线，板上钉钉的同类项取最高等级。
BOTTOM_REEL_SKILLS = {"spin": (313,)}
SEA_REEL_SKILLS = {
    "spin": (1002,),
    "conv": (1008, 1020),
}

# 每个底钓钓组对应的子技能（按本地化描述）：
#   rare  = 技术 → 稀有鱼/奖杯机会更大（301/304/306/308/311/320）；
#   catch = 渔获量 → 体重更大（318/319/321/322/323/324/325/326）；
#   cast  = 抛投距离（305 诱饵笼、317 探测组，+10%/级）。
BOTTOM_RIG_SKILLS = {
    12: {"rare": (301,)},
    13: {"rare": (304,)},
    14: {"rare": (306,)},
    15: {"rare": (308,)},
    16: {"catch": (324,)},
    17: {"rare": (311,)},
    18: {"cast": (305,)},
    23: {"cast": (317,)},
    24: {"catch": (318,)},
    25: {"catch": (319,)},
    26: {"rare": (320,)},
    27: {"catch": (321,)},
    28: {"catch": (322,)},
    29: {"catch": (323,)},
    32: {"catch": (325,)},
    34: {"catch": (326,)},
}

# 每个海洋钓组对应的子技能：
#   1003/1009/1011/1013 描述是「捕获奖杯的机会」→ 星鱼率（与 rare 同落点）；
#   1004/1005/1012/1018/1019/1022 描述是「捕获稀有鱼」→ 星鱼率；
#   60 海洋倒钓只对应 1016 倒钓臂（0 级纯解锁），没有数值加成。
SEA_RIG_SKILLS = {
    50: {"rare": (1003,)},
    51: {"rare": (1004,)},
    52: {"rare": (1005,)},
    53: {"rare": (1018,)},
    54: {"rare": (1019,)},
    55: {"rare": (1009,)},
    56: {"rare": (1013,)},
    57: {"rare": (1012,)},
    58: {"rare": (1011,)},
    59: {"rare": (1022,)},
}

# 子技能幅度（与浮钓/纺车的同一套保守值）。
BOTTOM_CAST_PER_LEVEL = 0.05       # 抛投距离/准确性 +5%/级
BOTTOM_CONTROL_PER_LEVEL = 0.03    # 鱼的可控性 +3%/级 → 鱼力量 -3%/级
BOTTOM_TECH_RARE_PER_LEVEL = 0.01  # 技术 → 星鱼率 +1%/级
BOTTOM_CATCH_PER_LEVEL = 0.02      # 渔获量 → 体重 +2%/级
# 诱饵笼(305)/探测组(317) 的描述是「抛掷距离 +10%/级」，比竿型技能高一档。
BOTTOM_RIG_CAST_PER_LEVEL = 0.10
SEA_CAST_PER_LEVEL = 0.05
SEA_CONTROL_PER_LEVEL = 0.03
SEA_TECH_RARE_PER_LEVEL = 0.01
SEA_CATCH_PER_LEVEL = 0.02

# 底钓/海洋钓组的中文名（日志用）。
BOTTOM_RIG_NAMES = {
    10: "三叉钓组",
    12: "简易水底钓组",
    13: "链斗式钓组",
    14: "直排(in-line)钓组",
    15: "环型钓组",
    16: "传统方法钓组",
    17: "饵鱼底部钓组",
    18: "诱饵笼钓组",
    23: "探测组",
    24: "传统发丝钓组",
    25: "雪人钓组",
    26: "传统Pop-Up钓组",
    27: "Hinged Stiff钓组",
    28: "Chod钓组",
    29: "蛆虫钓组",
    32: "Pop-Up方法钓组",
    34: "Zig钓组",
}
SEA_RIG_NAMES = {
    50: "柳叶亮片钓组",
    51: "普通汲钩钓组",
    52: "鱼肉汲钩钓组",
    53: "巨型硅胶汲钩钓组",
    54: "巨型死鱼汲钩钓组",
    55: "海洋底部钓组",
    56: "带响珠底部钓组",
    57: "海洋链斗式钓组",
    58: "天平钓组",
    59: "死鱼底部钓组",
    60: "海洋倒钓钓组",
}


def is_bottom_rig(rig_type: int | None) -> bool:
    """这个钓组类型算不算底钓（竿型判不出时的兜底判定）。"""
    try:
        return rig_type is not None and int(rig_type) in BOTTOM_RIG_TYPES
    except (TypeError, ValueError):
        return False


def is_sea_rig(rig_type: int | None) -> bool:
    """这个钓组类型算不算海洋钓（竿型判不出时的兜底判定）。"""
    try:
        return rig_type is not None and int(rig_type) in SEA_RIG_TYPES
    except (TypeError, ValueError):
        return False


def is_fishing_rig(rig_type: int | None) -> bool:
    """钓组类型是否属于四个钓鱼大类之一（handlers 的兜底判据）。"""
    return (is_float_rig(rig_type) or is_spin_rig(rig_type)
            or is_bottom_rig(rig_type) or is_sea_rig(rig_type))


def bottom_rig_name(rig_type: int | None) -> str:
    """底钓钓组类型的中文名（不在表里时返回 rig#N）。"""
    try:
        return BOTTOM_RIG_NAMES.get(int(rig_type), "rig#%s" % rig_type)
    except (TypeError, ValueError):
        return "rig#?"


def sea_rig_name(rig_type: int | None) -> str:
    """海洋钓组类型的中文名（不在表里时返回 rig#N）。"""
    try:
        return SEA_RIG_NAMES.get(int(rig_type), "rig#%s" % rig_type)
    except (TypeError, ValueError):
        return "rig#?"


def _bottom_sea_bonus(userid: int, category: int, rig_type: int | None,
                      rod_item_id: str | None, reel_item_id: str | None,
                      style: str, rig_types: frozenset,
                      rod_skills: dict, reel_skills: dict,
                      rig_skill_map: dict, control_skills: frozenset | None,
                      cast_per: float, control_per: float,
                      tech_per: float, catch_per: float,
                      rig_cast_per: float | None = None) -> dict | None:
    """底钓/海洋共用的加成计算（`biterandom.pick` 直接吃这个结构）。

    大类归属看竿型：底钓竿只吃大类 3、海洋竿只吃大类 11；竿型判不出时
    退回按钓组类型判断。大类进度 100%~120% 体型 +1%/1%、120%~200%
    星率 +0.0003/1%，与浮钓/纺车完全同口径。
    """
    actual = rod_fishing_style(rod_item_id)
    if actual is not None and actual != style:
        return None
    try:
        rig_type = int(rig_type or 0)
    except (TypeError, ValueError):
        rig_type = 0
    if actual is None and rig_type not in rig_types:
        return None
    progress = get_progress(userid, category)
    points = capped_points(userid, category)

    def level(*skill_ids: int | None) -> int:
        return max((max(0, int(points.get(int(sid), 0)))
                    for sid in skill_ids if sid), default=0)

    rod_ids = rod_skills.get(_item_prefix(rod_item_id), ())
    rod_level = level(*rod_ids)
    reel_level = level(*(reel_skills.get(_item_prefix(reel_item_id)) or ()))
    # 底钓的 315/316 描述里没有「鱼的可控性」，只算抛投。
    control_level = rod_level if (control_skills is None
                                  or any(sid in control_skills
                                         for sid in rod_ids)) else 0

    rig_skills = rig_skill_map.get(rig_type, {})
    tech_rare = tech_per * level(*rig_skills.get("rare", ()))
    catch = catch_per * level(*rig_skills.get("catch", ()))
    cast_extra = ((rig_cast_per if rig_cast_per is not None else cast_per)
                  * level(*rig_skills.get("cast", ())))

    size_bonus = progress_size_bonus(progress)
    rare_bonus = progress_rare_bonus(progress)
    control = control_per * control_level

    return {
        "category": category,
        "categories": [category],
        "rig_type": rig_type,
        "rod_style": actual or style,
        "progress": progress,
        "size_mult": 1.0 + size_bonus,
        "catch_mult": 1.0 + catch,
        "star_bonus": rare_bonus + tech_rare,
        "rare_weight_mult": 1.0 + rare_bonus * RARE_WEIGHT_GAIN,
        "strength_mult": max(0.5, 1.0 - control),
        "cast_mult": 1.0 + cast_per * (rod_level + reel_level) + cast_extra,
    }


def bottom_fishing_bonus(userid: int, rig_type: int | None,
                         rod_item_id: str | None = None,
                         reel_item_id: str | None = None) -> dict | None:
    """水底钓鱼（大类 3）对一次咬钩/上鱼的全部加成；非底钓竿返回 None。

    飞德/派克/鲤鱼竿（以及同属大类 3 的打窝/测深竿）才吃这个技能；
    浮钓/路亚/海洋竿一律返回 None。竿判不出时退回按钓组类型判断。
    """
    return _bottom_sea_bonus(
        userid, BOTTOM_CATEGORY, rig_type, rod_item_id, reel_item_id,
        "bottom", BOTTOM_RIG_TYPES, BOTTOM_ROD_SKILLS, BOTTOM_REEL_SKILLS,
        BOTTOM_RIG_SKILLS, BOTTOM_CONTROL_SKILLS,
        BOTTOM_CAST_PER_LEVEL, BOTTOM_CONTROL_PER_LEVEL,
        BOTTOM_TECH_RARE_PER_LEVEL, BOTTOM_CATCH_PER_LEVEL,
        BOTTOM_RIG_CAST_PER_LEVEL)


def sea_fishing_bonus(userid: int, rig_type: int | None,
                      rod_item_id: str | None = None,
                      reel_item_id: str | None = None) -> dict | None:
    """海洋钓鱼（大类 11）对一次咬钩/上鱼的全部加成；非海洋竿返回 None。

    柳叶亮片(pilker)竿与船竿（海洋底部竿）才吃这个技能。
    """
    return _bottom_sea_bonus(
        userid, SEA_CATEGORY, rig_type, rod_item_id, reel_item_id,
        "sea", SEA_RIG_TYPES, SEA_ROD_SKILLS, SEA_REEL_SKILLS,
        SEA_RIG_SKILLS, None,
        SEA_CAST_PER_LEVEL, SEA_CONTROL_PER_LEVEL,
        SEA_TECH_RARE_PER_LEVEL, SEA_CATCH_PER_LEVEL)


def describe_bottom_bonus(bonus: dict | None) -> str:
    """日志用：底钓加成的摘要。"""
    return _describe_style_bonus(bonus, "底钓", "非底钓竿（水底钓鱼无加成）")


def describe_sea_bonus(bonus: dict | None) -> str:
    """日志用：海洋加成的摘要。"""
    return _describe_style_bonus(bonus, "海洋", "非海洋竿（海洋钓鱼无加成）")


def _describe_style_bonus(bonus: dict | None, title: str,
                          none_text: str) -> str:
    if not bonus:
        return none_text
    return ("%s加成 进度%.1f%% 体型×%.2f 渔获×%.2f 星率+%.1f%% "
            "稀有鱼种权重×%.2f 鱼力量×%.2f 抛投×%.2f"
            % (title, bonus["progress"], bonus["size_mult"],
               bonus["catch_mult"], bonus["star_bonus"] * 100.0,
               bonus["rare_weight_mult"], bonus["strength_mult"],
               bonus["cast_mult"]))


def merge_bonus(parts: list[dict | None]) -> dict | None:
    """把多个大类的加成合并成一个 ``biterandom.pick`` 能吃的字典。

    倍率相乘（体型/渔获/稀有鱼种权重/力量/抛投），星率增量相加；
    力量倍率下限仍然钳在 0.5（与单个大类一致）。``categories`` 是
    参与的大类 id，14/4 上鱼时按它给每个大类各 +0.1% 进度。
    """
    parts = [p for p in parts if p]
    if not parts:
        return None
    if len(parts) == 1:
        out = dict(parts[0])
        out["categories"] = list(out.get("categories") or ())
        return out
    out = dict(parts[0])
    for key in _MULT_KEYS:
        value = 1.0
        for part in parts:
            value *= float(part.get(key) or 1.0)
        out[key] = value
    out["strength_mult"] = max(0.5, out["strength_mult"])
    out["star_bonus"] = sum(float(p.get("star_bonus") or 0.0) for p in parts)
    out["progress"] = max(float(p.get("progress") or 0.0) for p in parts)
    categories: list[int] = []
    for part in parts:
        for cat in part.get("categories") or ():
            if int(cat) not in categories:
                categories.append(int(cat))
    out["categories"] = categories
    out["rig_type"] = next(
        (p["rig_type"] for p in parts if p.get("rig_type") is not None), None)
    return out


def fishing_skill_bonus(userid: int, rig_type: int | None,
                        rod_item_id: str | None = None,
                        reel_item_id: str | None = None) -> dict | None:
    """浮钓 + 纺车 + 水底 + 海洋对一次咬钩/上鱼的全部加成。

    大类归属看**竿型**：浮钓竿只吃大类 1、路亚竿只吃大类 2、飞德/派克/
    鲤鱼等只吃大类 3、柳叶亮片/船竿只吃大类 11，所以正常情况下只会命中
    一个大类。只有竿型判不出（`rod_item_id` 为空或前缀不认识）时才退回
    按钓组类型判断，那时 sbirolino（rig 19/20）会同时命中浮钓与纺车，
    这里把多套加成合并（倍率相乘、星率相加），``categories`` 里就是
    参与的大类 id，上鱼时每个大类都会 +0.1% 进度。
    """
    return merge_bonus([
        float_fishing_bonus(userid, rig_type, reel_item_id, rod_item_id),
        spin_fishing_bonus(userid, rig_type, rod_item_id, reel_item_id),
        bottom_fishing_bonus(userid, rig_type, rod_item_id, reel_item_id),
        sea_fishing_bonus(userid, rig_type, rod_item_id, reel_item_id),
    ])


def describe_fishing_bonus(bonus: dict | None) -> str:
    """日志用：按参与的大类输出一句话摘要。"""
    if not bonus:
        return "非钓鱼钓组（钓具技能无加成）"
    cats = [int(c) for c in bonus.get("categories") or ()]
    names = []
    if FLOAT_CATEGORY in cats:
        names.append("浮钓")
    if SPIN_CATEGORY in cats:
        names.append("纺车")
    if BOTTOM_CATEGORY in cats:
        names.append("底钓")
    if SEA_CATEGORY in cats:
        names.append("海洋")
    return ("%s加成 进度%.1f%% 体型×%.2f 渔获×%.2f 星率+%.1f%% "
            "稀有鱼种权重×%.2f 鱼力量×%.2f 抛投×%.2f"
            % ("+".join(names) or "钓具技能", bonus.get("progress", 0.0),
               bonus.get("size_mult", 1.0), bonus.get("catch_mult", 1.0),
               float(bonus.get("star_bonus") or 0.0) * 100.0,
               bonus.get("rare_weight_mult", 1.0),
               bonus.get("strength_mult", 1.0), bonus.get("cast_mult", 1.0)))


def dig(userid: int, tool_id: str, rng=None, *,
        multiplier: float = 1.0) -> list[tuple[str, int]]:
    """一次挖饵：返回 [(systemId, 数量)]，并累加技能进度。

    基础饵（铲子=蠕虫、勺子=红虫）必定出现；其他已解锁鱼饵各有
    30% 概率出现。未解锁的技能不会进入结果，即“服务器不发”。
    ``multiplier`` 是会员/欢乐时光倍率，只影响进度，不影响产出数量。
    """
    table = TOOL_SKILLS.get(tool_id)
    if table is None:
        return []
    progress = add_progress(userid, multiplier=multiplier)
    bonus = max(0, int(progress) - 100)
    points = get_points(userid)
    import random

    rand = rng or random.random
    basic_skill = 101 if table is SHOVEL_SKILLS else 108
    out: list[tuple[str, int]] = []
    for skill, (item_id, threshold, _name) in table.items():
        if not unlocked(progress, threshold):
            continue
        if skill != basic_skill and rand() > 0.30:
            continue
        qty = 10 * (1 + max(0, int(points.get(skill, 0)))) + bonus
        out.append((item_id, qty))
    return out


def dump(userid: int) -> str:
    """调试用：返回该账号的技能状态摘要。"""
    return json.dumps(
        {
            "progress": get_progress(userid),
            "points": get_points(userid),
        },
        ensure_ascii=False,
    )
