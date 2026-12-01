"""Committed catch notifications, with immutable comparisons and deduplication.

Initialize ``conn()`` before awarding a catch. Call ``prepare`` only from the
new-award callback, using its connection, after permanent catch history is
recorded. Once award_catch returns successfully, ``claim`` atomically consumes
that catch's events before returning them for online delivery. Never broadcast
inside the award transaction.

Delivery is at most once, not a durable network delivery guarantee. A crash or
disconnect after claim can lose a notification; reconnects do not replay it.
There is deliberately no pending-event drain or retry worker. Catch rewards,
history and leaderboard queries remain authoritative regardless of delivery.
"""

from __future__ import annotations

from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import sqlite3
import time

from rf4state import accounts, catchrecords, dbutil, progression


log = logging.getLogger(__name__)
_MAX_INT = (1 << 63) - 1
_KINDS = ("personal", "weekly", "pond", "absolute")


@lru_cache(maxsize=1)
def _known_places() -> frozenset[str]:
    """Use the same supported waterbodies as the public 24/21 leaderboard."""
    path = Path(__file__).resolve().parents[1] / "data" / "F_DATA" / "map_fish_manual.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("waterbody catalog must be an object")
        return frozenset(value)
    except (OSError, ValueError):
        log.exception("record notifications: waterbody catalog unavailable; pond notices disabled")
        return frozenset()


def _schema(c: sqlite3.Connection) -> None:
    # One marker is also saved for catches that break no record. Re-evaluating
    # such a catch after the week changes must not create a new notification.
    c.execute("""CREATE TABLE IF NOT EXISTS catch_record_notifications(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        catch_rowid INTEGER NOT NULL,
        events_json TEXT NOT NULL,
        claimed_at REAL CHECK(claimed_at>=0),
        PRIMARY KEY(userid,guid)
    )""")


def _init_conn(c: sqlite3.Connection) -> None:
    catchrecords._init_conn(c)
    _schema(c)


def conn() -> sqlite3.Connection:
    """Warm the notification schema and public epoch before the catch award."""
    return dbutil.cached(accounts.DB, "recordnotifications", _init_conn)


def _identity(userid: int, guid: bytes) -> tuple[int, bytes]:
    if type(userid) is not int or not 1 <= userid <= _MAX_INT:
        raise ValueError("invalid record notification user ID")
    return userid, progression._guid(guid)


def prepare(connection: sqlite3.Connection, userid: int, guid: bytes) -> int:
    """Freeze record changes in the new catch's transaction; never commit it.

    Return the number of newly prepared kinds. Ties are not records. Personal
    history includes pre-epoch catches; public records only consider post-epoch
    awards. Weekly means the species' highest weight in its UTC calendar week,
    not entering the top five. A supported place is required for pond notices.
    Only stored XP-ledger data can identify a catch; callers cannot supply a
    fabricated weight, owner or timestamp to create a notification. Trophy and
    super notices use only the saved history grade (3/4), independently of
    record comparisons and species rarity.
    """
    userid, guid = _identity(userid, guid)
    if not connection.in_transaction:
        raise ValueError("record notification preparation requires an active award transaction")
    c = connection
    _schema(c)
    if c.execute("SELECT 1 FROM catch_record_notifications WHERE userid=? AND guid=?",
                 (userid, guid)).fetchone() is not None:
        return 0
    raw = c.execute("""SELECT a.rowid AS catch_rowid,a.userid,a.species,a.weight_g,
                              a.place,a.awarded_at,u.name AS username
                       FROM catch_xp_awards a JOIN accounts u ON u.userid=a.userid
                       WHERE a.userid=? AND a.guid=?""", (userid, guid)).fetchone()
    if raw is None:
        raise LookupError("record notification requires a recorded catch and account")
    row = dict(raw)
    if type(row["weight_g"]) is not int or not 0 < row["weight_g"] <= _MAX_INT:
        raise ValueError("invalid recorded catch weight")
    # ranges validates the remaining identifiers/time on the same connection,
    # and excludes this exact owner/GUID from both ledger and personal history.
    before = catchrecords.ranges(userid, row["species"], row["place"], row["awarded_at"],
                                 connection=c, exclude_catch=(userid, guid))
    cutoff = catchrecords.epoch_rowid(connection=c)
    base = {key: row[key] for key in ("userid", "username", "species", "weight_g", "place", "awarded_at")}
    base.update(fish_guid=guid.hex(), caught_at=row["awarded_at"])
    history_exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catch_history'").fetchone()
    if history_exists:
        history = c.execute("""SELECT caught_at,grade,rarity,bait FROM catch_history
                               WHERE userid=? AND guid=? AND replace(species,'.','_')=? AND weight_g=?""",
                            (userid, guid, row["species"].replace(".", "_"), row["weight_g"])).fetchone()
        if history is not None:
            for name in ("grade", "rarity", "bait"):
                base[name] = history[name]
            caught_at = history["caught_at"]
            if type(caught_at) in (int, float) and math.isfinite(caught_at) and 0 <= caught_at < _MAX_INT:
                base["caught_at"] = caught_at
    events = []
    for kind in _KINDS:
        if kind != "personal" and row["catch_rowid"] <= cutoff:
            continue
        if kind == "pond" and row["place"] not in _known_places():
            continue
        previous = before[kind + "_g"]
        if row["weight_g"] > previous:
            events.append({**base, "kind": kind, "previous_weight_g": previous})
    # These are catch achievements, not record comparisons. A trophy can be
    # smaller than an existing record; rarity never substitutes for its grade.
    # base.grade exists only when the saved history matches this ledger fish.
    achievement = {3: "trophy", 4: "super"}.get(base.get("grade"))
    if achievement is not None:
        events.append({**base, "kind": achievement})
    c.execute("INSERT INTO catch_record_notifications(userid,guid,catch_rowid,events_json) VALUES(?,?,?,?)",
              (userid, guid, row["catch_rowid"], json.dumps(events, ensure_ascii=False, allow_nan=False,
                                                          separators=(",", ":"))))
    return len(events)


def claim(userid: int, guid: bytes) -> list[dict]:
    """Consume committed events once, across threads/processes, before delivery.

    Call only after a successful new award. This uses its own connection and
    transaction: another connection's uncommitted events are not visible and
    cannot be returned. Do not wrap claim in a caller-owned transaction. The
    persisted claim is intentionally not undone if sending to a socket fails.
    """
    userid, guid = _identity(userid, guid)
    c = conn()
    if c.in_transaction:
        raise ValueError("record notifications must be claimed after the award commits")
    query = """SELECT n.events_json FROM catch_record_notifications n
               JOIN catch_xp_awards a ON a.userid=n.userid AND a.guid=n.guid AND a.rowid=n.catch_rowid
               JOIN accounts u ON u.userid=a.userid
               WHERE n.userid=? AND n.guid=? AND n.claimed_at IS NULL"""
    # Read first: an uncommitted award on another connection is invisible, so
    # accidental early calls do not wait on that same thread's writer lock.
    if c.execute(query, (userid, guid)).fetchone() is None:
        return []
    with dbutil.write_transaction(c):
        # BEGIN IMMEDIATE serializes the read/mark pair across all processes.
        row = c.execute(query, (userid, guid)).fetchone()
        if row is None:
            return []
        events = json.loads(row["events_json"])
        for event in events:
            event["guid"] = guid
        c.execute("UPDATE catch_record_notifications SET claimed_at=? WHERE userid=? AND guid=?",
                  (time.time(), userid, guid))
    if events:
        log.info("record notifications claimed userid=%s fish_guid=%s kinds=%s; delivery is not replayed",
                 userid, guid.hex(), ",".join(event["kind"] for event in events))
    return events
