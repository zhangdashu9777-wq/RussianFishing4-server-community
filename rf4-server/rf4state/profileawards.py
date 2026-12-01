"""Permanent profile awards earned from waterbody tables and species milestones.

No tournament standings or sample-account awards are synthesized. Existing
account-owned award inventory is preserved, and a completed native catalogue
earns one Honorary Fisherman award for that waterbody.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import uuid

from rf4state import accounts, dbutil, inventory, playerrecords, trophytables

SPECIES_MILESTONES = (
    (3, "statuette_fisherman_", (3, 5, 10, 15, 30, 50, 75, 100)),
    (4, "statuette_supertrophy_", (1, 3, 5, 7, 10, 15, 20, 30, 50)),
)


def _grant(c, userid, key, sid, at, source, position=0):
    guid = uuid.uuid5(uuid.NAMESPACE_URL, f"rf4:profile-award:{userid}:{key}").bytes
    c.execute("INSERT OR IGNORE INTO profile_awards"
              "(userid,award_key,guid,item_id,awarded_at,source,position) VALUES(?,?,?,?,?,?,?)",
              (userid, key, guid, sid, at, source, position))


def _sync_species_milestones(c, userid, known):
    for grade, prefix, thresholds in SPECIES_MILESTONES:
        first_catches = [row["first_at"] for row in c.execute(
            "SELECT MIN(CASE WHEN caught_at>0 THEN caught_at END) AS first_at "
            "FROM catch_history WHERE userid=? AND grade BETWEEN ? AND 4 "
            "GROUP BY replace(species,'.','_') ORDER BY first_at",
            (userid, grade))]
        dates_known = None not in first_catches
        for threshold in thresholds:
            if threshold > len(first_catches):
                break
            sid = f"{prefix}{threshold}"
            if sid in known:
                at = first_catches[threshold - 1] if dates_known else None
                _grant(c, userid, "milestone:" + sid, sid, at, "species_milestone")


@lru_cache(maxsize=1)
def _award_items():
    raw = json.loads((Path(__file__).resolve().parents[1] / "data" /
                      "item_defs.json").read_text(encoding="utf-8"))
    return {sid: tuple(info) for sid, info in raw.items() if info[1] == 72}


def _schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS profile_awards(
        userid INTEGER NOT NULL, award_key TEXT NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        item_id TEXT NOT NULL, awarded_at REAL,
        source TEXT NOT NULL, flags INTEGER NOT NULL DEFAULT 0,
        position INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(userid,award_key), UNIQUE(userid,guid)
    )""")


def _init_conn(c):
    playerrecords._init_conn(c)
    inventory._init_conn(c)
    _schema(c)


def conn():
    return dbutil.cached(accounts.DB, "profileawards", _init_conn)


def sync(userid, *, connection=None, definitions=None):
    """Repair awards and return persistent rows without committing a caller's transaction.

    Pass the catch-award transaction as ``connection`` after recording history.
    Without one, profile queries perform the same idempotent historical repair.
    """
    from rf4state import qualificationawards

    userid = playerrecords._integer(userid, "userid", minimum=1)
    if connection is not None and not connection.in_transaction:
        raise ValueError("external profile-awards connection requires an active transaction")
    c = conn() if connection is None else connection
    catalogue = trophytables.definitions() if definitions is None else definitions
    known = _award_items()
    with dbutil.write_transaction(c):
        if connection is not None:
            _init_conn(c)
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise LookupError("account does not exist")
        # Only this account's persistent inventory is evidence of an existing
        # award. Global captured item samples and replay templates are not.
        for row in c.execute("SELECT i.guid,i.item_id,i.bought_at FROM inventory i "
                             "WHERE i.userid=? AND i.count>0 AND NOT EXISTS "
                             "(SELECT 1 FROM discarded d WHERE d.userid=i.userid AND d.guid=i.guid) "
                             "ORDER BY i.bought_at,i.id", (userid,)):
            sid = row["item_id"]
            if sid not in known or len(row["guid"]) != 16:
                continue
            if (sid in ("weekly_medal_1", "ann_rec_1", "ann_rec_2", "ann_rec_3")
                    or sid.startswith("qual_")) and c.execute(
                    "SELECT 1 FROM profile_awards WHERE userid=? AND item_id=? "
                    "AND source IN ('ranking','qualification')", (userid, sid)).fetchone():
                continue
            key = ("trophy:" + sid[len("trophy_"):] if sid.startswith("trophy_")
                   else "inventory:" + bytes(row["guid"]).hex())
            if sid.startswith(("statuette_fisherman_", "statuette_supertrophy_")):
                previous_key = key
                key = "milestone:" + sid
                c.execute("UPDATE OR IGNORE profile_awards SET award_key=? "
                          "WHERE userid=? AND award_key=?", (key, userid, previous_key))
            at = row["bought_at"] if row["bought_at"] and row["bought_at"] > 0 else None
            c.execute("INSERT OR IGNORE INTO profile_awards"
                      "(userid,award_key,guid,item_id,awarded_at,source) VALUES(?,?,?,?,?,?)",
                      (userid, key, row["guid"], sid, at, "inventory"))

        for table in trophytables.tables(userid, connection=c, definitions=catalogue):
            place = table["place"]
            needed = {sid.replace(".", "_") for sid in catalogue[place]}
            caught = {row["species"] for row in table["fish"]}
            sid = "trophy_" + place
            if not needed or not needed.issubset(caught) or sid not in known:
                continue
            # A missing historical time cannot establish the actual completion
            # date. Retain the unknown sentinel instead of inventing today's date.
            times = [row["first_trophy_at"] for row in table["fish"]
                     if row["species"] in needed]
            at = max(times) if times and all(t is not None and t > 0 for t in times) else None
            placeholders = ",".join("?" for _ in needed)
            if c.execute("SELECT 1 FROM catch_history WHERE userid=? AND place=? "
                         "AND grade IN (3,4) AND caught_at IS NULL AND species IN (" +
                         placeholders + ") LIMIT 1", (userid, place, *sorted(needed))).fetchone():
                at = None
            key = "trophy:" + place
            _grant(c, userid, key, sid, at, "trophy_table")
        _sync_species_milestones(c, userid, known)
        qualificationawards.sync_total(c, userid)
        # Imported inventory retains its original ownership/deletion semantics.
        # Keep its ledger key even after deletion, so a completed table does not
        # recreate that same imported award on the next read. Independently
        # earned trophy-table entries are permanent and have no inventory item.
        return [dict(row) for row in c.execute("""SELECT a.* FROM profile_awards a
            WHERE a.userid=? AND (a.source<>'inventory' OR EXISTS(
                SELECT 1 FROM inventory i WHERE i.userid=a.userid AND i.guid=a.guid
                AND i.item_id=a.item_id AND i.count>0 AND NOT EXISTS(
                    SELECT 1 FROM discarded d WHERE d.userid=i.userid AND d.guid=i.guid)))
            ORDER BY a.awarded_at DESC,a.award_key""", (userid,))]
