"""Catch-ruler records and the one-time reset boundary for public fish records.

Personal bests retain all known history. Weekly, waterbody and absolute records
start after the XP-ledger row that existed when epoch v1 was first initialized.
No catches, experience or profile history are deleted. Initialize conn() before
the first new catch award so that catch belongs to the new record period.
"""

from __future__ import annotations

from contextlib import contextmanager
import math
import sqlite3
import time

from rf4state import accounts, dbutil, progression


EPOCH_NAME = "v1"
_MAX_INT = (1 << 63) - 1


def _init_conn(c: sqlite3.Connection) -> None:
    progression._init_conn(c)
    c.execute("""CREATE TABLE IF NOT EXISTS record_epoch(
        name TEXT PRIMARY KEY,
        after_rowid INTEGER NOT NULL CHECK(after_rowid>=0)
    )""")
    c.execute("INSERT OR IGNORE INTO record_epoch(name,after_rowid) "
              "SELECT ?,COALESCE(MAX(rowid),0) FROM catch_xp_awards", (EPOCH_NAME,))
    c.execute("CREATE INDEX IF NOT EXISTS idx_catchrecords_species "
              "ON catch_xp_awards(replace(species,'.','_'),weight_g DESC)")


def conn() -> sqlite3.Connection:
    """Initialize the persistent boundary in the configured account database."""
    return dbutil.cached(accounts.DB, "catchrecords", _init_conn)


def epoch_rowid(connection: sqlite3.Connection | None = None) -> int:
    """Return the immutable v1 cutoff, using only the supplied connection.

    Initialization on an external connection joins its transaction (or starts
    one when needed). Call before inserting the first post-reset catch. Never
    recreate a writing connection while an award transaction holds the lock.
    """
    c = conn() if connection is None else connection
    exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_epoch'").fetchone()
    row = (c.execute("SELECT after_rowid FROM record_epoch WHERE name=?", (EPOCH_NAME,)).fetchone()
           if exists else None)
    if row is None:
        with dbutil.write_transaction(c):
            _init_conn(c)
            row = c.execute("SELECT after_rowid FROM record_epoch WHERE name=?", (EPOCH_NAME,)).fetchone()
    return int(row[0])


@contextmanager
def _snapshot(c):
    nested = c.in_transaction
    if not nested:
        c.execute("BEGIN")
    try:
        yield
    finally:
        if not nested:
            c.rollback()  # End this read snapshot without committing caller work.


def ranges(userid: int, species: str, place: str | None, now: int | float | None = None,
           connection: sqlite3.Connection | None = None,
           exclude_catch: tuple[int, bytes] | None = None) -> dict[str, int]:
    """Return current personal/weekly/pond/absolute maxima in integer grams.

    Personal bests are account-specific and include all ledger/history rows.
    Public records include every account after the shared reset boundary.
    Weekly records use UTC Monday 00:00 through the current second inclusive,
    matching 24/21. A missing place yields no pond record. Dot/underscore fish
    identifiers are equivalent. An award's supplied connection sees its newly
    inserted catch before commit, and this function never commits that award.
    exclude_catch=(owner, guid) omits that exact catch from both sources, for
    comparing a landed fish with the records that preceded it. It does not
    freeze a historical snapshot: other catches remain visible on a replay.
    """
    if type(userid) is not int or not 1 <= userid <= _MAX_INT:
        raise ValueError("invalid record user ID")
    if not isinstance(species, str) or not species or len(species) > 128:
        raise ValueError("invalid record species")
    if place is not None and (not isinstance(place, str) or not place or len(place) > 128):
        raise ValueError("invalid record place")
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not 0 <= now < _MAX_INT or not math.isfinite(now):
        raise ValueError("invalid record time")
    excluded = ()
    omit = ""
    if exclude_catch is not None:
        if not isinstance(exclude_catch, tuple) or len(exclude_catch) != 2:
            raise ValueError("excluded catch must be an owner/GUID pair")
        owner, guid = exclude_catch
        if type(owner) is not int or not 1 <= owner <= _MAX_INT:
            raise ValueError("invalid excluded catch owner")
        excluded = (owner, progression._guid(guid))
        omit = " AND NOT (userid=? AND guid=?)"
    timestamp = int(now)
    # Unix day zero was Thursday; subtract the weekday to find UTC Monday.
    day = timestamp // 86400
    since = (day - (day + 3) % 7) * 86400
    until = timestamp + 1
    species = species.replace(".", "_")
    c = conn() if connection is None else connection
    cutoff = epoch_rowid(connection=c)
    with _snapshot(c):
        row = c.execute("""SELECT
            COALESCE(MAX(CASE WHEN userid=? THEN weight_g END),0) AS personal_g,
            COALESCE(MAX(CASE WHEN rowid>? AND awarded_at>=? AND awarded_at<?
                             THEN weight_g END),0) AS weekly_g,
            COALESCE(MAX(CASE WHEN rowid>? AND place=? THEN weight_g END),0) AS pond_g,
            COALESCE(MAX(CASE WHEN rowid>? THEN weight_g END),0) AS absolute_g
            FROM catch_xp_awards
            WHERE replace(species,'.','_')=? AND weight_g>0""" + omit,
            (userid, cutoff, since, until, cutoff, place, cutoff, species, *excluded)).fetchone()
        result = {name: int(row[index]) for index, name in enumerate(
            ("personal_g", "weekly_g", "pond_g", "absolute_g"))}
        # Some older keepnet catches predate XP bookkeeping. Their recovered
        # profile history still contributes to personal bests, never public
        # records after this reset. Do not import/backfill through another writer.
        history = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catch_history'").fetchone()
        if history:
            best = c.execute("SELECT COALESCE(MAX(weight_g),0) FROM catch_history "
                             "WHERE userid=? AND replace(species,'.','_')=? AND weight_g>0" + omit,
                             (userid, species, *excluded)).fetchone()[0]
            result["personal_g"] = max(result["personal_g"], int(best))
        return result
