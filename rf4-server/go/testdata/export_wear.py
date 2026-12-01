"""Run via tools/run_tests.py --child go/testdata/export_wear.py --scratch TEMP.

Reference per-catch wear (handlers._wear_fish, without the pull-break check)
on each starter rod of a fresh account, after the backpack is normalized.
"""
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, rigs, wear

uid = accounts.create("wear", level=1)
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("wear", uid, "wear", 1)
h._conn = Mock(session=sess)
h._schedule_rig_push = Mock()
h._prepare_baits(sess)
rods = [g for g in h._backpack_template_map() if rigs.load(uid, g) is not None]
cases = []
with patch.object(handlers, "PULL_BREAK_ENABLED", False):
    for rod in rods:
        for _ in range(3):
            h._wear_fish(sess, rod, None)
        with wear.conn() as c:
            rows = [[r["owner_guid"].hex(), r["part"], r["used"], r["broken"]] for r in c.execute(
                "SELECT owner_guid,part,used,broken FROM item_wear WHERE userid=? ORDER BY owner_guid,part", (uid,))]
            c.execute("DELETE FROM item_wear WHERE userid=?", (uid,))
        cases.append(dict(rod=rod.hex(), rig=json.loads(json.dumps(rigs.load(uid, rod), default=lambda b: b.hex())),
                          wear=rows))
Path(__file__).with_name("wear.json").write_text(json.dumps(dict(cases=cases), indent=1) + "\n", encoding="utf-8")
print(len(cases), "rods")
