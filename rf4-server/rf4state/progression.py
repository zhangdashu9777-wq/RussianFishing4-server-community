"""Persistent catch XP ledger and player progression in accounts.DB.

Award at landing, before the player's keep/release choice; selling a fish never
awards XP. The caller validates the catch and supplies its stable server GUID.
The ledger and account update commit in one SQLite transaction. Replays,
parallel requests and restarts cannot award a second time for that GUID.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from rf4server import experience
from rf4state import accounts, dbutil, playerstats


_online_lock = threading.RLock()
_online: dict[tuple[str, int], dict] = {}
# 欢乐时光时长：激活后按现实墙钟计，最长 24 小时且不跨 UTC 日界线
# （每天 00:00 UTC = 北京 08:00 刷新，属新的一天就回到「就绪」）；官服文案是
# 「一个现实小时」；可用 RF4_HAPPY_HOUR_SECONDS 覆盖以便调试。
try:
    HAPPY_HOUR_SECONDS = max(1, int(os.environ.get("RF4_HAPPY_HOUR_SECONDS", "86400")))
except ValueError:
    HAPPY_HOUR_SECONDS = 24 * 3600


def _init_conn(c: sqlite3.Connection) -> None:
    from rf4server import drinkxp
    drinkxp.schema(c)
    accounts._init_conn(c)
    playerstats._schema(c)
    from rf4state import boattickets
    boattickets.schema(c)
    c.execute("""CREATE TABLE IF NOT EXISTS catch_xp_awards(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        species TEXT NOT NULL,
        weight_g INTEGER NOT NULL,
        xp INTEGER NOT NULL,
        total_after INTEGER NOT NULL,
        level_after INTEGER NOT NULL,
        breakdown_json TEXT NOT NULL,
        place TEXT,
        awarded_at INTEGER NOT NULL,
        PRIMARY KEY(userid, guid)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS xp_entitlements(
        userid INTEGER PRIMARY KEY,
        premium_until INTEGER NOT NULL DEFAULT 0,
        happy_hour_until INTEGER NOT NULL DEFAULT 0
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS xp_happy_hour(
        userid INTEGER NOT NULL,
        utc_day INTEGER NOT NULL,
        activated INTEGER NOT NULL DEFAULT 0,
        used_seconds INTEGER NOT NULL DEFAULT 0,
        activated_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(userid, utc_day)
    )""")
    columns = [row[1] for row in c.execute("PRAGMA table_info(xp_happy_hour)")]
    if "activated_at" not in columns:
        c.execute("ALTER TABLE xp_happy_hour ADD COLUMN activated_at INTEGER NOT NULL DEFAULT 0")


def conn() -> sqlite3.Connection:
    # Resolve dynamically: test databases and configured account paths stay in
    # the same file instead of silently writing to a module-level DB constant.
    return dbutil.cached(accounts.DB, "progression", _init_conn)


def _guid(value: bytes) -> bytes:
    if not isinstance(value, (bytes, bytearray)) or len(value) != 16 or not any(value):
        raise ValueError("catch GUID must contain 16 nonzero-total bytes")
    return bytes(value)


def _time(now: int | None) -> int:
    return experience._integer(int(time.time()) if now is None else now, "server time")


def _online_key(userid: int) -> tuple[str, int]:
    return os.path.abspath(accounts.DB), int(userid)


def _hh_start(c, userid: int, row, now: int) -> int:
    """Anchor legacy remaining time once; old schemas have no start timestamp."""
    value = int(row["activated_at"])
    if value <= 0:
        value = max(1, now - min(HAPPY_HOUR_SECONDS, max(0, int(row["used_seconds"]))))
        c.execute("UPDATE xp_happy_hour SET activated_at=? "
                  "WHERE userid=? AND utc_day=? AND activated_at=0",
                  (value, userid, row["utc_day"]))
    return value


def _hh_status(c: sqlite3.Connection, userid: int, now: int) -> dict:
    # 欢乐时光按现实墙钟计时，并在每天 00:00 UTC（= 北京时间 08:00）刷新：
    # 当天激活后最多持续到当天 24:00 UTC，跨到新的一天就重新变回「就绪」，
    # 不再延续昨天那一段（2026-11-11 用户口径：现实 24 小时 + 会员每天 8 点刷新）。
    sql = ("SELECT utc_day,activated,used_seconds,activated_at FROM xp_happy_hour "
           "WHERE userid=? AND utc_day=?")
    day = now // 86400
    row = c.execute(sql, (userid, day)).fetchone()
    used = min(HAPPY_HOUR_SECONDS, int(row["used_seconds"])) if row else 0
    remaining = HAPPY_HOUR_SECONDS
    active = False
    if row is not None and row["activated"]:
        start = _hh_start(c, userid, row, now)
        window_end = min(start + HAPPY_HOUR_SECONDS, (day + 1) * 86400)
        remaining = max(0, window_end - max(start, now))
        active = remaining > 0
    return {"utc_day": day, "activated": bool(row and row["activated"]),
            "used_seconds": used, "remaining_seconds": remaining,
            "active": active}


def happy_hour_status(userid: int, *, now: int | None = None) -> dict:
    """Read status without billing online time; anchor legacy rows once."""
    with dbutil.write_transaction(conn()) as c:
        return _hh_status(c, int(userid), _time(now))


def _accrue_online(c: sqlite3.Connection, userid: int, previous: int, now: int) -> None:
    from rf4server import drinkxp
    drinkxp.elapse(c, userid, max(0, now - previous))
    playerstats.add_online_seconds(userid, max(0, now - previous), connection=c)
    from rf4state import boattickets
    boattickets.elapse(c, userid, max(0, now - previous))
    # Official 2023-12-20 fix: once started, HH is not interrupted by premium
    # expiry. Premium's separate x2 multiplier still expires normally.
    end = now
    cursor = previous
    while cursor < end:
        day = cursor // 86400
        stop = min(end, (day + 1) * 86400)
        c.execute("UPDATE xp_happy_hour SET used_seconds=MIN(?,used_seconds+?) "
                  "WHERE userid=? AND utc_day=? AND activated=1",
                  (HAPPY_HOUR_SECONDS, stop - cursor, userid, day))
        cursor = stop


def session_open(userid: int, session_id: str, *, now: int | None = None) -> None:
    """Track a real server connection; login alone does not activate Happy Hour.

    The RF4 server is a single process. Its sessions share one online clock per
    account, so simultaneous connections never consume Happy Hour twice.
    """
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session ID is required")
    now = _time(now)
    key = _online_key(userid)
    with _online_lock:
        state = _online.get(key)
        with dbutil.write_transaction(conn()) as c:
            if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
                raise LookupError("account does not exist")
            if state is not None:
                _accrue_online(c, userid, state["last"], now)
        if state is None:
            state = _online[key] = {"sessions": set(), "last": now}
        state["sessions"].add(session_id)
        state["last"] = max(state["last"], now)


def session_touch(userid: int, *, now: int | None = None) -> dict:
    """Persist elapsed online time; call periodically and before catch awards.

    Clean disconnects persist the final interval. A process crash can lose at
    most the uncheckpointed interval; restarting never bills offline time.
    """
    now = _time(now)
    with _online_lock:
        state = _online.get(_online_key(userid))
        with dbutil.write_transaction(conn()) as c:
            if state is not None:
                _accrue_online(c, userid, state["last"], now)
            result = _hh_status(c, userid, now)
        if state is not None:
            state["last"] = max(state["last"], now)
        return result


def session_close(userid: int, session_id: str, *, now: int | None = None) -> None:
    now = _time(now)
    with _online_lock:
        key = _online_key(userid)
        state = _online.get(key)
        if state is None or session_id not in state["sessions"]:
            return
        session_touch(userid, now=now)
        state["sessions"].remove(session_id)
        if not state["sessions"]:
            _online.pop(key, None)


def activate_happy_hour(userid: int, *, now: int | None = None) -> bool:
    """Activate today's premium Happy Hour on a validated server activity.

    Call for casting/bait harvesting/crafting, not simply logging in. This
    activation trigger follows community observations of the 2021 change;
    it is a compatibility choice, not an independently verified official rule.
    激活后按现实墙钟计时，窗口截到当天 24:00 UTC（北京时间次日 08:00），
    最长 24 小时；同一天内再次激活不会重置开始时刻，新的一天（08:00 刷新后）
    可以重新激活。
    """
    now = _time(now)
    with _online_lock:
        state = _online.get(_online_key(userid))
        if state is None:
            return False
        with dbutil.write_transaction(conn()) as c:
            _accrue_online(c, userid, state["last"], now)
            ent = c.execute("SELECT premium_until FROM xp_entitlements WHERE userid=?", (userid,)).fetchone()
            enabled = bool(ent and int(ent["premium_until"]) > now)
            if enabled:
                c.execute(
                    "INSERT INTO xp_happy_hour(userid,utc_day,activated,activated_at) "
                    "VALUES(?,?,1,?) ON CONFLICT(userid,utc_day) DO UPDATE SET "
                    "activated=1, activated_at=CASE WHEN activated=0 "
                    "THEN excluded.activated_at ELSE activated_at END",
                    (userid, now // 86400, now))
            result = _hh_status(c, userid, now)
        state["last"] = max(state["last"], now)
        return result["active"]


def snapshot(userid: int, *, rules: dict | None = None) -> dict:
    rules = experience.load_rules() if rules is None else rules
    row = conn().execute("SELECT exp,level FROM accounts WHERE userid=?", (userid,)).fetchone()
    if row is None:
        raise LookupError("account does not exist")
    return experience.level_progress(int(row["exp"]), int(row["level"]), rules=rules)


def premium_until(userid: int) -> int:
    """会员到期时间（Unix 秒，0=无会员）。只读，不推进在线计时。"""
    row = conn().execute("SELECT premium_until FROM xp_entitlements WHERE userid=?",
                         (int(userid),)).fetchone()
    return int(row["premium_until"]) if row else 0


def set_entitlements(userid: int, *, premium_until: int | None = None,
                     happy_hour_until: int | None = None, now: int | None = None) -> None:
    """Server-admin entitlement updates, never exposed to catch packet fields.

    happy_hour_until is an OPTIONAL manual wall-clock boost, disabled by default,
    separate from the daily online-time Happy Hour above.
    Premium and manual HH multiply to 4x when both are active.
    """
    values = {}
    for key, value in (("premium_until", premium_until), ("happy_hour_until", happy_hour_until)):
        if value is not None:
            values[key] = experience._integer(value, key)
    session_touch(userid, now=now)
    with dbutil.write_transaction(conn()) as c:
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise LookupError("account does not exist")
        c.execute("INSERT OR IGNORE INTO xp_entitlements(userid) VALUES(?)", (userid,))
        for key, value in values.items():
            c.execute("UPDATE xp_entitlements SET " + key + "=? WHERE userid=?", (value, userid))


def catch_awarded(userid: int, fish_guid: bytes) -> bool:
    """Whether this account has already committed the catch's reward."""
    return conn().execute(
        "SELECT 1 FROM catch_xp_awards WHERE userid=? AND guid=?",
        (int(userid), bytes(fish_guid))).fetchone() is not None


def award_catch(userid: int, fish_guid: bytes, species: str, weight_g: int, *,
                fishing_method: str | None = None, equipment_ids=(),
                place: str | None = None, now: int | None = None,
                rules: dict | None = None, on_award=None, on_result=None) -> dict:
    """Award one validated, server-created catch exactly once.

    On duplicate delivery gain is zero, while catch_xp/breakdown retain the
    first award for consistent result UI. total/level reflect current state.
    previous_level/levels_gained describe this transaction only; replayed
    catches never request another level-up notification.
    Bonuses come only from persisted entitlements and server-owned rules.
    on_award(connection), when supplied, runs only for a new award inside the
    same transaction; use it to register the pending catch atomically.
    on_result(connection, result) runs before commit for both new awards and
    replays, after on_award for new awards. It can validate/build the response
    from the updated state; an exception rolls back every change made inside
    this transaction. Neither callback may commit or open another writing
    connection. Callback return values are ignored.
    """
    guid = _guid(fish_guid)
    rules = experience.load_rules() if rules is None else rules
    experience.validate_rules(rules)
    now = _time(now)
    daily_hh = session_touch(userid, now=now)
    with dbutil.write_transaction(conn()) as c:
        account = c.execute("SELECT exp,level FROM accounts WHERE userid=?", (userid,)).fetchone()
        if account is None:
            raise LookupError("account does not exist")
        old = c.execute("SELECT xp,breakdown_json FROM catch_xp_awards WHERE userid=? AND guid=?",
                        (userid, guid)).fetchone()
        if old is not None:
            progress = experience.level_progress(int(account["exp"]), int(account["level"]), rules=rules)
            result = {**progress, "previous_level": progress["level"], "levels_gained": 0,
                      "gain": 0, "catch_xp": int(old["xp"]), "awarded": False,
                      "breakdown": json.loads(old["breakdown_json"])}
            if on_result is not None:
                on_result(c, result)
            return result
        entitlements = c.execute("SELECT premium_until,happy_hour_until FROM xp_entitlements WHERE userid=?",
                                 (userid,)).fetchone()
        from rf4server import drinkxp
        drink = drinkxp.status(c, userid)
        breakdown = experience.calculate(
            species, weight_g, place=place,
            fishing_method=fishing_method, equipment_ids=equipment_ids,
            drink_multiplier=drink["multiplier"],
            premium=bool(entitlements and int(entitlements["premium_until"]) > now),
            happy_hour=bool(daily_hh["active"] or (entitlements and int(entitlements["happy_hour_until"]) > now)), rules=rules)
        # 保留饮酒明细，上鱼结算面板据此生成“酒兴/经验加倍”加成行；
        # 重放同一鱼获时直接复用旧流水，不重新按当前酒量计算。
        breakdown["drink"] = drink
        gain = breakdown["xp"]
        before = experience.level_progress(int(account["exp"]), int(account["level"]), rules=rules)
        baseline = max(int(account["exp"]), before["level_start"] or 0)
        breakdown["baseline_adjustment"] = baseline - int(account["exp"])
        total = baseline + gain
        if total > experience.MAX_TOTAL:
            raise OverflowError("total XP exceeds SQLite signed 64-bit range")
        progress = experience.level_progress(total, int(account["level"]), rules=rules)
        c.execute("INSERT INTO catch_xp_awards(userid,guid,species,weight_g,xp,total_after,level_after,"
                  "breakdown_json,place,awarded_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (userid, guid, species, int(weight_g), gain, total, progress["level"],
                   json.dumps(breakdown, ensure_ascii=False, sort_keys=True), place, now))
        c.execute("UPDATE accounts SET exp=?,level=? WHERE userid=?", (total, progress["level"], userid))
        if on_award is not None:
            on_award(c)
        result = {**progress, "previous_level": before["level"],
                  "levels_gained": max(0, progress["level"] - before["level"]),
                  "gain": gain, "catch_xp": gain, "awarded": True, "breakdown": breakdown}
        if on_result is not None:
            on_result(c, result)
        return result
