"""Native competition lobby RPCs; no captured player or competition replay."""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re
import struct
import unicodedata

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, items
from rf4server.fishids import wire_species_id
from rf4state import competitions as state


# bbpmdcodcee native group 6 methods. Unsupported actions get a business
# error instead of falling through to a missing capture and timing out.
COMMANDS = frozenset(f"6/{index}" for index in range(1, 15))
FILTER_ENUMS = {"amhbkaohlmp": ("261", set(range(6))),
                "mpgoibheelo": ("262", set(range(1, 12))),
                "dahgacbnjki": ("256", set(range(1, 5))),
                "jkkdjaofgbm": ("257", {0, 1, 2, 100})}


def _filter_object(args, pos):
    """DTO2 contains marker-7 enum arrays absent from the generic item codec."""
    fields = {}
    pos += 5
    for field in items.layouts().get(2)["fields"]:
        key = field["name"]
        if field["kind"] == "str32":
            if pos + 4 > len(args):
                raise ValueError("truncated filter string")
            count = struct.unpack_from("<I", args, pos)[0]
            pos += 4
            if count == 0x7fffffff:
                fields[key] = None
            else:
                if count > 512 or pos + count > len(args):
                    raise ValueError("invalid filter string")
                fields[key] = args[pos:pos + count].decode("utf-8", "strict")
                pos += count
        elif field["kind"] == "val":
            if pos + 4 > len(args):
                raise ValueError("truncated filter integer")
            fields[key] = struct.unpack_from("<i", args, pos)[0]
            pos += 4
        else:
            if pos >= len(args):
                raise ValueError("truncated filter array")
            if args[pos] == 0:
                fields[key], pos = [], pos + 1
                continue
            alias, allowed = FILTER_ENUMS[key]
            header = b"\x07" + px.enc_str8(alias)
            if args[pos:pos + len(header)] != header:
                raise ValueError("invalid filter enum alias")
            pos += len(header)
            if pos + 2 > len(args):
                raise ValueError("truncated filter count")
            count = struct.unpack_from("<H", args, pos)[0]
            pos += 2
            if count > 32 or pos + count * 4 > len(args):
                raise ValueError("invalid filter enum count")
            values = list(struct.unpack_from("<" + "i" * count, args, pos))
            if not set(values).issubset(allowed):
                raise ValueError("undefined competition filter enum")
            fields[key], pos = values, pos + count * 4
    return {"type": 2, "fields": fields}, pos


def parse_args(args):
    """Strict Phoenix argument framing with bounded native DTO1/DTO2 support."""
    if args.startswith(px.REQUEST_PREFIX):
        args = args[len(px.REQUEST_PREFIX):]
    if not args:
        return []
    if len(args) > 16384 or len(args) < 3 or args[1] != 0 or args[0] > 8:
        raise ValueError("invalid competition arguments")
    values, pos = [], 2
    for _ in range(args[0]):
        if pos >= len(args):
            raise ValueError("truncated competition arguments")
        mark = args[pos]
        if mark == px.T_OBJECT:
            if pos + 5 > len(args) or struct.unpack_from("<I", args, pos + 1)[0] not in (1, 2):
                raise ValueError("invalid competition object")
            if struct.unpack_from("<I", args, pos + 1)[0] == 2:
                value, pos = _filter_object(args, pos)
            else:
                start = pos
                _, value, pos = dtomodel.decode_value(items.layouts(), args, pos)
                if dtomodel.encode_value(items.layouts(), value) != args[start:pos]:
                    raise ValueError("noncanonical competition object")
        elif mark in (px.T_STRING, px.T_BYTES):
            # Native 0x15 is the long UTF-8 string variant, not a JSON blob.
            width = 1 if mark == px.T_STRING else 2
            start = pos + 1 + width
            if start > len(args):
                raise ValueError("truncated string length")
            size = int.from_bytes(args[pos + 1:start], "little")
            if size == (1 << (width * 8)) - 1:
                value, pos = None, start
            else:
                if start + size > len(args):
                    raise ValueError("truncated string")
                value, pos = args[start:start + size].decode("utf-8", "strict"), start + size
        else:
            mark, value, pos = px.decode_typed(args, pos)
        values.append((mark, value))
    if args[pos:] not in (b"\x00", b"\x01"):
        raise ValueError("invalid competition request tail")
    return values


@lru_cache(maxsize=1)
def _maps():
    path = Path(__file__).resolve().parents[1] / "data" / "F_DATA" / "map_fish_manual.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _text(value, label, maximum, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum
            or (not empty and not value.strip())
            or any(unicodedata.category(char).startswith("C") for char in value)):
        raise ValueError("invalid " + label)
    return value.strip()


def _integer(value, label, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid " + label)
    return value


def create_parameters(value, password):
    """Keep only editable fields; owner, members, state and totals are server-owned."""
    if not isinstance(value, dict) or value.get("type") != 1:
        raise ValueError("expected competition DTO1")
    fields = value["fields"]
    name = _text(fields.get("kdihicjpggi"), "name", 32)
    fee = _integer(fields.get("focbbngicfc"), "fee", 0, 0x7fffffffffffffff)
    if fee:
        raise state.CompetitionError("本地比赛暂未接入奖金结算，请将报名费设为0。")
    if fields.get("dplgljpgnhb") or password:
        raise state.CompetitionError("本地比赛暂未接入密码报名，请关闭比赛密码。")
    # The native waterbody picker returns String.Empty for “Any”.
    place = _text(fields.get("dhaenhabecc") or "", "map", 128, empty=True)
    if place and place not in _maps():
        raise ValueError("unknown competition map")
    region = _text(fields.get("cddnjehkknm") or "GL", "region", 16)
    if re.fullmatch(r"[A-Za-z0-9_-]+", region) is None:
        raise ValueError("invalid competition region")
    selected = {"kdihicjpggi": name, "dhaenhabecc": place, "cddnjehkknm": region,
                "focbbngicfc": 0, "pijhcepcpdi": False, "dplgljpgnhb": False,
                "jjjldlbcman": True}
    # Enum ranges are the client's native options; individual flag values are
    # derived from those options, never copied from untrusted flag bytes.
    for key, label, low, high in (
        ("nlgdmdafmpj", "format", 1, 5),
        ("ecdgbohiooi", "duration", 1, 4),
        ("celfaalpngg", "participants", 2, 100),
        ("hboieaoebjn", "minimum level", 1, 1000),
        ("acmpcmegfjj", "maximum level", 1, 1000),
        ("fganmgjlifl", "rig class", 0, 5),
        ("dhmdgifbcme", "rig type", 0, 60),
        ("kmhbdgfcbfd", "rod type", 0, 16),
        ("nkebgeoajep", "rod power", 0, 10),
        ("pkicepplhca", "win condition", 1, 11),
    ):
        selected[key] = _integer(fields.get(key), label, low, high)
    if 36 <= selected["dhmdgifbcme"] <= 49:
        raise ValueError("undefined rig type")
    condition = selected["pkicepplhca"]
    if condition == 9:
        # This enum exists, but the verified native creation switch never emits
        # it. Do not return a speculative fish-selection layout to the client.
        raise state.CompetitionError("此比赛胜利条件暂未支持。")
    if selected["hboieaoebjn"] > selected["acmpcmegfjj"]:
        raise ValueError("invalid level range")
    for flag, key in (("abodhniepao", "fganmgjlifl"), ("fgnehjfonbl", "dhmdgifbcme"),
                      ("aokjbjggjmg", "kmhbdgfcbfd"), ("fgggjakodbb", "nkebgeoajep")):
        selected[flag] = selected[key] != 0
    fishes = fields.get("poenepaeehe")
    if fishes is not None:
        if not isinstance(fishes, dict) or set(fishes) != {"strings"}:
            raise ValueError("invalid fish selection")
        fishes = fishes["strings"]
        if not isinstance(fishes, list) or len(fishes) > 3:
            raise ValueError("invalid fish count")
        fishes = [wire_species_id(_text(fish, "fish species", 128)) for fish in fishes]
        if fishes:
            known_fish = {wire_species_id(fish["id"]) for lake in _maps().values()
                          for fish in lake["fish"]}
            if not set(fishes).issubset(known_fish):
                raise ValueError("unknown competition fish")
            if len(set(fishes)) != len(fishes):
                raise ValueError("duplicate fish species")
            selected["poenepaeehe"] = {"strings": fishes}
    # pemlfkkmfbl @0xa332e0: 1/4/7/10 copy the single fish button;
    # 2/5/6/8/11 explicitly clear the array; 3 copies all three buttons.
    # jhihknbfmca @0xa34b00 rejects an unselected button in that three-fish
    # branch, whose UI title is kDlg_CompetitionEdit_ThreeFishTypes.
    required = 3 if condition == 3 else 1 if condition in (1, 4, 7, 10) else 0
    if len(fishes or ()) != required:
        raise ValueError("fish selection does not match the win condition")
    return {"name": name, "fee": fee, "fields": selected}


def definition(record):
    if record is None:
        return None
    fields = dict(record["parameters"]["fields"])
    fields.update({"cahhdnicmbn": record["id"], "nmimkghpoig": record["owner"],
                   "fopghcfbnnb": 1, "focbbngicfc": 0,
                   "opllepjpnnk": 0, "koadaccifnb": 0, "ilndigcmhik": 0,
                   "ciakccpnncd": {"name": "5", "items": [{"type": 3, "fields": {
                       "jfflfjglkhc": record["owner"], "akobagpbmgl": 0,
                       "emegkdcimkp": 1}}]}})
    return {"type": 1, "fields": fields}


def _expect(values, count):
    if len(values) != count:
        raise ValueError("wrong competition argument count")


def lobby_results(record):
    if record is None:
        return None
    empty_score = {"type": 5, "fields": {
        "peipahjmida": {"name": "9", "items": []}, "cgjlogbmcjo": 0}}
    member = {"type": 6, "fields": {"jfflfjglkhc": record["owner"],
              "akobagpbmgl": 0, "emegkdcimkp": 1, "imppoolkenn": empty_score,
              "ijahnpdddfc": 0, "jhebeopmnhk": False, "aehkidojafc": False,
              "koadaccifnb": 0}}
    return {"type": 4, "fields": {"cpmeihcedob": {"name": "8", "items": [member]},
             "bfmgdipepen": 0, "jcdmmjchcbf": empty_score, "mleiehcaeli": empty_score}}


def reply(cmd, args, userid, *, request_id=None):
    """Complete creation/current/list/leave; fail unsupported actions explicitly."""
    try:
        values = parse_args(args)
        if cmd == "6/4":
            _expect(values, 2)
            if values[0][0] != px.T_OBJECT or values[1][0] not in (px.T_NULL, px.T_STRING, px.T_BYTES):
                raise ValueError("invalid creation arguments")
            parameters = create_parameters(values[0][1], values[1][1])
            def prepare(record):
                if record["cancelled_at"] is not None:
                    raise state.CompetitionError("该创建请求对应的比赛已取消，请重新创建。")
                return dtomodel.encode_value(items.layouts(), definition(record))
            return state.create(userid, parameters, request_id=request_id, prepare=prepare)
        if cmd == "6/2":
            _expect(values, 0)
            return dtomodel.encode_value(items.layouts(), definition(state.current(userid)))
        if cmd == "6/3":
            _expect(values, 0)
            return dtomodel.encode_value(items.layouts(), lobby_results(state.current(userid)))
        if cmd == "6/1":
            _expect(values, 1)
            filter_value = values[0][1]
            if values[0][0] != px.T_OBJECT or filter_value.get("type") != 2:
                raise ValueError("expected competition filter DTO2")
            filters = filter_value["fields"]
            name = filters.get("kdihicjpggi") or ""
            place = filters.get("bocobfhdpba") or ""
            region = filters.get("cddnjehkknm") or ""
            _text(name, "filter name", 128, empty=True)
            _text(place, "filter map", 128, empty=True)
            _text(region, "filter region", 16, empty=True)
            rows = state.list_open(name=name, place=place, region=region,
                                   formats=filters.get("amhbkaohlmp") or (),
                                   conditions=filters.get("mpgoibheelo") or (),
                                   durations=filters.get("dahgacbnjki") or (),
                                   fees=filters.get("jkkdjaofgbm") or ())
            return dtomodel.encode_value(items.layouts(), {"name": "3", "items": [
                definition(row) for row in rows]})
        if cmd == "6/8":
            _expect(values, 0)
            state.leave(userid, request_id=request_id)
            # A void native callback still needs the RPC response envelope.
            return bytes((px.T_TRUE,))
        raise state.CompetitionError("本地比赛当前仅支持创建、查看和取消；此赛事操作尚未接入。")
    except state.CompetitionError as exc:
        raise RpcError(str(exc)) from None
    except (ValueError, TypeError, KeyError, UnicodeError, OverflowError, dtomodel.DecodeError, struct.error):
        raise RpcError("比赛请求参数无效。") from None
