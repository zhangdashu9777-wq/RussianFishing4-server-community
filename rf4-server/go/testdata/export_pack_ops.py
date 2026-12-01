"""Run via tools/run_tests.py --child go/testdata/export_pack_ops.py --scratch TEMP.

Reference 4/9 favorite toggles and 4/7 drops: a mounted hook leaves its rig,
a starter item is marked discarded.
"""
import json
from os import environ
from uuid import UUID
import struct
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, rigs

ROD = bytes([0x71]) * 16
HOOK = bytes([0x72]) * 16
LURE = bytes([0x73]) * 16
STARTER = UUID(environ["RF4_FIXTURE_BREAD_GUID"]).bytes  # bread
uid = accounts.create("packops", level=1)
with inventory.conn() as c:
    for n, (guid, sid) in enumerate(((ROD, "feeder_10048_FD390"), (HOOK, "c_hook_20712"), (LURE, "crank_2603"))):
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,?)", (uid, guid, sid, n + 1))
rigs.save(uid, ROD, {"type": 10, "name": None, "comps": [[12, HOOK, 250]], "line": None, "reel": None})
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("packops", uid, "packops", 1)
h._conn = Mock(session=sess)
h._push_element_refresh = Mock()


def guids(*values):
    return b"\x06" + struct.pack("<H", len(values)) + b"".join(values)


i32 = lambda v: b"\x0d" + struct.pack("<i", v)
steps = [("4/9", bytes([4, 0]) + i32(0) + i32(1) + i32(1) + guids(LURE) + b"\x00"),
         ("4/9", bytes([4, 0]) + i32(0) + i32(1) + i32(1) + guids(LURE, HOOK) + b"\x00"),
         ("4/7", bytes([2, 0]) + i32(0) + guids(HOOK) + b"\x00"),
         ("4/7", bytes([2, 0]) + i32(0) + guids(STARTER) + b"\x00")]
replies = [h.handle(cmd, px.REQUEST_PREFIX + args, sess).hex() for cmd, args in steps]
with inventory.conn() as c:
    state = dict(
        inventory=[[r[0].hex(), r[1]] for r in c.execute("SELECT guid,item_id FROM inventory WHERE userid=? AND guid IN (?,?,?) ORDER BY guid",
                                                         (uid, ROD, HOOK, LURE))],
        discarded=[r[0].hex() for r in c.execute("SELECT guid FROM discarded WHERE userid=? ORDER BY guid", (uid,))],
        flags=[[r[0].hex(), r[1]] for r in c.execute("SELECT guid,favorite FROM item_flag WHERE userid=? ORDER BY guid", (uid,))],
        rig=json.loads(c.execute("SELECT comps FROM rod_rigs WHERE userid=? AND rod_guid=?", (uid, ROD)).fetchone()[0]))
Path(__file__).with_name("pack_ops.json").write_text(json.dumps(dict(
    steps=[[cmd, args.hex()] for cmd, args in steps], replies=replies, state=state), indent=1) + "\n", encoding="utf-8")
print(state)
