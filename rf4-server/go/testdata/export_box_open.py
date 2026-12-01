"""Run via tools/run_tests.py --child go/testdata/export_box_open.py --scratch TEMP.

Reference 4/8 box opening: stacked contents, separate instances and a box
that is used up, compared by the resulting backpack rows.
"""
import json
import struct
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory

STOCK = [("box_AV_shamp_1l_10", 2), ("AV_shamp1_pack_6_8", 1), ("box_mix_combi_10", 1), ("AV_shamp_1l", 3)]
OPEN = [0, 0, 1, 2]
uid = accounts.create("boxes", level=1)
with inventory.conn() as c:
    c.execute("DELETE FROM inventory WHERE userid=?", (uid,))
    for n, (sid, count) in enumerate(STOCK):
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)",
                  (uid, bytes([0x60 + n]) * 16, sid, count, n + 1))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("boxes", uid, "boxes", 1)
h._conn = Mock(session=sess)
for method in ("_schedule_item_push", "_push_many", "_push_element_refresh"):
    setattr(h, method, Mock())
replies = []
for n in OPEN:
    args = bytes([2, 0, 0x0d]) + struct.pack("<i", 0) + b"\x0c" + bytes([0x60 + n]) * 16 + b"\x00"
    replies.append(h.handle("4/8", px.REQUEST_PREFIX + args, sess).hex())
with inventory.conn() as c:
    rows = [[r["item_id"], r["count"]] for r in c.execute(
        "SELECT item_id,count FROM inventory WHERE userid=? ORDER BY item_id,count", (uid,))]
Path(__file__).with_name("box_open.json").write_text(json.dumps(dict(stock=STOCK, open=OPEN, replies=replies, rows=rows),
                                                              indent=1) + "\n", encoding="utf-8")
print(rows)
