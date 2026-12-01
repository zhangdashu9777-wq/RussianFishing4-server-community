"""Explicit ownership of caught-fish cards, separate from permanent provenance.

Pending cards belong to the personal-profile storage, not the backpack. A card
instance is never synthesized from a profile's former best-card projection.
Sales use the account database's integer silver cents and one transaction for
ownership, immutable receipts, wallet credit and response preparation.
"""
from __future__ import annotations

import sqlite3
import hashlib
import time
import uuid

from rf4state import dbutil


_MAX_INT = (1 << 63) - 1
_ACTIVE = ("pending", "album")


def _schema(c: sqlite3.Connection) -> None:
    from rf4state import profileawards, skillpoints
    profileawards._schema(c)
    skillpoints.reward_schema(c)
    c.execute("""CREATE TABLE IF NOT EXISTS player_card_deck_claims(
        userid INTEGER NOT NULL, system_id TEXT NOT NULL,
        deck_guid BLOB NOT NULL CHECK(length(deck_guid)=16),
        sealed_at INTEGER NOT NULL CHECK(sealed_at>0),
        PRIMARY KEY(userid,system_id), UNIQUE(userid,deck_guid)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS player_card_states(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        state TEXT NOT NULL CHECK(state IN ('pending','album','sold','unavailable','conflict')),
        deck_guid BLOB CHECK(deck_guid IS NULL OR length(deck_guid)=16),
        updated_at INTEGER NOT NULL CHECK(updated_at>=0),
        reason TEXT NOT NULL,
        PRIMARY KEY(userid,guid),
        CHECK((state='album' AND deck_guid IS NOT NULL) OR (state<>'album' AND deck_guid IS NULL))
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_player_card_states_owner ON player_card_states(userid,state)")
    c.execute("""CREATE TABLE IF NOT EXISTS player_card_sales(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        item_id TEXT NOT NULL,
        amount_cents INTEGER NOT NULL CHECK(amount_cents>=0),
        sold_at INTEGER NOT NULL CHECK(sold_at>=0),
        PRIMARY KEY(userid,guid)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS player_card_decks(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        system_id TEXT NOT NULL,
        created_at INTEGER NOT NULL CHECK(created_at>=0),
        PRIMARY KEY(userid,guid),
        UNIQUE(userid,system_id)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS player_card_slots(
        userid INTEGER NOT NULL,
        deck_guid BLOB NOT NULL CHECK(length(deck_guid)=16),
        item_id TEXT NOT NULL,
        card_guid BLOB NOT NULL CHECK(length(card_guid)=16),
        PRIMARY KEY(userid,deck_guid,item_id),
        UNIQUE(userid,card_guid)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS player_card_requests(
        userid INTEGER NOT NULL,
        request_id TEXT NOT NULL,
        command TEXT NOT NULL,
        fingerprint BLOB NOT NULL CHECK(length(fingerprint)=32),
        touched_guids BLOB NOT NULL CHECK(length(touched_guids)%16=0),
        PRIMARY KEY(userid,request_id)
    )""")


def conn() -> sqlite3.Connection:
    # Share the card-reward connection and migration order; do not recursively
    # initialize or open a second writer from a catch/sale transaction.
    from rf4state import carddrops
    return carddrops.conn()


def _identity(userid, guid=None):
    if type(userid) is not int or not 0 < userid <= _MAX_INT:
        raise ValueError("userid must be a positive integer")
    if guid is None:
        return userid
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16 or not any(guid):
        raise ValueError("card GUID must contain 16 nonzero-total bytes")
    return userid, bytes(guid)


def _timestamp(now):
    value = int(time.time()) if now is None else now
    if type(value) is not int or not 0 <= value <= _MAX_INT:
        raise ValueError("invalid card operation time")
    return value


def _set_initial_state(c, row, state, reason):
    c.execute("INSERT INTO player_card_states(userid,guid,state,updated_at,reason) VALUES(?,?,?,?,?)",
              (row["userid"], row["guid"], state, int(row["acquired_at"]), reason))


def _migrate_pending(c: sqlite3.Connection, card_for_species) -> int:
    """Move only proven grants; a persistent state row is the migration receipt.

    A missing former backpack item stays unavailable. Only the old explicit
    collection receipt proves a never-materialized grant may become pending.
    Purchases, duplicate GUID rows and ambiguous receipts are left untouched.
    """
    migrated = 0
    rows = c.execute("""SELECT p.*,r.item_guid AS receipt_guid,r.item_id AS receipt_item,
                               r.storage AS receipt_storage
                        FROM player_fish_cards p LEFT JOIN catch_card_rolls r
                        ON r.userid=p.userid AND r.fish_guid=p.fish_guid
                        WHERE NOT EXISTS(SELECT 1 FROM player_card_states s
                                         WHERE s.userid=p.userid AND s.guid=p.guid)""").fetchall()
    for row in rows:
        sale = c.execute("SELECT 1 FROM player_card_sales WHERE userid=? AND guid=?",
                         (row["userid"], row["guid"])).fetchone()
        discarded = c.execute("SELECT 1 FROM discarded WHERE userid=? AND guid=?",
                              (row["userid"], row["guid"])).fetchone()
        if sale is not None:
            _set_initial_state(c, row, "sold", "existing_sale_receipt")
            continue
        if discarded is not None:
            _set_initial_state(c, row, "unavailable", "legacy_discarded")
            continue
        if (row["receipt_guid"] != row["guid"] or row["receipt_item"] != row["item_id"]
                or card_for_species(row["species"]) != row["item_id"]):
            _set_initial_state(c, row, "conflict", "unproven_reward")
            continue
        owned = c.execute("SELECT id,item_id,price,count,bought_at FROM inventory WHERE userid=? AND guid=?",
                          (row["userid"], row["guid"])).fetchall()
        if owned and (len(owned) != 1 or owned[0]["item_id"] != row["item_id"]
                      or owned[0]["price"] != 0 or owned[0]["count"] != 1
                      or owned[0]["bought_at"] != row["acquired_at"]):
            _set_initial_state(c, row, "conflict", "inventory_ownership_conflict")
            continue
        if row["receipt_storage"] not in ("inventory", "collection", "pending"):
            _set_initial_state(c, row, "conflict", "unsupported_legacy_storage")
            continue
        if not owned and row["receipt_storage"] == "inventory":
            _set_initial_state(c, row, "unavailable", "legacy_inventory_missing")
            continue
        # A new-format pending receipt normally already has its state row.
        # Missing state is not permission to resurrect a damaged/deleted item.
        if not owned and row["receipt_storage"] == "pending":
            _set_initial_state(c, row, "unavailable", "pending_state_missing")
            continue
        _set_initial_state(c, row, "pending", "legacy_" + row["receipt_storage"])
        if owned:
            c.execute("DELETE FROM inventory WHERE id=?", (owned[0]["id"],))
        c.execute("UPDATE catch_card_rolls SET storage='pending' WHERE userid=? AND fish_guid=?",
                  (row["userid"], row["fish_guid"]))
        migrated += 1
    return migrated


def register_pending(connection: sqlite3.Connection, userid: int, guid: bytes, now: int) -> None:
    """Register a new saved card in its caller-owned catch transaction."""
    userid, guid = _identity(userid, guid)
    timestamp = _timestamp(now)
    if not connection.in_transaction:
        raise ValueError("pending card registration requires an active transaction")
    row = connection.execute("SELECT 1 FROM player_fish_cards WHERE userid=? AND guid=?",
                             (userid, guid)).fetchone()
    if row is None:
        raise LookupError("pending card requires saved provenance")
    connection.execute("INSERT INTO player_card_states(userid,guid,state,updated_at,reason) "
                       "VALUES(?,?,'pending',?,'catch_drop')", (userid, guid, timestamp))


_INSTANCE_QUERY = """SELECT p.*,s.state,s.deck_guid,s.updated_at,s.reason
                     FROM player_fish_cards p JOIN player_card_states s
                     ON s.userid=p.userid AND s.guid=p.guid"""


def get_instance(userid: int, guid: bytes, *, connection=None) -> dict | None:
    """Read an actively owned pending/album instance, never a sold history row."""
    userid, guid = _identity(userid, guid)
    c = conn() if connection is None else connection
    row = c.execute(_INSTANCE_QUERY + " WHERE p.userid=? AND p.guid=? AND s.state IN ('pending','album')",
                    (userid, guid)).fetchone()
    return dict(row) if row is not None else None


def list_pending(userid: int, connection=None) -> list[dict]:
    userid = _identity(userid)
    c = conn() if connection is None else connection
    return [dict(row) for row in c.execute(_INSTANCE_QUERY +
        " WHERE p.userid=? AND s.state='pending' ORDER BY p.acquired_at,p.guid", (userid,))]


def list_album(userid: int, connection=None) -> list[dict]:
    userid = _identity(userid)
    c = conn() if connection is None else connection
    return [dict(row) for row in c.execute(_INSTANCE_QUERY + """
        JOIN player_card_slots slot ON slot.userid=p.userid AND slot.card_guid=p.guid
                                   AND slot.deck_guid=s.deck_guid AND slot.item_id=p.item_id
        JOIN player_card_decks d ON d.userid=slot.userid AND d.guid=slot.deck_guid
        WHERE p.userid=? AND s.state='album' ORDER BY p.acquired_at,p.guid""", (userid,))]


def list_decks(userid: int, connection=None) -> list[dict]:
    userid = _identity(userid)
    c = conn() if connection is None else connection
    return [dict(row) for row in c.execute(
        "SELECT d.*,COALESCE(r.sealed_at,0) AS sealed_at FROM player_card_decks d "
        "LEFT JOIN player_card_deck_claims r ON r.userid=d.userid AND r.deck_guid=d.guid "
        "WHERE d.userid=? ORDER BY d.created_at,d.guid", (userid,))]


def seal(userid: int, deck_guid: bytes, *, now=None, prepare=None) -> dict:
    """Explicit native 27/4: seal a complete owned deck and grant its reward once."""
    from rf4state import carddrops, profileawards
    import json
    userid, deck_guid = _identity(userid, deck_guid)
    timestamp = _timestamp(now)
    if timestamp <= 0:
        raise ValueError("invalid sealing time")
    definitions = json.loads(carddrops.DEFINITIONS_PATH.read_text(encoding="utf-8"))["decks"]
    with dbutil.write_transaction(conn()) as c:
        deck = c.execute("SELECT * FROM player_card_decks WHERE userid=? AND guid=?",
                         (userid, deck_guid)).fetchone()
        if deck is None:
            raise LookupError("card deck does not belong to this account")
        definition = definitions[deck["system_id"]]
        needed = set(definition["cards"])
        owned = {r["item_id"] for r in list_album(userid, connection=c)
                 if r["deck_guid"] == deck_guid}
        if not needed or owned != needed:
            raise ValueError("card deck is incomplete")
        prizes = definition.get("reward_items")
        if (not prizes or any(sid not in profileawards._award_items() for sid in prizes)
                or definition.get("reward_points") != 1):
            raise ValueError("card deck reward definition is unavailable")
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise LookupError("account does not exist")
        fresh = c.execute("INSERT OR IGNORE INTO player_card_deck_claims VALUES(?,?,?,?)",
                          (userid, deck["system_id"], deck_guid, timestamp)).rowcount == 1
        if fresh:
            c.execute("INSERT INTO skill_point_rewards VALUES(?,'card_deck',?,1,?)",
                      (userid, deck["system_id"], timestamp))
            for sid in prizes:
                profileawards._grant(c, userid, "card_deck:" + deck["system_id"] + ":" + sid,
                                     sid, timestamp, "card_deck")
        result = {"deck": dict(deck), "awarded": fresh, "points": 1 if fresh else 0}
        if prepare is not None:
            prepare(c, result)
        return result


def collect(userid: int, deck_system_id: str, deck_guid: bytes, card_guid: bytes, *, now=None, prepare=None) -> dict:
    """Choose one pending instance for an empty native deck slot.

    Guid.Empty requests the account's deck of this definition, creating it
    once if needed. A filled slot is not replaced implicitly; remove first.
    """
    from rf4state import carddrops
    import json
    userid, card_guid = _identity(userid, card_guid)
    if not isinstance(deck_guid, (bytes, bytearray)) or len(deck_guid) != 16:
        raise ValueError("deck GUID must contain 16 bytes")
    deck_guid = bytes(deck_guid)
    definitions = json.loads(carddrops.DEFINITIONS_PATH.read_text(encoding="utf-8"))["decks"]
    if not isinstance(deck_system_id, str) or deck_system_id not in definitions:
        raise ValueError("unknown native card deck")
    timestamp = _timestamp(now)
    with dbutil.write_transaction(conn()) as c:
        card = get_instance(userid, card_guid, connection=c)
        if card is None or card["item_id"] not in definitions[deck_system_id]["cards"]:
            raise ValueError("card is not owned or does not belong to this deck")
        legacy_guid = uuid.uuid5(uuid.NAMESPACE_URL,
            f"rf4:profile-card-deck:{userid}:{deck_system_id}:native").bytes
        legacy_alias = deck_guid if deck_guid == legacy_guid else None
        if any(deck_guid) and legacy_alias is None:
            raw = c.execute("SELECT * FROM player_card_decks WHERE userid=? AND guid=? AND system_id=?",
                            (userid, deck_guid, deck_system_id)).fetchone()
            if raw is None:
                raise LookupError("card deck does not belong to this account/definition")
        else:
            raw = c.execute("SELECT * FROM player_card_decks WHERE userid=? AND system_id=?",
                            (userid, deck_system_id)).fetchone()
        created = raw is None
        if created:
            deck_guid = legacy_alias or uuid.uuid4().bytes
            c.execute("INSERT INTO player_card_decks(userid,guid,system_id,created_at) VALUES(?,?,?,?)",
                      (userid, deck_guid, deck_system_id, timestamp))
            deck = {"userid": userid, "guid": deck_guid, "system_id": deck_system_id, "created_at": timestamp}
        else:
            deck = dict(raw)
            deck_guid = deck["guid"]
        slot = c.execute("SELECT card_guid FROM player_card_slots WHERE userid=? AND deck_guid=? AND item_id=?",
                         (userid, deck_guid, card["item_id"])).fetchone()
        retired = []
        if card["state"] == "album":
            if card["deck_guid"] != deck_guid or slot is None or slot["card_guid"] != card_guid:
                raise ValueError("card is already collected in another deck")
            changed = False
        else:
            if slot is not None:
                sealed = c.execute("SELECT 1 FROM player_card_deck_claims WHERE userid=? AND deck_guid=?",
                                   (userid, deck_guid)).fetchone()
                if sealed is None:
                    raise ValueError("deck slot is occupied; remove the selected card first")
                # Native UI explicitly confirms adding a new card to a laminated
                # slot. The previous laminated card must never become saleable.
                old = get_instance(userid, slot["card_guid"], connection=c)
                if old is None or old["state"] != "album" or old["deck_guid"] != deck_guid:
                    raise ValueError("sealed deck slot has no matching card")
                retired = [bytes(old["guid"])]
                c.execute("UPDATE player_card_states SET state='unavailable',deck_guid=NULL,updated_at=?,"
                          "reason='sealed_replaced' WHERE userid=? AND guid=?",
                          (timestamp, userid, old["guid"]))
                c.execute("DELETE FROM player_card_slots WHERE userid=? AND card_guid=?", (userid, old["guid"]))
            c.execute("INSERT INTO player_card_slots(userid,deck_guid,item_id,card_guid) VALUES(?,?,?,?)",
                      (userid, deck_guid, card["item_id"], card_guid))
            c.execute("UPDATE player_card_states SET state='album',deck_guid=?,updated_at=?,reason='player_collect' "
                      "WHERE userid=? AND guid=?", (deck_guid, timestamp, userid, card_guid))
            changed = True
        result = {"changed": changed, "created_deck": created, "deck": deck,
                  "retired": retired,
                  "legacy_alias": legacy_alias if legacy_alias != deck_guid else None,
                  "card": get_instance(userid, card_guid, connection=c)}
        if prepare is not None:
            prepare(c, result)
        return result


def remove(userid: int, card_guid: bytes, *, now=None, prepare=None) -> dict:
    """Return the selected instance to pending; retain the persistent empty deck."""
    userid, card_guid = _identity(userid, card_guid)
    timestamp = _timestamp(now)
    with dbutil.write_transaction(conn()) as c:
        card = get_instance(userid, card_guid, connection=c)
        if card is None:
            raise LookupError("card does not belong to this account")
        deck = None
        changed = card["state"] == "album"
        if changed:
            if c.execute("SELECT 1 FROM player_card_deck_claims WHERE userid=? AND deck_guid=?",
                         (userid, card["deck_guid"])).fetchone() is not None:
                raise ValueError("sealed cards cannot be removed")
            raw = c.execute("SELECT d.* FROM player_card_decks d JOIN player_card_slots slot "
                            "ON slot.userid=d.userid AND slot.deck_guid=d.guid "
                            "WHERE d.userid=? AND d.guid=? AND slot.card_guid=? AND slot.item_id=?",
                            (userid, card["deck_guid"], card_guid, card["item_id"])).fetchone()
            if raw is None:
                raise ValueError("collected card has no matching owned deck slot")
            deck = dict(raw)
            c.execute("DELETE FROM player_card_slots WHERE userid=? AND card_guid=?", (userid, card_guid))
            c.execute("UPDATE player_card_states SET state='pending',deck_guid=NULL,updated_at=?,reason='player_remove' "
                      "WHERE userid=? AND guid=?", (timestamp, userid, card_guid))
        result = {"changed": changed, "deck": deck, "card": get_instance(userid, card_guid, connection=c)}
        if prepare is not None:
            prepare(c, result)
        return result


def sell_cards(userid: int, guids, price_for, *, quoted_cents: int, now=None, prepare=None) -> dict:
    """Sell a validated pending-card batch atomically, in integer silver cents.

    price_for(saved_instance) is a trusted server definition lookup, never a
    client-supplied price. The client total only validates the complete quote.
    Existing sale receipts are idempotent and retain their original price.
    prepare(connection, result), when given, encodes/validates the reply before
    commit; it must neither commit nor open another writing connection.
    """
    userid = _identity(userid)
    if not isinstance(guids, (list, tuple)) or not guids or len(guids) > 65535:
        raise ValueError("card sale requires a nonempty GUID list")
    targets = [_identity(userid, guid)[1] for guid in guids]
    if len(set(targets)) != len(targets):
        raise ValueError("duplicate card GUID in sale")
    if type(quoted_cents) is not int or not 0 <= quoted_cents <= _MAX_INT:
        raise ValueError("card quote must be nonnegative integer silver cents")
    if not callable(price_for):
        raise ValueError("server card price lookup is required")
    timestamp = _timestamp(now)
    with dbutil.write_transaction(conn()) as c:
        account = c.execute("SELECT money FROM accounts WHERE userid=?", (userid,)).fetchone()
        if account is None:
            raise LookupError("account does not exist")
        balance = account["money"]
        if type(balance) is not int or not 0 <= balance <= _MAX_INT:
            raise ValueError("invalid account balance")
        sales, fresh, total, paid = [], [], 0, 0
        for guid in targets:
            receipt = c.execute("SELECT * FROM player_card_sales WHERE userid=? AND guid=?",
                                (userid, guid)).fetchone()
            if receipt is not None:
                entry = dict(receipt)
                entry["replayed"] = True
            else:
                card = get_instance(userid, guid, connection=c)
                if card is None or card["state"] != "pending":
                    raise ValueError("only owned pending cards can be sold")
                price = price_for(card)
                if type(price) is not int or not 0 <= price <= _MAX_INT:
                    raise ValueError("card has no valid server sale price")
                entry = {"userid": userid, "guid": guid, "item_id": card["item_id"],
                         "amount_cents": price, "sold_at": timestamp, "replayed": False}
                fresh.append(entry)
                paid += price
            total += entry["amount_cents"]
            sales.append(entry)
        if total != quoted_cents:
            raise ValueError("card sale quote differs from server prices")
        if paid > _MAX_INT - balance:
            raise OverflowError("card sale exceeds account silver limit")
        for entry in fresh:
            changed = c.execute("UPDATE player_card_states SET state='sold',updated_at=?,reason='player_sale' "
                                "WHERE userid=? AND guid=? AND state='pending'",
                                (timestamp, userid, entry["guid"])).rowcount
            if changed != 1:
                raise ValueError("card ownership changed during sale")
            c.execute("INSERT INTO player_card_sales(userid,guid,item_id,amount_cents,sold_at) VALUES(?,?,?,?,?)",
                      (userid, entry["guid"], entry["item_id"], entry["amount_cents"], timestamp))
        if paid:
            c.execute("UPDATE accounts SET money=money+? WHERE userid=?", (paid, userid))
        result = {"sales": sales, "total_cents": total, "paid_cents": paid, "balance_cents": balance + paid}
        if prepare is not None:
            prepare(c, result)
        return result


def execute_request(userid, request_id, command, arguments, operation, refresh):
    """Commit an RPC receipt with its action; replay refreshes current ownership.

    Returning an old encoded collection response could resurrect a card in the
    UI after a later sale. Keep affected identities and rebuild their current
    state instead. Direct state operations still have their own transactions.
    """
    userid = _identity(userid)
    if request_id is not None and (not isinstance(request_id, str) or not request_id
                                   or len(request_id) > 256):
        raise ValueError("invalid card request identity")
    fingerprint = hashlib.sha256(arguments).digest()
    with dbutil.write_transaction(conn()) as c:
        if request_id is not None:
            receipt = c.execute("SELECT * FROM player_card_requests WHERE userid=? AND request_id=?",
                                (userid, request_id)).fetchone()
            if receipt is not None:
                if receipt["command"] != command or receipt["fingerprint"] != fingerprint:
                    raise ValueError("card request identity reused with different arguments")
                raw = receipt["touched_guids"]
                return refresh(c, [raw[p:p+16] for p in range(0, len(raw), 16)])
        result = operation(c)
        if request_id is not None:
            touched = list(dict.fromkeys(_identity(userid, guid)[1] for guid in result["guids"]))
            c.execute("INSERT INTO player_card_requests VALUES(?,?,?,?,?)",
                      (userid, request_id, command, fingerprint, b"".join(touched)))
        return result["payload"]
