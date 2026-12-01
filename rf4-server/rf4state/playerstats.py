"""Account-scoped activity counters, recorded from committed server events.

No account-age or captured-template values are backfilled. Events have stable
server IDs; replaying one never changes either its count or best-cast record.
Caller-owned SQLite transactions are preserved for orders and equipment.
"""
from __future__ import annotations

import math
import sqlite3
import time

from rf4state import accounts, dbutil


COUNTERS = ("casts", "escaped_fish", "broken_rods", "broken_reels",
            "cafe_orders", "competitions_played", "competitions_won")


def _schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS player_activity(
        userid INTEGER PRIMARY KEY, online_seconds INTEGER NOT NULL DEFAULT 0,
        casts INTEGER NOT NULL DEFAULT 0, escaped_fish INTEGER NOT NULL DEFAULT 0,
        broken_rods INTEGER NOT NULL DEFAULT 0, broken_reels INTEGER NOT NULL DEFAULT 0,
        cafe_orders INTEGER NOT NULL DEFAULT 0,
        competitions_played INTEGER NOT NULL DEFAULT 0,
        competitions_won INTEGER NOT NULL DEFAULT 0,
        cast_distance_m REAL NOT NULL DEFAULT 0, cast_rod_id TEXT, cast_reel_id TEXT,
        cast_rod_type INTEGER NOT NULL DEFAULT 0, cast_reel_type INTEGER NOT NULL DEFAULT 0
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS player_activity_events(
        userid INTEGER NOT NULL, kind TEXT NOT NULL, event_id TEXT NOT NULL,
        at INTEGER NOT NULL, PRIMARY KEY(userid,kind,event_id)
    )""")


def _init_conn(c):
    accounts._init_conn(c)
    _schema(c)


def conn():
    return dbutil.cached(accounts.DB, "playerstats", _init_conn)


def _event_id(value):
    if isinstance(value, (bytes, bytearray)):
        if len(value) != 16 or not any(value):
            raise ValueError("activity event GUID must be nonzero and 16 bytes")
        return bytes(value).hex()
    if not isinstance(value, str) or not value or len(value) > 200:
        raise ValueError("stable activity event ID is required")
    return value


def record(userid, kind, event_id, *, connection=None):
    """Count one validated event; callers must never use a client-supplied count."""
    if kind not in COUNTERS:
        raise ValueError("unknown activity counter")
    event_id = _event_id(event_id)
    c = connection if connection is not None else conn()
    with dbutil.write_transaction(c):
        _schema(c)
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (int(userid),)).fetchone() is None:
            raise LookupError("account does not exist")
        changed = c.execute("INSERT OR IGNORE INTO player_activity_events VALUES(?,?,?,?)",
                            (int(userid), kind, event_id, int(time.time()))).rowcount
        if not changed:
            return False
        c.execute("INSERT OR IGNORE INTO player_activity(userid) VALUES(?)", (int(userid),))
        c.execute(f"UPDATE player_activity SET {kind}={kind}+1 WHERE userid=?", (int(userid),))
        return True


def record_cast(userid, event_id, *, distance_m=None, rod_id=None, reel_id=None,
                rod_type=0, reel_type=0, connection=None):
    """Count a successful cast and retain the farthest validated distance."""
    if distance_m is not None and (isinstance(distance_m, bool)
            or not isinstance(distance_m, (int, float))
            or not math.isfinite(distance_m) or not 0 <= distance_m <= 10000):
        raise ValueError("invalid cast distance")
    if any(type(value) is not int or not 0 <= value <= 255 for value in (rod_type, reel_type)):
        raise ValueError("invalid casting equipment type")
    if any(value is not None and (not isinstance(value, str) or len(value.encode("utf-8")) > 254)
           for value in (rod_id, reel_id)):
        raise ValueError("invalid casting equipment ID")
    c = connection if connection is not None else conn()
    with dbutil.write_transaction(c):
        if not record(userid, "casts", event_id, connection=c):
            return False
        # A record needs a real rod definition so native tooltips can resolve it.
        if distance_m and rod_id:
            c.execute("""UPDATE player_activity SET cast_distance_m=?,cast_rod_id=?,cast_reel_id=?,
                cast_rod_type=?,cast_reel_type=? WHERE userid=? AND cast_distance_m<?""",
                (float(distance_m), rod_id, reel_id, rod_type, reel_type, int(userid), float(distance_m)))
        return True


def record_escape(userid, event_id, *, connection=None):
    """Record loss of a server-accepted fish, never an empty retrieve/release."""
    return record(userid, "escaped_fish", event_id, connection=connection)


def record_competition_result(userid, event_id, *, won, connection):
    """Future settlement hook; no client RPC or fabricated historical results.

    Must be called inside the real competition settlement transaction. The
    first result is authoritative; replay cannot upgrade a loss to a win.
    """
    if type(won) is not bool:
        raise ValueError("competition outcome must be boolean")
    with dbutil.write_transaction(connection):
        if not record(userid, "competitions_played", event_id, connection=connection):
            return False
        if won:
            record(userid, "competitions_won", event_id, connection=connection)
        return True


def add_online_seconds(userid, seconds, *, connection):
    """Called once per account interval by progression's locked session clock."""
    if type(seconds) is not int or seconds < 0:
        raise ValueError("invalid online interval")
    if not seconds:
        return
    _schema(connection)
    connection.execute("INSERT OR IGNORE INTO player_activity(userid) VALUES(?)", (int(userid),))
    connection.execute("UPDATE player_activity SET online_seconds=online_seconds+? WHERE userid=?",
                       (seconds, int(userid)))


def snapshot(userid, *, connection=None):
    """Read saved totals without opening a second connection in a transaction."""
    c = connection if connection is not None else conn()
    row = c.execute("SELECT * FROM player_activity WHERE userid=?", (int(userid),)).fetchone()
    if row is not None:
        return dict(row)
    return dict.fromkeys(("online_seconds", *COUNTERS, "cast_distance_m", "cast_rod_type",
                          "cast_reel_type"), 0) | {"userid": int(userid), "cast_rod_id": None,
                                                 "cast_reel_id": None}
