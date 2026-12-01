"""Strict request decoding for native player activity reports.

FisherStatisticsController's coroutine (RVA 0x4e2c90, build 4.0.25034)
sends 3/9 as [bbfpkkjmoee / DTO 309, Int32 client tick] every 12.5 real
seconds. Its effort accumulator is a raw amount, not normalized stamina.
The state layer must bound elapsed time and effort before applying them.
"""

from __future__ import annotations

import math
import struct

from rf4proto import phoenix as px

ACTIVITY_TYPE = 309
_ACTIVITY_BODY = struct.Struct("<7f2i")


def _arguments(payload: bytes, count: int, size: int) -> bytes:
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("invalid activity packet")
    raw = bytes(payload)
    if raw.startswith(px.REQUEST_PREFIX):
        raw = raw[len(px.REQUEST_PREFIX):]
    if len(raw) != size or raw[:2] != bytes((count, 0)) or raw[-1] not in (0, 1):
        raise ValueError("invalid activity argument framing")
    return raw


def parse_activity(payload: bytes) -> dict:
    """Decode 3/9 without trusting client effort, clocks, or coordinates.

    DTO 309's serializer writes position x/y/z, elapsed wall seconds, active
    frame seconds, real-time-since-startup, accumulated effort, activity flags,
    then input flags. The two flag fields are bitmasks, not energy values.

    The trailing call counter is an unsigned 32-bit value on the live client
    (0x10). The first implementation required 0x0d, which rejected every
    report and left energy/hunger frozen. Accept both markers and read the
    value unsigned: the counter is never negative in the native serializer.
    """
    raw = _arguments(payload, 2, 49)
    if (raw[2:7] != px.enc_object(ACTIVITY_TYPE, b"")
            or raw[43] not in (px.T_UINT32, px.T_INT32)):
        raise ValueError("expected activity DTO 309 and a 32-bit clock")
    x, y, z, elapsed, active, client_time, effort, flags, input_flags = (
        _ACTIVITY_BODY.unpack_from(raw, 7)
    )
    if not all(math.isfinite(value) for value in
               (x, y, z, elapsed, active, client_time, effort)):
        raise ValueError("non-finite player activity")
    if min(elapsed, active, client_time, effort) < 0:
        raise ValueError("negative player activity time or effort")
    return {
        "energy_cost": effort,
        "elapsed": elapsed,
        "active_seconds": active,
        "client_time": client_time,
        "position": (x, y, z),
        "flags": flags,
        "input_flags": input_flags,
        "client_tick": struct.unpack_from("<I", raw, 44)[0],
    }


def parse_clock_report(payload: bytes) -> int:
    """Legacy helper name: 3/8 carries player flags, not clock or stamina.

    The caller at 0x6997b0 ORs tutorial flags into profile307.hgaijieklek
    before invoking the Int32 sender at 0x5fc4e0.
    """
    raw = _arguments(payload, 1, 8)
    if raw[2] != px.T_INT32:
        raise ValueError("expected Int32 player flags")
    return struct.unpack_from("<i", raw, 3)[0]


def parse_boolean_flag(payload: bytes) -> bool:
    """Decode the single Boolean in 3/10, without assigning unproven meaning."""
    raw = _arguments(payload, 1, 4)
    if raw[2] not in (px.T_TRUE, px.T_FALSE):
        raise ValueError("expected Boolean player flag")
    return raw[2] == px.T_TRUE
