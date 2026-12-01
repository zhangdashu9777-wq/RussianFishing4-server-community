"""Run via tools/run_tests.py --child go/testdata/export_vitals.py --scratch TEMP.

Reference player condition handling: 3/9 activity reports, 4/8 eating and
drinking (with drink XP servings), the "player is full" refusal and the 3/13
field kitchen, on a disposable save with a pinned clock.
"""
import json
import struct
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4proto.wire import RpcError, RpcOperationError
from rf4server import handlers, vitals, weather
from rf4server.templates import Templates
from rf4state import accounts, inventory, places, vitals as vital_state

T0 = 1795000000.25
STOCK = [("apples", 3), ("AV_shamp_1l", 2), ("AV_shamp_p_a0", 1), ("baked_potato", 2)]
uid = accounts.create("vitals", level=1)
places.save(uid, "level_001_lake")
with inventory.conn() as c:
    for n, (sid, count) in enumerate(STOCK):
        c.execute("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)",
                  (uid, bytes([0x30 + n]) * 16, sid, count, n + 1))
h = handlers.Handlers(Templates())
sess = handlers.PlayerSession("vitals", uid, "vitals", 1)
sess.place = "level_001_lake"
conn = Mock(session=sess)
h._conn = conn


def activity(t, effort, elapsed, tick):
    body = struct.pack("<7f2i", 1.0, 2.0, 3.0, elapsed, elapsed, t, effort, 0, 0)
    return bytes([2, 0]) + px.enc_object(309, body) + b"\x10" + struct.pack("<I", tick) + b"\x00"


def use(n):
    return bytes([2, 0, 0x0d]) + struct.pack("<i", 0) + b"\x0c" + bytes([0x30 + n]) * 16 + b"\x00"


steps = [(0.0, "3/9", activity(100.0, 0.0, 12.5, 1)),
         (12.5, "3/9", activity(112.5, 50000.0, 12.5, 2)),
         (12.5, "3/9", activity(112.5, 50000.0, 12.5, 2)),
         (20.0, "4/8", use(0)),
         (21.0, "4/8", use(1)),
         (22.0, "4/8", use(1)),
         (23.0, "4/8", use(2)),
         (30.0, "3/13", bytes([1, 0, 0x14, 10]) + b"kitchen_01" + b"\x00"),
         (31.0, "4/8", use(3)),
         (32.0, "3/13", bytes([1, 0, 0x14, 10]) + b"kitchen_01" + b"\x00")]
clock = [T0]
replies = []
with patch.object(vital_state.time, "time", side_effect=lambda: clock[0]), \
     patch.object(vitals.time, "time", side_effect=lambda: clock[0]), \
     patch.object(weather.time, "time", side_effect=lambda: clock[0]), \
     patch.object(handlers.time, "time", side_effect=lambda: clock[0]):
    for at, cmd, args in steps:
        clock[0] = T0 + at
        conn.push.reset_mock()
        try:
            out = h.handle(cmd, px.REQUEST_PREFIX + args, sess)
            result = {"reply": out.hex() if isinstance(out, bytes) else None}
        except RpcOperationError as exc:
            result = {"operation": exc.operation_code}
        except RpcError as exc:
            result = {"error": str(exc)}
        result["pushes"] = [[call.args[0], call.args[1], call.args[2].hex()] for call in conn.push.call_args_list
                            if call.args[:2] == (2, 2)]
        replies.append(result)
with inventory.conn() as c:
    state = dict(c.execute("SELECT * FROM player_vitals WHERE userid=?", (uid,)).fetchone())
    drinks = [list(r) for r in c.execute("SELECT item_id,portions,remaining_seconds FROM player_drink_xp WHERE userid=? ORDER BY 1", (uid,))]
    counters = [list(r) for r in c.execute("SELECT kind,item_id,count FROM item_counters WHERE userid=? ORDER BY 1,2", (uid,))]
    stock = [[r[0].hex(), r[1]] for r in c.execute("SELECT guid,count FROM inventory WHERE userid=? AND item_id IN (?,?,?,?) ORDER BY guid",
                                                    (uid, *[s for s, _ in STOCK]))]
    meals = [list(r) for r in c.execute("SELECT kitchen_id,game_day,at FROM kitchen_meals WHERE userid=?", (uid,))]
Path(__file__).with_name("vitals.json").write_text(json.dumps(dict(
    t0=T0, stock=STOCK, steps=[[at, cmd, args.hex()] for at, cmd, args in steps], replies=replies,
    state=state, drinks=drinks, counters=counters, inventory=stock, meals=meals), indent=1) + "\n", encoding="utf-8")
print(len(steps), "steps")
