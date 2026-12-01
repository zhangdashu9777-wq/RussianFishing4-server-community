"""Run via tools/run_tests.py --child go/testdata/export_tickets_flow.py --scratch TEMP.

Reference boat tickets on the North Sea: 3/7 queries and a chosen B ticket,
a quad query (placeholder), 4/8 on a wrong-map and an A ticket, then the
online countdown running out.
"""
import json
import struct
import sys
from pathlib import Path
from unittest.mock import Mock, patch

patch("time.time", return_value=1793948400).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, boattickets, inventory, places

T = {"ticket_boat_norw_sea_b_24": bytes([0x51]) * 16, "ticket_boat_norw_sea_a_24": bytes([0x52]) * 16,
     "ticket_boat_komar_24": bytes([0x53]) * 16}
uid = accounts.create("tickets", level=1)
places.save(uid, "level_012_north_sea")
with inventory.conn() as c:
    for sid, guid in T.items():
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,1793948400)", (uid, guid, sid))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("tickets", uid, "tickets", 1)
h._conn = Mock(session=sess)
h._push_element_refresh = Mock()


def ticket_args(kind, guid=None):
    return bytes([2, 0]) + b"\x0d" + struct.pack("<i", kind) + (b"\x0c" + guid if guid else b"\x17") + b"\x00"


def use_args(guid):
    return bytes([2, 0]) + b"\x0d" + struct.pack("<i", 0) + b"\x0c" + guid + b"\x00"


steps = [("3/7", ticket_args(1)), ("3/7", ticket_args(1, T["ticket_boat_norw_sea_b_24"])), ("3/7", ticket_args(1)),
         ("3/7", ticket_args(4)), ("4/8", use_args(T["ticket_boat_komar_24"])),
         ("4/8", use_args(T["ticket_boat_norw_sea_a_24"])), ("3/7", ticket_args(2))]
replies = []
for cmd, args in steps:
    try:
        replies.append(h.handle(cmd, px.REQUEST_PREFIX + args, sess).hex())
    except handlers.RpcError:
        replies.append("error")
with boattickets.conn() as c:
    boattickets.elapse(c, uid, 3000)
    remaining = sorted([r[0].hex(), r[1]] for r in c.execute("SELECT guid,remaining_seconds FROM boat_ticket_time WHERE userid=?", (uid,)))
    boattickets.elapse(c, uid, 1000)
expired = sorted(r["guid"].hex() for r in boattickets.expire(uid))
with inventory.conn() as c:
    left = sorted(r[0] for r in c.execute("SELECT item_id FROM inventory WHERE userid=? AND item_id LIKE 'ticket_%'", (uid,)))
Path(__file__).with_name("tickets_flow.json").write_text(json.dumps(dict(
    steps=[[cmd, args.hex()] for cmd, args in steps], replies=replies, remaining=remaining, expired=expired, left=left),
    indent=1) + "\n", encoding="utf-8")
print(["error" if r == "error" else len(r) // 2 for r in replies], remaining, expired, left)
