"""Run via tools/run_tests.py --child go/testdata/export_competitions.py --scratch TEMP.

Reference competition lobbies: create, repeat, conflict, view, standings,
filtered lists, refusals and cancel. Lobby IDs are c0 00..01, ... in order.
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
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, handlers, items
from rf4server.templates import Templates
from rf4state import accounts, competitions

host = accounts.create("host", level=1)
guest = accounts.create("guest", level=1)
competitions.conn()
counter = iter(range(1, 1000))
fake = SimpleNamespace(**vars(uuid))
fake.uuid4 = lambda: uuid.UUID(bytes=b"\xc0" + next(counter).to_bytes(15, "big"))
patch.object(competitions, "uuid", fake).start()
h = handlers.Handlers(Templates())
sessions = {host: handlers.PlayerSession("host", host, "host", 1), guest: handlers.PlayerSession("guest", guest, "guest", 1)}
h._conn = Mock(session=sessions[host])
lay = items.layouts()


def dto1(**over):
    f = {n["name"]: 0 for n in lay.get(1)["fields"]}
    for k in ("dplgljpgnhb", "pijhcepcpdi", "jjjldlbcman", "abodhniepao", "fgnehjfonbl", "aokjbjggjmg", "fgggjakodbb"):
        f[k] = False
    f.update(cahhdnicmbn=None, kdihicjpggi="  Spring Cup ", dhaenhabecc="level_001_lake", cddnjehkknm="GL",
             poenepaeehe={"strings": ["perch"]}, ciakccpnncd=None, ilndigcmhik=0.0, nlgdmdafmpj=2, ecdgbohiooi=1,
             celfaalpngg=10, hboieaoebjn=1, acmpcmegfjj=50, pkicepplhca=1, dhmdgifbcme=3, kmhbdgfcbfd=1)
    f.update(over)
    return dtomodel.encode_value(lay, {"type": 1, "fields": f})


def create(password=None, **over):
    pw = b"\x00" if password is None else b"\x14" + bytes([len(password)]) + password.encode()
    return b"\x02\x00" + dto1(**over) + pw + b"\x00"


def enum(alias, values):
    if values is None:
        return b"\x00"
    return b"\x07" + bytes([len(alias)]) + alias.encode() + struct.pack("<H", len(values)) + b"".join(struct.pack("<i", v) for v in values)


def s32(v):
    return struct.pack("<I", 0x7fffffff) if v is None else struct.pack("<I", len(v.encode())) + v.encode()


def search(name=None, place=None, region=None, formats=None, conditions=None, durations=None, fees=None):
    body = (b"\x01" + struct.pack("<I", 2) + s32(name) + s32(place) + struct.pack("<ii", 0, 0)
            + enum("261", formats) + enum("262", conditions) + enum("256", durations) + enum("257", fees) + s32(region))
    return b"\x01\x00" + body + b"\x00"


NONE = b"\x00\x00\x01"
steps = [
    (host, "6/2", NONE), (host, "6/4", create()), (host, "6/4", create()), (host, "6/4", create(kdihicjpggi="Other")),
    (host, "6/2", NONE), (host, "6/3", NONE), (guest, "6/1", search()),
    (guest, "6/1", search(name="spring", formats=[2], conditions=[1, 4], durations=[1], fees=[0])),
    (guest, "6/1", search(place="level_015_tunguska")), (guest, "6/1", search(fees=[1])),
    (guest, "6/4", create(focbbngicfc=500)), (guest, "6/4", create(password="x")), (guest, "6/4", create(pkicepplhca=9)),
    (guest, "6/4", create(pkicepplhca=3)), (guest, "6/4", create(dhmdgifbcme=40)), (guest, "6/4", create(kdihicjpggi="\u0007bad")),
    (guest, "6/1", search(formats=[9])), (guest, "6/5", NONE), (guest, "6/4", create(kdihicjpggi="Night", pkicepplhca=2, poenepaeehe=None, dhaenhabecc="")),
    (guest, "6/1", search(region="GL")), (host, "6/8", NONE), (host, "6/2", NONE), (host, "6/3", NONE), (guest, "6/1", search()),
]
replies = []
for uid, cmd, args in steps:
    try:
        replies.append(h.handle(cmd, px.REQUEST_PREFIX + args, sessions[uid]).hex())
    except RpcError as e:
        replies.append("error:" + str(e))
Path(__file__).with_name("competitions.json").write_text(json.dumps(dict(
    users=[host, guest], steps=[[u, c, a.hex()] for u, c, a in steps], replies=replies), indent=1, ensure_ascii=False) + "\n",
    encoding="utf-8")
print([r[:24] if r.startswith("error") else len(r) // 2 for r in replies])
