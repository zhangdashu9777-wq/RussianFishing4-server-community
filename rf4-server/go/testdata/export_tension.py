"""Run via tools/run_tests.py --child go/testdata/export_tension.py --scratch TEMP.

Reference 17/9 handling (handlers._on_tension, _break_weakest_piece, the
14/9 snag release and the landing pull break) on disposable saves.
"""
import json
import struct
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, linebreak, rigs, wear, playerstats

ROD = bytes([1]) * 16
REEL = bytes([0xb1]) * 16
LINE = bytes([0xb2]) * 16
LEADER = bytes([0xb3]) * 16
HOOK = bytes([0xb4]) * 16
BAIT = bytes([0xb5]) * 16
LURE = bytes([0xb6]) * 16
cases = []


def report(load, threshold, drag, fighting):
    body = struct.pack("<Bfffif?fi", 0, load, threshold, drag, 0, 50.0, fighting, 0.0, 0)
    return px.enc_object(23, body)


def tension_args(piece, obj):
    return (bytes([3, 0]) + b"\x0c" + ROD
            + (b"\x0c" + piece if piece else b"\x00") + obj + b"\x00")


def run(name, comps, steps, settings=None):
    uid = accounts.create(name, level=1)
    stock = [(ROD, "feeder_10048_FD390", 1), (REEL, "bclp_5004", 1), (LINE, "mono_15065", 100),
             (LEADER, "br_leader_40077", 25), (HOOK, "c_hook_20712", 1), (BAIT, "bloodworm", 5), (LURE, "crank_2603", 1)]
    with inventory.conn() as c:
        for i, (guid, sid, count) in enumerate(stock):
            c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)",
                      (uid, guid, sid, count, i + 1))
    state = {"type": 10, "name": None, "comps": comps, "line": LINE, "reel": REEL}
    if settings:
        state["settings"] = settings
    rigs.save(uid, ROD, state)
    h = handlers.Handlers(Templates())
    sess = handlers.PlayerSession(name, uid, name, 1)
    h._conn = Mock(session=sess)
    for method in ("_schedule_rig_push", "_push_element_refresh", "_push_removed_guids", "_push_profile"):
        setattr(h, method, Mock())
    st = h._rig_state(uid, ROD)
    st.update(in_water=True, cast_dist=30.0)
    clock = [1795000000.0]
    with patch.object(handlers.time, "time", side_effect=lambda: clock[0]), \
         patch.object(linebreak.random, "uniform", return_value=1.0), \
         patch.object(handlers.random, "randint", side_effect=lambda a, b: a):
        for step in steps:
            clock[0] = 1795000000.0 + step["t"]
            if step["op"] == "tension":
                h._on_tension(sess, tension_args(bytes.fromhex(step["piece"]) if step.get("piece") else None,
                                                 report(*step["report"])))
            elif step["op"] == "lift":
                h.handle("14/9", px.REQUEST_PREFIX + bytes([1, 0]) + b"\x0c" + ROD + b"\x00", sess)
            elif step["op"] == "land":
                st["clicks"] = step["clicks"]
                h._wear_fish(sess, ROD, None)
    with inventory.conn() as c:
        inv = [[r["guid"].hex(), r["count"]] for r in c.execute(
            "SELECT guid,count FROM inventory WHERE userid=? AND guid IN (?,?,?,?,?,?,?) ORDER BY guid",
            (uid, ROD, REEL, LINE, LEADER, HOOK, BAIT, LURE))]
        worn = [[r["owner_guid"].hex(), r["part"], r["used"], r["broken"]] for r in c.execute(
            "SELECT owner_guid,part,used,broken FROM item_wear WHERE userid=? AND (broken=1 OR part IN ('reel.brake','line')) "
            "ORDER BY owner_guid,part", (uid,))]
    saved = rigs.load(uid, ROD)
    activity = playerstats.snapshot(uid)
    cases.append(dict(name=name, comps=[[k, g.hex(), s] for k, g, s in comps], settings=settings or {}, steps=steps,
                      inventory=inv, wear=worn,
                      rig=[[k, bytes(g).hex(), s] for k, g, s in saved["comps"]],
                      line=bytes(saved["line"]).hex() if saved.get("line") else None,
                      activity={k: activity[k] for k in ("broken_rods", "broken_reels", "escaped_fish")}))


line_rig = [[15, LEADER, 150], [12, HOOK, 250], [27, BAIT, 350]]
overload = [{"op": "tension", "t": t, "report": [9.0, 3.1, 5.0, True]} for t in (0, 1, 2, 3.2)]
run("reported_line", line_rig, [dict(s, piece=LINE.hex()) for s in overload])
run("reported_hook", line_rig, [dict(s, piece=HOOK.hex()) for s in overload])
run("weakest", line_rig, overload)
run("underload", line_rig, [{"op": "tension", "t": t, "report": [2.0, 10.0, 5.0, True]} for t in (0, 1, 2, 3.2)])
run("slip", line_rig, [{"op": "tension", "t": t, "report": [6.0, 3.1, 5.0, True]} for t in (0, 1, 1.5)],
    settings={"cneblbfjidi": 27})
run("snag", [[15, LEADER, 150], [17, LURE, 1000]],
    [{"op": "tension", "t": t, "report": [1.0, 3.1, 5.0, False]} for t in (0, 1, 2)]
    + [{"op": "lift", "t": 2.5}, {"op": "lift", "t": 2.8}])
run("landing", line_rig, [{"op": "land", "t": 0, "clicks": 6}])
run("landing_light", line_rig, [{"op": "land", "t": 0, "clicks": 3}])
Path(__file__).with_name("tension.json").write_text(json.dumps(dict(
    rod=ROD.hex(), stock=[REEL.hex(), LINE.hex(), LEADER.hex(), HOOK.hex(), BAIT.hex(), LURE.hex()], cases=cases),
    indent=1) + "\n", encoding="utf-8")
print(len(cases), "cases")
