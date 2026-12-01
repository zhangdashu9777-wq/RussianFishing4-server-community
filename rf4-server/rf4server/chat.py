"""Native 24/27 chat messages, built from local events instead of captures.

401 serializer RVA 0x12c72c0 writes kind:u8, text:str16, user:i32,
UTC FILETIME:i64 and a typed array (alias 135) of DTO400 properties.
The generic item layout incorrectly treats its str16 as an object; keep this
small protocol explicit rather than changing unrelated item encoders.
"""
from __future__ import annotations

import math
import struct
import time
import unicodedata

from rf4proto import phoenix as px
from rf4server import market
from rf4server.fishids import wire_species_id

MAX_MESSAGE_CHARS = 512
FILETIME_EPOCH = 11644473600
RECORD_KINDS = {"absolute": 17, "pond": 19, "weekly": 21, "trophy": 26, "super": 25}


def room_with_count(room: bytes, users: int) -> bytes:
    """Refresh DTO402 usersCount; retain native nav ID, region and flags."""
    if room[:5] != px.enc_object(402, b"") or not 0 <= users <= 0x7fffffff:
        raise ValueError("invalid chat room")
    pos = 5
    for _ in range(3):
        if pos >= len(room) or room[pos] == 255:
            raise ValueError("invalid chat room name")
        size = room[pos]
        pos += 1 + size
    if pos + 12 > len(room):
        raise ValueError("truncated chat room")
    return room[:pos] + px.i32(users) + room[pos + 4:]


def parse_text(args: bytes) -> str:
    """Read the single text argument of the public-chat request (24/10)."""
    if args.startswith(px.REQUEST_PREFIX):
        args = args[len(px.REQUEST_PREFIX):]
    if len(args) > 4096 or args[:2] != b"\x01\x00":
        raise ValueError("invalid chat arguments")
    if len(args) < 5 or args[2] not in (0x14, 0x15):
        raise ValueError("invalid chat text")
    # Native typed strings use UTF-8 byte length: 0x14/u8 below 255 bytes,
    # 0x15/u16 above. Phoenix's legacy item helper labels 0x15 as bytes.
    start = 4 if args[2] == 0x14 else 5
    length = args[3] if args[2] == 0x14 else struct.unpack_from("<H", args, 3)[0]
    end = start + length
    if length == (255 if start == 4 else 65535) or args[end:] not in (b"\x00", b"\x01"):
        raise ValueError("invalid chat text length or tail")
    value = args[start:end].decode("utf-8", "strict").strip()
    if (not value or len(value) > MAX_MESSAGE_CHARS
            or any(unicodedata.category(char) == "Cc" for char in value)):
        raise ValueError("empty, oversized or control-character chat text")
    return value


def message(kind: int, userid: int, *, text: str | None = None,
            properties: tuple[tuple[int, bytes], ...] = (), now: float | None = None) -> bytes:
    """Encode a DTO401, with property values already encoded as Phoenix values."""
    if type(kind) is not int or not 0 <= kind <= 255:
        raise ValueError("invalid message kind")
    if type(userid) is not int or not 0 < userid <= 0x7fffffff:
        raise ValueError("invalid message author")
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
        raise ValueError("invalid message time")
    params = b"\x03\x03135" + struct.pack("<H", len(properties))
    for key, value in properties:
        params += px.enc_object(400, bytes((key,)) + value)
    body = (bytes((kind,)) + px.enc_str16(text) + struct.pack("<iq", userid,
            int((now + FILETIME_EPOCH) * 10_000_000)) + params)
    return px.enc_object(401, body)


def push(message_value: bytes, *, channel: str = "") -> bytes:
    """24/27 takes [message, channel, Int32(0)] in an object[] request.

    Native mipeagdhipm @ 0xa899a0 uses marker 0x10 for signed Int32.
    The historical Phoenix constant calls this UINT32; positive bytes agree.
    """
    return px.REQUEST_PREFIX + px.encode_args(
        [message_value, px.enc_string(channel), bytes((px.T_UINT32,)) + px.u32(0)], tail=1)


def record_notice(event: dict) -> bytes:
    """Use native localized record templates and original fish species IDs."""
    species = wire_species_id(event["species"])
    weight = event["weight_g"]
    if type(weight) is not int or not 0 < weight <= 0x7fffffff:
        raise ValueError("invalid notification weight")
    if event["kind"] == "personal":
        fish = market.lookup(event.get("place"), species) or {}
        name = fish.get("name_cn") or fish.get("name_en") or "鱼获"
        return push(message(100, event["userid"], now=event["caught_at"],
                            text=f"个人纪录：{name}，{weight / 1000:.3f} kg。"))
    return push(message(RECORD_KINDS[event["kind"]], event["userid"], now=event["caught_at"],
                        properties=((1, px.enc_string(species)),
                                    (2, b"\x10" + px.u32(weight)))))
