"""Actual client ranking protocol (24/20 and 24/21), backed by local data.

24/21 is a Phoenix 0x08 UTF-8 JSON blob, NOT a binary fish DTO. The request
and JSON property names match data/templates/full.json and the captured
24/21 request. Native callback RVA 0x613550 reads four arguments and parses
the response at 0x13df580 into oogpkoeboig. No official player rows are reused.

24/20: native wrapper 0x6019d0 -> callback 0x6143b0, arguments ratingId/region;
parser 0x649670 reads id/modified/users and id/name/avatar/level/game_time.
These literal keys were recovered from this build's embedded metadata.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path
import time

from rf4proto import phoenix as px
from rf4server import market
from rf4server.fishids import wire_species_id
from rf4state import playerrecords, rankings as state

DATA = Path(__file__).resolve().parents[1] / "data"


@lru_cache(maxsize=1)
def _maps():
    return json.loads((DATA / "F_DATA" / "map_fish_manual.json").read_text(encoding="utf-8"))


# 鱼获榜的器材分类由客户端原生选择器给出：DEF/UL/L/TL/BL/SEA
# （metadata 字符串区，`jgeejpghjgg.jjejpmfmhdm`，RVA 0xcc6a90）。
# 竿型与竿等级都取原生物品定义，不看名称后缀、经验倍率或当前背包：
#   +0xA0（ext[8]）高 32 位 = 鱼竿类型枚举
#       1 纺车 2 抛竿 3 手竿(tele/pomor/竹竿) 4 博洛尼亚 5 赛竿 6 传统竿
#       7/8 飞钓 9 picker 10 feeder 11 carp 12 铁板 13 spod 14 标记竿
#       15 pilker 16 船竿
#   +0x90（ext[6]）低 32 位 = 竿等级，型号后缀实测一致：
#       1 UL 2 L 3 ML 4 M 5 MH 6 H 7 XH 8 XXH，0/9/10 是配件或超重型。
@lru_cache(maxsize=1)
def _record_rods():
    """单类鱼获榜的竿 ID 集合；全部来自原生物品定义。

    UL = 超轻竿（等级 1）；L = 轻或超轻竿（等级 1、2）；TL = 手竿类型
    （含 telescopic、波莫尔竿与竹竿，客户端说明为 telescopic rod）；
    BL = 底轻（picker/feeder/carp 竿）；SEA = 海钓（pilker/船竿）。
    底轻说明还要求 1000/2000/3000 号轮，但 14/4 目前只冻结实际鱼竿，
    没有可信的轮尺寸快照，因此本服先按竿型归类，不用当前背包推测。
    """
    rows = json.loads((DATA / "item_defs_full.json").read_text(encoding="utf-8"))["items"]
    rods = {}
    for row in rows:
        if row.get("iclass") != 3 or not row.get("s50"):
            continue
        ext = row.get("ext") or []
        if len(ext) <= 8:
            continue
        level = int(ext[6], 16) & 0xFFFFFFFF
        rod_type = int(ext[8], 16) >> 32
        rods[row["s50"]] = (level, rod_type)
    return {
        "UL": frozenset(sid for sid, (level, _) in rods.items() if level == 1),
        "L": frozenset(sid for sid, (level, _) in rods.items() if level in (1, 2)),
        "TL": frozenset(sid for sid, (_, rod_type) in rods.items() if rod_type == 3),
        "BL": frozenset(sid for sid, (_, rod_type) in rods.items() if rod_type in (9, 10, 11)),
        "SEA": frozenset(sid for sid, (_, rod_type) in rods.items() if rod_type in (15, 16)),
    }


def _args(args, count):
    if args.startswith(px.REQUEST_PREFIX):
        args = args[len(px.REQUEST_PREFIX):]
    if len(args) > 4096 or len(args) < 3 or args[:2] != bytes((count, 0)):
        raise ValueError("invalid ranking request arguments")
    values, pos = [], 2
    for _ in range(count):
        kind, value, pos = px.decode_typed(args, pos)
        values.append((kind, value))
    if args[pos:] != b"\x00":
        raise ValueError("invalid ranking request tail")
    return values


def _string(value, name, *, maximum=128):
    if value[0] != px.T_STRING or not isinstance(value[1], str) or not 0 < len(value[1]) <= maximum:
        raise ValueError(f"invalid {name}")
    return value[1]


def _region(value):
    if value[0] != px.T_INT32 or type(value[1]) is not int or not 0 <= value[1] <= 255:
        raise ValueError("invalid region")
    return value[1]


def _blob(value):
    return px.enc_blob(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _species_name(sid, place, locale):
    row = market.lookup(place, wire_species_id(sid)) or {}
    return row.get("name_cn" if locale.lower().startswith("zh") else "name_en") or sid


def players_reply(args: bytes, *, now=None) -> bytes:
    """The client's 'most_exp' leaderboard uses current local level/XP order.

    No lifetime play clock exists for old accounts; game_time is zero instead
    of treating account age/offline time as play time. The client displays
    level and play time, and derives rank from array order, not a rank field.
    """
    values = _args(args, 2)
    rating_id = _string(values[0], "rating identifier")
    region = _region(values[1])
    timestamp = int(time.time()) if now is None else state._int(now, "now")
    rows = state.players(limit=100) if rating_id == "most_exp" and region == 0 else []
    users = [{"id": row["userid"], "name": row["name"], "avatar": "",
              "level": row["level"], "game_time": 0} for row in rows]
    return _blob({"success": True, "id": rating_id, "region": "GL",
                  "modified": timestamp, "users": users})


def records_reply(args: bytes, *, now=None) -> bytes:
    """Return current absolute, weekly, or named-waterbody fish standings.

    DEF is the standard board; UL/L/TL/BL/SEA are the client's tackle-class
    selectors. Classification uses the immutable rod saved in the XP ledger
    by 14/4, so legacy catches without that evidence remain on the standard
    board only. Unsupported regions/kinds return an empty table instead of
    mislabelling global/standard records.
    """
    values = _args(args, 4)
    board_id = _string(values[0], "record table")
    region = _region(values[1])
    kind = _string(values[2], "record kind", maximum=16)
    locale = _string(values[3], "locale", maximum=16)
    timestamp = int(time.time()) if now is None else state._int(now, "now")
    maps = _maps()
    place, since, until = None, None, None
    supported = region == 0 and kind in ("DEF", "UL", "L", "TL", "BL", "SEA")
    if board_id == "weekly":
        today = datetime.fromtimestamp(timestamp, timezone.utc)
        monday = (today - timedelta(days=today.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        since, until = int(monday.timestamp()), timestamp + 1
    elif board_id in maps:
        place = board_id
    elif board_id != "absolute":
        supported = False
    rod_ids = _record_rods()[kind] if supported and kind != "DEF" else None
    entries = state.board(place=place, since=since, until=until, rod_ids=rod_ids) if supported else []
    groups, trophy_counts = {}, {}
    for row in entries:
        if row["userid"] not in trophy_counts:
            trophy_counts[row["userid"]] = playerrecords.trophy_count(row["userid"])
        sid = row["species"]
        # The native table uses fish.id for both localization and previews;
        # fish.name alone cannot repair normalized database aliases like c_carp.
        group = groups.setdefault(sid, {
            "fish": {"id": wire_species_id(sid),
                     "name": _species_name(sid, row["place"], locale)},
            "records": [],
        })
        place_id = row["place"] or ""
        place_row = maps.get(place_id, {})
        place_name = place_row.get("name_cn" if locale.lower().startswith("zh") else "name_en") or place_id
        group["records"].append({
            "skin": None, "weight": row["weight_g"],
            "location": {"id": place_id, "name": place_name},
            "bait_lure": {"id": row["bait"] or "", "name": row["bait"] or ""},
            # hhfaoacdccj.chcoimbpmbc is Int32 in this client's JSON parser.
            # The authoritative award/account XP remains signed 64-bit.
            "date": row["caught_at"], "exp": min(max(0, row["xp"]), (1 << 31) - 1),
            "user": {"id": row["userid"], "name": row["name"], "avatar": "",
                     "level": row["level"], "online": False, "pvp": 0,
                     "trph": trophy_counts[row["userid"]],
                     "role": 0, "qual": 0, "region": "GL"},
        })
    return _blob({"success": True, "id": board_id, "type": kind, "locale": locale,
                  "region": "GL", "modified": timestamp, "records": list(groups.values())})
