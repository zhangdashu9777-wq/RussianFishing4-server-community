"""Fishing-tour offers and native profile 307 / entitlement 1506 encoding.

Prices/duration come from client cache 1505, not the request. Rental loadouts
are explicitly local presets. Time is persisted in UTC by the state layer and
rebased onto each profile's game clock (322) without changing that clock.
"""

from __future__ import annotations

import json
from pathlib import Path
import struct

from rf4server import dtomodel, items, travel
from rf4state import fishing_tours as state

RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "fishing_tours.json"
TOURS_FIELD = "kadfpolbmlh"


def load_rules() -> dict:
    with RULES_PATH.open(encoding="utf-8") as source:
        rules = json.load(source)
    if rules.get("schema_version") != 1 or not isinstance(rules.get("tours"), dict):
        raise ValueError("invalid fishing-tour configuration")
    for place, rec in rules["tours"].items():
        if not isinstance(place, str) or not isinstance(rec, dict):
            raise ValueError("invalid fishing-tour offer")
        for field in ("silver_cents", "gold", "duration_game_minutes"):
            value = rec.get(field)
            if type(value) is not int or not 0 < value <= 0x7FFFFFFF:
                raise ValueError("invalid fishing-tour " + field)
        if not items.supports(rec.get("ticket_id", "")):
            raise ValueError("unsupported fishing-tour ticket")
        for spec in rec.get("rental_items", []):
            if not items.supports(spec["item_id"]) or type(spec.get("count", 1)) is not int:
                raise ValueError("invalid fishing-tour rental item")
    return rules


def offer(place: str, *, rules: dict | None = None) -> dict | None:
    return (load_rules() if rules is None else rules)["tours"].get(place)


def ticket_offer(item_id: str) -> tuple[str, dict] | None:
    return next(((place, rec) for place, rec in load_rules()["tours"].items()
                 if rec["ticket_id"] == item_id), None)


def process_purchase(userid: int, params, *, rules=None, now=None, request_id=None) -> dict:
    if (not isinstance(params, (list, tuple)) or len(params) != 3
            or not isinstance(params[0], str) or type(params[1]) is not bool
            or type(params[2]) is not int):
        return {"allowed": False, "reason": "invalid_arguments"}
    place, is_gold, quote = params
    rec = offer(place, rules=rules)
    if rec is None:
        return {"allowed": False, "reason": "unknown_place"}
    price = rec["gold" if is_gold else "silver_cents"]
    if quote != price:
        return {"allowed": False, "reason": "price_mismatch"}
    return state.purchase(userid, place, price, "gold" if is_gold else "money",
                          rec["duration_game_minutes"], now,
                          asset_specs=rec.get("rental_items", []), request_id=request_id)


def profile_spans(payload: bytes) -> dict[str, tuple[int, int]]:
    if payload[:5] != b"\x01\x33\x01\x00\x00":
        raise ValueError("expected profile 307")
    lay, pos, spans = travel._layouts(), 5, {}
    for field in lay.get(307)["fields"]:
        start = pos
        pos = travel._skip_field(lay, 307, field, payload, pos)
        spans[field["name"]] = (start, pos)
        if field["name"] == TOURS_FIELD:
            break  # Map-entry templates append other state after this profile.
    return spans


def clock_base(payload: bytes) -> int:
    start, end = profile_spans(payload)["doibcbkdbee"]
    clock = payload[start:end]
    if clock[:5] != b"\x01\x42\x01\x00\x00" or len(clock) < 9:
        raise ValueError("profile game clock 322 is missing")
    return struct.unpack_from("<i", clock, 5)[0]


def inject_profile(payload: bytes, userid: int, *, now=None,
                   clock_minutes: int | None = None) -> bytes:
    """把 1506 旅行权益写进 profile 307。

    ``clock_minutes`` 是客户端应用这份 profile 时的游戏时钟。客户端
    ``d6cdd0`` 算 ``duration + min(start, N) - (N)``（N = 游戏时钟 + 3），
    所以 ``start`` 必须贴着客户端“现在”，不能每次都写 profile 里 322 的
    累计基准：3/1 等资料刷新不会把客户端时钟倒回基准，写基准会让倒计时
    把本次在线时间再扣一遍，表现为旅途提前结束、不能抛竿。
    """
    spans = profile_spans(payload)
    base = clock_base(payload)
    clock = base if clock_minutes is None else int(clock_minutes)
    # 68e1a0 -> 109d650 resets the client game clock to this profile's base.
    # d6cdd0 computes duration + min(start, now + 3) - (now + 3).
    # Rebase remaining time so reconnects/profile refreshes never reset a tour.
    values = [{"type": 1506, "fields": {
        "dhaenhabecc": rec["place"],
        "acnjgklbdbd": rec["purchase_count"],
        "ecdgbohiooi": rec["remaining_game_minutes"],
        "knpoijanngk": rec["active"],
        "oieepfcgjgn": clock + 3 if rec["active"] else 0,
    }} for rec in state.list_entitlements(userid, now, include_expired=True)]
    encoded = dtomodel.encode_value(travel._layouts(), {"name": "181", "items": values})
    start, end = spans[TOURS_FIELD]
    return payload[:start] + encoded + payload[end:]


def inject_tour_access(payload: bytes, userid: int, *, now=None) -> bytes:
    """把有效旅行所在的水体写进 307 的永久访问数组。

    客户端抛竿前的 ``Fisher.omomkbdgibd`` 先走 ``hncnmlgnhjm`` 的旅行
    判定，判定失败后还会查永久访问/房屋；低等级账号在这条分支里会被
    判「CurrentPlaceAccessDenied」。旅行券本身包含该水体的访问权，
    这里只把权益反映到同一个永久访问数组（不落库、不改变购买次数），
    到期后不再写入，访问权随旅行一起消失。
    """
    places = [rec["place"] for rec in state.list_entitlements(userid, now)]
    if not places:
        return payload
    try:
        spans = travel._ownership_spans(payload)
        owned = travel.state.owned_places(userid)
        permanent = sorted({place for place, rights in owned.items() if rights["permanent"]}
                           | set(places))
        start, end = spans[travel.PERMANENT_FIELD]
        from rf4proto import phoenix as px
        return payload[:start] + px.enc_string_array(permanent) + payload[end:]
    except (ValueError, KeyError):
        # 调试用的精简 profile / 模板缺少字段时保持原字节。
        return payload


def equip_rentals(userid: int, place: str, *, rules=None, now=None) -> list[bytes]:
    """Install a local preset on a new rental rod, preserving player changes.

    All references are current, separately tracked rental inventory GUIDs. An
    existing rig, a missing component, or a component mounted elsewhere leaves
    that rod alone. The returned rods need the usual inventory/rig refresh.
    """
    import time
    from rf4state import dbutil, rigs

    rec = offer(place, rules=rules)
    if rec is None:
        return []
    userid = int(userid)
    instant = time.time() if now is None else float(now)
    changed = []
    with dbutil.write_transaction(state.conn()) as c:
        entitlement = state.active(userid, place, instant)
        if entitlement is None:
            return []
        rows = c.execute(
            """SELECT a.slot,a.asset_guid,a.item_id,i.count AS inventory_count
               FROM fishing_tour_assets a
               JOIN inventory i ON i.userid=a.userid AND i.guid=a.asset_guid
                               AND i.item_id=a.item_id
               WHERE a.userid=? AND a.place=? AND a.grant_id=?
                 AND a.revoked_at IS NULL AND i.count>0""",
            (userid, place, entitlement["grant_id"]),
        ).fetchall()
        assets = {row["slot"]: row for row in rows}
        # A player may already have moved a rental accessory onto another rod.
        # A new replacement rod must not silently take it back.
        occupied = set()
        existing_rods = set()
        for row in c.execute("SELECT rod_guid,comps,extra FROM rod_rigs WHERE userid=?", (userid,)):
            existing_rods.add(bytes(row["rod_guid"]))
            try:
                occupied.update(str(comp[1]) for comp in json.loads(row["comps"] or "[]")
                                if isinstance(comp, list) and len(comp) == 3)
                extra = json.loads(row["extra"] or "{}")
                occupied.update(extra[key] for key in ("line", "reel")
                                if isinstance(extra.get(key), str))
            except (TypeError, ValueError, AttributeError):
                # An unreadable existing rig cannot safely release its parts.
                return []
        for preset in rec.get("rigs", []):
            slots = [preset["rod_slot"], preset["line_slot"], preset["reel_slot"]]
            slots.extend(comp["slot"] for comp in preset.get("comps", []))
            if len(slots) != len(set(slots)) or any(slot not in assets for slot in slots):
                continue
            # Mounted component quantities are rendered by the client. Never
            # attach a whole bait/hook stack as a single rig component.
            # 鱼线/编织前导线的数量字段是长度（米），整轴按出厂米数配发，
            # 不能拿“1 件”的规则把整根竿的装配跳过。
            if any(int(assets[slot]["inventory_count"]) != 1
                   and not items.length_based(assets[slot]["item_id"])
                   for slot in slots):
                continue
            rod_guid = bytes(assets[preset["rod_slot"]]["asset_guid"])
            if rod_guid in existing_rods:
                continue
            if any(bytes(assets[slot]["asset_guid"]).hex() in occupied for slot in slots[1:]):
                continue
            expected = [(preset["rod_slot"], 3), (preset["line_slot"], 11),
                        (preset["reel_slot"], 6)]
            expected.extend((comp["slot"], int(comp["class"]))
                            for comp in preset.get("comps", []))
            definitions = [(items.item_definition(assets[slot]["item_id"]), cls)
                           for slot, cls in expected]
            if any(definition is None or definition[1] != cls
                   for definition, cls in definitions):
                continue
            comps = [[int(comp["class"]), bytes(assets[comp["slot"]]["asset_guid"]).hex(),
                      int(comp["pos"])] for comp in preset.get("comps", [])]
            extra = {key: bytes(assets[preset[key + "_slot"]]["asset_guid"]).hex()
                     for key in ("line", "reel")}
            if preset.get("mount") is not None:
                extra["mount"] = int(preset["mount"])
            c.execute(
                """INSERT INTO rod_rigs(userid,rod_guid,rig_type,rig_name,comps,extra,at)
                   VALUES(?,?,?,?,?,?,?)""",
                (userid, rod_guid, int(preset["rig_type"]), preset["rig_name"],
                 json.dumps(comps), json.dumps(extra), int(instant)),
            )
            existing_rods.add(rod_guid)
            occupied.update(bytes(assets[slot]["asset_guid"]).hex() for slot in slots[1:])
            changed.append(rod_guid)
    if changed:
        rigs._version += 1
    return changed
