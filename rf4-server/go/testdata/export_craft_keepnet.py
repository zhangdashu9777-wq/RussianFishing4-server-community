"""Run via tools/run_tests.py --child go/testdata/export_craft_keepnet.py --scratch TEMP.

Reference crafting from the keepnet: 9/4 quotes, cut fish, two live baits,
taxidermy with a coupon and with gold, and failures. New items get the GUIDs
c0 00..01, c0 00..02, ... in creation order.
"""
import json
import struct
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

T0 = 1793948400
patch("time.time", return_value=T0).start()
patch("rf4server.keepnet.catchtime.modified_ticks", return_value=621355968000000000 + T0 * 10_000_000).start()
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4server import handlers
from rf4proto.wire import RpcError
from rf4server.templates import Templates
from rf4state import accounts, corf, inventory, skills

uid = accounts.create("keeper", level=1)
STOCK = [("tool_fish_knife", 1), ("syb_can_lf12", 1), ("coupon_chuchelo", 2)]
G = {sid: bytes([0x31 + n]) * 16 for n, (sid, _) in enumerate(STOCK)}
FISH = [  # guid byte, species, grams, metres, size, place, caught
    (0x51, "pike", 592, 0.4, 0, "level_001_lake", T0 - 500.25),
    (0x52, "perch", 120, 0.2, 0, "level_001_lake", T0 - 400),
    (0x53, "perch", 130, 0.21, 1, None, T0 - 300.5),
    (0x54, "pike", 2000, 0.7, 2, "level_015_tunguska", T0 - 200),
    (0x55, "perch", 300, 0.3, 0, "level_001_lake", T0 - 100),
    (0x56, "pike", 900, 0.5, 0, "level_001_lake", T0 - 50),
]
with inventory.conn() as c:
    c.execute("DELETE FROM inventory WHERE userid=?", (uid,))
    for sid, count in STOCK:
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)",
                  (uid, G[sid], sid, count, T0))
corf.conn()
with inventory.conn() as c:
    for g, sp, w, l, size, place, at in FISH:
        c.execute("INSERT INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,place,caught_at,bait) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", (uid, bytes([g]) * 16, sp, w, l, size, place, at, "worm_01"))
    c.execute("UPDATE accounts SET money=100000,gold=150 WHERE userid=?", (uid,))
with skills.conn() as c:
    c.execute("UPDATE skill_state SET progress=100 WHERE userid=? AND category=4", (uid,))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("keeper", uid, "keeper", 1)
h._conn = Mock(session=sess)
h._schedule_item_push = Mock()
h._push_many = Mock()
h._push_removed_guids = Mock()
h._push_wallet = Mock()

counter = iter(range(1, 1000))
fake = SimpleNamespace(**vars(uuid))
fake.uuid4 = lambda: uuid.UUID(bytes=b"\xc0" + next(counter).to_bytes(15, "big"))
patch.object(inventory, "uuid", fake).start()


def s8(v):
    return b"\xff" if v is None else bytes([len(v.encode())]) + v.encode()


def slots(pairs):
    out = b"\x03\x0211" + struct.pack("<H", len(pairs))
    for slot, guid, sid in pairs:
        out += b"\x01" + struct.pack("<I", 9) + s8(slot) + guid + s8(sid)
    return out


def craft(recipe, tools, materials, name=None):
    body = b"\x01\x00\x01" + struct.pack("<I", 8) + s8(recipe) + slots(tools) + slots(materials) + b"\x00"
    body += b"\xff\xff" if name is None else s8(name)
    return body + struct.pack("<i", 0) + b"\x00"


def fish(n, sp):
    return ("bait_fishForCut", bytes([n]) * 16, sp)


KNIFE = [("bait_fishknife", G["tool_fish_knife"], "tool_fish_knife")]
CAN = [("craft_bait_tool_lf_can", G["syb_can_lf12"], "syb_can_lf12")]
COUPON = ("mat_coupon_chuchelo", G["coupon_chuchelo"], "coupon_chuchelo")
steps = [
    ("9/4", craft("craft_fish_board_s_01", [], [fish(0x54, "pike"), COUPON])),
    ("9/4", craft("craft_fish_stand_xl_01", [], [fish(0x55, "perch")])),
    ("9/1", craft("craft_bait_cut_fish", KNIFE, [fish(0x51, "pike")])),
    ("9/1", craft("craft_bait_livefish_perch", CAN, [("fish_perch", bytes([0x52]) * 16, "perch")])),
    ("9/1", craft("craft_bait_livefish_perch", CAN, [("fish_perch", bytes([0x53]) * 16, "perch")])),
    ("9/1", craft("craft_fish_board_s_01", [], [fish(0x54, "pike"), COUPON], name="Trophy")),
    ("9/1", craft("craft_fish_stand_xl_01", [], [fish(0x55, "perch")])),
    ("9/1", craft("craft_fish_board_m_17", [], [fish(0x56, "pike")])),
    ("9/1", craft("craft_bait_cut_fish", KNIFE, [fish(0x51, "pike")])),
    ("9/4", craft("craft_fish_board_s_01", KNIFE, [fish(0x56, "pike")])),
    ("9/4", craft("craft_cook_thermos_tea", [], [])),
]
replies = []
for cmd, args in steps:
    if cmd == "9/4":
        try:
            replies.append(h._craft_quote(sess, args).hex())
        except RpcError as e:
            replies.append("error:" + str(e))
    else:
        replies.append(h.handle(cmd, px.REQUEST_PREFIX + args, sess).hex())
with inventory.conn() as c:
    stock = sorted([r[0].hex(), r[1], r[2]] for r in c.execute(
        "SELECT guid,item_id,count FROM inventory WHERE userid=?", (uid,)))
    parts = sorted([r[0].hex(), r[1]] for r in c.execute("SELECT guid,parts FROM item_parts WHERE userid=?", (uid,)))
    makers = sorted([r[0].hex(), r[1]] for r in c.execute("SELECT guid,name FROM item_maker WHERE userid=?", (uid,)))
    keepnet = sorted(r[0].hex() for r in c.execute("SELECT guid FROM corf WHERE userid=?", (uid,)))
    wallet = list(c.execute("SELECT money,gold FROM accounts WHERE userid=?", (uid,)).fetchone())
Path(__file__).with_name("craft_keepnet.json").write_text(json.dumps(dict(
    stock_items=[[G[s].hex(), s, n] for s, n in STOCK],
    fish=[[bytes([g]).hex() * 16, sp, w, l, size, place, at] for g, sp, w, l, size, place, at in FISH],
    steps=[[c, a.hex()] for c, a in steps], replies=replies, stock=stock, parts=parts, makers=makers,
    keepnet=keepnet, wallet=wallet, progress=skills.get_progress(uid, 4)), indent=1, ensure_ascii=False) + "\n",
    encoding="utf-8")
print(wallet, keepnet, [r[:12] if r.startswith("error") else len(r) // 2 for r in replies])
