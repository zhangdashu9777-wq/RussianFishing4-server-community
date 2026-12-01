"""Run via tools/run_tests.py --child go/testdata/export_consume.py --scratch TEMP.

Reference bait and PVA consumption after a retrieve (handlers._consume_bait
and _consume_pva) on disposable saves: owned stacks, free stock, a legacy
mounted stack, and the starter backpack's template bait.
"""
import json
from os import environ
from uuid import UUID
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, rigs

ROD = bytes([1]) * 16
HOOK = bytes([2]) * 16
TEMPLATE_BLOODWORM = UUID(environ["RF4_FIXTURE_BLOODWORM_GUID"]).bytes
cases = []


def g(n):
    return bytes([0xa0 + n]) * 16


def run(name, stock, comps, actions):
    """stock: (guid, item, count); comps: (class, guid, slot)."""
    uid = accounts.create(name, level=1)
    with inventory.conn() as c:
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,1)", (uid, ROD, "tele_10012_tl16"))
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,2)", (uid, HOOK, "orig_20008_14"))
        for i, (guid, item, count) in enumerate(stock):
            c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)",
                      (uid, guid, item, count, 3 + i))
    rigs.save(uid, ROD, {"type": 1, "name": None, "comps": [[12, HOOK, 250]] + [list(c) for c in comps],
                         "line": None, "reel": None})
    h = handlers.Handlers(Templates())
    sess = handlers.PlayerSession(name, uid, name, 1)
    h._conn = Mock(session=sess)
    pushes = []
    h._push_element_refresh = lambda s, guids, *a, **k: pushes.append(["refresh", [x.hex() for x in guids]])
    h._push_removed_guids = lambda guids, *a, **k: pushes.append(["removed", [x.hex() for x in guids]])
    # A logged-in player's backpack listing has already normalized starter bait.
    h._prepare_baits(sess)
    pushes.clear()
    for action in actions:
        getattr(h, action)(sess, ROD)
    with inventory.conn() as c:
        inv = [[r["guid"].hex(), r["item_id"], r["count"]] for r in c.execute(
            "SELECT guid,item_id,count FROM inventory WHERE userid=? ORDER BY id", (uid,))]
        counts = [[r["guid"].hex(), r["count"]] for r in c.execute(
            "SELECT guid,count FROM template_count WHERE userid=? ORDER BY guid", (uid,))]
        dropped = [r["guid"].hex() for r in c.execute(
            "SELECT guid FROM discarded WHERE userid=? ORDER BY guid", (uid,))]
        comps_after = json.loads(c.execute("SELECT comps FROM rod_rigs WHERE userid=? AND rod_guid=?",
                                           (uid, ROD)).fetchone()[0])
    cases.append(dict(name=name, stock=[[x.hex(), i, n] for x, i, n in stock],
                      comps=[[k, x.hex(), s] for k, x, s in comps], actions=actions,
                      inventory=inv, template_count=counts, discarded=dropped,
                      rig=comps_after, pushes=pushes))


B = "_consume_bait"
P = "_consume_pva"
run("spare", [(g(1), "bloodworm", 1), (g(2), "bloodworm", 5)], [(27, g(1), 350)], [B])
run("last", [(g(1), "maggot", 1)], [(27, g(1), 350)], [B])
run("legacy", [(g(1), "maggot", 3)], [(27, g(1), 350)], [B])
run("two", [(g(1), "maggot", 1), (g(2), "bread", 1), (g(3), "maggot", 2)], [(27, g(1), 350), (27, g(2), 351)], [B])
run("pva", [(g(4), "pva_stick", 1), (g(5), "pva_stick", 2)], [(30, g(4), 450)], [P, B])
run("pvalast", [(g(4), "pva_stick_s", 1)], [(30, g(4), 450), (27, g(1), 350)], [P])
run("starter", [], [(27, TEMPLATE_BLOODWORM, 350)], [B])
run("pvaspare", [(g(4), "pva_stick", 1), (g(6), "pva_stick", 1)], [(30, g(4), 450)], [P, P])
Path(__file__).with_name("consume.json").write_text(json.dumps(
    dict(rod=ROD.hex(), hook=HOOK.hex(), cases=cases), indent=1) + "\n", encoding="utf-8")
print(len(cases), "cases")
