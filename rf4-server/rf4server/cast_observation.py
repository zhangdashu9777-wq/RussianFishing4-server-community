"""Read-only observations of the verified 4.0.25034 cast-report prefix.

No gameplay decisions or persistent state belong here. DTO19's confirmed
prefix contains horizontal distance and scene X/Z, not a confirmed water
depth. Its remaining fields deliberately are not decoded using the incomplete
generic DTO325 layout. A malformed observation never rejects a cast.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import math
import re
import struct

from rf4proto import phoenix as px

MAX_REPORT_BYTES = 4096
MAX_SEEN_REQUESTS = 512


class _Invalid(Exception):
    pass


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, count: int) -> bytes:
        if self.pos + count > len(self.data):
            raise _Invalid("truncated")
        value = self.data[self.pos:self.pos + count]
        self.pos += count
        return value

    def byte(self) -> int:
        return self.take(1)[0]

    def number(self) -> float:
        return struct.unpack("<f", self.take(4))[0]


def parse(args: bytes) -> dict:
    """Decode only a bounded, statically confirmed prefix; never infer depth.

The source is the 14/2 request, not the player's 3/9 position. The first float
is already a horizontal distance. The variable-length string is consumed but
never logged: arbitrary client strings may contain private text.
"""
    result = {
        "parse_status": "not_parsed",
        "horizontal_distance_m": None,
        "landing_scene_x": None,
        "landing_scene_z": None,
        "native_cdhmoecfblh": None,
        "native_hkgndoipdlc": None,
        "client_timestamp": None,
        "water_depth_m": None,
        "water_depth_reason": "not_in_confirmed_cast_fields",
        "position_source": "cast_report_scene_xz",
        "tail_decoded": False,
    }
    try:
        if not isinstance(args, (bytes, bytearray)):
            raise _Invalid("invalid_type")
        if len(args) > MAX_REPORT_BYTES + len(px.REQUEST_PREFIX):
            raise _Invalid("oversized")
        data = bytes(args)
        if data.startswith(px.REQUEST_PREFIX):
            data = data[len(px.REQUEST_PREFIX):]
        if len(data) > MAX_REPORT_BYTES:
            raise _Invalid("oversized")
        reader = _Reader(data)
        if reader.take(3) != b"\x03\x00\x0c":
            raise _Invalid("invalid_prefix")
        reader.take(16)  # Rod identity comes from the already validated handler.
        if reader.take(5) != b"\x01\x13\x00\x00\x00":
            raise _Invalid("unexpected_dto")
        invalid_numbers = []

        def number(key):
            value = reader.number()
            if math.isfinite(value):
                result[key] = value
            else:
                invalid_numbers.append(key)

        number("horizontal_distance_m")
        number("native_cdhmoecfblh")
        number("native_hkgndoipdlc")
        length = reader.byte()
        if length != 255:
            try:
                reader.take(length).decode("utf-8", "strict")
            except UnicodeError:
                raise _Invalid("invalid_string") from None
        reader.take(4)  # gafhbbmlbgm, Int32; not a coordinate.
        if reader.byte() not in (0, 1):
            raise _Invalid("invalid_boolean")
        number("landing_scene_x")
        number("landing_scene_z")
        reader.take(1)  # fjgpodppipe, byte enum; semantics not used here.
        number("client_timestamp")
        result["parse_status"] = "non_finite" if invalid_numbers else "ok_known_prefix"
        if invalid_numbers:
            result["invalid_number_fields"] = invalid_numbers
    except _Invalid as exc:
        result["parse_status"] = str(exc)
    return result


def record(handler, session, rod: bytes, args: bytes, accepted_distance,
           logger, *, distance_min: float, distance_max: float) -> None:
    """Emit one bounded event per account/rod/request; diagnostics cannot fail RPC.

Only request identities are kept for deduplication, never observations, tokens
or payloads. Normal handlers serialize account RPCs before entering this hook.
"""
    try:
        uid = session.userid
        if type(uid) is not int or uid <= 0 or not isinstance(rod, (bytes, bytearray)) or len(rod) != 16:
            return
        request = getattr(session, "rpc_request_id", None)
        key = None
        seen = getattr(handler, "_cast_observation_requests", None)
        if seen is None:
            seen = OrderedDict()
            handler._cast_observation_requests = seen
        if isinstance(request, str) and 0 < len(request) <= 256:
            key = (uid, bytes(rod), request)
            if key in seen:
                return
        observation = parse(args)
        value = observation["horizontal_distance_m"]
        if accepted_distance is not None:
            use = "used"
        elif value is not None and not distance_min <= value <= distance_max:
            use = "not_used_out_of_range"
        else:
            use = "not_used_unavailable"
        place = getattr(session, "place", None)
        # Server map IDs only; never emit DTO strings or arbitrary client text.
        place = place if isinstance(place, str) and re.fullmatch(r"level[a-zA-Z0-9_]{0,75}", place) else None
        event = {"userid": uid, "rod": bytes(rod).hex()[:8], "map": place,
                 "distance_use": use, **observation}
        logger.info("CAST_OBSERVATION %s", json.dumps(event, ensure_ascii=False,
                                                       allow_nan=False, separators=(",", ":")))
        if key is not None:
            seen[key] = None
            while len(seen) > MAX_SEEN_REQUESTS:
                seen.popitem(last=False)
    except Exception:
        # The logger, malformed observer input or optional diagnostics must not
        # change the established response, cast-distance acceptance or bite flow.
        return
