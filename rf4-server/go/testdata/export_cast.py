"""Run via tools/run_tests.py --child go/testdata/export_cast.py --scratch TEMP."""
import json
from os import environ
from uuid import UUID
from pathlib import Path

from rf4server import handlers
from rf4server.templates import Templates
from rf4state import inventory, partoverride

assert Path(inventory.DB).resolve().parent != Path(__file__).resolve().parents[2] / "data"
spin, tele, lure, hook, extra = (f"{n:02x}" * 16 for n in range(1, 6))
captured = UUID(environ["RF4_FIXTURE_ROD_GUID"]).hex
reel = UUID(environ["RF4_FIXTURE_REEL_GUID"]).hex
request = lambda guid: "01000c" + guid
cases = []
user = 301
h = handlers.Handlers(Templates())

def case(name, statements, args="", who=user):
    with inventory.conn() as db:
        for stmt in statements:
            db.execute(stmt)
    session = handlers.PlayerSession("", who, "fixture", 1)
    result = h.handle("14/1", bytes.fromhex(args), session)
    assert len(result) == 45
    cases.append(dict(name=name, sql=statements, user=who, args=args, response=result.hex()))

def item(guid, sid, at):
    return f"INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(301,X'{guid}','{sid}',{at})"

def rig(guid, kind, comps, reel_id=None):
    data = json.dumps(comps)
    parts = json.dumps(dict(reel=reel_id))
    return (f"INSERT OR REPLACE INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) "
            f"VALUES(301,X'{guid}',{kind},'{data}','{parts}',1)")

case("empty account", [])
case("template rod, factory lure and oil", [], request(captured))
case("latest inventory rod", [
    item(spin,"spin_10001_S60L",1),item(tele,"tele_10012_tl16",2),
    "INSERT INTO skill_points VALUES(301,1,501,99),(301,2,702,99),(301,2,701,99)",
    rig(tele,1,[[12,hook,250]])])
case("slot four before remembered", [
    f"INSERT INTO equipment_slots VALUES(301,4,X'{tele}',2)",
    f"INSERT INTO held_rod VALUES(301,X'{spin}',9)"])
case("requested spinning rod before held rod", [
    item(lure,"crank_2603",3), rig(spin,5,[[17,lure,300],[12,extra,1001]],reel)
], "0200140131060100"+spin)
h._reel_oil_cache.clear()
partoverride._CACHE.clear()  # The SQL fixture bypasses set_many's invalidation.
case("workshop oil and empty first factory slot", [
    f"INSERT INTO lure_hooks VALUES(301,X'{lure}',0,X'','',1)",
    f"INSERT INTO item_part_override VALUES(301,X'{reel}','reel.oil','spk_reel_oil',1)"
], request(spin))
case("replacement hook", [
    f"INSERT INTO lure_hooks VALUES(301,X'{lure}',1,X'{hook}','c_hook_20712',1)"
], request(spin))
case("slot 250 before lure and auxiliary hook", [
    rig(spin,51,[[12,extra,1001],[17,lure,300],[12,hook,250]])], request(spin))
case("hidden hooks ignored", [rig(spin,57,[[17,lure,1002],[12,extra,1001]])], request(spin))
case("visible auxiliary lure", [rig(spin,51,[[17,lure,1002],[12,extra,1001]])], request(spin))
case("remembered after unequipping slot four", ["DELETE FROM equipment_slots WHERE userid=301"])
case("other equipped rod before newest purchase", [
    "DELETE FROM held_rod WHERE userid=301",f"INSERT INTO equipment_slots VALUES(301,2,X'{spin}',4)"])
case("foreign account", [], request(spin), 302)
case("unknown rod", [], request("ef"*16))
case("bottom rig extra", [item(extra,"feeder_10048_FD390",4),rig(extra,18,[]),
    "INSERT INTO skill_points VALUES(301,3,305,2)"], request(extra))
case("sea rod highest matching skill", [item(hook,"boatr_10213_012",5),rig(hook,55,[]),
    "INSERT INTO skill_points VALUES(301,11,1010,2),(301,11,1015,3)"], request(hook))
for n in (40,41):
    bought = f"{n:02x}" * 16
    case("new rod with owner-specific factory hook " + str(n),
         [item(bought,"ffish_10181_4",n)], request(bought))
Path(__file__).with_name("cast.json").write_bytes((json.dumps(cases,indent=2)+"\n").encode())
