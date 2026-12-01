"""Run via tools/run_tests.py --child go/testdata/export_records.py --scratch TEMP.

Reference profile and record pages: 3/2 statistics, 3/16 awards, 3/17
trophy tables, 24/18 profiles (owner and visitor), 24/19 identities and
24/24 named fish, with the rows they read saved for the Go test.
"""
import json
import struct
import sys
from pathlib import Path
from unittest.mock import Mock, patch

T0 = 1793948400
patch("time.time", return_value=T0).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, inventory, namedfish, playerrecords, profileawards, playerstats, itemstats

owner = accounts.create("recorder", level=1)
visitor = accounts.create("visitor", level=1)
playerrecords.conn()
profileawards.conn()
playerstats.conn()
itemstats.conn()
namedfish.conn()
G = lambda n: bytes([n]) * 16
HISTORY = [  # guid, species, grams, metres, grade, rarity, bait, place, caught, xp, method, rod, rig
    (0x11, "perch", 450, 0.31, 3, 0, "worm_01", "level_001_lake", T0 - 9000.5, 120, "float", 1, 1),
    (0x12, "perch", 610, 0.35, 4, 0, "worm_01", "level_001_lake", T0 - 8000, 300, "float", 1, 1),
    (0x13, "perch", 200, 0.2, 1, 0, None, "level_001_lake", None, None, None, None, None),
    (0x14, "c_carp", 5200, 0.7, 3, 1, "boil_red", "level_001_lake", T0 - 7000, 900, "bottom", 4, 7),
    (0x15, "pike", 3100, 0.8, 2, 0, "hm_spinner_n1_cop_lq", "level_015_tunguska", T0 - 6000, 410, "spin", 2, 3),
    (0x16, "pike", 3100, 0.81, 4, 2, "hm_spinner_n1_cop_lq", "level_015_tunguska", T0 - 5000, 1200, "spin", 2, 3),
    (0x17, "bream", 1500, 0.4, None, None, "", None, T0 - 4000, 50, None, None, None),
]
COUNTERS = [("eat", "bread", 3), ("eat", "thermos_tea", 5), ("craft", "feed_karas", 2), ("craft", "thermos_tea", 2)]
ACTIVITY = dict(online_seconds=3725, escaped_fish=4, broken_rods=1, broken_reels=2, cafe_orders=3,
                cast_distance_m=61.5, cast_rod_id="feeder_10048_FD390", cast_reel_id="reel_x", cast_rod_type=4, cast_reel_type=1)
AWARDS = [  # key, guid, item, awarded_at, source, flags, position
    ("ranking:weekly", G(0x21), "weekly_medal_1", T0 - 3000.25, "ranking", 1, 2),
    ("ranking:annual", G(0x22), "ann_rec_2", None, "ranking", 0, 0),
]
BADGES = [(3, 1, T0 - 2000), (3, 2, None), (1, 1, T0 - 1000.5)]
NAMED = [  # id, place, species, name, owner, bait, created, grams, metres, caught, history
    ("6f1e0c52-3c4b-4c5e-9d0a-1b2c3d4e5f60", "level_001_lake", "perch", "Old Stripe", visitor, "worm_01", T0 - 86400 * 30, 800, 0.4, 2,
     [{"id": 1, "userid": visitor, "catched": (T0 - 3600) * 10_000_000 + 621355968000000000, "weight": 0.905, "length": 0.41, "baitID": "worm_01"},
      {"id": 2, "userid": owner, "catched": (T0 - 60) * 10_000_000 + 621355968000000000, "weight": 0.93, "length": 0.0, "baitID": ""}]),
    ("0b7c1d2e-aaaa-4bbb-8ccc-0123456789ab", "level_001_lake", "pike", "Toothy", owner, None, T0 - 86400 * 400, 4000, 0.9, 0, []),
    ("1b7c1d2e-aaaa-4bbb-8ccc-0123456789ab", "level_015_tunguska", "pike", "Far", owner, "", T0 - 100, 2000, 0.7, 1, []),
]
with inventory.conn() as c:
    for g, sp, w, l, grade, rarity, bait, place, at, xp, method, rod, rig in HISTORY:
        c.execute("INSERT INTO catch_history(userid,guid,species,weight_g,length_m,grade,rarity,bait,place,caught_at,xp,"
                  "fishing_method,rod_type,rig_type,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'live')",
                  (owner, G(g), sp, w, l, grade, rarity, bait, place, at, xp, method, rod, rig))
    for kind, item, n in COUNTERS:
        c.execute("INSERT INTO item_counters(userid,kind,item_id,count) VALUES(?,?,?,?)", (owner, kind, item, n))
    c.execute("INSERT INTO player_activity(userid," + ",".join(ACTIVITY) + ") VALUES(?" + ",?" * len(ACTIVITY) + ")",
              (owner, *ACTIVITY.values()))
    for key, g, item, at, source, flags, position in AWARDS:
        c.execute("INSERT INTO profile_awards(userid,award_key,guid,item_id,awarded_at,source,flags,position) VALUES(?,?,?,?,?,?,?,?)",
                  (owner, key, g, item, at, source, flags, position))
    c.execute("""CREATE TABLE IF NOT EXISTS qualification_badges(userid INTEGER NOT NULL,qualification_id INTEGER NOT NULL,
        stage INTEGER NOT NULL,awarded_at REAL,PRIMARY KEY(userid,qualification_id,stage))""")
    for q, stage, at in BADGES:
        c.execute("INSERT INTO qualification_badges VALUES(?,?,?,?)", (owner, q, stage, at))
    for fid, place, sp, name, who, bait, created, w, l, caught, history in NAMED:
        c.execute("INSERT INTO named_fish(id,place,system_id,name,owner_userid,owner_name,bait_id,created_at,base_weight_g,"
                  "base_length_m,caught_count,active,history) VALUES(?,?,?,?,?,'',?,?,?,?,?,1,?)",
                  (fid, place, sp, name, who, bait, created, w, l, caught, json.dumps(history)))
    c.execute("INSERT OR REPLACE INTO last_place(userid,place,at) VALUES(?,?,?)", (visitor, "level_015_tunguska", T0))

h = handlers.Handlers(Templates())
sessions = {uid: handlers.PlayerSession(name, uid, name, 1) for uid, name in ((owner, "recorder"), (visitor, "visitor"))}
h._conn = Mock(session=sessions[owner])
NONE = b"\x00\x00\x01"


def player(uid, kind=0x10):
    return b"\x01\x00" + bytes([kind]) + struct.pack("<i", uid) + b"\x00"


steps = [
    (owner, "3/2", NONE), (owner, "3/16", NONE), (owner, "3/17", NONE), (owner, "3/16", b"\x01\x00\x10\x01\x00\x00\x00\x00"),
    (owner, "24/18", player(owner)), (visitor, "24/18", player(owner, 0x0d)), (visitor, "24/18", player(visitor)),
    (visitor, "24/19", player(owner)), (owner, "24/19", player(999999)), (owner, "24/19", player(0)),
    (owner, "24/24", b"\x01\x00\x14\x0elevel_001_lake\x00"), (visitor, "24/24", NONE), (owner, "24/24", NONE),
]
replies = []
for uid, cmd, args in steps:
    try:
        replies.append(h.handle(cmd, px.REQUEST_PREFIX + args, sessions[uid]).hex())
    except RpcError as e:
        replies.append("error:" + str(e))
with inventory.conn() as c:
    awards = [[r[0], r[1].hex(), r[2], r[3], r[4], r[5], r[6]] for r in c.execute(
        "SELECT award_key,guid,item_id,awarded_at,source,flags,position FROM profile_awards WHERE userid=? ORDER BY award_key", (owner,))]
Path(__file__).with_name("records.json").write_text(json.dumps(dict(
    owner=owner, visitor=visitor,
    history=[[g * 16 and bytes([g]).hex() * 16, *rest] for g, *rest in HISTORY],
    counters=COUNTERS, activity=ACTIVITY, awards=[[k, g.hex(), *rest] for k, g, *rest in AWARDS], badges=BADGES,
    named=[list(n[:10]) + [json.dumps(n[10])] for n in NAMED],
    steps=[[u, c, a.hex()] for u, c, a in steps], replies=replies, awards_after=awards), indent=1, ensure_ascii=False) + "\n",
    encoding="utf-8")
print([r[:20] if r.startswith("error") else len(r) // 2 for r in replies])
