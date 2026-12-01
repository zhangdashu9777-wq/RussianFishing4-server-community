"""Run via tools/run_tests.py --child go/testdata/export_spare_tackle.py --scratch TEMP.

Reference spare tackle: a float kit, a repeat within the hour, then a spin
kit. New items get the GUIDs c0 00..01, c0 00..02, ... in order.
"""
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

T0 = 1793948400
patch("time.time", return_value=T0).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, sparetackle

uid = accounts.create("spare", level=1)
with inventory.conn() as c:
    c.execute("DELETE FROM inventory WHERE userid=?", (uid,))
counter = iter(range(1, 1000))
fake = SimpleNamespace(**vars(uuid))
fake.uuid4 = lambda: uuid.UUID(bytes=b"\xc0" + next(counter).to_bytes(15, "big"))
patch.object(sparetackle, "uuid", fake).start()
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("spare", uid, "spare", 1)
h._conn = Mock(session=sess)
h._schedule_rig_push = Mock()
steps = ["3/14", "3/14", "3/15"]
replies = []
for cmd in steps:
    try:
        replies.append(h.handle(cmd, px.REQUEST_PREFIX + b"\x00\x00\x01", sess).hex())
    except RpcError as e:
        replies.append("error:" + str(e))
with inventory.conn() as c:
    stock = sorted([bytes(r[0]).hex(), r[1], r[2]] for r in c.execute("SELECT guid,item_id,count FROM inventory WHERE userid=?", (uid,)))
    rigs = sorted([bytes(r[0]).hex(), r[1], r[2], r[3], r[4]] for r in c.execute(
        "SELECT rod_guid,rig_type,rig_name,comps,extra FROM rod_rigs WHERE userid=?", (uid,)))
    claims = [[r[0], r[1], bytes(r[2]).hex(), r[3], r[4]] for r in c.execute(
        "SELECT kind,claimed_at,rod_guid,entries_json,rig_json FROM spare_tackle_claims WHERE userid=? ORDER BY id", (uid,))]
Path(__file__).with_name("spare_tackle.json").write_text(json.dumps(dict(
    steps=steps, replies=replies, stock=stock, rigs=rigs, claims=claims), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
print(replies)
