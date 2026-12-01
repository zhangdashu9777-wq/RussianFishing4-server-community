"""Player condition DTO 308 and its profile/2/2 synchronization paths.

Keep profile bytes intact: its avatar URLs use str16 on the wire, while the
generic DTO table describes str8. Re-encoding the whole profile corrupts it.
"""

from __future__ import annotations

import math
import json
from pathlib import Path
import struct
import time

from rf4proto import phoenix as px
from rf4server import dtomodel, travel


TYPE = 308
PROFILE_FIELD = "dpccpdkjhjm"
FILETIME_EPOCH = 11644473600
# All accounts/maps use the same server-date clock. Captured profile offsets
# belong to the replay account and must never be restored by a catch/food reply.
WORLD_CLOCK_OFFSET = 0


def _unit(value: float) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("player condition must be finite")
    return min(1.0, max(0.0, value))


def element(state: dict, *, now: float | None = None,
            game_clock_offset: int = 0) -> bytes:
    """Encode the verified native float order; timestamps are FILETIME ticks."""
    now = time.time() if now is None else float(now)
    temperature = float(state.get("temperature", 15.0))
    if not math.isfinite(now) or not math.isfinite(temperature):
        raise ValueError("invalid condition clock/temperature")
    # Native 0x699660 stores gnijkfnhcbl on kdcpbdibcnk; 0xbdcc6f
    # adds it as signed game MINUTES. It is not the client's report tick.
    if type(game_clock_offset) is not int or not -(2**31) <= game_clock_offset < 2**31:
        raise ValueError("invalid game-clock minute offset")
    body = struct.pack(
        "<7fqi", _unit(state["energy"]), _unit(state["hunger"]),
        _unit(state.get("gcljiimpfdm", 0.0)), _unit(state.get("comfort", 1.0)),
        _unit(state.get("luck_penalty", 0.0)), temperature,
        _unit(state.get("cogbdbniaop", 0.0)),
        int((now + FILETIME_EPOCH) * 10_000_000), game_clock_offset,
    )
    return px.enc_object(TYPE, body)


def push_payload(state: dict, *, now: float | None = None,
                 game_clock_offset: int = 0) -> bytes:
    value = element(state, now=now, game_clock_offset=game_clock_offset)
    return px.REQUEST_PREFIX + px.encode_args([value], tail=1)


def profile_span(payload: bytes) -> tuple[int, int]:
    if payload[:5] != px.enc_object(307, b""):
        raise ValueError("expected a type 307 profile")
    layouts, pos = travel._layouts(), 5
    for field in layouts.get(307)["fields"]:
        end = travel._skip_field(layouts, 307, field, payload, pos)
        if field["name"] == PROFILE_FIELD:
            return pos, end
        pos = end
    raise ValueError("profile condition field is missing")


def inject_profile(payload: bytes, state: dict, *, now: float | None = None,
                   game_clock_offset: int | None = None) -> bytes:
    start, end = profile_span(payload)
    # Updating stamina must not change the world's existing time offset.
    offset = (read_profile(payload)["gnijkfnhcbl"]
              if game_clock_offset is None else game_clock_offset)
    replacement = element(state, now=now, game_clock_offset=offset)
    return payload[:start] + replacement + payload[end:]


def read_profile(payload: bytes) -> dict:
    start, _ = profile_span(payload)
    _, value, _ = dtomodel.decode_value(travel._layouts(), payload, start)
    if not isinstance(value, dict) or value.get("type") != TYPE:
        raise ValueError("profile has no condition DTO")
    return value["fields"]


RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "food_consumption.json"


def food_rules() -> dict:
    with RULES_PATH.open(encoding="utf-8") as source:
        data = json.load(source)
    if data.get("schema_version") != 1:
        raise ValueError("unsupported food rules schema")
    return data


def food_policy(system_id: str) -> dict | None:
    """Keep native food/drink/special classification alongside local effects."""
    rules = food_rules()
    entry = rules["items"].get(system_id)
    if not entry or not entry["edible"]:
        return None
    kind = {1: "food", 2: "drink", 3: "special"}.get(entry["kind"])
    if kind is None:
        return None
    effect = dict(rules["effects"][kind])
    effect.update(rules.get("overrides", {}).get(system_id, {}))
    for name in ("energy_delta", "hunger_delta", "comfort_delta"):
        if name in effect and not 0 <= float(effect[name]) <= 1:
            raise ValueError("food recovery must be between zero and one")
    return {"kind": entry["kind"], "effect": effect}


def food_effect(system_id: str) -> dict | None:
    """Compatibility view of server-selected effects for edible items."""
    policy = food_policy(system_id)
    return policy["effect"] if policy is not None else None
