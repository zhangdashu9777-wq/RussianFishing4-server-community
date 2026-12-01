"""Personal-card storage (container 18) and explicitly selected collection decks.

Loose cards have no parent. Collected cards have one saved deck parent and
are present both in the flat storage and in the profile's DTO11304 graph.
"""
from __future__ import annotations

from functools import lru_cache
import json

from rf4proto import phoenix as px
from rf4server import dtomodel, items, keepnet
from rf4state import carddrops, cardstorage, catchtime

CONTAINER = 18


@lru_cache(maxsize=1)
def definitions():
    return json.loads(carddrops.DEFINITIONS_PATH.read_text(encoding="utf-8"))


def _item_fields(type_id, system_id, guid, timestamp):
    definition, _, visual = items.item_definition(system_id)
    fields = items._blank_fields(items.layouts(), type_id)
    fields.update({dtomodel.FIELD_GUID: guid, dtomodel.FIELD_DEF: definition,
                   dtomodel.FIELD_KIND: visual | 0x800, dtomodel.FIELD_CONTAINER: 18,
                   dtomodel.FIELD_CONDITION: 1.0, dtomodel.FIELD_CONDITION2: 1.0,
                   dtomodel.FIELD_FILETIME: catchtime.filetime(timestamp),
                   dtomodel.FIELD_TICKS: catchtime.modified_ticks()})
    return fields


def card_object(row, deck_guid):
    """Use the saved catch's actual species, size, bait, place and capture time."""
    native_species = definitions()["cards"][row["item_id"]]["species"]
    fish = keepnet.element_for({
        "system_id": native_species, "weight_g": row["weight_g"],
        "length_m": row.get("length_m") or 0, "fish_size": row.get("grade") or 0,
        "guid": bytes(row["fish_guid"]), "caught_at": row.get("caught_at"),
        "place": row.get("place"), "bait": row.get("bait"), "rarity": row.get("rarity") or 0,
    }, container=4, use45=True)
    _, source, end = dtomodel.decode_value(items.layouts(), fish)
    if end != len(fish):
        raise ValueError("profile card source fish has trailing bytes")
    source["fields"]["odflendafcg"] = bytes(row["guid"])
    fields = _item_fields(11301, row["item_id"], bytes(row["guid"]), row["acquired_at"])
    fields["odflendafcg"] = deck_guid
    fields["peipahjmida"] = source
    return {"type": 11301, "fields": fields}


def pending_object(row):
    """The profile cards explorer lists loose cards from native container 18."""
    return card_object(row, None)


def reward_object(userid: int, reward: dict, *, connection):
    """Build only a fresh award from its saved fish before the transaction commits."""
    if not reward.get("awarded"):
        return None
    if not connection.in_transaction or reward.get("storage") != "pending":
        raise ValueError("card delivery requires an active pending-card award transaction")
    row = carddrops.get_card(userid, reward["guid"], connection=connection)
    if row is None or (row["item_id"], row["species"]) != (reward["item_id"], reward["species"]):
        raise ValueError("card delivery disagrees with the saved reward")
    if row["state"] != "pending" or row["deck_guid"] is not None:
        raise ValueError("new card must await the player's collection/sale choice")
    return pending_object(row)


def decks(userid: int, *, connection=None):
    """One actual instance per saved deck, containing only player-selected cards."""
    c = cardstorage.conn() if connection is None else connection
    members = {}
    for row in cardstorage.list_album(userid, connection=c):
        members.setdefault(bytes(row["deck_guid"]), []).append(row)
    result = []
    for deck in cardstorage.list_decks(userid, connection=c):
        guid = bytes(deck["guid"])
        owned = members.get(guid, [])
        fields = _item_fields(11304, deck["system_id"], guid, deck["created_at"])
        fields["mjbciidhldo"] = {"name": "362", "items": [card_object(row, guid) for row in owned]}
        fields["mkkhpfgnjei"] = catchtime.filetime(deck["sealed_at"]) if deck.get("sealed_at") else 0
        result.append({"type": 11304, "fields": fields})
    return result


def storage_guids(userid: int, *, connection=None) -> list[bytes]:
    # Unsealed native decks resolve members from the flat container by parent.
    c = cardstorage.conn() if connection is None else connection
    return ([bytes(row["guid"]) for row in cardstorage.list_pending(userid, connection=c)]
            + [bytes(row["guid"]) for row in cardstorage.list_album(userid, connection=c)]
            + [bytes(row["guid"]) for row in cardstorage.list_decks(userid, connection=c)])


def page(userid: int, offset: int, count: int) -> bytes:
    return px.enc_guid_array(storage_guids(userid)[offset:offset + count])


def objects(userid: int, requested, *, connection=None) -> list[dict]:
    """Owned storage details, including a selected child requested by its GUID."""
    c = cardstorage.conn() if connection is None else connection
    by_guid = {obj["fields"][dtomodel.FIELD_GUID]: obj for obj in decks(userid, connection=c)}
    result = []
    for guid in requested:
        obj = by_guid.get(guid)
        if obj is None:
            row = cardstorage.get_instance(userid, guid, connection=c)
            if row is not None:
                obj = card_object(row, row["deck_guid"])
        if obj is not None:
            result.append(obj)
    return result


def details(userid: int, requested, *, connection=None) -> bytes:
    values = objects(userid, requested, connection=connection)
    return dtomodel.encode_value(items.layouts(), {"name": "61", "items": values})


def update(userid: int, changed=(), removed=(), *, connection, sealed=False, rewarded=False) -> bytes:
    """DTO800 refreshes changed cards/decks; only actual sales delete GUIDs."""
    values = objects(userid, list(dict.fromkeys(changed)), connection=connection)
    array = dtomodel.encode_value(items.layouts(), {"name": "61", "items": values}) if values else b"\x00"
    body = array + b"\x00" + (px.enc_guid_array(list(removed)) if removed else b"\x00")
    if not sealed:
        return px.enc_object(800, body)
    # Native 0x79ea6c rejects a null/empty gift array. Type 4 selects the
    # collection reward title (jump table 0xd4c04c -> 0xd4beec).
    from rf4server import profileawards
    prizes = []
    if rewarded:
        for guid in changed:
            rows = connection.execute("SELECT a.* FROM profile_awards a JOIN player_card_decks d "
                "ON a.userid=d.userid AND a.award_key='card_deck:'||d.system_id||':'||a.item_id "
                "WHERE d.userid=? AND d.guid=? AND a.source='card_deck'", (userid, guid))
            prizes.extend(profileawards.award_object(dict(row)) for row in rows)
    rewards = {"name": "173", "items": [{"type": 811, "fields": {
        "fjfejmomhed": 4, "kbobbfmmibp": 1 if rewarded else 0,
        "nbkhfhenbag": {"name": "61", "items": prizes} if prizes else None,
        "fmpbnollnmf": None}}]}
    # Prize objects are display-only here; they never enter the inventory arrays.
    return px.enc_object(809, dtomodel.encode_value(items.layouts(), rewards) + body)
