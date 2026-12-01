"""Run via tools/run_tests.py --child go/testdata/export_land.py --scratch TEMP.

Reference 14/4 settlements from the baseline handler on disposable saves.
Card rolls and GUIDs are fixed per case. Qualification progress can be prefilled.
"""
import json
import random
import struct
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import biterandom, catchprogress, chat, handlers, market
from rf4server.templates import Templates
from rf4state import accounts, inventory, places, rigs
from rf4state import progression
from rf4state import skills as skill_state

ROD = bytes([1]) * 16
HOOK = bytes([2]) * 16
LINE = bytes([3]) * 16
BAIT = bytes([4]) * 16
NOW = 1795000000.25
cases = []


def run(name, place, seed, exp, level, premium, prior, rod_id, skill=None, card_roll=0.9, qual=(), happy=False, history=(), award_items=(), drinks=()):
    uid = accounts.create(name, level=1)
    with accounts.conn() as c:
        c.execute("UPDATE accounts SET exp=?,level=? WHERE userid=?", (exp, level, uid))
    places.save(uid, place)
    for category, value in (skill or {}).items():
        skill_state.set_progress(uid, value, category)
    if premium:
        progression.set_entitlements(uid, premium_until=int(NOW) + 3600, now=int(NOW))
    if happy:
        progression.session_open(uid, name, now=int(NOW) - 100)
        progression.activate_happy_hour(uid, now=int(NOW) - 100)
    with inventory.conn() as c:
        for item, portions, seconds in drinks:
            c.execute("CREATE TABLE IF NOT EXISTS player_drink_xp(userid INTEGER NOT NULL, item_id TEXT NOT NULL, portions INTEGER NOT NULL, remaining_seconds REAL NOT NULL, PRIMARY KEY(userid,item_id))")
            c.execute("INSERT INTO player_drink_xp VALUES(?,?,?,?)", (uid, item, portions, seconds))
        for i, sid in enumerate(award_items):
            c.execute("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", (uid, bytes([0xd0 + i]) * 16, sid, 100 + i))
        for guid, sid, at in ((ROD, rod_id, 1), (HOOK, "orig_20008_14", 2), (LINE, "mono_15065", 3), (BAIT, "bloodworm", 4)):
            c.execute("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", (uid, guid, sid, at))
    rigs.save(uid, ROD, {"type": 1, "name": None, "comps": [[12, HOOK, 1], [27, BAIT, 300]], "line": LINE, "reel": None})
    cfg = biterandom.pick(place, rng=random.Random(seed))
    grade = market.grade_code(place, cfg["species"], cfg["weight_g"]) or cfg["catch_fish_size"]
    fish_guid = random.Random(seed).randbytes(16)
    cfg = dict(cfg, fish_size=grade, catch_fish_size=grade, _bite_guid=fish_guid)
    with progression.conn() as c:
        # Each case sees only its own prior records, not earlier cases' catches.
        for table in ("catch_xp_awards", "catch_history", "catch_pending", "ranking_catches"):
            if c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                c.execute("DELETE FROM " + table)
        for table in ("qualification_jig_catches", "qualification_badges", "profile_awards"):
            if c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                c.execute("DELETE FROM " + table)
        c.execute("""CREATE TABLE IF NOT EXISTS qualification_jig_catches(
            userid INTEGER NOT NULL, condition_id INTEGER NOT NULL, match_key TEXT NOT NULL,
            guid BLOB NOT NULL, rig_type INTEGER NOT NULL,
            PRIMARY KEY(userid,condition_id,match_key))""")
        for i, (species, grade, at) in enumerate(history):
            c.execute("INSERT INTO catch_history(userid,guid,species,weight_g,length_m,grade,rarity,bait,place,caught_at,xp,source) "
                      "VALUES(?,?,?,1000,0.3,?,0,NULL,?,?,10,'live')", (uid, bytes([0xc0 + i]) * 16, species, grade, place, at))
        for condition, count in qual:
            for i in range(count):
                c.execute("INSERT INTO qualification_jig_catches VALUES(?,?,?,?,1)", (uid, condition, "zz%d" % i, b"\xee" * 16))
        for i, (species, grams, who, where, at) in enumerate(prior):
            guid = bytes([i + 1]) * 16
            c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,1,1,1,'{}',?,?)",
                      (uid if who == "self" else uid + 1000, guid, species.replace("SPECIES", cfg["species"]),
                       grams, where, at))
    card_guid = random.Random(seed + 1).randbytes(16)
    h = handlers.Handlers(Templates())
    sess = handlers.PlayerSession(name, uid, name, level)
    h._conn = Mock(session=sess)
    for method in ("_wear_fish", "_consume_bait", "_consume_pva", "_schedule_rig_push",
                   "_schedule_item_push", "_schedule_inventory_sync", "_push_element_refresh",
                   "_publish_record_notices", "_push_profile"):
        setattr(h, method, Mock())
    st = h._rig_state(uid, ROD)
    st.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish_guid,
              pushed_fish=[cfg], fight_state=(2.0, 1.5, cfg["physical_weight_g"] / 1000.0),
              qualification_rig_type=1)
    with patch.object(handlers.time, "time", return_value=NOW), \
         patch.object(handlers.carddrops, "_RANDOM", Mock(random=Mock(return_value=card_roll))), \
         patch("rf4state.carddrops.uuid.uuid4", return_value=uuid.UUID(bytes=card_guid)), \
         patch.object(handlers.carddrops, "RULES_PATH", handlers.carddrops.RULES_PATH):
        payload = h.handle("14/4", px.REQUEST_PREFIX + px.encode_args([b"\x0c" + ROD], tail=0), sess)
    _, profile_span = catchprogress._spans(payload)
    with progression.conn() as c:
        rows = {}
        for table, key in (("catch_xp_awards", "guid"), ("catch_pending", "guid"),
                           ("ranking_catches", "guid"), ("catch_history", "guid")):
            row = c.execute(f"SELECT * FROM {table} WHERE userid=? AND {key}=?", (uid, fish_guid)).fetchone()
            rows[table] = {k: (v.hex() if isinstance(v, bytes) else v) for k, v in dict(row).items()}
        skills = {r["category"]: r["progress"] for r in c.execute("SELECT category,progress FROM skill_state WHERE userid=?", (uid,))}
        receipt = c.execute("SELECT changes_json FROM catch_skill_awards WHERE userid=? AND guid=?", (uid, fish_guid)).fetchone()
        quals = {table: [[v.hex() if isinstance(v, bytes) else v for v in row] for row in c.execute(
            "SELECT * FROM " + table + " WHERE userid=? ORDER BY 2,3", (uid,))]
            for table in ("qualification_jig_catches", "qualification_badges")}
        quals["profile_awards"] = [[v.hex() if isinstance(v, bytes) else v for v in row] for row in c.execute(
            "SELECT * FROM profile_awards WHERE userid=? ORDER BY award_key", (uid,))]
        notice = c.execute("SELECT events_json FROM catch_record_notifications WHERE userid=? AND guid=?", (uid, fish_guid)).fetchone()[0]
        pushes = [chat.record_notice(e).hex() for e in json.loads(notice) if e["kind"] != "personal"]
        cards = {}
        for table, key, value in (("catch_card_rolls", "fish_guid", fish_guid), ("player_fish_cards", "fish_guid", fish_guid),
                                  ("player_card_states", "guid", card_guid)):
            row = c.execute(f"SELECT * FROM {table} WHERE userid=? AND {key}=?", (uid, value)).fetchone()
            if row is not None:
                cards[table] = {k: (v.hex() if isinstance(v, bytes) else v) for k, v in dict(row).items()}
        account = dict(c.execute("SELECT exp,level FROM accounts WHERE userid=?", (uid,)).fetchone())
    cases.append(dict(name=name, place=place, seed=seed, exp=exp, level=level, premium=premium,
                      prior=prior, rod_id=rod_id, skill=skill or {}, skills=skills,
                      skill_receipt=receipt[0] if receipt else None, fish=fish_guid.hex(), species=cfg["species"],
                      weight=cfg["weight_g"], payload=payload.hex(), profile_span=list(profile_span), rows=rows, cards=cards, happy=happy, drinks=drinks, history=history, award_items=award_items, quals=quals, uid=uid, notice=notice, pushes=pushes, qual=qual, card_roll=card_roll, card_guid=card_guid.hex(), account=account))


raw = json.loads(Path(biterandom.CONFIG_PATH).read_text("utf-8"))
maps = [p for p, conf in raw["places"].items() if conf.get("species_weights")]
week = int(NOW) - 86400
run("plain", maps[0], 11, 0, 1, False, [], "spin_10001_S60L", card_roll=0.001)
run("levelup", maps[1], 12, 290, 1, True,
    [("SPECIES", 999999, "other", maps[1], week), ("SPECIES", 50, "self", maps[0], week)], "tele_10012_tl16", {1: 29.8})
run("records", maps[2], 13, 120000, 12, False,
    [("SPECIES", 70000, "other", maps[2], int(NOW) - 30 * 86400), ("SPECIES", 3, "self", maps[2], week)], "feeder_10048_FD390", {3: 24.95, 1: 50.0}, card_roll=0.004)
for n, place in enumerate(maps[3:9]):
    run("m%d" % n, place, 20 + n, 1000 * n, 1 + n, n % 2 == 0, [], ("spin_10003_S60UL", "picker_10053_240L", "match_10077_390")[n % 3],
        card_roll=(0.9, 0.001, 0.9, 0.6, 0.9, 0.0049)[n])
# Hand rod qualification 4: one species short of stage 1, then of the cup.
stage1 = [(4001, 4), (4002, 1), (4003, 5)]
full = [(4001, 5), (4002, 1), (4003, 5), (4101, 10), (4102, 1), (4103, 1), (4201, 1), (4202, 1), (4203, 1),
        (4301, 15), (4302, 1), (4303, 1), (4401, 1), (4402, 1), (4403, 1), (4501, 12), (4502, 1), (4503, 1),
        (4601, 15), (4602, 74), (4603, 1)]
run("qualstage", maps[0], 31, 200000, 20, False, [], "tele_10012_tl16", qual=stage1)
run("qualcup", maps[1], 32, 900000, 30, True, [], "tele_10012_tl16", qual=full)
run("qualspin", maps[2], 33, 200000, 20, False, [], "spin_10001_S60L")
run("happy", maps[3], 34, 50000, 8, True, [], "tele_10012_tl16", happy=True)
# A complete waterbody trophy table, trophy and super-trophy milestones, an award item.
lake = json.loads(Path(biterandom.CONFIG_PATH).with_name("trophy_table_defs.json").read_text("utf-8"))["tables"][maps[0]]
run("awards", maps[0], 35, 200000, 12, False, [], "spin_10001_S60L",
    history=[(sid.replace(".", "_"), 4 if n < 3 else 3, int(NOW) - 1000 + n) for n, sid in enumerate(lake)], award_items=["ann_rec_4"])
run("drinks", maps[4], 36, 30000, 8, True, [], "spin_10001_S60L", drinks=[("AV_shamp_1l", 10, 3000.0), ("AV_shamp_p_a0", 3, 2000.0)])
Path(__file__).with_name("land.json").write_text(json.dumps(
    dict(rod=ROD.hex(), hook=HOOK.hex(), line=LINE.hex(), bait=BAIT.hex(), now=NOW, cases=cases),
    ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(len(cases), "cases")
