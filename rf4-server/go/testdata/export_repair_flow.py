"""Run via tools/run_tests.py --child go/testdata/export_repair_flow.py --scratch TEMP.

Reference the workshop: 21/1 list, 21/2 details of a worn rod and reel,
21/3 preview, 21/4 silver and gold payments and a free replay, then the
reel's gear replaced by its first alternative (preview, payment, listing).
"""
import json
import struct
import sys
from pathlib import Path
from unittest.mock import Mock, patch

patch("time.time", return_value=1793948400).start()  # as export_lure_hooks.py
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers, items
from rf4server.templates import Templates
from rf4state import accounts, inventory, wear

ROD = bytes([0x71]) * 16
REEL = bytes([0x74]) * 16
REEL_ID = "bclp_5004"
uid = accounts.create("repair", level=1)
with inventory.conn() as c:
    c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'feeder_10048_FD390',1,1793948400)", (uid, ROD))
    c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,1793948400)", (uid, REEL, REEL_ID))
with accounts.conn() as c:
    c.execute("UPDATE accounts SET money=5000000,gold=900 WHERE userid=?", (uid,))
with wear.conn() as c:
    for guid, part, used in ((ROD, "rod.rings", 9000), (REEL, "reel.gear", 6000), (REEL, "reel.bearing", 10)):
        c.execute("INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,0,1)", (uid, guid, part, used))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("repair", uid, "repair", 1)
h._conn = Mock(session=sess)
h._push_element_refresh = Mock()
h._push_wallet = Mock()


def order(guid, parts, use_gold, amount):
    rows = b"".join(b"\x01" + struct.pack("<I", 17509) + bytes([items.item_definition(p["system_id"])[1]])
                    + bytes([len(p["system_id"])]) + p["system_id"].encode() for p in parts)
    return (b"\x02\x00\x14\xff\x01" + struct.pack("<I", 17510) + guid + b"\x03\x03503" + struct.pack("<H", len(parts))
            + rows + bytes([use_gold]) + struct.pack("<q", amount))


def quote(parts, use_gold):
    shown = [handlers.repair_price(p["cond"], first=True) or 1 for p in parts]
    return sum(handlers.repair_gold(c) for c in shown) if use_gold else sum(shown)


def detail(guid):
    return [p for p in wear.repair_parts(h._element_for_guid(sess, guid))]


def typed_guid(guid):
    return bytes([1, 0]) + b"\x0c" + guid


rod_parts = [p for p in detail(ROD) if p["part"] == "rod.rings"]
reel_parts = [p for p in detail(REEL) if p["part"] in ("reel.gear", "reel.bearing")]
steps = [("21/1", b"\x00\x00"), ("21/2", typed_guid(ROD)), ("21/2", typed_guid(REEL)),
         ("21/3", order(REEL, reel_parts, False, 0)),
         ("21/4", order(REEL, reel_parts, False, quote(reel_parts, False))),
         ("21/4", order(ROD, rod_parts, True, quote(rod_parts, True))),
         ("21/4", order(ROD, rod_parts, True, quote(rod_parts, True)))]
replies = [h.handle(cmd, px.REQUEST_PREFIX + args, sess).hex() for cmd, args in steps]
# Replace the reel's gear with its first listed alternative, then list again.
gear = next(p for p in detail(REEL) if p["part"] == "reel.gear")
gear_class = items.item_definition(gear["system_id"])[1]
alt = next(sid for sid in items.part_candidates(REEL_ID, gear_class, gear["system_id"]) if sid != gear["system_id"])
swap = [{"system_id": alt}]
price = handlers.REPAIR_WORK_CENTS + items.part_price_cents(alt, gear_class)
for cmd, args in (("21/3", order(REEL, swap, False, 0)), ("21/4", order(REEL, swap, False, price)),
                  ("21/2", typed_guid(REEL))):
    steps.append((cmd, args))
    replies.append(h.handle(cmd, px.REQUEST_PREFIX + args, sess).hex())
with wear.conn() as c:
    overrides = [[r[0].hex(), r[1], r[2]] for r in c.execute("SELECT owner_guid,part,system_id FROM item_part_override WHERE userid=?", (uid,))]
with accounts.conn() as c:
    wallet = list(c.execute("SELECT money,gold FROM accounts WHERE userid=?", (uid,)).fetchone())
with wear.conn() as c:
    worn = [[r[0].hex(), r[1], r[2], r[3]] for r in c.execute("SELECT owner_guid,part,used,broken FROM item_wear WHERE userid=? ORDER BY owner_guid,part", (uid,))]
Path(__file__).with_name("repair_flow.json").write_text(json.dumps(dict(
    reel=REEL_ID, steps=[[cmd, args.hex()] for cmd, args in steps], replies=replies, wallet=wallet, wear=worn,
    overrides=overrides), indent=1) + "\n", encoding="utf-8")
print(wallet, worn, overrides)
