"""Run via tools/run_tests.py --child go/testdata/export_wear_view.py --scratch TEMP.

Reference item elements (handlers._element_for_guid with wear.inject) for
owned gear with saved part wear: a half-worn ring set, a broken rod blank,
an exhausted reel gear and worn lure hooks.
"""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, wear

ITEMS = [("spin_10001_S60L", [("rod.rings", 15000.0, 0), ("rod.blank", 0.0, 1)]),
         ("tele_10012_tl16", [("rod.rings", 29999.0, 0)]),
         ("bclp_5004", [("reel.gear", 30000.0, 0), ("reel.spool", 1234.0, 0), ("reel.brake", 50000.0, 0)]),
         ("crank_2603", [("lure.body", 1500.0, 0), ("lure.hook.0", 2500000.0, 0)]),
         ("c_hook_20712", [("hook", 250000000.0, 0)]),
         ("bclp_5005", [])]
uid = accounts.create("wearview", level=1)
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("wearview", uid, "wearview", 1)
h._conn = Mock(session=sess)
cases = []
for n, (sid, rows) in enumerate(ITEMS):
    guid = bytes([0xe0 + n]) * 16
    with inventory.conn() as c:
        c.execute("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", (uid, guid, sid, 1795000000 + n))
    with wear.conn() as c:
        for part, used, broken in rows:
            c.execute("INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,?,1)",
                      (uid, guid, part, used, broken))
    cases.append(dict(item=sid, guid=guid.hex(), wear=rows, element=h._element_for_guid(sess, guid).hex()))
Path(__file__).with_name("wear_view.json").write_text(json.dumps(dict(cases=cases), indent=1) + "\n", encoding="utf-8")
print(len(cases), "items")
