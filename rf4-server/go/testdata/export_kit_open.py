"""Run via tools/run_tests.py --child go/testdata/export_kit_open.py --scratch TEMP.

Reference 4/8 on kits: a rod kit opened twice (the second uses it up), a
bait kit and a 12-bottle pack whose bottles stay separate.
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
from rf4state import accounts, inventory

KITS = {"box_cast": bytes([0x61]) * 16, "box_baits_01": bytes([0x62]) * 16, "tungus_12pack": bytes([0x63]) * 16}
POD = bytes([0x64]) * 16
uid = accounts.create("kitopen", level=1)
with inventory.conn() as c:
    for n, (sid, guid) in enumerate(KITS.items()):
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,1793948400)",
                  (uid, guid, sid, 2 if sid == "box_cast" else 1))
    c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'rod_pod_03al',1,1793948400)", (uid, POD))
    before = {bytes(r[0]) for r in c.execute("SELECT guid FROM inventory WHERE userid=?", (uid,))}
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("kitopen", uid, "kitopen", 1)
h._conn = Mock(session=sess)
h._push_element_refresh = Mock()
h._push_many = Mock()
h._schedule_item_push = Mock()
steps = [KITS["box_cast"], KITS["box_cast"], KITS["box_baits_01"], KITS["tungus_12pack"], POD]
replies = []
for guid in steps:
    args = bytes([2, 0]) + b"\x0d" + struct.pack("<i", 0) + b"\x0c" + guid + b"\x00"
    replies.append(h.handle("4/8", px.REQUEST_PREFIX + args, sess).hex())
with inventory.conn() as c:
    rows = sorted([r[0], r[1]] for r in c.execute("SELECT item_id,count FROM inventory WHERE userid=? AND guid NOT IN (%s)"
                                                  % ",".join("?" * len(before)), (uid, *before)))
    kits = sorted([r[0], r[1]] for r in c.execute("SELECT item_id,count FROM inventory WHERE userid=? AND item_id IN (?,?,?)",
                                                  (uid, *KITS)))
Path(__file__).with_name("kit_open.json").write_text(json.dumps(dict(
    steps=[g.hex() for g in steps], replies=replies, added=rows, kits=kits), indent=1) + "\n", encoding="utf-8")
print(rows, kits)
