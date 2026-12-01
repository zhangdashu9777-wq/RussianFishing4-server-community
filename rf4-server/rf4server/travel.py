"""Validated travel purchases and the profile fields used by the client UI.

Static client evidence: 3/33 buys a house (id, int64 price, bool isGold),
3/37 buys an access package (place, int32 packet, int64 price). Only the
permanent package, packet 1, is handled here. Other packages are not aliases.
Prices must come from server rules, never from the client quote.
"""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import struct

from rf4proto import phoenix
from rf4server import dtomodel
from rf4state import accounts, travel as state


RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "travel_rules.json"
PROFILE_TYPE = 307
PERMANENT_FIELD = "cfnabcoaakm"
HOUSE_FIELD = "nnhccgdhkfl"


def load_rules() -> dict:
    """Read the small server rules file afresh so a price update takes effect."""
    try:
        with RULES_PATH.open(encoding="utf-8") as source:
            rules = json.load(source)
    except FileNotFoundError:
        return {"schema_version": 1, "maps": {}, "houses": {}}
    if not isinstance(rules, dict) or rules.get("schema_version") != 1:
        raise ValueError("unsupported travel rules schema")
    if not isinstance(rules.get("maps"), dict) or not isinstance(rules.get("houses"), dict):
        raise ValueError("travel rules maps and houses must be objects")
    return rules


def _price(value) -> int | None:
    return value if type(value) is int and 0 <= value <= 0x7FFFFFFFFFFFFFFF else None


def entry_fee(place: str, *, rules: dict | None = None) -> int | None:
    rules = load_rules() if rules is None else rules
    rec = rules.get("maps", {}).get(place)
    return _price(rec.get("entry_fee_cents")) if isinstance(rec, dict) else None


def _denied(userid: int, reason: str, *, place=None, kind=None, currency="money") -> dict:
    return {
        "allowed": False, "owned": False, "charged": 0, "reason": reason,
        "place": place, "kind": kind, "currency": currency,
        "balance": accounts.get_gold(userid) if currency == "gold" else accounts.get_money(userid),
    }


def process_purchase(userid: int, cmd: str, params: list, *, rules: dict | None = None) -> dict:
    """Validate decoded arguments and atomically debit/grant an owned right.

    The handler decides the RPC success/error envelope and profile/wallet push.
    An unavailable server price or a stale client quote causes no mutation.
    """
    rules = load_rules() if rules is None else rules
    if not isinstance(params, (list, tuple)) or len(params) != 3:
        return _denied(userid, "invalid_arguments")
    if cmd == "3/37":
        place, packet, quote = params
        if not isinstance(place, str) or type(packet) is not int or type(quote) is not int:
            return _denied(userid, "invalid_arguments")
        if packet != 1:
            return _denied(userid, "unsupported_package", place=place, kind="permanent", currency="gold")
        rec = rules.get("maps", {}).get(place)
        if not isinstance(rec, dict):
            return _denied(userid, "unknown_place", place=place, kind="permanent", currency="gold")
        price = _price(rec.get("permanent_gold"))
        kind, currency = "permanent", "gold"
    elif cmd == "3/33":
        house_id, quote, is_gold = params
        if not isinstance(house_id, str) or type(quote) is not int or type(is_gold) is not bool:
            return _denied(userid, "invalid_arguments")
        rec = rules.get("houses", {}).get(house_id)
        if not isinstance(rec, dict):
            return _denied(userid, "unknown_house", kind="house", currency="gold" if is_gold else "money")
        place = rec.get("place")
        if not isinstance(place, str) or not isinstance(rules.get("maps", {}).get(place), dict):
            return _denied(userid, "unknown_place", kind="house", currency="gold" if is_gold else "money")
        mapped = house_id_for_place(place, rules=rules)
        if mapped != house_id:
            return _denied(userid, "invalid_house_mapping", place=place, kind="house")
        # RUIShopItemBuyButton (0xda9b70) uses sale560.addjbfkdeoa for
        # non-premium profiles when that sale is present. Both shipped profile
        # templates have premiumType=0, which build_profile preserves. The
        # separate premium-sale amount is evidence only until profile premium
        # state and this server-side selection are wired together.
        price = _price(rec.get("gold_sale", rec.get("gold"))) if is_gold else _price(rec.get("silver_cents"))
        kind, currency = "house", "gold" if is_gold else "money"
    else:
        return _denied(userid, "unsupported_command")
    if price is None:
        return _denied(userid, "price_unavailable", place=place, kind=kind, currency=currency)
    if quote != price:
        return _denied(userid, "price_mismatch", place=place, kind=kind, currency=currency)
    return state.purchase(userid, place, kind, price, currency)


def house_id_for_place(place: str, *, rules: dict | None = None) -> str | None:
    rules = load_rules() if rules is None else rules
    maps, houses = rules.get("maps", {}), rules.get("houses", {})
    rec = maps.get(place, {})
    explicit = rec.get("house_id") if isinstance(rec, dict) else None
    if isinstance(explicit, str) and explicit:
        house = houses.get(explicit)
        return explicit if isinstance(house, dict) and house.get("place") == place else None
    matches = [key for key, house in houses.items()
               if isinstance(house, dict) and house.get("place") == place]
    return matches[0] if len(matches) == 1 else None


@lru_cache(maxsize=1)
def _layouts() -> dtomodel.Layouts:
    return dtomodel.Layouts()


def _check(buf: bytes, pos: int, size: int) -> int:
    if size < 0 or pos < 0 or pos + size > len(buf):
        raise ValueError("truncated profile value")
    return pos + size


def _skip_value(lay: dtomodel.Layouts, buf: bytes, pos: int, depth=0) -> int:
    if depth > 16:
        raise ValueError("profile nesting is too deep")
    _check(buf, pos, 1)
    mark, pos = buf[pos], pos + 1
    if mark in (0, 14, 15):
        return pos
    if mark == 1:
        _check(buf, pos, 4)
        tid = struct.unpack_from("<I", buf, pos)[0]
        return _skip_body(lay, tid, buf, pos + 4, depth + 1)
    if mark in (3, 4, 6):
        if mark == 3:
            _check(buf, pos, 1)
            pos = _check(buf, pos + 1, buf[pos])
        _check(buf, pos, 2)
        count = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        if mark == 6:
            return _check(buf, pos, count * 16)
        for _ in range(count):
            if mark == 4:
                _check(buf, pos, 4)
                size = struct.unpack_from("<I", buf, pos)[0]
                pos = _check(buf, pos + 4, size)
            else:
                pos = _skip_value(lay, buf, pos, depth + 1)
        return pos
    raise ValueError(f"unsupported profile marker {mark:#x}")


def _skip_field(lay, tid, field, buf, pos, depth=0):
    kind = field["kind"]
    # The generic DTO layouts flatten strings to str8, but ghfbofgdflm's
    # avatar/community URLs explicitly use str16. Rebuilding the whole profile
    # through that generic codec would shift every following field by a byte.
    if tid == PROFILE_TYPE and field["name"] in ("jpjpjellifi", "pglnncllkih"):
        _check(buf, pos, 2)
        size = struct.unpack_from("<H", buf, pos)[0]
        return _check(buf, pos + 2, 0 if size == 0xFFFF else size)
    if kind == "val":
        return _check(buf, pos, field["size"])
    if kind == "guidraw":
        return _check(buf, pos, 16)
    if kind == "guid":
        _check(buf, pos, 1)
        return _check(buf, pos + 1, 16 if buf[pos] else 0)
    if kind in ("str8", "str32"):
        width = 1 if kind == "str8" else 4
        _check(buf, pos, width)
        size = int.from_bytes(buf[pos:pos + width], "little")
        nulls = (255,) if width == 1 else (0x7FFFFFFF, 0xFFFFFFFF)
        return _check(buf, pos + width, 0 if size in nulls else size)
    return _skip_value(lay, buf, pos, depth + 1)


def _skip_body(lay, tid, buf, pos, depth=0):
    layout = lay.get(tid)
    if layout is None:
        raise ValueError(f"unknown profile nested type {tid}")
    for field in layout["fields"]:
        pos = _skip_field(lay, tid, field, buf, pos, depth)
    return pos


def _ownership_spans(payload: bytes) -> dict[str, tuple[int, int]]:
    if payload[:5] != b"\x01\x33\x01\x00\x00":
        raise ValueError("expected a type 307 profile")
    lay, pos, spans = _layouts(), 5, {}
    for field in lay.get(PROFILE_TYPE)["fields"]:
        start = pos
        pos = _skip_field(lay, PROFILE_TYPE, field, payload, pos)
        if field["name"] in (PERMANENT_FIELD, HOUSE_FIELD):
            spans[field["name"]] = (start, pos)
            if len(spans) == 2:
                return spans
    raise ValueError("profile ownership fields are missing")


def inject_profile_ownership(payload: bytes, userid: int, *, rules: dict | None = None) -> bytes:
    """Replace only the two account-owned string arrays; preserve all other bytes.

    Captured template rights belong to a different account and are deliberately
    replaced, including when this account has no purchases.
    """
    rules = load_rules() if rules is None else rules
    owned = state.owned_places(userid)
    permanent = sorted(place for place, rights in owned.items() if rights["permanent"])
    houses = sorted({house_id for place, rights in owned.items() if rights["house"]
                     for house_id in (house_id_for_place(place, rules=rules),) if house_id})
    values = {PERMANENT_FIELD: permanent, HOUSE_FIELD: houses}
    spans = _ownership_spans(payload)
    out = bytearray(payload)
    for name, (start, end) in sorted(spans.items(), key=lambda item: item[1][0], reverse=True):
        out[start:end] = phoenix.enc_string_array(values[name])
    return bytes(out)
