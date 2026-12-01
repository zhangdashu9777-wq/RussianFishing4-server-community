"""RF4 Phoenix 编码原语（服务端侧）。

从客户端反编译确认的编码：

- 请求参数列表: u8 count + u8 flag + count×(u8 type + value) + u8 tail
- 响应返回值: 直接是 typed value 序列，没有外层 count/tail

类型:
    0x01 object    : u32 type_id + 对象字段（schema 驱动）
    0x04 string[]  : u16 count + count×(u32 len + bytes)
    0x06 guid[]    : u16 count + count×16 bytes
    0x08 blob/json : u32 len + bytes
    0x0d int32     : 4 字节小端
    0x0e true      : 独立标记，无后续值字节
    0x0f false     : 独立标记，无后续值字节
    0x10 uint32    : 4 字节
    0x11 long      : 固定 8 字节有符号小端整数
    0x14 string    : u8 len + UTF-8
    0x15 bytes     : u16 len + bytes

对象字段编码（客户端序列化器）:
    int16/uint16 = 2 字节；int32/uint32/float/枚举 = 4；int64/uint64/double = 8
    Guid = 16 字节
    str8  = u8 len（0xff = null）+ bytes
    str16 = u16 len（0xffff = null）+ bytes
    str32 = u32 len（0x7fffffff = null）+ bytes
    ref   = u8 0（null）或 u8 1 + u32 type_id + 子对象
"""

from __future__ import annotations

import struct

T_NULL = 0x00
T_OBJECT = 0x01
T_PAYLOAD = 0x03
T_STRING_ARRAY = 0x04
T_GUID_ARRAY = 0x06
T_BLOB = 0x08
T_INT32 = 0x0D
T_TRUE = 0x0E
T_FALSE = 0x0F
# Preserve imported names; 0x0f was previously misidentified as nullable.
T_BOOL = T_TRUE
T_NULLABLE = T_FALSE
T_UINT32 = 0x10
T_LONG = 0x11
T_STRING = 0x14
T_BYTES = 0x15

REQUEST_PREFIX = b"\x03\x03\x35\x32\x34"  # 固定请求 payload 头: 3,3,"524"


def u8(v: int) -> bytes:
    return struct.pack("<B", v)


def u16(v: int) -> bytes:
    return struct.pack("<H", v)


def u32(v: int) -> bytes:
    return struct.pack("<I", v)


def i32(v: int) -> bytes:
    return struct.pack("<i", v)


def i64(v: int) -> bytes:
    return struct.pack("<q", v)


def f32(v: float) -> bytes:
    return struct.pack("<f", v)


def enc_str8(s: str | None) -> bytes:
    if s is None:
        return b"\xff"
    raw = s.encode("utf-8")
    if len(raw) > 0xFE:
        raise ValueError("str8 过长")
    return bytes((len(raw),)) + raw


def enc_str16(s: str | None) -> bytes:
    if s is None:
        return b"\xff\xff"
    raw = s.encode("utf-8")
    if len(raw) >= 0xFFFF:
        raise ValueError("str16 过长（0xffff 保留给 null）")
    return struct.pack("<H", len(raw)) + raw


def enc_str32(s: str | None) -> bytes:
    if s is None:
        return u32(0x7FFFFFFF)
    raw = s.encode("utf-8")
    return u32(len(raw)) + raw


def enc_guid(g: bytes) -> bytes:
    if len(g) != 16:
        raise ValueError("Guid 必须是 16 字节")
    return g


def enc_guid_array(guids: list[bytes]) -> bytes:
    return bytes((T_GUID_ARRAY,)) + u16(len(guids)) + b"".join(enc_guid(g) for g in guids)


def enc_string_array(items: list[str]) -> bytes:
    out = bytearray((T_STRING_ARRAY,))
    out += u16(len(items))
    for s in items:
        raw = s.encode("utf-8")
        out += u32(len(raw)) + raw
    return bytes(out)


def enc_string(s: str) -> bytes:
    raw = s.encode("utf-8")
    if len(raw) > 0xFF:
        raise ValueError("string 过长")
    return bytes((T_STRING, len(raw))) + raw


def enc_long(v: int) -> bytes:
    """0x11 + signed Int64, identical in requests and responses."""
    return bytes((T_LONG,)) + struct.pack("<q", v)


def enc_object(type_id: int, body: bytes) -> bytes:
    return bytes((T_OBJECT,)) + u32(type_id) + body


def enc_ref(type_id: int, body: bytes) -> bytes:
    """对象字段里的嵌套引用。"""
    return b"\x01" + u32(type_id) + body


def enc_ref_null() -> bytes:
    return b"\x00"


def enc_bool(v: bool) -> bytes:
    return bytes((T_TRUE if v else T_FALSE,))


def enc_blob(data: bytes) -> bytes:
    return bytes((T_BLOB,)) + u32(len(data)) + data


def _require(data: bytes, pos: int, size: int) -> None:
    if pos < 0 or size < 0 or pos + size > len(data):
        raise ValueError(f"Phoenix 数据截断 @ {pos}: 需要 {size} 字节")


def decode_long(data: bytes, pos: int = 0) -> tuple[int, int]:
    _require(data, pos, 8)
    return struct.unpack_from("<q", data, pos)[0], pos + 8


def encode_args(values: list[bytes], tail: int = 0) -> bytes:
    """编码请求参数列表（服务端主动请求时用）。values 是已编码的 typed value。"""
    return bytes((len(values), 0)) + b"".join(values) + bytes((tail,))


def decode_typed(data: bytes, pos: int = 0):
    """尽量解码单个 typed value，返回 (type, value, new_pos)。未知类型抛错。"""
    _require(data, pos, 1)
    t = data[pos]
    pos += 1
    if t == T_INT32:
        _require(data, pos, 4)
        return t, struct.unpack_from("<i", data, pos)[0], pos + 4
    if t == T_UINT32:
        _require(data, pos, 4)
        return t, struct.unpack_from("<I", data, pos)[0], pos + 4
    if t == T_STRING:
        _require(data, pos, 1)
        n = data[pos]
        _require(data, pos + 1, n)
        return t, data[pos + 1 : pos + 1 + n].decode("utf-8", "replace"), pos + 1 + n
    if t == T_GUID_ARRAY:
        _require(data, pos, 2)
        n = struct.unpack_from("<H", data, pos)[0]
        start = pos + 2
        _require(data, start, n * 16)
        return t, [data[start + i * 16 : start + (i + 1) * 16] for i in range(n)], start + n * 16
    if t == T_STRING_ARRAY:
        _require(data, pos, 2)
        n = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        items = []
        for _ in range(n):
            _require(data, pos, 4)
            ln = struct.unpack_from("<I", data, pos)[0]
            _require(data, pos + 4, ln)
            items.append(data[pos + 4 : pos + 4 + ln].decode("utf-8", "replace"))
            pos += 4 + ln
        return t, items, pos
    if t == T_LONG:
        v, pos = decode_long(data, pos)
        return t, v, pos
    if t == T_TRUE or t == T_FALSE:
        return t, t == T_TRUE, pos
    if t == T_OBJECT:
        _require(data, pos, 4)
        type_id = struct.unpack_from("<I", data, pos)[0]
        return t, {"type_id": type_id, "raw": data[pos + 4 :].hex()}, len(data)
    if t == T_BLOB:
        _require(data, pos, 4)
        ln = struct.unpack_from("<I", data, pos)[0]
        _require(data, pos + 4, ln)
        return t, data[pos + 4 : pos + 4 + ln], pos + 4 + ln
    if t == T_BYTES:
        _require(data, pos, 2)
        ln = struct.unpack_from("<H", data, pos)[0]
        _require(data, pos + 2, ln)
        return t, data[pos + 2 : pos + 2 + ln], pos + 2 + ln
    if t == T_NULL:
        return t, None, pos
    raise ValueError(f"未知 Phoenix 类型 {t:#x} @ {pos-1}")


def decode_args(data: bytes) -> tuple[list[tuple[int, object]], int | None]:
    """解码请求参数列表，返回 (values, tail)。"""
    _require(data, 0, 2)
    count, flag = data[0], data[1]
    pos = 2
    values = []
    for _ in range(count):
        t, v, pos = decode_typed(data, pos)
        values.append((t, v))
    tail = data[pos] if pos < len(data) else None
    return values, tail
