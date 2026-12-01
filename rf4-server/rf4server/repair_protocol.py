"""Strict decoding of native workshop orders, without account or item access.

The native writers gcllbdkgkna (0x66c150) and nfmkdcbnkhp (0xe63fa0)
serialize DTO17509 as a one-byte part class and a nullable str8, and DTO17510
as item GUID, typed rows, a Boolean, and Int64. An order row is never a GUID.
The Boolean selects gold on payment (21/4); it is not a confirmation flag.
The raw field remains available as ``flag`` for callers inspecting the DTO.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class RepairRow:
    part_class: int
    system_id: str | None


@dataclass(frozen=True)
class RepairOrder:
    item_guid: bytes
    rows: tuple[RepairRow, ...]
    flag: bool
    amount: int
    store_id: str | None

    @property
    def use_gold(self) -> bool:
        """DTO17510.hljfpolpjeg: false selects silver, true selects gold."""
        return self.flag


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, count: int) -> bytes:
        end = self.pos + count
        if end > len(self.data):
            raise ValueError("Truncated workshop order")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def byte(self) -> int:
        return self.take(1)[0]

    def expect(self, value: bytes) -> None:
        if self.take(len(value)) != value:
            raise ValueError("Unexpected workshop order type or array name")

    def string(self) -> str | None:
        size = self.byte()
        if size == 0xFF:
            return None
        try:
            return self.take(size).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid workshop string encoding") from exc

    def boolean(self) -> bool:
        value = self.byte()
        if value not in (0, 1):
            raise ValueError("Invalid workshop Boolean")
        return bool(value)


def parse_order(args: bytes) -> RepairOrder:
    """Decode two RPC arguments and an optional outer request-tail Boolean.

Null/empty native row arrays and nullable/empty system IDs are preserved for
the caller to validate against its business rules. Invalid, truncated, or
extra data raises ValueError rather than silently selecting other parts.
"""
    if not isinstance(args, (bytes, bytearray)):
        raise ValueError("Workshop order must contain bytes")
    reader = _Reader(bytes(args))
    reader.expect(b"\x02\x00\x14")
    store_id = reader.string()
    reader.expect(b"\x01" + struct.pack("<I", 17510))
    item_guid = reader.take(16)
    array_mark = reader.byte()
    rows: list[RepairRow] = []
    if array_mark == 0x03:
        reader.expect(b"\x03" + b"503")
        count = struct.unpack("<H", reader.take(2))[0]
        for _ in range(count):
            reader.expect(b"\x01" + struct.pack("<I", 17509))
            rows.append(RepairRow(reader.byte(), reader.string()))
    elif array_mark != 0x00:
        raise ValueError("Invalid workshop row array")
    flag = reader.boolean()
    amount = struct.unpack("<q", reader.take(8))[0]
    if reader.pos < len(reader.data):
        reader.boolean()  # hleobgpcadg.emnmnimdnhc, outside DTO17510
    if reader.pos != len(reader.data):
        raise ValueError("Trailing data in workshop order")
    return RepairOrder(item_guid, tuple(rows), flag, amount, store_id)
