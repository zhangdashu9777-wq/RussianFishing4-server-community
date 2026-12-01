"""Run via tools/run_tests.py --child go/testdata/export_dig.py --scratch TEMP.

Reference digging: three shovel digs around 100% bait progress, a scoop dig,
a 22/4 scoop dig and a non-tool request, with seeded draws.
"""
import json
import random
import struct
import sys
from pathlib import Path
from unittest.mock import Mock, patch

T0 = 1793948400
SEED = 20261127
patch("time.time", return_value=T0).start()
patch("random.random", random.Random(SEED).random).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, skills

SHOVEL, SCOOP, ROD = bytes([0x31]) * 16, bytes([0x32]) * 16, bytes([0x33]) * 16
uid = accounts.create("digger", level=1)
with inventory.conn() as c:
    for guid, sid in ((SHOVEL, "tool_shovel"), (SCOOP, "tool_scoop"), (ROD, "feeder_10048_FD390")):
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,?)", (uid, guid, sid, T0))
with skills.conn() as c:
    c.execute("INSERT INTO skill_state(userid,category,progress) VALUES(?,4,93) "
              "ON CONFLICT(userid,category) DO UPDATE SET progress=93", (uid,))
    c.execute("INSERT INTO skill_points(userid,category,skill,points) VALUES(?,4,101,2)", (uid,))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("digger", uid, "digger", 1)
h._conn = Mock(session=sess)
h._schedule_item_push = Mock()


def guid_args(guid):
    return bytes([1, 0, 0x0c]) + guid + b"\x00"


steps = [("9/3", guid_args(SHOVEL)), ("9/3", guid_args(SHOVEL)), ("9/3", guid_args(SHOVEL)),
         ("9/3", guid_args(SCOOP)), ("22/4", bytes([1, 0, 0x14, 10]) + b"tool_scoop" + b"\x00"),
         ("9/3", guid_args(ROD))]
replies = [h.handle(cmd, px.REQUEST_PREFIX + args, sess).hex() for cmd, args in steps]
with inventory.conn() as c:
    stacks = sorted([r[0], r[1]] for r in c.execute(
        "SELECT item_id,count FROM inventory WHERE userid=? AND guid NOT IN (?,?,?)", (uid, SHOVEL, SCOOP, ROD)))
progress = skills.get_progress(uid, 4)
Path(__file__).with_name("dig.json").write_text(json.dumps(dict(
    seed=SEED, steps=[[c, a.hex()] for c, a in steps], replies=replies, stacks=stacks, progress=progress),
    indent=1) + "\n", encoding="utf-8")
print(stacks, progress, [len(r) // 2 for r in replies])
