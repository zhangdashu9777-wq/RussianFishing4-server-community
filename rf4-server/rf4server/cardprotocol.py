"""Native trading-card RPC arguments and definition-backed silver prices.

27/1: Guid[] cards, Int64 quoted silver cents (wrapper RVA 0x603bc0).
27/2: string deck definition ID, Guid deck, Guid card (0x5f9990).
27/3: Guid card to remove from its deck (0x60a5a0).
All three return DTO800; ownership and atomic mutations belong to state code.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re
import struct
import unicodedata

from rf4proto import phoenix as px


DEFINITIONS_PATH = Path(__file__).resolve().parents[1] / "data" / "item_defs_full.json"
EMPTY_GUID = b"\x00" * 16
MAX_INT64 = (1 << 63) - 1


class _Arguments:
    def __init__(self, data: bytes, count: int):
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("card request must be bytes")
        data = bytes(data)
        if data.startswith(px.REQUEST_PREFIX):
            data = data[len(px.REQUEST_PREFIX):]
        if data[:2] != bytes((count, 0)):
            raise ValueError("invalid card argument count or flag")
        self.data, self.pos = data, 2

    def take(self, size: int) -> bytes:
        end = self.pos + size
        if end > len(self.data):
            raise ValueError("truncated card arguments")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def marker(self, expected: int) -> None:
        if self.take(1)[0] != expected:
            raise ValueError("invalid card argument type")

    def guid(self, *, allow_empty: bool = False) -> bytes:
        self.marker(0x0c)
        value = self.take(16)
        if value == EMPTY_GUID and not allow_empty:
            raise ValueError("card GUID must not be empty")
        return value

    def optional_guid(self) -> bytes:
        """Nullable Guid: the native serializer writes Guid.Empty as one 0x17 byte.

        实机 27/2（2026-11-11 20:43）的收藏集 GUID 就是 `0x17`，不是
        `0x0c`+16 个零字节；旧解析器因此在第一张卡入册时就抛
        `invalid card argument type`，客户端弹「发生内部错误」。
        非空 GUID 仍是 `0x0c`+16 字节，两种写法都接受。
        """
        if self.data[self.pos:self.pos + 1] == b"\x17":
            self.pos += 1
            return EMPTY_GUID
        return self.guid(allow_empty=True)

    def string(self) -> str:
        marker = self.take(1)[0]
        if marker == 0x14:
            size, null = self.take(1)[0], 255
        elif marker == 0x15:
            size, null = struct.unpack("<H", self.take(2))[0], 65535
        else:
            raise ValueError("invalid deck identifier type")
        if size == null:
            raise ValueError("null deck identifier")
        value = self.take(size).decode("utf-8", "strict")
        if (not value or value != value.strip()
                or any(unicodedata.category(char) == "Cc" for char in value)):
            raise ValueError("invalid deck identifier")
        return value

    def finish(self) -> None:
        if self.data[self.pos:] not in (b"\x00", b"\x01"):
            raise ValueError("invalid card argument tail")

    def int32(self, marker=0x10) -> int:
        if self.take(1)[0] != marker:
            raise ValueError("invalid card storage integer")
        return struct.unpack("<i", self.take(4))[0]


def parse_page(args: bytes) -> tuple[int, int]:
    """Native 4/4(container, offset, count), requested in pages of 500."""
    reader = _Arguments(args, 3)
    if reader.int32(0x0d) != 18:
        raise ValueError("wrong card container")
    offset, count = reader.int32(), reader.int32()
    reader.finish()
    if offset < 0 or not 1 <= count <= 500:
        raise ValueError("invalid card page range")
    return offset, count


def parse_details(args: bytes) -> list[bytes]:
    reader = _Arguments(args, 2)
    if reader.int32(0x0d) != 18:
        raise ValueError("wrong card container")
    reader.marker(0x06)
    count = struct.unpack("<H", reader.take(2))[0]
    if count > 500:
        raise ValueError("card detail page too large")
    raw = reader.take(count * 16)
    reader.finish()
    guids = [raw[pos:pos + 16] for pos in range(0, len(raw), 16)]
    if EMPTY_GUID in guids or len(set(guids)) != len(guids):
        raise ValueError("invalid card detail GUIDs")
    return guids


def parse_sell(args: bytes) -> tuple[list[bytes], int]:
    """Read 27/1; the quote must still match server prices before any credit."""
    reader = _Arguments(args, 2)
    reader.marker(0x06)
    count = struct.unpack("<H", reader.take(2))[0]
    if count == 0:
        raise ValueError("empty card sale")
    raw = reader.take(count * 16)
    guids = [raw[pos:pos + 16] for pos in range(0, len(raw), 16)]
    if EMPTY_GUID in guids or len(set(guids)) != count:
        raise ValueError("empty or duplicate card GUID in sale")
    reader.marker(0x11)
    quote = struct.unpack("<q", reader.take(8))[0]
    if quote < 0:
        raise ValueError("negative card sale quote")
    reader.finish()
    return guids, quote


def parse_collect(args: bytes) -> tuple[str, bytes, bytes]:
    """Read 27/2; Guid.Empty for the deck is the native first-insertion path."""
    reader = _Arguments(args, 3)
    deck_id = reader.string()
    deck_guid = reader.optional_guid()
    card_guid = reader.guid()
    reader.finish()
    return deck_id, deck_guid, card_guid


def parse_remove(args: bytes) -> bytes:
    """Read 27/3; its sole GUID identifies the card, not the deck or slot."""
    reader = _Arguments(args, 1)
    card_guid = reader.guid()
    reader.finish()
    return card_guid


def parse_seal(args: bytes) -> bytes:
    """Native 27/4 takes one nonempty deck GUID and returns DTO809."""
    return parse_remove(args)


@lru_cache(maxsize=1)
def _sale_prices() -> dict[str, int]:
    try:
        with DEFINITIONS_PATH.open(encoding="utf-8") as source:
            definitions = json.load(source)
    except (OSError, ValueError):
        return {}
    if not isinstance(definitions, dict) or not isinstance(definitions.get("items"), list):
        return {}
    prices, invalid = {}, set()
    for row in definitions["items"]:
        if not isinstance(row, dict) or row.get("iclass") != 78:
            continue
        item_id, ext = row.get("s50"), row.get("ext")
        if not isinstance(item_id, str) or not item_id:
            continue
        # The existing native definition dump records 8-byte slots from +0x60.
        # elmpiaboohb.obcephkkfhi is a signed Int64, never a pointer or float.
        raw = ext[0] if isinstance(ext, list) and ext else None
        if not isinstance(raw, str) or re.fullmatch(r"0x[0-9a-fA-F]{1,16}", raw) is None:
            invalid.add(item_id)
            continue
        price = int(raw, 16)
        if price > MAX_INT64 or (item_id in prices and prices[item_id] != price):
            invalid.add(item_id)
            continue
        prices[item_id] = price
    return {item_id: price for item_id, price in prices.items() if item_id not in invalid}


def sale_price(item_id: str) -> int | None:
    """Return native silver cents. Known zero prices remain zero; unknown is None.

    Sale UI reads definition +0x60 (0x79d730 / 0xc45620). Its confirmation
    selects SilverCoins (0x78f020 -> 0x81b040, isGold=false); display divides
    the stored value by 100 (0x81b360). No state or database is consulted.
    """
    return _sale_prices().get(item_id) if isinstance(item_id, str) else None
