"""Account-scoped fishing-tour time and separately owned rental equipment.

The local policy is continuous elapsed time after first entry: 24 game minutes
per real minute. A purchased, unstarted tour does not expire. All mutations use
one accounts-database connection, including inventory and rig cleanup. Rental
history survives removal so replayed equipment GUIDs cannot become owned gear.

Rental lines use the same item category as purchased ones, so their quantity
field is a length in metres, not a stack count; delivery therefore writes the
factory length from ``data/line_defs.json``. Rental gear is reclaimed when the
player leaves its map and re-issued as fresh instances on every map entry
(durability, quantity and rig are reset to the preset). Other maps never
inherit an instance, matching the rule that tour tackle cannot leave the water
body.
"""

from __future__ import annotations

import json
import math
import operator
import os
import sqlite3
import time
import uuid

from rf4state import accounts, dbutil, equipment, inventory, rigs, wear

GAME_MINUTES_PER_REAL_MINUTE = 24

_LINE_LENGTHS: dict[str, int] | None = None
_LINE_LENGTHS_MTIME: float = 0.0


def _line_lengths() -> dict[str, int]:
    """租赁配发需要的出厂线长（米），按 mtime 热加载 ``data/line_defs.json``。

    协议层 ``items.line_spec`` 是真正的权威实现，但状态层不能反过来依赖
    它；这里只读同一份纯数据文件。数据库目录优先（线上把它和 data 放在
    一起），离线测试库在临时目录时回落到仓库的 data 目录。两者都没有就
    返回空字典，按原数量配发。
    """
    global _LINE_LENGTHS, _LINE_LENGTHS_MTIME
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(accounts.DB)), "line_defs.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "line_defs.json"),
    ]
    path = next((item for item in candidates if os.path.exists(item)), None)
    if path is None:
        _LINE_LENGTHS = {}
        return _LINE_LENGTHS
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _LINE_LENGTHS = {}
        return _LINE_LENGTHS
    if _LINE_LENGTHS is None or mtime != _LINE_LENGTHS_MTIME:
        try:
            raw = json.load(open(path, encoding="utf-8"))
            _LINE_LENGTHS = {
                str(k): int(v.get("m") or 0)
                for k, v in (raw.get("items") or {}).items()
            }
        except (OSError, ValueError):
            _LINE_LENGTHS = {}
        _LINE_LENGTHS_MTIME = mtime
    return _LINE_LENGTHS


def rental_count(item_id: str, count: int) -> int:
    """配发/补发时写进数量字段的真实值（鱼线 = 出厂米数）。"""
    meters = _line_lengths().get(item_id)
    return int(meters) if meters and meters > 0 else int(count)


def _init_conn(c: sqlite3.Connection) -> None:
    for module in (accounts, inventory, equipment, rigs, wear):
        module._init_conn(c)
    statements = """
        CREATE TABLE IF NOT EXISTS fishing_tours(
            userid INTEGER NOT NULL, place TEXT NOT NULL,
            grant_id TEXT NOT NULL, duration_game_minutes INTEGER NOT NULL,
            purchased_at REAL NOT NULL, started_at REAL, expires_at REAL,
            used_seconds REAL NOT NULL DEFAULT 0, tick_at REAL,
            currency TEXT NOT NULL, price INTEGER NOT NULL,
            purchase_count INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'purchase',
            preset_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY(userid,place)
        );
        CREATE TABLE IF NOT EXISTS fishing_tour_redemptions(
            userid INTEGER NOT NULL, ticket_guid BLOB NOT NULL,
            ticket_id TEXT NOT NULL, place TEXT NOT NULL,
            grant_id TEXT NOT NULL, redeemed_at REAL NOT NULL,
            PRIMARY KEY(userid,ticket_guid)
        );
        CREATE TABLE IF NOT EXISTS fishing_tour_assets(
            userid INTEGER NOT NULL, place TEXT NOT NULL,
            grant_id TEXT NOT NULL, slot TEXT NOT NULL,
            asset_guid BLOB NOT NULL, item_id TEXT NOT NULL,
            count INTEGER NOT NULL, created_at REAL NOT NULL,
            revoked_at REAL, root_slot TEXT NOT NULL,
            replaceable INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(userid,asset_guid)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tour_live_slot
            ON fishing_tour_assets(userid,grant_id,slot) WHERE revoked_at IS NULL;
        CREATE INDEX IF NOT EXISTS idx_tour_assets_place
            ON fishing_tour_assets(userid,place,revoked_at);
        CREATE TABLE IF NOT EXISTS fishing_tour_purchases(
            userid INTEGER NOT NULL, request_id TEXT NOT NULL,
            place TEXT NOT NULL, currency TEXT NOT NULL, price INTEGER NOT NULL,
            duration_game_minutes INTEGER NOT NULL, grant_id TEXT NOT NULL,
            purchased_at REAL NOT NULL, PRIMARY KEY(userid,request_id)
        );
    """
    for statement in statements.split(";"):
        if statement.strip():
            c.execute(statement)
    columns = {row[1] for row in c.execute("PRAGMA table_info(fishing_tours)")}
    for name, declaration in (("purchase_count", "INTEGER NOT NULL DEFAULT 0"),
                              ("source", "TEXT NOT NULL DEFAULT 'purchase'"),
                              ("used_seconds", "REAL NOT NULL DEFAULT 0"),
                              ("tick_at", "REAL")):
        if name not in columns:
            c.execute(f"ALTER TABLE fishing_tours ADD COLUMN {name} {declaration}")
    columns = {row[1] for row in c.execute("PRAGMA table_info(fishing_tour_assets)")}
    for name, declaration in (("root_slot", "TEXT NOT NULL DEFAULT ''"),
                              ("replaceable", "INTEGER NOT NULL DEFAULT 1"),
                              ("reclaimed_at", "REAL")):
        if name not in columns:
            c.execute(f"ALTER TABLE fishing_tour_assets ADD COLUMN {name} {declaration}")
    c.execute("UPDATE fishing_tour_assets SET root_slot=slot WHERE root_slot=''")
    _migrate_line_lengths(c)
    _migrate_boat_ticket(c)
    _ensure_boat_ticket_a(c)
    _migrate_online_clock(c)
    _migrate_entry_reset(c)


def _migrate_line_lengths(c: sqlite3.Connection) -> None:
    """把旧版本按“1 件”配发的租赁线改成出厂长度。

    修复前的配发把数量字段写成 1，客户端显示“长度 1 米”并立刻判定线已用完。
    只处理仍然在线、且库存数量 <= 1 的线，不会把断线后剩下的短线段续满。

    v1 在数据文件缺失时也写了标记，导致之后永远不会再修（用户实测仍然
    只有 1 米）；v2 重新扫一遍，并且只有真正读到长度表才写标记。
    """
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    key = "tour_line_length_v2"
    if c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone():
        return
    lengths = _line_lengths()
    if not lengths:
        return  # 下次连接时再试，不能把“没读到数据”当成修完。
    rows = c.execute(
        """SELECT a.userid,a.asset_guid,a.item_id,i.id AS inventory_id,i.count
           FROM fishing_tour_assets a
           JOIN inventory i ON i.userid=a.userid AND i.guid=a.asset_guid
                           AND i.item_id=a.item_id
           WHERE a.revoked_at IS NULL AND i.count<=1""").fetchall()
    fixed = 0
    for row in rows:
        meters = lengths.get(row["item_id"])
        if not meters or meters <= 1:
            continue
        c.execute("UPDATE inventory SET count=? WHERE id=?", (meters, row["inventory_id"]))
        c.execute("UPDATE fishing_tour_assets SET count=? WHERE userid=? AND asset_guid=?",
                  (meters, row["userid"], row["asset_guid"]))
        fixed += 1
    c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(fixed)))


def _migrate_online_clock(c: sqlite3.Connection) -> None:
    """把旧的“激活后连续墙钟到期”折算成在线累计秒。

    以前的 ``expires_at = started_at + 18000`` 在下线期间也计时；现在只累计
    玩家在线的时间。迁移时保留已经按墙钟消耗掉的部分，之后的离线时间不再
    计入。``tick_at`` 由会话第一次请求重置，避免把跨重启的间隔算进去。
    """
    key = "tour_online_clock_v1"
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    if c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone():
        return
    now = time.time()
    rows = c.execute(
        """SELECT userid,place,duration_game_minutes,started_at,expires_at
           FROM fishing_tours WHERE started_at IS NOT NULL""").fetchall()
    for row in rows:
        total = int(row["duration_game_minutes"]) * 60 / GAME_MINUTES_PER_REAL_MINUTE
        if row["expires_at"] is None:
            used = 0.0
        else:
            used = min(total, max(0.0, total - float(row["expires_at"]) + now))
        c.execute(
            "UPDATE fishing_tours SET used_seconds=?,tick_at=NULL WHERE userid=? AND place=?",
            (used, row["userid"], row["place"]))
    c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, "1"))


def _migrate_entry_reset(c: sqlite3.Connection) -> None:
    """把旧的「离图保留实例」账本作废，统一按每次进图重置处理。

    2026-11-15 上一版离图只收背包、回图用原 GUID 恢复耐久/钓组/余量；
    用户随后明确飞机票装备**进图后要重置到初始状态**。历史 ``reclaimed_at``
    行如果留着，回图会被旧逻辑恢复成半磨损实例，所以这里直接写
    ``revoked_at`` 作废；回图由 ``enter_in_transaction`` 重新配发新实例。
    """
    key = "tour_entry_reset_v1"
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    if c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone():
        return
    now = time.time()
    c.execute(
        """UPDATE fishing_tour_assets SET revoked_at=COALESCE(reclaimed_at,?)
           WHERE reclaimed_at IS NOT NULL AND revoked_at IS NULL""",
        (now,))
    c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, "1"))


def _ensure_boat_ticket_a(c: sqlite3.Connection) -> None:
    """给在途的挪威海旅行补一张 A 类租赁船票（B 票保留）。

    2026-11-15 用户实测：玩家在 A 类快艇旁按 E，``3/7`` 上报载具类型 2，
    服务端按船型过滤后只有 B 类租赁票 → 回占位票「买 A 类票」。旅行券含
    租船，两种船都要能上；新配发在 ``data/fishing_tours.json`` 同时给
    A/B 两张，旧批次在这里补 A。
    """
    key = "tour_boat_ticket_a_v1"
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    if c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone():
        return
    now = time.time()
    # 不要求 B 票此刻在背包：玩家可能正离开地图，票已被 reclaim 收回；
    # 只要批次还在有效期内，就补上 A 票账本行；回图重置时会按预设一起配发。
    rows = c.execute(
        """SELECT DISTINCT t.userid,t.grant_id FROM fishing_tours t
           JOIN fishing_tour_assets a ON a.userid=t.userid AND a.place=t.place
                                     AND a.grant_id=t.grant_id
           WHERE t.place='level_012_north_sea' AND t.started_at IS NOT NULL
             AND t.used_seconds<t.duration_game_minutes*?
             AND a.slot='boat_ticket' AND a.revoked_at IS NULL""",
        (60 / GAME_MINUTES_PER_REAL_MINUTE,)).fetchall()
    for row in rows:
        if c.execute("""SELECT 1 FROM fishing_tour_assets WHERE userid=? AND slot='boat_ticket_a'
                        AND revoked_at IS NULL""", (row["userid"],)).fetchone():
            continue
        guid = uuid.uuid4().bytes
        c.execute("""INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
                     VALUES(?,?,?,0,1,?)""",
                  (row["userid"], guid, "ticket_boat_norw_sea_a_120", int(now)))
        c.execute("""INSERT INTO fishing_tour_assets
                     (userid,place,grant_id,slot,asset_guid,item_id,count,created_at,root_slot)
                     VALUES(?,?,?,?,?,?,?,?,?)""",
                  (row["userid"], "level_012_north_sea", row["grant_id"], "boat_ticket_a",
                   guid, "ticket_boat_norw_sea_a_120", 1, now, "boat_ticket_a"))
    c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, "1"))


def _migrate_boat_ticket(c: sqlite3.Connection) -> None:
    """把旧配置里的 A 类票改成 B 类（同 guid），作为默认船票。"""
    key = "tour_boat_ticket_b_v1"
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    if c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone():
        return
    c.execute(
        """UPDATE fishing_tour_assets SET item_id='ticket_boat_norw_sea_b_120'
           WHERE place='level_012_north_sea' AND slot='boat_ticket'
             AND item_id='ticket_boat_norw_sea_a_120' AND revoked_at IS NULL""")
    c.execute(
        """UPDATE inventory SET item_id='ticket_boat_norw_sea_b_120'
           WHERE item_id='ticket_boat_norw_sea_a_120' AND guid IN (
               SELECT asset_guid FROM fishing_tour_assets
               WHERE place='level_012_north_sea' AND slot='boat_ticket'
                 AND item_id='ticket_boat_norw_sea_b_120' AND revoked_at IS NULL)""")
    c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, "1"))


def conn() -> sqlite3.Connection:
    return dbutil.cached(accounts.DB, "fishing_tours", _init_conn)


def _text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + " must be a non-empty string")
    return value.strip()


def _integer(value: int, label: str, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError(label + " must be an integer")
    try:
        result = operator.index(value)
    except TypeError as exc:
        raise ValueError(label + " must be an integer") from exc
    if not minimum <= result <= 0x7FFFFFFFFFFFFFFF:
        raise ValueError(label + " is out of range")
    return result


def _now(value: float | None) -> float:
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("now must be a finite non-negative timestamp")
    if not math.isfinite(value) or value < 0:
        raise ValueError("now must be a finite non-negative timestamp")
    return float(value)


def _duration(value: int) -> int:
    value = _integer(value, "duration_game_minutes", 1)
    if value > 0x7FFFFFFF:
        raise ValueError("duration exceeds protocol Int32")
    return value


def _specs(values) -> list[dict]:
    result, seen = [], set()
    for spec in values:
        slot = _text(spec["slot"], "slot")
        if slot in seen:
            raise ValueError("duplicate rental slot")
        seen.add(slot)
        result.append({"slot": slot, "item_id": _text(spec["item_id"], "item_id"),
                       "count": _integer(spec.get("count", 1), "count", 1)})
    return result


def _row(c, userid, place):
    return c.execute("SELECT * FROM fishing_tours WHERE userid=? AND place=?",
                     (userid, place)).fetchone()


def _total_seconds(duration_game_minutes: int) -> float:
    return int(duration_game_minutes) * 60 / GAME_MINUTES_PER_REAL_MINUTE


def _view(row, now: float) -> dict | None:
    if row is None:
        return None
    result = dict(row)
    duration = int(row["duration_game_minutes"])
    total = _total_seconds(duration)
    # 旅行时间只在会话内累计（``tick``）；used_seconds 是已消耗的现实秒，
    # 下线期间不变，所以这里不再用 expires_at 判断。
    used = max(0.0, float(row["used_seconds"] or 0.0))
    seconds = max(0.0, total - used)
    remaining = min(duration, math.ceil(seconds * GAME_MINUTES_PER_REAL_MINUTE / 60))
    status = "expired" if not remaining else "pending" if row["started_at"] is None else "active"
    result.update(status=status, active=status == "active", available=bool(remaining),
                  remaining_game_minutes=remaining, remaining_seconds=seconds)
    result.pop("preset_json", None)
    return result


def get_entitlement(userid: int, place: str, now: float | None = None) -> dict | None:
    return _view(_row(conn(), int(userid), _text(place, "place")), _now(now))


def active(userid: int, place: str, now: float | None = None) -> dict | None:
    """Return an available entitlement, including one awaiting its first entry."""
    result = get_entitlement(userid, place, now)
    return result if result and result["available"] else None


def list_entitlements(userid: int, now: float | None = None,
                      include_expired: bool = False) -> list[dict]:
    now = _now(now)
    rows = conn().execute("SELECT * FROM fishing_tours WHERE userid=? ORDER BY place",
                          (int(userid),)).fetchall()
    values = [_view(row, now) for row in rows]
    return [row for row in values if include_expired or row["available"]]


def begin_session(userid: int, now: float | None = None) -> None:
    """新会话开始时把计时锚点推到当前时刻，离线时间不计入。

    只重置 ``tick_at``，不改已消耗秒数。同账号多开时会互相把锚点往后推，
    最多少计两段会话之间的重叠时间，不会多扣。
    """
    now = _now(now)
    with dbutil.write_transaction(conn()) as c:
        c.execute("UPDATE fishing_tours SET tick_at=? WHERE userid=? AND started_at IS NOT NULL",
                  (now, int(userid)))


def tick(userid: int, now: float | None = None) -> None:
    """累计本会话已经在线的时间（``used_seconds``）。

    调用方按固定间隔（约 5 秒）执行。``tick_at`` 为空说明还没开始计时的
    未激活权益；已到期的记录不再累加。
    """
    userid, now = int(userid), _now(now)
    c = conn()
    rows = c.execute(
        """SELECT place,duration_game_minutes,used_seconds,tick_at
           FROM fishing_tours WHERE userid=? AND started_at IS NOT NULL""",
        (userid,)).fetchall()
    live = [row for row in rows
            if float(row["used_seconds"] or 0.0) < _total_seconds(row["duration_game_minutes"])]
    if not live:
        return
    with dbutil.write_transaction(c) as w:
        for row in live:
            base = row["tick_at"]
            if base is None:
                w.execute("UPDATE fishing_tours SET tick_at=? WHERE userid=? AND place=?",
                          (now, userid, row["place"]))
                continue
            delta = now - float(base)
            if delta <= 0:
                # 时钟回拨：保持锚点，避免把回拨的时间再扣一次。
                continue
            total = _total_seconds(row["duration_game_minutes"])
            used = min(total, float(row["used_seconds"] or 0.0) + delta)
            w.execute("UPDATE fishing_tours SET used_seconds=?,tick_at=? WHERE userid=? AND place=?",
                      (used, now, userid, row["place"]))


def _grant(c, userid, place, duration, currency, price, now, specs,
           purchase_count=0, source="purchase"):
    grant_id = uuid.uuid4().hex
    c.execute("""INSERT INTO fishing_tours
        (userid,place,grant_id,duration_game_minutes,purchased_at,started_at,expires_at,
         used_seconds,tick_at,currency,price,preset_json,purchase_count,source)
        VALUES(?,?,?,?,?,NULL,NULL,0,NULL,?,?,?,?,?)
        ON CONFLICT(userid,place) DO UPDATE SET grant_id=excluded.grant_id,
        duration_game_minutes=excluded.duration_game_minutes,purchased_at=excluded.purchased_at,
        started_at=NULL,expires_at=NULL,used_seconds=0,tick_at=NULL,
        currency=excluded.currency,price=excluded.price,
        preset_json=excluded.preset_json,purchase_count=excluded.purchase_count,source=excluded.source""",
        (userid, place, grant_id, duration, now, currency, price, json.dumps(specs), purchase_count, source))
    return _view(_row(c, userid, place), now)


def purchase(userid: int, place: str, price: int, currency: str,
             duration_game_minutes: int, now: float | None = None, *, asset_specs=(),
             request_id: str | None = None) -> dict:
    """Purchase/extend up to three times; a stable request ID deduplicates retries.

    A new request without an ID is a new purchase, as on the client's Extend
    Voucher button. The handler must reuse its transport request identity on
    retry, never derive it only from place/price (which would block renewals).
    """
    userid, place = int(userid), _text(place, "place")
    price = _integer(price, "price")
    duration = _duration(duration_game_minutes)
    column, now, specs = accounts._currency_column(currency), _now(now), _specs(asset_specs)
    if request_id is not None:
        request_id = _text(request_id, "request_id")
        if len(request_id) > 256:
            raise ValueError("request_id is too long")
    with dbutil.write_transaction(conn()) as c:
        account = c.execute(f"SELECT {column} FROM accounts WHERE userid=?", (userid,)).fetchone()
        balance = int(account[column]) if account else 0
        base = dict(allowed=False, charged=0, balance=balance, place=place, currency=currency)
        if account is None:
            return dict(base, reason="account_missing")
        current = _view(_row(c, userid, place), now)
        if request_id is not None:
            old = c.execute("SELECT * FROM fishing_tour_purchases WHERE userid=? AND request_id=?",
                             (userid, request_id)).fetchone()
            if old:
                same = (old["place"], old["currency"], old["price"], old["duration_game_minutes"]) == (
                    place, currency, price, duration)
                return {**(current or {}), **base, "allowed": same,
                        "reason": "already_purchased" if same else "request_mismatch"}
        count = current["purchase_count"] if current else 0
        if count >= 3:
            return {**(current or {}), **base, "reason": "limit_exceeded"}
        if balance < price:
            return dict(base, reason="insufficient_funds")
        if current and current["available"] and current["duration_game_minutes"] + duration > 0x7FFFFFFF:
            return dict(base, reason="duration_overflow")
        cleanup = _expire(c, userid, now, place)
        c.execute(f"UPDATE accounts SET {column}={column}-? WHERE userid=?", (price, userid))
        if current and current["available"]:
            c.execute("""UPDATE fishing_tours SET duration_game_minutes=duration_game_minutes+?,
                expires_at=CASE WHEN expires_at IS NULL THEN NULL ELSE expires_at+? END,
                purchase_count=purchase_count+1,currency=?,price=?,source='purchase'
                WHERE userid=? AND place=?""",
                (duration, duration*60/GAME_MINUTES_PER_REAL_MINUTE, currency, price, userid, place))
            result = _view(_row(c, userid, place), now)
        else:
            result = _grant(c, userid, place, duration, currency, price, now, specs, count+1)
        if request_id is not None:
            c.execute("INSERT INTO fishing_tour_purchases VALUES(?,?,?,?,?,?,?,?)",
                      (userid, request_id, place, currency, price, duration, result["grant_id"], now))
        return {**result, **base, "allowed": True,
                "reason": "extended" if current and current["available"] else "purchased", "charged": price,
                "balance": balance-price, **cleanup}


def redeem(userid: int, ticket_guid: bytes, place: str, duration_game_minutes: int,
           ticket_id: str, now: float | None = None, *, asset_specs=()) -> dict:
    """Consume exactly the configured tour coupon once, including after expiry.

    ``ticket_id`` is the handler's verified whitelist value for ``place``. It
    must never be copied from the incoming item ID without checking that map.
    """
    if not isinstance(ticket_guid, (bytes, bytearray)) or len(ticket_guid) != 16:
        raise ValueError("ticket_guid must be 16 bytes")
    userid, place = int(userid), _text(place, "place")
    ticket_id, ticket_guid = _text(ticket_id, "ticket_id"), bytes(ticket_guid)
    duration, now = _duration(duration_game_minutes), _now(now)
    specs = _specs(asset_specs)
    with dbutil.write_transaction(conn()) as c:
        base = dict(allowed=False, charged=0, place=place, ticket_guid=ticket_guid,
                    ticket_consumed=False)
        if not c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone():
            return dict(base, reason="account_missing")
        old = c.execute("SELECT * FROM fishing_tour_redemptions WHERE userid=? AND ticket_guid=?",
                         (userid, ticket_guid)).fetchone()
        current = _view(_row(c, userid, place), now)
        if old is not None:
            same = old["place"] == place and old["ticket_id"] == ticket_id
            return {**(current or {}), **base, "allowed": bool(same),
                    "reason": "already_redeemed" if same else "ticket_mismatch"}
        ticket = c.execute("SELECT id,item_id,count,used_at FROM inventory WHERE userid=? AND guid=?",
                            (userid, ticket_guid)).fetchone()
        if ticket is None or ticket["item_id"] != ticket_id or ticket["count"] < 1:
            return dict(base, reason="ticket_missing" if ticket is None else "ticket_mismatch")
        if ticket["used_at"]:
            return dict(base, reason="ticket_used")
        # A coupon is one unique instance; reject corrupt stacked coupon rows.
        if ticket["count"] != 1:
            return dict(base, reason="ticket_mismatch")
        if current and current["available"] and current["duration_game_minutes"] + duration > 0x7FFFFFFF:
            return dict(base, reason="duration_overflow")
        cleanup = _expire(c, userid, now, place)
        c.execute("DELETE FROM inventory WHERE id=?", (ticket["id"],))
        inventory._delete_metadata(c, userid, ticket_guid)
        if current and current["available"]:
            # Local coupon policy: extend an existing tour without consuming
            # one of the three paid purchases. The GUID ledger still dedupes.
            c.execute("""UPDATE fishing_tours SET duration_game_minutes=duration_game_minutes+?,
                expires_at=CASE WHEN expires_at IS NULL THEN NULL ELSE expires_at+? END,
                source='coupon' WHERE userid=? AND place=?""",
                (duration, duration*60/GAME_MINUTES_PER_REAL_MINUTE, userid, place))
            result = _view(_row(c, userid, place), now)
        else:
            result = _grant(c, userid, place, duration, "coupon", 0, now, specs,
                            current["purchase_count"] if current else 0, "coupon")
        c.execute("INSERT INTO fishing_tour_redemptions VALUES(?,?,?,?,?,?)",
                  (userid, ticket_guid, ticket_id, place, result["grant_id"], now))
        return {**result, **base, "allowed": True, "reason": "redeemed",
                "ticket_consumed": True, **cleanup}


def grant_assets(c: sqlite3.Connection, userid: int, place: str, asset_specs,
                 now: float | None = None) -> list[dict]:
    """Create independent rental slots inside the caller's existing transaction.

    Item IDs and quantities must come from a server-side preset. Existing slots
    are never topped up or duplicated by a replay; replacement is separate.
    """
    if not c.in_transaction:
        raise ValueError("grant_assets requires an existing write transaction")
    userid, place, now = int(userid), _text(place, "place"), _now(now)
    specs = _specs(asset_specs)
    current = _view(_row(c, userid, place), now)
    if not current or not current["active"]:
        raise ValueError("rental equipment requires an active tour")
    added = []
    for spec in specs:
        old = c.execute("""SELECT 1 FROM fishing_tour_assets WHERE userid=? AND grant_id=?
                           AND slot=? AND revoked_at IS NULL""",
                        (userid, current["grant_id"], spec["slot"])).fetchone()
        if old:
            continue
        guid = uuid.uuid4().bytes
        # 鱼线的数量字段是长度（米），必须按出厂长度配发，不能写配置里的件数。
        count = rental_count(spec["item_id"], spec["count"])
        c.execute("""INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
                     VALUES(?,?,?,0,?,?)""", (userid, guid, spec["item_id"], count, int(now)))
        c.execute("""INSERT INTO fishing_tour_assets
                     (userid,place,grant_id,slot,asset_guid,item_id,count,created_at,root_slot)
                     VALUES(?,?,?,?,?,?,?,?,?)""",
                  (userid, place, current["grant_id"], spec["slot"], guid,
                   spec["item_id"], count, now, spec["slot"]))
        added.append({**spec, "count": count, "guid": guid,
                      "grant_id": current["grant_id"], "place": place})
    return added


def enter(userid: int, place: str, now: float | None = None, *, asset_specs=()) -> dict:
    with dbutil.write_transaction(conn()) as c:
        return enter_in_transaction(c, userid, place, now, asset_specs=asset_specs)


def enter_in_transaction(c: sqlite3.Connection, userid: int, place: str,
                         now: float | None = None, *, asset_specs=()) -> dict:
    """Activate and deliver inside the same transaction as last-place changes."""
    if not c.in_transaction:
        raise ValueError("tour entry requires an existing write transaction")
    userid, place, now = int(userid), _text(place, "place"), _now(now)
    specs = _specs(asset_specs)
    row = _row(c, userid, place)
    current = _view(row, now)
    if not current or not current["available"]:
        return dict(allowed=False, reason="tour_expired" if current else "tour_missing", place=place)
    first = row["started_at"] is None
    if first:
        expires = now + _total_seconds(row["duration_game_minutes"])
        # used_seconds 从 0 开始；tick_at 从这里开始累计本会话在线时间。
        c.execute("""UPDATE fishing_tours
                     SET started_at=?,expires_at=?,used_seconds=0,tick_at=?
                     WHERE userid=? AND place=?""",
                  (now, expires, now, userid, place))
    preset = json.loads(row["preset_json"])
    if first and specs:
        preset = specs
        c.execute("UPDATE fishing_tours SET preset_json=? WHERE userid=? AND place=?",
                  (json.dumps(specs), userid, place))
    updates = ({"added": grant_assets(c, userid, place, preset, now),
                "removed_guids": [], "changed_rods": []} if first
               else _reset_assets(c, userid, place, now, preset))
    return {**_view(_row(c, userid, place), now), **updates, "allowed": True,
            "reason": "started" if first else "already_active"}


def _reset_assets(c, userid, place, now, specs):
    """每次进图重置租赁装备：作废旧实例后再按预设配发全新实例。

    旧实现只在装备丢失/损坏时补发，完好的竿会带着上次的耐久、数量和
    钓组继续用。玩家口径（2026-11-15）：飞机票装备进图后必须回到初始
    状态，所以这里无条件收回当前批次的全部实例（``_remove_assets`` 同时
    清理耐久、装备槽、手持和所有钓组引用），再让 ``grant_assets`` 产生
    新 GUID。玩家自购装备不受影响；装在自购竿上的租赁配件会被摘掉。
    """
    current = _view(_row(c, userid, place), now)
    if not current or not current["active"]:
        return {"added": [], "removed_guids": [], "changed_rods": []}
    rows = c.execute(
        """SELECT * FROM fishing_tour_assets
           WHERE userid=? AND place=? AND revoked_at IS NULL""",
        (userid, place)).fetchall()
    removed = (_remove_assets(c, userid, rows, now) if rows
               else {"removed_guids": [], "changed_rods": []})
    added = grant_assets(c, userid, place, specs, now)
    return {"added": added, "removed_guids": removed["removed_guids"],
            "changed_rods": removed["changed_rods"]}


def rental_guids(userid: int, *, include_revoked: bool = True) -> set[bytes]:
    sql = "SELECT asset_guid FROM fishing_tour_assets WHERE userid=?"
    if not include_revoked:
        sql += " AND revoked_at IS NULL"
    return {bytes(row[0]) for row in conn().execute(sql, (int(userid),))}


def is_rental(userid: int, guid: bytes) -> bool:
    return bool(conn().execute("SELECT 1 FROM fishing_tour_assets WHERE userid=? AND asset_guid=?",
                               (int(userid), bytes(guid))).fetchone())


def usage_exempt_guids(userid: int, now: float | None = None) -> set[bytes]:
    """Live Copper Lake / Norwegian Sea rentals may bypass use requirements.

    Historical rental provenance remains separate: revoked, missing, replaced
    or expired instances must not acquire an exemption from their old ledger
    entry. Check the deadline directly, even before periodic expiry cleanup.
    Split components retain their own rental GUID and are checked identically.
    Boat tickets keep their existing activation/rental flags, not a gear bypass.
    Rental lures cannot be customized by current handlers; legacy nonempty
    hook overrides must not let owned hooks inherit a lure/rod-wide exemption.
    """
    instant = _now(now)
    rows = conn().execute(
        """SELECT a.asset_guid FROM fishing_tour_assets a
           JOIN fishing_tours t ON t.userid=a.userid AND t.place=a.place
                               AND t.grant_id=a.grant_id
           JOIN inventory i ON i.userid=a.userid AND i.guid=a.asset_guid
                           AND i.item_id=a.item_id
           WHERE a.userid=? AND a.place IN (?,?) AND a.revoked_at IS NULL
             AND a.root_slot<>'boat_ticket' AND a.item_id NOT GLOB 'ticket_*'
             AND t.started_at IS NOT NULL AND t.started_at<=?
             AND t.used_seconds < t.duration_game_minutes * ? AND i.count>0
             AND NOT EXISTS (
                 SELECT 1 FROM lure_hooks h
                 WHERE h.userid=a.userid AND h.lure_guid=a.asset_guid
                   AND length(h.hook_guid)=16 AND h.hook_item<>'')""",
        (int(userid), "level_018_moskitnoe", "level_012_north_sea", instant,
         60 / GAME_MINUTES_PER_REAL_MINUTE),
    )
    return {bytes(row[0]) for row in rows}


def asset_rows(userid: int, place: str, *, include_revoked: bool = False) -> list[dict]:
    sql = "SELECT * FROM fishing_tour_assets WHERE userid=? AND place=?"
    if not include_revoked:
        sql += " AND revoked_at IS NULL"
    return [dict(row) for row in conn().execute(sql + " ORDER BY slot,created_at",
                                               (int(userid), _text(place, "place")))]


def _remove_assets(c, userid, rows, now, *, retained_roots=frozenset(), revoke=True):
    removed = {bytes(row["asset_guid"]) for row in rows}
    changed = set()
    for guid in removed:
        c.execute("DELETE FROM inventory WHERE userid=? AND guid=?", (userid, guid))
        inventory._delete_metadata(c, userid, guid)
        c.execute("DELETE FROM item_wear WHERE userid=? AND owner_guid=?", (userid, guid))
        c.execute("UPDATE equipment_slots SET guid=NULL,at=? WHERE userid=? AND guid=?",
                  (int(now), userid, guid))
        c.execute("DELETE FROM held_rod WHERE userid=? AND guid=?", (userid, guid))
        c.execute("DELETE FROM rod_rigs WHERE userid=? AND rod_guid=?", (userid, guid))
        # A rental hook may have been installed on an independently owned lure.
        c.execute("UPDATE lure_hooks SET hook_guid=?,hook_item='',at=? WHERE userid=? AND hook_guid=?",
                  (b"", int(now), userid, guid))
        if revoke and guid not in retained_roots:
            c.execute("UPDATE fishing_tour_assets SET revoked_at=? WHERE userid=? AND asset_guid=?",
                      (now, userid, guid))
    hexes = {guid.hex() for guid in removed}
    for row in c.execute("SELECT * FROM rod_rigs WHERE userid=?", (userid,)).fetchall():
        try:
            comps, extra = json.loads(row["comps"]), json.loads(row["extra"])
        except (ValueError, TypeError):
            # Legacy unreadable rigs must not prevent expired equipment from
            # being reclaimed; the existing rig loader also ignores bad JSON.
            continue
        if not isinstance(comps, list) or not isinstance(extra, dict):
            continue
        kept = [part for part in comps if not (isinstance(part, (list, tuple))
                and len(part) >= 2 and isinstance(part[1], str) and part[1] in hexes)]
        dirty = len(kept) != len(comps)
        for key in rigs.GUID_EXTRA_KEYS:
            if isinstance(extra.get(key), str) and extra[key] in hexes:
                extra[key], dirty = None, True
        if dirty:
            c.execute("UPDATE rod_rigs SET comps=?,extra=?,at=? WHERE userid=? AND rod_guid=?",
                      (json.dumps(kept), json.dumps(extra), int(now), userid, row["rod_guid"]))
            changed.add(bytes(row["rod_guid"]))
    if removed:
        rigs._version += 1  # Invalidate handler parent-GUID caches after direct SQL cleanup.
    return {"removed_guids": sorted(removed), "changed_rods": sorted(changed)}


def _expire(c, userid, now, place=None):
    query = """SELECT a.* FROM fishing_tour_assets a JOIN fishing_tours t
        ON a.userid=t.userid AND a.place=t.place AND a.grant_id=t.grant_id
        WHERE a.userid=? AND a.revoked_at IS NULL AND t.started_at IS NOT NULL
        AND t.used_seconds>=t.duration_game_minutes*?"""
    params = [userid, 60 / GAME_MINUTES_PER_REAL_MINUTE]
    if place is not None:
        query += " AND a.place=?"
        params.append(place)
    return _remove_assets(c, userid, c.execute(query, params).fetchall(), now)


def expire(userid: int, now: float | None = None) -> dict:
    userid, now = int(userid), _now(now)
    c = conn()
    # 大多数请求没有到期记录，避免每 5 秒开一次写事务。
    overdue = c.execute(
        """SELECT 1 FROM fishing_tours WHERE userid=? AND started_at IS NOT NULL
           AND used_seconds>=duration_game_minutes*? LIMIT 1""",
        (userid, 60 / GAME_MINUTES_PER_REAL_MINUTE)).fetchone()
    if not overdue:
        return {"removed_guids": [], "changed_rods": []}
    with dbutil.write_transaction(c) as w:
        return _expire(w, userid, now)


def reclaim_in_transaction(c, userid: int, place: str, now: float | None = None) -> dict:
    """收回离开水域的租赁装备（实例作废，回图重新配发）。

    玩家口径（2026-11-15）：飞机票装备出图后消失、回图重新出现，并且
    每次进图都重置到初始状态。因此离图不再保留实例：删除背包行、耐久、
    装备槽/手持引用和钓组引用，并写 ``revoked_at``。旧 GUID 仍留在账本里
    作为历史，防止重放后变成自购装备；回图由 ``enter_in_transaction``
    按预设重新配发新 GUID，``equip_rentals`` 重新装配出厂钓组。
    """
    if not c.in_transaction:
        raise ValueError("tour reclaim requires an existing write transaction")
    userid, place, now = int(userid), _text(place, "place"), _now(now)
    rows = c.execute(
        """SELECT a.* FROM fishing_tour_assets a
           JOIN fishing_tours t ON t.userid=a.userid AND t.place=a.place
                               AND t.grant_id=a.grant_id
           WHERE a.userid=? AND a.place=? AND a.revoked_at IS NULL
             AND t.started_at IS NOT NULL
             AND t.used_seconds<t.duration_game_minutes*?""",
        (userid, place, 60 / GAME_MINUTES_PER_REAL_MINUTE)).fetchall()
    if not rows:
        return {"removed_guids": [], "changed_rods": []}
    return _remove_assets(c, userid, rows, now)


def replace_missing(userid: int, place: str, now: float | None = None) -> dict:
    """Replace only missing/broken preset assets; ordinary wear is retained."""
    userid, place, now = int(userid), _text(place, "place"), _now(now)
    with dbutil.write_transaction(conn()) as c:
        return _replace_missing(c, userid, place, now)


def _replace_missing(c, userid, place, now):
    current = _view(_row(c, userid, place), now)
    if not current or not current["active"]:
        return dict(allowed=False, reason="tour_inactive", added=[], removed_guids=[], changed_rods=[])
    rows = c.execute("""SELECT a.* FROM fishing_tour_assets a WHERE userid=? AND grant_id=?
            AND revoked_at IS NULL AND replaceable=1 AND (NOT EXISTS(
                SELECT 1 FROM inventory i WHERE i.userid=a.userid AND i.guid=a.asset_guid AND i.count>0)
                OR EXISTS(SELECT 1 FROM item_wear w WHERE w.userid=a.userid
                          AND w.owner_guid=a.asset_guid AND w.broken<>0))""",
                     (userid, current["grant_id"])).fetchall()
    # Healthy split parts can be mounted on other rods. Keep them and refill
    # only the missing quantity, instead of removing working tackle elsewhere.
    # A replaceable row's count retains its original quota, even when a refill
    # delivers a smaller stack; inventory.count records the actual stack size.
    cleanup_rows, specs, quotas, retained_roots = [], [], {}, set()
    for row in rows:
        children = c.execute("""SELECT a.*,i.count AS inventory_count,
            EXISTS(SELECT 1 FROM item_wear w WHERE w.userid=a.userid
                   AND w.owner_guid=a.asset_guid AND w.broken<>0) AS broken
            FROM fishing_tour_assets a LEFT JOIN inventory i
                ON i.userid=a.userid AND i.guid=a.asset_guid AND i.item_id=a.item_id
            WHERE a.userid=? AND a.grant_id=? AND a.root_slot=?
                  AND a.revoked_at IS NULL AND a.replaceable=0""",
            (userid, current["grant_id"], row["root_slot"])).fetchall()
        healthy_count = 0
        for child in children:
            quantity = int(child["inventory_count"] or 0)
            if quantity > 0 and not child["broken"]:
                healthy_count += quantity
            else:
                cleanup_rows.append(child)
        needed = max(0, int(row["count"]) - healthy_count)
        root_inventory = c.execute("SELECT 1 FROM inventory WHERE userid=? AND guid=?",
                                   (userid, row["asset_guid"])).fetchone()
        if needed:
            cleanup_rows.append(row)
            quotas[row["slot"]] = int(row["count"])
            specs.append({"slot": row["slot"], "item_id": row["item_id"], "count": needed})
        elif root_inventory is not None:
            # All usable units are in children. Remove a broken root, but keep
            # its empty refill slot so later consumption can restore the deficit.
            cleanup_rows.append(row)
            retained_roots.add(bytes(row["asset_guid"]))
        # An already missing root with no deficit stays as an empty refill slot.
    cleanup = _remove_assets(c, userid, cleanup_rows, now, retained_roots=retained_roots)
    added = grant_assets(c, userid, place, specs, now)
    for asset in added:
        c.execute("UPDATE fishing_tour_assets SET count=? WHERE userid=? AND asset_guid=?",
                  (quotas[asset["slot"]], userid, asset["guid"]))
    return dict(allowed=True, reason="replaced", added=added, **cleanup)
