"""Run via tools/run_tests.py --child go/testdata/export_lure_hook_swap.py --scratch TEMP.

Reference 15/1 and 15/2 on an owned two-hook lure: a native mount replaces
the factory hook, a factory hook is removed, a legacy mount fills the empty
slot and the first mounted hook is removed again with its wear.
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
from rf4state import accounts, inventory

LURE = bytes([0x73]) * 16
HOOK = bytes([0x72]) * 16
uid = accounts.create("hookswap", level=1)
with inventory.conn() as c:
    c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'crank_2603',1,1)", (uid, LURE))
    c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'c_hook_20712',3,2)", (uid, HOOK))
    c.execute("CREATE TABLE IF NOT EXISTS item_wear(userid INTEGER NOT NULL,owner_guid BLOB NOT NULL,part TEXT NOT NULL,"
              "used REAL NOT NULL DEFAULT 0,broken INTEGER NOT NULL DEFAULT 0,at INTEGER NOT NULL,PRIMARY KEY(userid,owner_guid,part))")
    c.execute("INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,'hook',50000000,0,1)", (uid, HOOK))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("hookswap", uid, "hookswap", 1)
h._conn = Mock(session=sess)
h._push_element_refresh = Mock()


def args(lure, middle, hook, slot):
    i32 = lambda v: b"\x0d" + struct.pack("<i", v)
    return bytes([5, 0]) + i32(0) + b"\x0c" + lure + i32(middle) + b"\x0c" + hook + (b"\x00" if slot is None else i32(slot)) + b"\x00"


def mounted(slot):
    with inventory.conn() as c:
        return bytes(c.execute("SELECT hook_guid FROM lure_hooks WHERE userid=? AND lure_guid=? AND slot=?", (uid, LURE, slot)).fetchone()[0])


steps, replies, minted = [], [], []
for cmd, make in (("15/1", lambda: args(LURE, 0, HOOK, 0)),
                  ("15/2", lambda: args(LURE, 0, items._lure_hook_guid(LURE, 1), 1)),
                  ("15/1", lambda: args(LURE, 1, HOOK, None)),
                  ("15/2", lambda: args(LURE, 0, mounted(0), 0))):
    a = make()
    steps.append([cmd, a.hex()])
    replies.append(h.handle(cmd, px.REQUEST_PREFIX + a, sess).hex())
    if cmd == "15/1":
        minted.append(mounted(len(minted)).hex())
with inventory.conn() as c:
    state = dict(
        inventory=[[r[0].hex(), r[1], r[2]] for r in c.execute("SELECT guid,item_id,count FROM inventory WHERE userid=? ORDER BY guid", (uid,))
                   if items.item_definition(r[1])[1] in (12, 17)],
        hooks=[[r[0], r[1].hex(), r[2]] for r in c.execute("SELECT slot,hook_guid,hook_item FROM lure_hooks WHERE userid=? ORDER BY slot", (uid,))],
        wear=[[r[0].hex(), r[1], r[2], r[3]] for r in c.execute("SELECT owner_guid,part,used,broken FROM item_wear WHERE userid=? ORDER BY owner_guid,part", (uid,))])
Path(__file__).with_name("lure_hook_swap.json").write_text(json.dumps(dict(
    defaults=items.default_lure_hooks("crank_2603"), minted=minted, steps=steps, replies=replies, state=state), indent=1) + "\n", encoding="utf-8")
print(json.dumps(state, indent=1))
