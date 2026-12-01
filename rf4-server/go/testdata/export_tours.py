"""Run via tools/run_tests.py --child go/testdata/export_tours.py --scratch TEMP.

Reference travel rights and fishing tours step by step: permanent access and
a house, a Norwegian Sea tour bought, entered, played, left, re-entered, a
Copper Lake coupon, the purchase limit and expiry. After each step the tour
rows, rental ledger, rental rigs and wallet are recorded; at the end the
profile's house, access and tour arrays.
"""
import base64
import json
import sys
from pathlib import Path
from unittest.mock import patch

T0 = 1793948400
patch("time.time", return_value=T0).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rf4server import fishing_tours, travel
from rf4state import accounts, fishing_tours as tours, inventory
from rf4state import travel as travel_state

go = Path(__file__).resolve().parents[1]
uid = accounts.create("tours", level=1)
with accounts.conn() as c:
    c.execute("UPDATE accounts SET money=20000000,gold=5000 WHERE userid=?", (uid,))
    c.execute("INSERT INTO last_place(userid,place,at) VALUES(?,'level_001_lake',1) "
              "ON CONFLICT(userid) DO UPDATE SET place=excluded.place", (uid,))
rules = fishing_tours.load_rules()
north, copper = rules["tours"]["level_012_north_sea"], rules["tours"]["level_018_moskitnoe"]
COUPON = bytes([0x41]) * 16


def snapshot():
    c = tours.conn()
    slots = {bytes(r["asset_guid"]).hex(): r["slot"] for r in c.execute("SELECT * FROM fishing_tour_assets WHERE userid=?", (uid,))}
    rows = [[r["place"], r["duration_game_minutes"], r["purchase_count"], r["started_at"] is not None,
             round(r["used_seconds"], 3), r["source"], r["currency"], r["price"]]
            for r in c.execute("SELECT * FROM fishing_tours WHERE userid=? ORDER BY place", (uid,))]
    assets = sorted([r["place"], r["slot"], r["item_id"], r["count"], r["revoked_at"] is not None, r["replaceable"]]
                    for r in c.execute("SELECT * FROM fishing_tour_assets WHERE userid=?", (uid,)))
    live = sorted([slots[bytes(r[0]).hex()], r[1], r[2]] for r in c.execute(
        "SELECT i.guid,i.item_id,i.count FROM inventory i JOIN fishing_tour_assets a ON a.userid=i.userid AND a.asset_guid=i.guid WHERE i.userid=?", (uid,)))
    rigs = []
    for r in c.execute("SELECT * FROM rod_rigs WHERE userid=?", (uid,)):
        comps = [[k, slots.get(g, g), p] for k, g, p in json.loads(r["comps"])]
        extra = {k: slots.get(v, v) if isinstance(v, str) else v for k, v in json.loads(r["extra"]).items()}
        rigs.append([slots.get(bytes(r["rod_guid"]).hex()), r["rig_type"], r["rig_name"], comps, extra])
    wallet = list(c.execute("SELECT money,gold FROM accounts WHERE userid=?", (uid,)).fetchone())
    owned = sorted([r[0], r[1]] for r in c.execute("SELECT place,kind FROM travel_ownership WHERE userid=?", (uid,)))
    return dict(tours=rows, assets=assets, live=live, rigs=sorted(rigs, key=str), wallet=wallet, owned=owned)


def enter(place, now):
    result = travel_state.enter(uid, place, 0, now)
    if result.get("allowed"):
        fishing_tours.equip_rentals(uid, place, now=now)
    return bool(result.get("tour"))


steps, out = [], []


def step(name, fn):
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001 - recorded as the step's refusal
        value = "error:" + type(exc).__name__
    steps.append([name, value if isinstance(value, (bool, str, int)) or value is None else bool(value)])
    out.append(snapshot())


step("permanent", lambda: travel.process_purchase(uid, "3/37", ["level_003_viiveri_lake", 1, 690])["allowed"])
step("house", lambda: travel.process_purchase(uid, "3/33", ["level_003_viiveri_lake_house", 2850000, False])["allowed"])
step("buy", lambda: fishing_tours.process_purchase(uid, ["level_012_north_sea", False, north["silver_cents"]], now=T0)["allowed"])
step("enter", lambda: enter("level_012_north_sea", T0 + 10))
step("tick", lambda: (tours.begin_session(uid, T0 + 10), tours.tick(uid, T0 + 610)) and True)
step("leave", lambda: enter("level_001_lake", T0 + 620))
step("return", lambda: enter("level_012_north_sea", T0 + 630))
with inventory.conn() as c:
    c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,?)", (uid, COUPON, copper["ticket_id"], T0))
step("coupon", lambda: tours.redeem(uid, COUPON, "level_018_moskitnoe", copper["duration_game_minutes"], copper["ticket_id"],
                                    T0 + 640, asset_specs=copper.get("rental_items", []))["allowed"])
step("buy2", lambda: fishing_tours.process_purchase(uid, ["level_012_north_sea", True, north["gold"]], now=T0 + 650)["allowed"])
step("buy3", lambda: fishing_tours.process_purchase(uid, ["level_012_north_sea", False, north["silver_cents"]], now=T0 + 660)["allowed"])
step("buy4", lambda: fishing_tours.process_purchase(uid, ["level_012_north_sea", False, north["silver_cents"]], now=T0 + 670)["reason"])
scene = json.loads((go / "scene_data.json").read_bytes())
raw = base64.b64decode(scene["profiles"]["3"]["raw"])
profile = travel.inject_profile_ownership(raw, uid)
profile = fishing_tours.inject_profile(profile, uid, now=T0 + 680, clock_minutes=0)
profile = fishing_tours.inject_tour_access(profile, uid, now=T0 + 680)
step("expire", lambda: (tours.tick(uid, T0 + 10 ** 6), tours.expire(uid, T0 + 10 ** 6)) and True)
(go / "testdata" / "tours.json").write_text(json.dumps(dict(steps=steps, states=out, profile=profile.hex(), T0=T0,
                                                            coupon=COUPON.hex()), indent=0) + "\n", encoding="utf-8")
print(steps)
