"""Default tutorial opt-out in native player profiles and map entry replies.

DTO307.hgaijieklek is UInt16. Bits 0/1 mean base tutorial done/skipped;
bits 2/3 mean lure tutorial done/skipped. Keep every unrelated player flag.
"""

from __future__ import annotations

import struct

from rf4proto import phoenix as px
from rf4server import travel


PROFILE_FIELD = "hgaijieklek"
SKIP_FLAGS = 0x000A


def _field_span(payload: bytes, tid: int, name: str) -> tuple[int, int]:
    if not isinstance(payload, bytes) or payload[:5] != px.enc_object(tid, b""):
        raise ValueError(f"expected a type {tid} object")
    layouts, pos = travel._layouts(), 5
    for field in layouts.get(tid)["fields"]:
        end = travel._skip_field(layouts, tid, field, payload, pos)
        if field["name"] == name:
            return pos, end
        pos = end
    raise ValueError(f"type {tid} is missing field {name}")


def skip_profile(payload: bytes) -> bytes:
    """Disable both tutorial entry gates without granting completion rewards."""
    start, end = _field_span(payload, 307, PROFILE_FIELD)
    if end - start != 2:
        raise ValueError("player flags must be UInt16")
    flags = struct.unpack_from("<H", payload, start)[0]
    return payload[:start] + struct.pack("<H", flags | SKIP_FLAGS) + payload[end:]


def entry_profile_span(payload: bytes) -> tuple[int, int]:
    """Map entry profiles differ in length; do not borrow the 3/1 size."""
    start, end = _field_span(payload, 98765, "bjipldipkph")
    if payload[start:start + 5] != px.enc_object(307, b""):
        raise ValueError("map entry must include a type 307 profile")
    return start, end


def skip_entry_profile(payload: bytes) -> bytes:
    start, end = entry_profile_span(payload)
    return payload[:start] + skip_profile(payload[start:end]) + payload[end:]
