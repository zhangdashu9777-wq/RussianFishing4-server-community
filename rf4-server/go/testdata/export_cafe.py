"""Run via tools/run_tests.py --child go/testdata/export_cafe.py --scratch TEMP.

Reference cafe orders: 20/3 lists, deliveries of a valuable and a blue
order, a repeat, wrong fish and an unknown order. The generator uses
random.Random(SEED); order GUIDs are c0 00..01, c0 00..02, ... in order.
"""
import json
import random
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

T0 = 1793948400
SEED = 20261128
patch("time.time", return_value=T0).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4server.templates import Templates
from rf4state import accounts, cafe, corf, inventory

uid = accounts.create("barista", level=1)
other = accounts.create("drifter", level=1)
corf.conn()
cafe.conn()
counter = iter(range(1, 1000))
patch.object(cafe, "random", random.Random(SEED)).start()
patch.object(cafe, "os", SimpleNamespace(path=cafe.os.path, urandom=lambda n: b"\xc0" + next(counter).to_bytes(n - 1, "big"))).start()
h = handlers.Handlers(Templates())
sessions = {uid: handlers.PlayerSession("barista", uid, "barista", 1), other: handlers.PlayerSession("drifter", other, "drifter", 1)}
h._conn = Mock(session=sessions[uid])
h._push_wallet = Mock()
h._push_profile = Mock()
h._push_removed_guids = Mock()


def args(market, guids=()):
    body = b"\x14" + bytes([len(market)]) + market.encode()
    if guids:
        body += b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
    return bytes([2 if guids else 1, 0]) + body + b"\x00"


def orders():
    with inventory.conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM cafe_orders WHERE userid=? ORDER BY grade,created_at,guid", (uid,))]


def add_fish(n, species, grams, place="level_001_lake"):
    g = bytes([n]) * 16
    with inventory.conn() as c:
        c.execute("INSERT INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,place,caught_at) VALUES(?,?,?,?,?,0,?,?)",
                  (uid, g, species, grams, 0.5, place, T0 - 100))
    return g


steps, fish, replies = [], [], []


def run(user, cmd, a, new_fish=()):
    steps.append([user, cmd, a.hex()])
    fish.append([[g.hex(), sp, w] for g, sp, w in new_fish])
    replies.append(h.handle(cmd, px.REQUEST_PREFIX + a, sessions[user]).hex())


run(uid, "20/3", args("fmarket_01"))
o = orders()
valuable = next(x for x in o if x["grade"] == 2)
blue = next(x for x in o if x["grade"] == 4)
f1 = [(add_fish(0x41 + k, valuable["species"], valuable["weight_g"] + k), valuable["species"], valuable["weight_g"] + k)
      for k in range(valuable["fish_count"])]
run(uid, "20/4", args("fmarket_01", [bytes(valuable["guid"])] + [g for g, _, _ in f1]), f1)
run(uid, "20/4", args("fmarket_01", [bytes(valuable["guid"])] + [g for g, _, _ in f1]))
light = [(add_fish(0x51, blue["species"], blue["weight_g"] - 1), blue["species"], blue["weight_g"] - 1)]
run(uid, "20/4", args("fmarket_01", [bytes(blue["guid"]), light[0][0]]), light)
heavy = [(add_fish(0x52, blue["species"], blue["weight_g"]), blue["species"], blue["weight_g"])]
run(uid, "20/4", args("fmarket_01", [bytes(blue["guid"]), heavy[0][0]]), heavy)
run(uid, "20/4", args("fmarket_01", [b"\x77" * 16, heavy[0][0]]))
run(uid, "20/3", args("fmarket_01"))
run(other, "20/3", args("no_such_market"))
with inventory.conn() as c:
    wallet = list(c.execute("SELECT money,gold FROM accounts WHERE userid=?", (uid,)).fetchone())
    keepnet = sorted(bytes(r[0]).hex() for r in c.execute("SELECT guid FROM corf WHERE userid=?", (uid,)))
    cafe_orders = sorted([bytes(r[0]).hex(), r[1], r[2], r[3], r[4], r[5]] for r in c.execute(
        "SELECT guid,species,grade,weight_g,fish_count,reward_cents FROM cafe_orders WHERE userid=?", (uid,)))
    cafe_count = c.execute("SELECT cafe_orders FROM player_activity WHERE userid=?", (uid,)).fetchone()[0]
Path(__file__).with_name("cafe.json").write_text(json.dumps(dict(
    seed=SEED, users=[uid, other], steps=steps, fish=fish, replies=replies, wallet=wallet, keepnet=keepnet,
    orders=cafe_orders, cafe_count=cafe_count), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
print(wallet, cafe_count, [len(r) // 2 for r in replies])
