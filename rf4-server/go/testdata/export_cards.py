"""Run via tools/run_tests.py --child go/testdata/export_cards.py --scratch TEMP.

Reference personal card storage (container 18) reads and the native card
actions 27/1-27/4 on a disposable save: first collection into a new deck,
collect, remove, sell, completing and sealing a deck, then details.
"""
import json
import struct
import sys
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import cardprotocol, handlers
from rf4server.templates import Templates
from rf4state import accounts, carddrops, cardstorage, catchtime

DECK = "tcdeck_carp"
DECK_GUID = bytes([0xdc]) * 16
TICKS = 638000000000000000
defs = json.loads(carddrops.DEFINITIONS_PATH.read_text(encoding="utf-8"))
items = list(defs["decks"][DECK]["cards"]) + ["card_a_catfish", "card_a_char"]
uid = accounts.create("cards", level=1)
cards = []
with cardstorage.conn() as c:
    for n, item in enumerate(items):
        guid, fish = bytes([0x40 + n]) * 16, bytes([0x80 + n]) * 16
        c.execute("""INSERT INTO player_fish_cards(userid,fish_guid,guid,item_id,species,weight_g,length_m,grade,rarity,bait,place,
            caught_at,acquired_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'catch_drop')""",
                  (uid, fish, guid, item, defs["cards"][item]["species"], 1000 + n, 0.3 + n / 100, 2 + n % 3, n % 2,
                   "bloodworm" if n % 2 else None, "level_001_lake" if n % 3 else None, 1795000000.5 + n, 1795000000 + n))
        c.execute("INSERT INTO player_card_states(userid,guid,state,updated_at,reason) VALUES(?,?,'pending',?,'catch_drop')",
                  (uid, guid, 1795000000 + n))
        cards.append(guid)


def i32(marker, value):
    return bytes([marker]) + struct.pack("<i", value)


def guids(values):
    return b"\x06" + struct.pack("<H", len(values)) + b"".join(values)


def collect(card, deck):
    return (bytes([3, 0]) + b"\x14" + bytes([len(DECK)]) + DECK.encode()
            + (b"\x0c" + deck if deck else b"\x17") + b"\x0c" + card + b"\x00")


sell_price = cardprotocol.sale_price(items[19])
steps = [("4/1", bytes([1, 0]) + i32(0x0d, 18) + b"\x00"),
         ("4/4", bytes([3, 0]) + i32(0x0d, 18) + i32(0x10, 0) + i32(0x10, 500) + b"\x00"),
         ("27/2", collect(cards[0], None)),
         ("27/2", collect(cards[1], DECK_GUID)),
         ("27/3", bytes([1, 0]) + b"\x0c" + cards[1] + b"\x00"),
         ("27/1", bytes([2, 0]) + guids([cards[19]]) + b"\x11" + struct.pack("<q", sell_price) + b"\x00")]
steps += [("27/2", collect(card, DECK_GUID)) for card in cards[1:19]]
steps += [("27/4", bytes([1, 0]) + b"\x0c" + DECK_GUID + b"\x00"),
          ("4/4", bytes([3, 0]) + i32(0x0d, 18) + i32(0x10, 0) + i32(0x10, 500) + b"\x00"),
          ("4/5", bytes([2, 0]) + i32(0x0d, 18) + guids([DECK_GUID, cards[20], cards[19], cards[5]]) + b"\x00")]
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("cards", uid, "cards", 1)
h._conn = Mock(session=sess)
replies = []
with patch.object(catchtime, "modified_ticks", return_value=TICKS), \
     patch("rf4state.cardstorage.uuid.uuid4", return_value=uuid.UUID(bytes=DECK_GUID)), \
     patch("rf4state.cardstorage.time.time", return_value=1795100000):
    for cmd, args in steps:
        out = h.handle(cmd, px.REQUEST_PREFIX + args, sess)
        replies.append(out.hex() if isinstance(out, bytes) else None)
with cardstorage.conn() as c:
    state = {table: [[v.hex() if isinstance(v, bytes) else v for v in row] for row in c.execute(
        "SELECT * FROM " + table + " WHERE userid=? ORDER BY 2,3", (uid,))]
        for table in ("player_card_states", "player_card_slots", "player_card_decks", "player_card_deck_claims",
                      "player_card_sales", "skill_point_rewards")}
    state["profile_awards"] = [[v.hex() if isinstance(v, bytes) else v for v in row] for row in c.execute(
        "SELECT * FROM profile_awards WHERE userid=? AND source='card_deck' ORDER BY award_key", (uid,))]
    money = c.execute("SELECT money FROM accounts WHERE userid=?", (uid,)).fetchone()[0]
Path(__file__).with_name("cards.json").write_text(json.dumps(dict(
    uid=uid, items=items, ticks=TICKS, deck=DECK_GUID.hex(), now=1795100000,
    steps=[[cmd, args.hex()] for cmd, args in steps], replies=replies, state=state, money=money), indent=1) + "\n",
    encoding="utf-8")
print(len(steps), "steps")
