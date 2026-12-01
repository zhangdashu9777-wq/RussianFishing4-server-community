"""装备部件耐久（每件装备的每个部件分别保存）。

客户端物品 DTO（`onobdmohahp` 基类，见 `dto_layouts.json`）的
`nmidlgejlcp`（+0x4c）是**当前耐久**，归一化到 0..1；`hgaijieklek`
（+0x10）的 0x80 位是「耐久耗尽 / 已损坏」。客户端物品对象上的
`nmidlgejlcp` 属性只有 getter（Ghidra 反编译 `onobdmohahp` /
`fbankbpbdbf.nknmmbkjnmc`：非可磨损类别直接返回 1.0，否则读 +0x4c），
**客户端不会本地扣耐久**，所以磨损必须由服务端按客户端上报的钓鱼
事件累计，并在 4/5 / 4/22 / 800 下发时写回。

部件在 DTO 里的位置（官服 4/5 完整元素 + `data/item_bom.json` 实测）：

鱼竿（网络类型 157 = bhbcmbicnlm，物品类别 3）::

    ajkflmejnih  type 155  竿坯   (类别 36 rodblank)
    ofpkgghjmmf  type 156  手柄   (类别 4)
    ddbadcmdkcl  type 159  竿尾导环 (类别 5，部分手杆该字段为 null)

卷线器（网络类型 149）::

    dlfjnokncfl  type 151  线轴/线杯  (类别 8  spool)
    mlfjkaoicdn  type 147  摩擦片     (类别 9  fricbrake)
    fkmdfljgann  type 146  轴承       (类别 7  bb)
    mglgpmpeond  type 148  握把       (类别 34 knobs)
    fblnceginlm  type 150  润滑油     (类别 10 reel_oil)
    oiaplokhcii  type 610  主齿轮     (类别 52 reelgearmain)
    dfjpnambjcj  type 1470 发动机     (类别 81，仅电动轮有)

拟饵（141）的 `lure.body` 是拟饵自身；`gpoaffnjbdo` 数组里的三本钩
（type 131）按槽位记 `lure.hook.<slot>`。独立鱼钩（类别 12）记 `hook`，
前导线材料（类别 13 / 15）记 `leader`。

耐久规则（用户指定，单位“次”；`used` 是已消耗量）::

    rod.rings    30000 次
    reel.engine  10000 次
    reel.gear    30000 次
    reel.bearing 50000 次
    reel.brake   出线打滑才磨：29 档 41.7 秒磨 0.01%（总量 250000 点）
    reel.spool   50000 次
    reel.oil     15000 次
    leader       15000 次
    lure.body    3000 次
    hook         25000 次只磨损 0.01 个百分点（剩 99.99，见 WEAR_FACTOR）
    rod.blank    不消耗，可被折断（broken=1 -> 耐久 0）
    rod.handle / reel.knobs 不消耗

以上是 2026-10-31 用户要求「所有上限 ×5」后的数值（原值为
6000/2000/6000/10000/50000 点/10000/3000/3000/600/5000）。

“次”的计法（服务端只能看到客户端请求，14/3/14/7/14/12 的语义见
`rf4server/handlers.py` 的 `_wear_on_cast/_wear_on_reel/_wear_on_fish`）：

* 14/12 处理鱼获（上鱼）-> 导环、发动机、齿轮、轴承、线轴、润滑油、
  拟饵身体、引线、每个鱼钩各 +1（用户口径：上鱼为一频次）；
* 14/3 抛竿不扣耐久；
* 17/9 受力遥测 -> 摩擦片**只在出线打滑时**磨（口径同开源
  rf4server 的 `reel_fight_wear.go`，2026-11-15 对齐）：客户端上报的
  线载超过泄力 1.05 倍才算打滑，按相邻两条上报的真实间隔累计秒数，
  再按 17/14 档位曲线折算磨损点。收线、空竿、挂底时线杯不转，不磨；
  `halihhfpmih` 是水深（2026-11-13 更正），不参与磨损。

`used` 直接落库（SQLite WAL），`cond` 每次现场算，避免浮点累积误差。
"""

from __future__ import annotations
import os
import sqlite3
import time
import uuid

from rf4state import dbutil, playerstats

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")

# 部件 -> 使用上限（单位见模块 docstring）。None = 不消耗。
# 2026-10-31 用户要求整体 ×5（原值见模块 docstring 末尾）。
LIMITS: dict[str, float | None] = {
    "rod.blank": None,
    "rod.handle": None,
    "rod.rings": 30000.0,
    "reel.engine": 10000.0,
    "reel.gear": 30000.0,
    "reel.bearing": 50000.0,
    "reel.brake": 250000.0,  # 磨损点：1 点 = 0.0004% 寿命（见 BRAKE_TOTAL）
    "reel.spool": 50000.0,
    "reel.oil": 15000.0,
    "reel.knobs": None,
    "lure.body": 3000.0,
    "hook": 25000.0,
    "leader": 15000.0,
    # 主线（类别 11）：断线按损失长度降低耐久。
    "line": 15000.0,
}

# 每次使用的耐久损耗系数。默认 1.0（used/limit 线性）；鱼钩按需求
# “使用 25000 次到还剩 99.99 耐久”，即 25000 次只走 0.0001（0.01%），
# 折合 2.5 亿次才耗尽。想改回“25000 次耗尽”把它设为 1.0 即可。
WEAR_FACTOR: dict[str, float] = {"hook": 0.0001}

# 摩擦片：旧口径按线杯圈数记（一圈 0.01 点），2026-11-15 起改成
# “出线打滑秒数 -> 磨损点”，口径与开源 rf4server 的
# `reel_fight_wear.go` 一致（官服 W5 实测：29 档 112 秒重度打滑磨 0.027%）。
# 历史记录由 _init_conn 按 1 圈 = 0.01 点迁移一次，耐久百分比不变。
BRAKE_PER_TURN = 0.01
BRAKE_TOTAL = 250000.0
# 29 档打滑 BRAKE_SLIP_SECONDS 秒 = 0.01% 寿命（开源同值 41.7 秒）。
BRAKE_SLIP_SECONDS = 41.7
# 每 41.7 秒打滑磨掉的寿命比例：<=24 档几乎不磨，25~29 档快速递增。
BRAKE_SLIP_RATIO_LOW = 0.000001
BRAKE_SLIP_RATIO = {
    25: 0.000025,
    26: 0.00005,
    27: 0.000075,
    28: 0.000095,
    29: 0.0001,
}
# 线载超过泄力这个倍率才算“线杯被拉得出线”（官服 1.04× 零磨损）。
BRAKE_SLIP_DEADBAND = 1.05
# 单条 17/9 最多折算的秒数（客户端约 0.1~0.6 秒一条；迟到上报不能记满整段）。
BRAKE_SLIP_MAX_TICK = 2.0
# 打滑开始的第一条 17/9 没有上一条间隔，按这个兜底秒数起算。
BRAKE_SLIP_FIRST_TICK = 0.3
# 14/7 状态对象里表示收线速度的字段（空闲 0.01，收线 1.1~1.2）。
REEL_SPEED_FIELD = "halihhfpmih"
# 低于该速度视为没有收线（抛竿准备/空闲）。
REEL_SPEED_MIN = 0.05

# 鱼竿 157：DTO 字段 -> 部件键。
ROD_FIELD_PARTS = {
    "ajkflmejnih": "rod.blank",
    "ofpkgghjmmf": "rod.handle",
    "ddbadcmdkcl": "rod.rings",
}
# 卷线器 149：DTO 字段 -> 部件键。
REEL_FIELD_PARTS = {
    "dlfjnokncfl": "reel.spool",
    "mlfjkaoicdn": "reel.brake",
    "fkmdfljgann": "reel.bearing",
    "mglgpmpeond": "reel.knobs",
    "fblnceginlm": "reel.oil",
    "oiaplokhcii": "reel.gear",
    "dfjpnambjcj": "reel.engine",
}

# 网络类型 -> 自身部件键（不带子对象的独立物品）。
SELF_PART = {
    131: "hook",    # 鱼钩（装钓组或拟饵上的独立实例）
    137: "leader",  # 前导线材料（class 13，钓组槽 150）
    138: "leader",  # 编织前导线（class 15）
    139: "leader",  # 钢丝前导线（class 15）
    140: "line",    # 主线（class 11）
}

NET_ROD = 157
NET_REEL = 149
NET_LURE = 141
NET_HOOK = 131
LURE_HOOKS_FIELD = "gpoaffnjbdo"

# 维修界面（21/2）返回部件的顺序，按官服 21/2 抓包排（竿坯、导环、手柄）。
# 卷线器不列 **摇柄（mglgpmpeond / reel.knobs）**：它没有耐久（LIMITS 里
# 是 None），维修界面显示它只会多出一行永远“损耗 0% / 无需维修”的干扰项。
ROD_REPAIR_ORDER = ("ajkflmejnih", "ddbadcmdkcl", "ofpkgghjmmf")
REEL_REPAIR_ORDER = ("dlfjnokncfl", "mlfjkaoicdn", "fkmdfljgann",
                     "fblnceginlm", "oiaplokhcii", "dfjpnambjcj")
# Workshop restriction confirmed by the user. Internal state-reset helpers
# remain available to offline tooling, but no paid repair may restore a blank.
# 2026-11-18 用户放开「通用杆胚」：杆坯可以**换**（swaps），仍然不能**修**
# （repairs）；竿坯折断后整根竿报废，换件也被拒绝（见 repair_and_swap_paid）。
NON_REPAIRABLE_PARTS = frozenset({"rod.blank"})

FIELD_COND = "nmidlgejlcp"
FIELD_GUID = "cahhdnicmbn"
# +0x60 是客户端详情页/维修界面显示的“损耗”（Wear / kItemDesc_Depreciation）：
# 1.0 = 全新、0.0 = 100% 磨损。官服 4/5 里同型号部件是 0.85/0.9/0.99 这类
# 固定值，正是“用过的装备”。只写 +0x4c 的话损耗百分比永远是 0%。
FIELD_WEAR = "hjilekjlgbk"
FIELD_KIND = "hgaijieklek"
KIND_BROKEN_FLAG = 0x80


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_wear(
            userid INTEGER NOT NULL,
            owner_guid BLOB NOT NULL,
            part TEXT NOT NULL,
            used REAL NOT NULL DEFAULT 0,
            broken INTEGER NOT NULL DEFAULT 0,
            at INTEGER NOT NULL,
            PRIMARY KEY(userid, owner_guid, part)
        )"""
    )
    # 一次性迁移标记表（各状态模块共用 accounts.db，用带前缀的 key 区分）。
    c.execute(
        """CREATE TABLE IF NOT EXISTS schema_meta(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )"""
    )
    # 摩擦片记录单位迁移（2026-11-15）：旧口径存线杯圈数（上限
    # 25,000,000 圈），新口径存磨损点（1 圈 = 0.01 点，上限 250,000 点）。
    # 只迁移一次，cond 百分比保持不变。
    if c.execute("SELECT 1 FROM schema_meta WHERE key='wear_brake_points_v1'"
                 ).fetchone() is None:
        c.execute("UPDATE item_wear SET used=used*? WHERE part='reel.brake'",
                  (BRAKE_PER_TURN,))
        c.execute("INSERT INTO schema_meta(key,value) "
                  "VALUES('wear_brake_points_v1','1')")


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "wear", _init_conn)


def limit_for(part: str) -> float | None:
    """部件键 -> 使用上限。拟饵内嵌钩按槽位命名，共用鱼钩的上限。"""
    if part.startswith("lure.hook."):
        return LIMITS["hook"]
    return LIMITS.get(part)


def wear_factor(part: str) -> float:
    """每次使用的耐久损耗系数（鱼钩特例见 WEAR_FACTOR）。"""
    if part.startswith("lure.hook."):
        return WEAR_FACTOR.get("hook", 1.0)
    return WEAR_FACTOR.get(part, 1.0)


def _guid(value) -> bytes | None:
    if isinstance(value, (bytes, bytearray)) and len(value) == 16:
        return bytes(value)
    return None


def _get(userid: int, owner_guid: bytes, part: str, *,
         connection: sqlite3.Connection | None = None) -> tuple[float, bool]:
    c = connection if connection is not None else conn()
    row = c.execute(
        "SELECT used,broken FROM item_wear "
        "WHERE userid=? AND owner_guid=? AND part=?",
        (int(userid), bytes(owner_guid), part),
    ).fetchone()
    if row is None:
        return 0.0, False
    return float(row["used"] or 0), bool(row["broken"])


def used(userid: int, owner_guid: bytes, part: str) -> float:
    return _get(userid, owner_guid, part)[0]


def is_broken(userid: int, owner_guid: bytes, part: str) -> bool:
    return _get(userid, owner_guid, part)[1]


def cond(userid: int, owner_guid: bytes, part: str, *,
         connection: sqlite3.Connection | None = None) -> float:
    """当前耐久（0..1）。不消耗的部件恒为 1.0（折断除外）。"""
    used_value, broken = _get(userid, owner_guid, part, connection=connection)
    if broken:
        return 0.0
    limit = limit_for(part)
    if not limit:
        return 1.0
    loss = used_value * wear_factor(part) / float(limit)
    return max(0.0, min(1.0, 1.0 - loss))


def _write(userid: int, owner_guid: bytes, part: str, used_value: float,
           broken: bool) -> None:
    with conn() as c:
        c.execute(
            """INSERT INTO item_wear(userid,owner_guid,part,used,broken,at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
                 used=excluded.used, broken=excluded.broken, at=excluded.at""",
            (int(userid), bytes(owner_guid), part, float(used_value),
             1 if broken else 0, int(time.time())),
        )


def tick(userid: int, owner_guid: bytes, part: str, amount: float = 1.0) -> float:
    """累计一次使用，返回新的耐久（0..1）。不消耗/已折断的部件直接返回。"""
    guid = _guid(owner_guid)
    known = part in LIMITS or part.startswith("lure.hook.")
    if guid is None or not known or amount <= 0:
        return 1.0
    limit = limit_for(part)
    used_value, broken = _get(userid, guid, part)
    if broken:
        return 0.0
    if not limit:
        # 不消耗的部件不建行，避免表里塞满无意义记录。
        return 1.0
    cap = float(limit) / max(wear_factor(part), 1e-12)
    used_value = min(cap, used_value + float(amount))
    _write(userid, guid, part, used_value, False)
    return max(0.0, min(1.0, 1.0 - used_value * wear_factor(part) / float(limit)))


def brake_slip_ratio(setting: int | None) -> float:
    """当前泄力档位下，每 BRAKE_SLIP_SECONDS 秒打滑磨掉的寿命比例。

    档位取 17/14 的线上值（0~29）。≤24 档几乎不磨；25~29 档按官方
    曲线递增；越界值按最近的边界档处理（<0 当 0，>29 当 29）。
    """
    try:
        d = int(setting or 0)
    except (TypeError, ValueError):
        d = 0
    if d < 0:
        d = 0
    if d <= 24:
        return BRAKE_SLIP_RATIO_LOW
    if d >= 29:
        return BRAKE_SLIP_RATIO[29]
    return BRAKE_SLIP_RATIO.get(d, BRAKE_SLIP_RATIO[29])


def brake_wear_points(seconds: float, setting: int | None) -> float:
    """把打滑秒数折算成摩擦片磨损点（总量 BRAKE_TOTAL）。"""
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return 0.0
    ratio = brake_slip_ratio(setting) * (float(seconds) / BRAKE_SLIP_SECONDS)
    return max(0.0, ratio * BRAKE_TOTAL)


def add_brake_slip(userid: int, owner_guid: bytes, seconds: float,
                   setting: int | None) -> float:
    """摩擦片按**出线打滑秒数**磨损，返回新的耐久（0..1）。

    只有线杯被鱼拉得出线（线载 > 泄力 × BRAKE_SLIP_DEADBAND）时调用；
    收线/空竿/挂底不调用，符合“线杯转动才减摩擦片”的口径。
    """
    points = brake_wear_points(seconds, setting)
    if points <= 0:
        return cond(userid, owner_guid, "reel.brake")
    return tick(userid, owner_guid, "reel.brake", points)


def add_brake_turns(userid: int, owner_guid: bytes, turns: float) -> float:
    """旧接口：按线杯转动圈数消耗（一圈 BRAKE_PER_TURN 点）。"""
    if turns <= 0:
        return 1.0
    return tick(userid, owner_guid, "reel.brake", float(turns) * BRAKE_PER_TURN)


def set_broken(userid: int, owner_guid: bytes, part: str,
               broken: bool = True) -> None:
    """标记/修复部件损坏。折断的竿坯耐久固定为 0。"""
    guid = _guid(owner_guid)
    if guid is None:
        return
    with dbutil.write_transaction(conn()) as c:
        row = c.execute("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part=?",
                        (int(userid), guid, part)).fetchone()
        used_value = float(row["used"] or 0) if row else 0.0
        was_broken = bool(row and row["broken"])
        counter = "broken_rods" if part == "rod.blank" else (
            "broken_reels" if part in REEL_FIELD_PARTS.values() else None)
        # A reel with several broken components is still one broken reel.
        existing_reel_damage = counter == "broken_reels" and c.execute(
            "SELECT 1 FROM item_wear WHERE userid=? AND owner_guid=? AND part LIKE 'reel.%' AND broken=1",
            (int(userid), guid)).fetchone() is not None
        limit = limit_for(part)
        if limit:
            cap = float(limit) / max(wear_factor(part), 1e-12)
            used_value = cap if broken else min(used_value, cap * (1 - 1e-6))
        c.execute("""INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,?,?)
            ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
            used=excluded.used,broken=excluded.broken,at=excluded.at""",
            (int(userid), guid, part, used_value, int(bool(broken)), int(time.time())))
        if broken and not was_broken and not existing_reel_damage and counter:
            # Standalone wear tools can operate without an account database.
            # Only authenticated player saves contribute personal statistics.
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone() \
                    and c.execute("SELECT 1 FROM accounts WHERE userid=?", (int(userid),)).fetchone():
                playerstats.record(userid, counter, uuid.uuid4().hex, connection=c)


def break_rod_blank(userid: int, rod_guid: bytes) -> None:
    """折断竿坯：之后 4/5、4/22、800 下发的竿坯耐久为 0 且带 0x80。"""
    set_broken(userid, rod_guid, "rod.blank", True)


def repair_gear(userid: int, owner_guid: bytes, part: str) -> None:
    """把某个部件完全修好（耐久 100%、清除折断标记）。"""
    guid = _guid(owner_guid)
    if guid is None or part not in LIMITS:
        return
    _write(userid, guid, part, 0.0, False)


def repair_paid(userid: int, owner_guid: bytes, parts: list[str], *,
                silver_cents: int, gold: int, use_gold: bool = False) -> bool:
    """Charge the quoted currency and repair selected parts atomically.

    The workshop caller holds the account operation lock, validates ownership
    and the item's actual parts, and calculates prices from its current DTO.
    This helper only persists that validated purchase; it sets no fee policy.
    A missing account or insufficient balance leaves all wear untouched.
    """
    from rf4state import accounts

    guid = _guid(owner_guid)
    if guid is None or not any(guid):
        raise ValueError("repair requires a valid item GUID")
    if (not isinstance(parts, list) or not parts
            or any(not isinstance(part, str) or part not in LIMITS for part in parts)
            or len(set(parts)) != len(parts)):
        raise ValueError("repair requires distinct known parts")
    if NON_REPAIRABLE_PARTS.intersection(parts):
        raise ValueError("rod blanks cannot be repaired")
    for amount in (silver_cents, gold):
        if type(amount) is not int or not 0 <= amount <= 0x7FFFFFFFFFFFFFFF:
            raise ValueError("repair prices must be non-negative int64 amounts")
    if type(use_gold) is not bool:
        raise ValueError("repair currency choice must be boolean")
    if os.path.normcase(os.path.abspath(accounts.DB)) != os.path.normcase(os.path.abspath(DB)):
        raise ValueError("repair wallet and wear must share one database")

    # Initialize both schemas before taking the business write lock. A cold
    # module connection must never try to initialize behind our own writer.
    accounts.conn()
    connection = conn()
    column, amount = ("gold", gold) if use_gold else ("money", silver_cents)
    with dbutil.write_transaction(connection):
        charged = connection.execute(
            f"UPDATE accounts SET {column}={column}-? WHERE userid=? AND {column}>=?",
            (amount, int(userid), amount),
        ).rowcount
        if charged != 1:
            return False
        now = int(time.time())
        for part in parts:
            connection.execute(
                """INSERT INTO item_wear(userid,owner_guid,part,used,broken,at)
                   VALUES(?,?,?,0,0,?)
                   ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
                     used=0, broken=0, at=excluded.at""",
                (int(userid), guid, part, now),
            )
    return True


def repair_and_swap_paid(userid: int, owner_guid: bytes, repairs: list[str],
                         swaps: dict[str, str], *, silver_cents: int,
                         gold: int, use_gold: bool = False) -> bool:
    """支付工作坊订单：维修若干部件 + 更换若干部件的型号，原子落库。

    ``repairs`` 是恢复 100% 的部件键（与 `repair_paid` 同规则）；
    ``swaps`` 是「部件键 -> 新件 systemId」，换件槽位清掉旧件磨损并写入
    `item_part_override`（下发时由 `items.apply_part_overrides` 覆盖型号）。
    扣款、清磨损、写覆盖在同一个事务里完成；余额不足时不改任何状态。

    竿坯（rod.blank）只换不修：它不在 ``repairs`` 里（`NON_REPAIRABLE_PARTS`），
    但允许出现在 ``swaps`` 里——2026-11-18 用户要求开放「通用杆胚」改装。
    竿坯一旦折断，整根竿报废，任何换件（含换杆胚）都被拒绝。
    """
    from rf4state import accounts, partoverride

    guid = _guid(owner_guid)
    if guid is None or not any(guid):
        raise ValueError("repair requires a valid item GUID")
    cleaned_repairs = list(dict.fromkeys(repairs or []))
    cleaned_swaps = {str(part): str(sid)
                     for part, sid in (swaps or {}).items() if part and sid}
    if not cleaned_repairs and not cleaned_swaps:
        raise ValueError("workshop order is empty")
    if set(cleaned_repairs) & set(cleaned_swaps):
        raise ValueError("repair and swap cannot target the same part")
    if (any(not isinstance(part, str) or part not in LIMITS
            for part in cleaned_repairs)
            or any(part not in LIMITS for part in cleaned_swaps)
            or len(set(cleaned_repairs)) != len(cleaned_repairs)):
        raise ValueError("workshop order requires distinct known parts")
    if NON_REPAIRABLE_PARTS.intersection(cleaned_repairs):
        raise ValueError("rod blanks cannot be repaired")
    # 断杆报废：竿坯折断后整根竿只能丢弃，不能再换任何部件（含换杆胚）。
    if is_broken(int(userid), guid, "rod.blank"):
        raise ValueError("a broken rod cannot be repaired or refitted")
    for amount in (silver_cents, gold):
        if type(amount) is not int or not 0 <= amount <= 0x7FFFFFFFFFFFFFFF:
            raise ValueError("repair prices must be non-negative int64 amounts")
    if type(use_gold) is not bool:
        raise ValueError("repair currency choice must be boolean")
    if (os.path.normcase(os.path.abspath(accounts.DB))
            != os.path.normcase(os.path.abspath(DB))):
        raise ValueError("repair wallet and wear must share one database")

    # 两张表都先初始化（不能在自己持有写锁时做 schema 迁移）。
    accounts.conn()
    connection = conn()
    partoverride.conn()
    column, amount = ("gold", gold) if use_gold else ("money", silver_cents)
    with dbutil.write_transaction(connection):
        charged = connection.execute(
            f"UPDATE accounts SET {column}={column}-? WHERE userid=? AND {column}>=?",
            (amount, int(userid), amount),
        ).rowcount
        if charged != 1:
            return False
        now = int(time.time())
        for part in cleaned_repairs:
            connection.execute(
                """INSERT INTO item_wear(userid,owner_guid,part,used,broken,at)
                   VALUES(?,?,?,0,0,?)
                   ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
                     used=0, broken=0, at=excluded.at""",
                (int(userid), guid, part, now),
            )
        for part in cleaned_swaps:
            connection.execute(
                """INSERT INTO item_wear(userid,owner_guid,part,used,broken,at)
                   VALUES(?,?,?,0,0,?)
                   ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
                     used=0, broken=0, at=excluded.at""",
                (int(userid), guid, part, now),
            )
        partoverride.set_many(int(userid), guid, cleaned_swaps,
                              connection=connection)
    return True


def transfer_hook(userid: int, source_guid: bytes, source_part: str,
                  target_guid: bytes, target_part: str, *,
                  keep_source: bool = False,
                  connection: sqlite3.Connection | None = None) -> None:
    """Move a hook's wear between its own GUID and an embedded lure slot.

    A new hook with no wear row clears the previous slot's damage. Both used
    wear and explicit breakage follow a removed hook back to the backpack.
    ``keep_source`` copies a single hook from a stack without changing the
    remaining hooks. A supplied inventory connection keeps this operation in
    the same transaction as the hook's location/count changes.
    """
    def hook_part(part: str) -> bool:
        if part == "hook":
            return True
        slot = part.removeprefix("lure.hook.")
        return part.startswith("lure.hook.") and slot.isdecimal()

    source = _guid(source_guid)
    target = _guid(target_guid)
    if source is None or target is None or not hook_part(source_part) or not hook_part(target_part):
        raise ValueError("hook wear transfer requires valid GUIDs and hook parts")
    if (source, source_part) == (target, target_part):
        return
    c = connection if connection is not None else conn()
    with dbutil.write_transaction(c):
        _init_conn(c)
        row = c.execute(
            "SELECT used,broken FROM item_wear "
            "WHERE userid=? AND owner_guid=? AND part=?",
            (int(userid), source, source_part),
        ).fetchone()
        if row is None:
            c.execute("DELETE FROM item_wear WHERE userid=? AND owner_guid=? AND part=?",
                      (int(userid), target, target_part))
        else:
            c.execute(
                """INSERT INTO item_wear(userid,owner_guid,part,used,broken,at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
                     used=excluded.used, broken=excluded.broken, at=excluded.at""",
                (int(userid), target, target_part, row["used"], row["broken"], int(time.time())),
            )
        if not keep_source:
            c.execute("DELETE FROM item_wear WHERE userid=? AND owner_guid=? AND part=?",
                      (int(userid), source, source_part))


def repair_all(userid: int, owner_guid: bytes) -> list[str]:
    """把某件装备的所有已记录部件全部修好，返回修过的部件列表。"""
    guid = _guid(owner_guid)
    if guid is None:
        return []
    parts = list(snapshot(userid, guid))
    for part in parts:
        repair_gear(userid, guid, part)
    return parts


def repair_rod_blank(userid: int, rod_guid: bytes) -> None:
    set_broken(userid, rod_guid, "rod.blank", False)


def snapshot(userid: int, owner_guid: bytes) -> dict[str, dict]:
    """某件装备的耐久快照，供调试接口/测试使用。"""
    guid = _guid(owner_guid)
    if guid is None:
        return {}
    with conn() as c:
        rows = c.execute(
            "SELECT part,used,broken FROM item_wear "
            "WHERE userid=? AND owner_guid=? ORDER BY part",
            (int(userid), guid),
        ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        part = str(row["part"])
        limit = limit_for(part)
        out[part] = {
            "used": float(row["used"] or 0),
            "limit": limit,
            "factor": wear_factor(part),
            "cond": cond(userid, guid, part),
            "broken": bool(row["broken"]),
        }
    return out


# ---------------------------------------------------------------------------
# DTO 注入
# ---------------------------------------------------------------------------

def _parts_of_object(lay, tid: int, fields: dict) -> list[tuple[str, dict]]:
    """列出一个物品元素里所有可磨损部件 -> [(部件键, 部件字段字典)]。"""
    out: list[tuple[str, dict]] = []
    mapping = ROD_FIELD_PARTS if tid == NET_ROD else (
        REEL_FIELD_PARTS if tid == NET_REEL else {})
    if mapping:
        for name, part in mapping.items():
            value = fields.get(name)
            sub = value.get("fields") if isinstance(value, dict) else None
            if isinstance(sub, dict):
                out.append((part, sub))
        return out
    if tid == NET_LURE:
        out.append(("lure.body", fields))
        hooks = fields.get(LURE_HOOKS_FIELD)
        items_list = hooks.get("items") if isinstance(hooks, dict) else None
        for slot, item in enumerate(items_list or []):
            sub = item.get("fields") if isinstance(item, dict) else None
            if isinstance(sub, dict) and item.get("type") == NET_HOOK:
                out.append((f"lure.hook.{slot}", sub))
        return out
    part = SELF_PART.get(tid)
    if part:
        out.append((part, fields))
    return out


def parts_in_element(element: bytes | None) -> list[str]:
    """元素里实际存在的可磨损部件键（不建表，不依赖账号）。"""
    if not element:
        return []
    from rf4server import dtomodel, items

    lay = items.layouts()
    if len(element) < 5 or element[0] != 0x01:
        return []
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None:
        return []
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
    except Exception:  # noqa: BLE001
        return []
    return [p for p, _f in _parts_of_object(lay, tid, fields)]


def repair_level(value: float) -> int:
    """部件状况等级（21/2 的 504.nmidlgejlcp）。

    官服抓包里 1.0 -> 5，0.9999963 -> 4：说明这是按状况分的整数档位，
    客户端用它在部件行显示「如新 / 轻度 / 中度 / 较大 / 严重」。
    """
    if value >= 0.99999:
        return 5
    if value >= 0.9:
        return 4
    if value >= 0.5:
        return 3
    if value >= 0.1:
        return 2
    return 1


def repair_parts(element: bytes | None) -> list[dict]:
    """21/2 用：列出元素里的真实部件（guid / 状况 / 档位）。

    504.cahhdnicmbn 必须与客户端当前物品对象里的嵌套子件 guid 一致，
    客户端才能按 guid 查到部件；拿官服别人的部件 guid 会让维修明细
    面板抛 NullReferenceException（无限转圈）。只处理鱼竿/卷线器：
    线、钩、前导、拟饵没有独立子件，工作坊也不列它们。
    """
    if not element or len(element) < 5 or element[0] != 0x01:
        return []
    from rf4server import dtomodel, items

    lay = items.layouts()
    tid = int.from_bytes(element[1:5], "little")
    if tid not in (NET_ROD, NET_REEL) or lay.get(tid) is None:
        return []
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
    except Exception:  # noqa: BLE001
        return []
    mapping = ROD_FIELD_PARTS if tid == NET_ROD else REEL_FIELD_PARTS
    order = ROD_REPAIR_ORDER if tid == NET_ROD else REEL_REPAIR_ORDER
    out: list[dict] = []
    by_index = items.def_index_map() if hasattr(items, "def_index_map") else {}
    for name in order:
        value = fields.get(name)
        sub = value.get("fields") if isinstance(value, dict) else None
        if not isinstance(sub, dict):
            continue
        guid = sub.get(FIELD_GUID)
        if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
            continue
        cond = sub.get(FIELD_COND)
        cond = float(cond) if isinstance(cond, (int, float)) else 1.0
        # 子件的定义下标 -> systemId（21/3 订单行里带的就是它）
        def_index = sub.get("iofbjlaadfg")
        system_id = None
        if isinstance(def_index, int):
            system_id = by_index.get(int(def_index))
        out.append({
            "field": name,
            "part": mapping.get(name, name),
            "guid": bytes(guid),
            "cond": max(0.0, min(1.0, cond)),
            "level": repair_level(cond),
            "system_id": system_id,
        })
    return out


def preview_repair(element: bytes, selected: list[str]) -> bytes:
    """Build the native 21/3 hypothetical item without changing saved wear.

    The client installs this reply in its comparison model, not its inventory.
    Keep every unselected part and all instance identities intact.
    """
    from rf4server import dtomodel, items

    if not element or len(element) < 5 or element[0] != 1:
        raise ValueError("invalid repair preview item")
    tid = int.from_bytes(element[1:5], "little")
    if tid not in (NET_ROD, NET_REEL) or NON_REPAIRABLE_PARTS.intersection(selected):
        raise ValueError("item or part cannot be repaired")
    lay = items.layouts()
    fields, end = dtomodel.decode_body(lay, tid, element, 5)
    if end != len(element):
        raise ValueError("invalid repair preview item boundary")
    fields.pop("_off", None)
    parts = _parts_of_object(lay, tid, fields)
    wanted = set(selected)
    if not wanted.issubset({key for key, _ in parts}):
        raise ValueError("repair preview part is absent")
    if not wanted:
        return element
    for key, sub in parts:
        if key in wanted:
            _set_condition(sub, 1.0)
    if tid == NET_REEL and parts:
        _set_condition(fields, min(float(sub.get(FIELD_COND, 1)) for _, sub in parts))
    return element[:5] + dtomodel.encode_body(lay, tid, fields)


def owner_condition(userid: int, owner_guid: bytes) -> float:
    """整件装备的状况（取最差部件）；没有耐久记录时按全新 1.0。"""
    snap = snapshot(userid, owner_guid)
    if not snap:
        return 1.0
    return min(float(row["cond"]) for row in snap.values())


def unusable_parts(userid: int, owner_guid: bytes) -> tuple[str, ...]:
    """已断裂或正常磨损耗尽的部件，供装配/抛竿检查使用。

    ``broken`` 列只表示一次性断裂；``tick`` 正常耗尽时该列仍为 0。
    两种情况都必须判为不可用，不能只检查 ``is_broken``。
    """
    return tuple(part for part, row in snapshot(userid, owner_guid).items()
                 if float(row["cond"]) <= 0.0)


def _set_condition(fields: dict, value: float) -> None:
    """同步耐久、损耗与损坏标志，保留物品的其它状态位。"""
    for name in (FIELD_COND, FIELD_WEAR):
        if name in fields:
            fields[name] = float(value)
    if FIELD_KIND in fields:
        kind = int(fields.get(FIELD_KIND) or 0)
        fields[FIELD_KIND] = ((kind | KIND_BROKEN_FLAG) if value <= 0.0
                              else (kind & ~KIND_BROKEN_FLAG))


def _inject_into(lay, tid: int, fields: dict, userid: int,
                 owner_guid: bytes, *, connection: sqlite3.Connection | None = None) -> None:
    parts = _parts_of_object(lay, tid, fields)
    conditions = []
    for part, sub in parts:
        value = (cond(userid, owner_guid, part) if connection is None
                 else cond(userid, owner_guid, part, connection=connection))
        conditions.append(value)
        _set_condition(sub, value)
    if tid == NET_ROD:
        # 竿坯折断后整根竿不可用。客户端判定“鱼竿损坏”除了看子件状态，
        # 详情页/快捷栏也会读竿自身（157）的耐久；跟着竿坯一起置 0 并打
        # 0x80，避免出现“竿坯断了但卡片还显示可用”。
        broken = (is_broken(userid, owner_guid, "rod.blank") if connection is None
                  else _get(userid, owner_guid, "rod.blank", connection=connection)[1])
        _set_condition(fields, 0.0 if broken else 1.0)
    elif tid == NET_REEL and conditions:
        # 客户端 fbankbpbdbf.nknmmbkjnmc@0x959000 对类别 6 直接读
        # 根 DTO 的 +0x4c，不会由嵌套零件重算。只改齿轮/轴承会使
        # 损坏的卷线器仍显示可用；维修时也须清掉旧根状态。与工作坊
        # owner_condition 一样取最差部件，只计本型号实际存在的部件。
        _set_condition(fields, min(conditions))


def inject(userid: int, owner_guid: bytes, element: bytes | None, *,
           connection: sqlite3.Connection | None = None) -> bytes | None:
    """把服务端保存的部件耐久写回一个物品元素（4/5、4/22、800 用）。

    只处理已知会磨损的物品类型（竿/轮/拟饵/钩/前导线），其它元素原样
    返回。``owner_guid`` 是顶层物品 guid；嵌套部件不按自己的 guid 存，
    因为 4/5 动态构造时会刷新子物品 guid（`items._refresh_guids`），
    按顶层 guid + 部件槽位才稳定。换钩事务可传入同一连接，让回执看见
    尚未提交的耐久转移，同时不会提交或结束调用者的事务。
    """
    guid = _guid(owner_guid)
    if not element or guid is None:
        return element
    from rf4server import dtomodel, items

    lay = items.layouts()
    if len(element) < 5 or element[0] != 0x01:
        return element
    tid = int.from_bytes(element[1:5], "little")
    if tid not in (NET_ROD, NET_REEL, NET_LURE, *SELF_PART.keys()):
        return element
    if lay.get(tid) is None:
        return element
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
        fields.pop("_off", None)
        _inject_into(lay, tid, fields, userid, guid, connection=connection)
        body = dtomodel.encode_body(lay, tid, fields)
    except Exception:  # noqa: BLE001
        return element
    return b"\x01" + tid.to_bytes(4, "little") + body


def owner_of_element(element: bytes | None) -> int | None:
    """元素自身的网络类型（调试用）。"""
    if not element or len(element) < 5 or element[0] != 0x01:
        return None
    return int.from_bytes(element[1:5], "little")


# ---------------------------------------------------------------------------
# 断裂（力度条满红）
# ---------------------------------------------------------------------------
#
# 客户端钓鱼时用 Unity 关节模拟鱼线受力（RigConnector 给每个关节写
# breakForce），**力度条/张力只存在于客户端本地**，14/7 每秒上报的
# 状态对象里没有张力字段（实测拉鱼时 compejeacgb/cnbagecphl/ikindpdnjjm
# 三个可疑字段都是 0），断线也不会发任何网络包。所以服务端只能用
# “客户端已上报的收线时长”近似满红：
#
#   收线累计 >= PULL_BREAK_SECONDS（默认 3 秒，即用户说的“满红 3 秒”）
#   且 该时长 × PULL_KG_PER_SEC >= 钓组里最弱一件的强度 -> 断裂最弱件
#
# 强度取物品元素自带的 `nlmnpekipjc`（kg）：主线 140/编织前导 138 在
# +0x84、钢丝/普通前导 137 在 +0x78、鱼钩 131 在 +0x78、卷线器 149 在
# +0x88、鱼竿 157 在 +0xac。这个字段是客户端详情页/物理共用的“强度”。

FIELD_STRENGTH = "nlmnpekipjc"

# 钓组里的五类受力件 -> 断裂时作废的部件键。
#   竿        整根竿的强度（客户端物理上限）-> 竿坯折断
#   卷线器    最大摩擦制动力 -> **主动齿轮崩齿**
#   主线      线材强度 -> 主线断
#   前导线    前导强度 -> 前导断
#   鱼钩      钩子强度 -> 钩断
#
# 轮的超载落点是主动齿轮（reel.gear）而不是摩擦片：摩擦片有自己的独立
# 消耗（14/7 按线杯圈数扣，玩家锁轮时不动、不锁时一直扣），再让它承担
# “最小拉力炸”会出现“没炸过也要修摩擦片”的混乱。主动齿轮属于机械件，
# 超载崩齿符合直觉（部件名：oiaplokhcii / type 610「主动齿轮」）。
GEAR_PARTS = {
    "rod": "rod.blank",
    "reel": "reel.gear",
    "line": "line",
    "leader": "leader",
    "hook": "hook",
    # 拟饵自带/玩家换上去的三本钩（嵌套在拟饵元素 gpoaffnjbdo 里）。
    # 断裂后只把该槽从拟饵上摘掉，拟饵保留。
    "lure_hook": "hook",
}


def element_strength(element: bytes | None) -> float | None:
    """物品元素自带的强度（`nlmnpekipjc`，kg）。取不到返回 None。"""
    if not element or len(element) < 5 or element[0] != 0x01:
        return None
    from rf4server import dtomodel, items

    lay = items.layouts()
    tid = int.from_bytes(element[1:5], "little")
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    except Exception:  # noqa: BLE001
        return None
    value = fields.get(FIELD_STRENGTH)
    if isinstance(value, (int, float)) and float(value) > 0:
        return float(value)
    return None


def pick_reported(entries, reported) -> tuple[float, bytes, str, str] | None:
    """按客户端 17/9 上报的断件 guid 选件。

    17/9 的参数是 `[竿 guid, 配件 guid, type23]`，第二个 guid 就是客户端
    本地物理判定的**断件**（`FishingSet.hmbjimllpme` 取阈值最小且掷中断裂
    的那件 → `bbpmdcodcee.hikfdalijmn(竿, 件, msg)`）。官服按它处置，
    不能自己另选最弱件：压杆（竿标称最弱但没受力）时客户端不会报竿，
    自己选最弱件就会把竿炸掉。

    `reported` 不在本钓组装配里（空/zero/已卸下/别人的件）时返回 None，
    由调用方回退。
    """
    if not isinstance(reported, (bytes, bytearray)) or len(reported) != 16:
        return None
    reported = bytes(reported)
    if reported == b"\x00" * 16:
        return None
    for kind, guid, strength in entries:
        if not isinstance(guid, (bytes, bytearray)) or bytes(guid) != reported:
            continue
        if not isinstance(strength, (int, float)) or strength <= 0:
            continue
        part = GEAR_PARTS.get(kind)
        if part is None:
            continue
        return (float(strength), reported, part, kind)
    return None


def pick_weakest(entries) -> tuple[float, bytes, str, str] | None:
    """从 [(kind, guid, strength), ...] 里挑强度最小的一件。

    返回 ``(strength, guid, part, kind)``；guid 缺失或强度无效的条目跳过。
    """
    best = None
    for kind, guid, strength in entries:
        if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
            continue
        if bytes(guid) == b"\x00" * 16:
            continue
        if not isinstance(strength, (int, float)) or strength <= 0:
            continue
        part = GEAR_PARTS.get(kind)
        if part is None:
            continue
        row = (float(strength), bytes(guid), part, kind)
        if best is None or row[0] < best[0]:
            best = row
    return best


def break_gear(userid: int, owner_guid: bytes, part: str) -> None:
    """把某件装备的部件一次性报废（耐久 0 + 状态位 0x80）。"""
    set_broken(userid, owner_guid, part, True)


def format_snapshot(userid: int, owner_guid: bytes) -> str:
    """调试接口用的可读快照。"""
    snap = snapshot(userid, owner_guid)
    if not snap:
        return f"{owner_guid.hex()}: (无记录)"
    lines = [owner_guid.hex()]
    for part in sorted(snap):
        row = snap[part]
        limit = row["limit"]
        limit_text = "-" if limit is None else f"{limit:g}"
        factor = float(row.get("factor") or 1.0)
        factor_text = "" if abs(factor - 1.0) < 1e-12 else f" x{factor:g}"
        lines.append(
            f"  {part:<14} cond={row['cond']:.6f} used={row['used']:g}/{limit_text}"
            f"{factor_text}" + (" BROKEN" if row["broken"] else "")
        )
    return "\n".join(lines)
