"""One roll per catch: a pending profile card plus permanent catch provenance."""
from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from rf4state import accounts, cardstorage, dbutil, inventory

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")
DEFINITIONS_PATH = Path(__file__).resolve().parents[1] / "data" / "card_collection_defs.json"


@lru_cache(maxsize=1)
def _species_cards() -> dict[str, str]:
    """Use native card definitions, not a naming convention or random pool."""
    data = json.loads(DEFINITIONS_PATH.read_text(encoding="utf-8"))
    return {entry["species"].replace(".", "_"): item_id
            for item_id, entry in data["cards"].items()}


def card_for_species(species: str) -> str | None:
    if not isinstance(species, str) or not species:
        return None
    return _species_cards().get(species.replace(".", "_"))


def _has_table(c: sqlite3.Connection, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _catch_snapshot(c: sqlite3.Connection, userid: int, fish_guid: bytes) -> dict | None:
    """Read permanent evidence; the original random card ID is not evidence."""
    ledger = history = None
    if _has_table(c, "catch_xp_awards"):
        ledger = c.execute("SELECT species,weight_g,place,awarded_at FROM catch_xp_awards "
                           "WHERE userid=? AND guid=?", (userid, fish_guid)).fetchone()
    if _has_table(c, "catch_history"):
        history = c.execute("SELECT species,weight_g,length_m,grade,rarity,bait,place,caught_at "
                            "FROM catch_history WHERE userid=? AND guid=?", (userid, fish_guid)).fetchone()
    if ledger is None and history is None:
        return None
    if ledger is not None and history is not None:
        if (ledger["species"].replace(".", "_") != history["species"].replace(".", "_")
                or ledger["weight_g"] != history["weight_g"]):
            return None  # ambiguous evidence must not remove an inventory item
    snapshot = {"species": None, "weight_g": None, "length_m": None, "grade": None,
                "rarity": None, "bait": None, "place": None, "caught_at": None}
    if ledger is not None:
        snapshot.update(species=ledger["species"], weight_g=ledger["weight_g"],
                        place=ledger["place"], caught_at=ledger["awarded_at"])
    if history is not None:
        snapshot.update({key: history[key] for key in snapshot if history[key] is not None})
    return snapshot


def _insert_card(c, userid, fish_guid, card_guid, item_id, snapshot, acquired_at, source):
    c.execute("""INSERT INTO player_fish_cards(
        userid,fish_guid,guid,item_id,species,weight_g,length_m,grade,rarity,bait,place,
        caught_at,acquired_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (userid, fish_guid, card_guid, item_id, snapshot["species"], snapshot["weight_g"],
         snapshot.get("length_m"), snapshot.get("grade"), snapshot.get("rarity"),
         snapshot.get("bait"), snapshot.get("place"), snapshot.get("caught_at"), acquired_at, source))


def _migrate_legacy_rewards(c: sqlite3.Connection) -> int:
    """Move proven grants atomically without rerolling or touching purchases."""
    migrated = 0
    rows = c.execute("SELECT r.* FROM catch_card_rolls r WHERE storage='inventory' "
                     "AND item_id IS NOT NULL AND item_guid IS NOT NULL "
                     "AND NOT EXISTS (SELECT 1 FROM player_fish_cards p "
                     "WHERE p.userid=r.userid AND p.fish_guid=r.fish_guid)").fetchall()
    for row in rows:
        # The old grant inserted one free card with this exact timestamp.
        owned = c.execute("SELECT id FROM inventory WHERE userid=? AND guid=? AND item_id=? "
                          "AND price=0 AND count=1 AND bought_at=?",
                          (row["userid"], row["item_guid"], row["item_id"], row["awarded_at"])).fetchall()
        if len(owned) != 1 or len(row["item_guid"]) != 16 or len(row["fish_guid"]) != 16:
            continue
        snapshot = _catch_snapshot(c, row["userid"], row["fish_guid"])
        if snapshot is None:
            continue
        item_id = card_for_species(snapshot["species"])
        if item_id is None or not snapshot["weight_g"] or snapshot["weight_g"] <= 0:
            continue
        snapshot["grade"] = row["grade"] if snapshot["grade"] is None else snapshot["grade"]
        _insert_card(c, row["userid"], row["fish_guid"], row["item_guid"], item_id,
                     snapshot, row["awarded_at"], "legacy_catch_drop")
        c.execute("UPDATE inventory SET item_id=? WHERE id=?", (item_id, owned[0]["id"]))
        c.execute("UPDATE catch_card_rolls SET species=?,storage='inventory',legacy_item_id=item_id,item_id=? "
                  "WHERE userid=? AND fish_guid=?",
                  (snapshot["species"], item_id, row["userid"], row["fish_guid"]))
        migrated += 1
    return migrated


def _init_conn(c: sqlite3.Connection) -> None:
    accounts._init_conn(c)
    inventory._init_conn(c)
    c.execute("""CREATE TABLE IF NOT EXISTS catch_card_rolls(
        userid INTEGER NOT NULL,
        fish_guid BLOB NOT NULL,
        grade INTEGER NOT NULL,
        tier TEXT NOT NULL,
        probability REAL NOT NULL,
        roll REAL NOT NULL,
        item_id TEXT,
        item_guid BLOB,
        awarded_at INTEGER NOT NULL,
        PRIMARY KEY(userid, fish_guid)
    )""")
    columns = {row[1] for row in c.execute("PRAGMA table_info(catch_card_rolls)")}
    for name, declaration in (("species", "TEXT"),
                              ("storage", "TEXT NOT NULL DEFAULT 'inventory'"),
                              ("legacy_item_id", "TEXT")):
        if name not in columns:
            c.execute(f"ALTER TABLE catch_card_rolls ADD COLUMN {name} {declaration}")
    c.execute("""CREATE TABLE IF NOT EXISTS player_fish_cards(
        userid INTEGER NOT NULL,
        fish_guid BLOB NOT NULL CHECK(length(fish_guid)=16),
        guid BLOB NOT NULL CHECK(length(guid)=16),
        item_id TEXT NOT NULL,
        species TEXT NOT NULL,
        weight_g INTEGER NOT NULL CHECK(weight_g>0),
        length_m REAL,
        grade INTEGER,
        rarity INTEGER,
        bait TEXT,
        place TEXT,
        caught_at REAL,
        acquired_at INTEGER NOT NULL,
        source TEXT NOT NULL,
        PRIMARY KEY(userid,fish_guid),
        UNIQUE(userid,guid)
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_fish_cards_species ON player_fish_cards(userid,species)")
    cardstorage._schema(c)
    _migrate_legacy_rewards(c)
    cardstorage._migrate_pending(c, card_for_species)


def conn() -> sqlite3.Connection:
    """Initialize/migrate before taking the catch transaction's write lock."""
    paths = {os.path.normcase(os.path.abspath(path)) for path in (DB, accounts.DB, inventory.DB)}
    if len(paths) != 1:
        raise ValueError("card rewards, inventory and accounts must share a database")
    return dbutil.cached(DB, "carddrops", _init_conn)


def list_cards(userid: int, connection: sqlite3.Connection | None = None) -> list[dict]:
    """Return permanent card provenance, including sold/unavailable instances.

    This is history, not current ownership. Profile/storage displays must use
    cardstorage.list_pending/list_decks and get_instance instead.
    """
    c = conn() if connection is None else connection
    return [dict(row) for row in c.execute(
        "SELECT * FROM player_fish_cards WHERE userid=? ORDER BY acquired_at,guid", (userid,))]


def get_card(userid: int, guid: bytes, *, connection: sqlite3.Connection) -> dict | None:
    """Read one actively owned reward on the supplied connection."""
    return cardstorage.get_instance(userid, guid, connection=connection)


def _result(row, *, rolled: bool) -> dict:
    won = row["item_id"] is not None
    return {"rolled": rolled, "awarded": rolled and won, "won": won,
            "grade": int(row["grade"]), "tier": row["tier"],
            "probability": float(row["probability"]), "roll": float(row["roll"]),
            "item_id": row["item_id"],
            "guid": bytes(row["item_guid"]) if row["item_guid"] is not None else None,
            "species": row["species"], "storage": row["storage"],
            "awarded_at": int(row["awarded_at"])}


def roll_once(userid: int, fish_guid: bytes, draw, *, connection: sqlite3.Connection,
              now: int | None = None) -> dict:
    """Draw/store once in the caller's catch transaction, including misses."""
    if not connection.in_transaction:
        raise ValueError("card roll must run inside the catch transaction")
    if not isinstance(fish_guid, (bytes, bytearray)) or len(fish_guid) != 16:
        raise ValueError("fish GUID must contain 16 bytes")
    if type(userid) is not int or userid <= 0:
        raise ValueError("userid must be a positive integer")
    actual = connection.execute("PRAGMA database_list").fetchall()
    main_path = next((row[2] for row in actual if row[1] == "main"), None)
    if not main_path or os.path.normcase(os.path.abspath(main_path)) != os.path.normcase(os.path.abspath(DB)):
        raise ValueError("card roll must use the shared account database connection")
    guid = bytes(fish_guid)
    prior = connection.execute("SELECT * FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
                               (userid, guid)).fetchone()
    if prior is not None:
        return _result(prior, rolled=False)
    if connection.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
        raise LookupError("account does not exist")
    decision = draw()
    item_id = decision["item_id"]
    species = decision["species"]
    if not isinstance(species, str) or not species or type(decision["weight_g"]) is not int or decision["weight_g"] <= 0:
        raise ValueError("card reward requires a valid caught species and weight")
    if item_id is not None and item_id != card_for_species(species):
        raise ValueError("card must match the caught species")
    item_guid = uuid.uuid4().bytes if item_id is not None else None
    timestamp = int(time.time()) if now is None else int(now)
    storage = "pending" if item_id is not None else "none"
    if item_id is not None:
        snapshot = _catch_snapshot(connection, userid, guid) or {}
        if snapshot and (snapshot["species"].replace(".", "_") != species.replace(".", "_")
                         or snapshot["weight_g"] != decision["weight_g"]):
            raise ValueError("card fish disagrees with the catch ledger")
        snapshot.update({key: value for key, value in decision.items() if value is not None})
        if snapshot.get("caught_at") is None:
            snapshot["caught_at"] = timestamp
        _insert_card(connection, userid, guid, item_guid, item_id, snapshot, timestamp, "catch_drop")
        cardstorage.register_pending(connection, userid, item_guid, timestamp)
    connection.execute(
        "INSERT INTO catch_card_rolls(userid,fish_guid,grade,tier,probability,roll,item_id,item_guid,awarded_at,species,storage) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (userid, guid, decision["grade"], decision["tier"], decision["probability"],
         decision["roll"], item_id, item_guid, timestamp, species, storage))
    return _result(connection.execute("SELECT * FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
                                      (userid, guid)).fetchone(), rolled=True)
