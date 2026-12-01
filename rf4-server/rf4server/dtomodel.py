"""物品网络 DTO 的编解码（依据客户端序列化器逆推的布局）。

线上“带类型值”格式（客户端 `bdgpabcfpjl.ghgfmpajoej` 读取器 /
`0xf664b0` 写入器，实测与官服 1986 件物品逐字节一致）：

    0x00                      null
    0x01 <u32 类型> <body>     对象
    0x03 <u8 名长> <名> <u16 数量> <元素…>   数组（元素也是带类型值）
    0x04 <u16 数量> <str32…>    字符串数组
    0x0e                      Boolean true

对象 body 按序列化器写出的字段顺序拼接：

    val      固定宽度小端（size 由反汇编得到）
    guid     1 字节标记 + 16 字节
    guidraw  直接 16 字节（无标记）
    str8     1 字节字节长度（0xff=null）+ UTF-8
    str32    u32 字节长度（0x7fffffff=null）+ UTF-8
    obj/arr  上面的带类型值，null 只占 1 字节 0x00

布局表 data/dto_layouts.json 由 rf4-re/extract_layouts.py 从
GameAssembly.dll 的序列化器写函数反汇编生成，353 个网络类型全覆盖。
"""
from __future__ import annotations

import json
import os
import struct

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

# 物品对象基类字段（onobdmohahp）的语义，均来自实测：
#   +0x10  hgaijieklek  物品定义里的 +0x2c（视觉/类型 id，带若干标志位）
#   +0x14  mfllbndghhe  固定 0
#   +0x18  cahhdnicmbn  物品 guid
#   +0x28  effnpjlfjai  存储位置对象（背包内为 null）
#   +0x30  iingicaldbk  创建时间（Windows FILETIME，100ns）
#   +0x38  dnmfciolgep  固定 0
#   +0x3c  odflendafcg  关联 guid（多为 null）
#   +0x4c  nmidlgejlcp  完好度（新物品 1.0）
#   +0x50  bkmnbppciao  恒为 null
#   +0x58  iofbjlaadfg  定义下标（客户端据此渲染卡片）
#   +0x5c  dbgaheblmei  状态枚举（新物品 0）
#   +0x60  hjilekjlgbk  磨损/耐久（新物品 1.0）
#   +0x68  adhajflcpcd  创建时间（.NET DateTime.Ticks）
#   +0x78  ljnnpokapig  堆叠数量（仅 phdchabilin 子类）
FIELD_GUID = "cahhdnicmbn"
FIELD_DEF = "iofbjlaadfg"
FIELD_KIND = "hgaijieklek"
FIELD_COUNT = "ljnnpokapig"
FIELD_FILETIME = "iingicaldbk"
FIELD_TICKS = "adhajflcpcd"
FIELD_CONDITION = "hjilekjlgbk"
FIELD_CONDITION2 = "nmidlgejlcp"
FIELD_LOCATION = "effnpjlfjai"
# +0x14 容器枚举（lmmhdlhogdc）：0 = 背包。客户端 eegjkjenhoe.ppcleebjjpk
# 按该字段去容器字典取 jcpfpcdjhif，再把物品 guid 加进去；值不对物品就
# 不会出现在背包里。
FIELD_CONTAINER = "mfllbndghhe"
CONTAINER_BACKPACK = 0

# 生成布局表时没能命名（dump 成 "?"）的字段，按 il2cpp 元数据补名。
#
# 2501 ``bdffkgnamff`` 的 ``+0x18`` 对象字段在 metadata 的字段名块里与
# ``dgnoilmagpc / daknlhmlpbj / ndmhgbbpoch`` 连续存放
# （``bdffkgnamff.ffgojdlggan.dgnoilmagpc...``），类型是 12 字节值类型
# ``femgofgonap``（type 600）。客户端读取器读完 12 字节后会拆箱，读到 null
# 直接抛 NullReferenceException；名字缺省时编码器拿不到值就写 0x00，正是
# 14/4 上鱼界面永久「请稍等…」的根因。
FIELD_NAME_PATCH = {
    (2501, 24): ("ffgojdlggan", "femgofgonap"),
}


class DecodeError(Exception):
    pass


class Layouts:
    """网络类型 -> 字段布局。"""

    def __init__(self, path: str | None = None):
        path = path or os.path.join(DATA_DIR, "dto_layouts.json")
        raw = json.load(open(path, encoding="utf-8"))
        self.class_to_type = {k: int(v) for k, v in raw.get("class_to_type", {}).items()}
        types = raw.get("types", raw)
        self.by_type: dict[int, dict] = {}
        for tid, rec in types.items():
            fields = []
            # 同一字段可能被写函数的多个分支重复记录：type 12700（mnlcmnibhmf）
            # 的 chfafilgifj 同时出现 str8 与 obj 两条，编码会多写一份字节，
            # 客户端读完真正的字段后整块错位，最终把后面的 0xff（null 字符串）
            # 当成元素标记报 “Not implemented 255”。按字段名去重，保留首次。
            seen: set[str] = set()
            for f in rec["fields"]:
                name = f.get("name")
                ctype = f.get("ctype", "?")
                patch = FIELD_NAME_PATCH.get((int(tid), f["off"]))
                if patch is not None and name in (None, "?"):
                    name, ctype = patch
                if name is not None:
                    if name in seen:
                        continue
                    seen.add(name)
                kind = f["kind"]
                if ctype == "System.Guid":
                    kind = "guidraw" if kind == "val" and f.get("size") == 16 else "guid"
                elif ctype.endswith("[]"):
                    kind = "arr"
                elif ctype == "System.String":
                    kind = "str8" if kind not in ("str8", "str32") else kind
                fields.append(
                    {
                        "off": f["off"],
                        "name": name,
                        "ctype": ctype,
                        "kind": kind,
                        "size": f.get("size"),
                    }
                )
            self.by_type[int(tid)] = {
                "dto": rec.get("dto"),
                "fields": fields,
                "type_ids": [int(x) for x in rec.get("type_ids", [])] or [int(tid)],
            }

    def get(self, tid: int) -> dict | None:
        return self.by_type.get(tid)


def _dec_str8(buf: bytes, pos: int):
    if pos >= len(buf):
        raise DecodeError("str8 越界")
    n = buf[pos]
    pos += 1
    if n == 0xFF:
        return None, pos
    raw = buf[pos : pos + n]
    if len(raw) != n:
        raise DecodeError("str8 数据越界")
    return raw.decode("utf-8", "replace"), pos + n


def _dec_str32(buf: bytes, pos: int):
    if pos + 4 > len(buf):
        raise DecodeError("str32 越界")
    n = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    if n in (0x7FFFFFFF, 0xFFFFFFFF):
        return None, pos
    raw = buf[pos : pos + n]
    if len(raw) != n:
        raise DecodeError("str32 数据越界")
    return raw.decode("utf-8", "replace"), pos + n


def decode_value(lay: Layouts, buf: bytes, pos: int = 0, depth: int = 0):
    """解析一个带类型值，返回 (kind, value, newpos)。"""
    # Profile -> deck[] -> deck -> card[] -> card -> fish -> DTO600 is a
    # legitimate native graph (depth 10). Retain a bound for corrupt input.
    if depth > 16:
        raise DecodeError("嵌套过深")
    if pos >= len(buf):
        raise DecodeError("带类型值越界")
    mark = buf[pos]
    pos += 1
    if mark == 0x00:
        return None, None, pos
    if mark == 0x0E:
        return "bool", True, pos
    if mark == 0x0F:
        return "bool", False, pos
    if mark == 0x01:
        if pos + 4 > len(buf):
            raise DecodeError("类型 id 越界")
        tid = struct.unpack_from("<I", buf, pos)[0]
        val, pos = decode_body(lay, tid, buf, pos + 4, depth + 1)
        return "obj", {"type": tid, "fields": val}, pos
    if mark == 0x03:
        if pos >= len(buf):
            raise DecodeError("数组名越界")
        nl = buf[pos]
        name = buf[pos + 1 : pos + 1 + nl].decode("ascii", "replace")
        pos += 1 + nl
        if pos + 2 > len(buf):
            raise DecodeError("数组数量越界")
        count = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        items = []
        for _ in range(count):
            _k, v, pos = decode_value(lay, buf, pos, depth + 1)
            items.append(v)
        return "arr", {"name": name, "items": items}, pos
    if mark == 0x04:
        if pos + 2 > len(buf):
            raise DecodeError("字符串数组数量越界")
        count = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        strings = []
        for _ in range(count):
            item, pos = _dec_str32(buf, pos)
            strings.append(item)
        return "strings", {"strings": strings}, pos
    if mark == 0x06:
        # 原生 Guid[]：u16 数量 + 每个 16 字节。
        if pos + 2 > len(buf):
            raise DecodeError("Guid 数组数量越界")
        count = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        if pos + 16 * count > len(buf):
            raise DecodeError("Guid 数组越界")
        guids = [buf[pos + 16 * i: pos + 16 * (i + 1)] for i in range(count)]
        return "guids", {"guids": guids}, pos + 16 * count
    if mark == 0x05:
        # 原生 Int32[]：u16 数量 + 每个 4 字节（客户端读取器 0x180f67a94）。
        if pos + 2 > len(buf):
            raise DecodeError("Int32 数组数量越界")
        count = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        if pos + 4 * count > len(buf):
            raise DecodeError("Int32 数组越界")
        ints = list(struct.unpack_from("<%di" % count, buf, pos))
        return "ints", {"ints": ints}, pos + 4 * count
    raise DecodeError(f"未知标记 {mark:#x} @ {pos - 1}")


def decode_body(lay: Layouts, tid: int, buf: bytes, pos: int, depth: int = 0):
    layout = lay.get(tid)
    if layout is None:
        raise DecodeError(f"没有类型 {tid} 的布局")
    out: dict = {}
    for f in layout["fields"]:
        kind = f["kind"]
        start = pos
        if kind == "val":
            size = f["size"]
            if pos + size > len(buf):
                raise DecodeError(f"type {tid} 字段 {f['name']} 越界")
            raw = buf[pos : pos + size]
            pos += size
            if f["ctype"] == "System.Single":
                val = struct.unpack("<f", raw)[0]
            elif f["ctype"] == "System.Double":
                val = struct.unpack("<d", raw)[0]
            elif f["ctype"] == "System.Boolean":
                val = bool(int.from_bytes(raw, "little"))
            else:
                val = int.from_bytes(raw, "little", signed=True)
            out[f["name"]] = val
        elif kind == "guidraw":
            if pos + 16 > len(buf):
                raise DecodeError("guidraw 越界")
            out[f["name"]] = buf[pos : pos + 16]
            pos += 16
        elif kind == "guid":
            if pos >= len(buf):
                raise DecodeError("guid 标记越界")
            flag = buf[pos]
            pos += 1
            if flag:
                if pos + 16 > len(buf):
                    raise DecodeError("guid 越界")
                out[f["name"]] = buf[pos : pos + 16]
                pos += 16
            else:
                out[f["name"]] = None
        elif kind == "str8":
            val, pos = _dec_str8(buf, pos)
            out[f["name"]] = val
        elif kind == "str32":
            val, pos = _dec_str32(buf, pos)
            out[f["name"]] = val
        else:
            _k, val, pos = decode_value(lay, buf, pos, depth)
            out[f["name"]] = val
        out.setdefault("_off", {})[f["name"]] = (start, pos)
    return out, pos


def encode_value(lay: Layouts, value) -> bytes:
    if value is None:
        return b"\x00"
    if value is True:
        return b"\x0e"
    if isinstance(value, dict) and "strings" in value:
        strings = value["strings"]
        out = bytearray(b"\x04" + struct.pack("<H", len(strings)))
        for item in strings:
            if item is None:
                out += struct.pack("<I", 0x7FFFFFFF)
            elif isinstance(item, str):
                raw = item.encode("utf-8")
                out += struct.pack("<I", len(raw)) + raw
            else:
                raise ValueError("字符串数组元素必须为字符串或 null")
        return bytes(out)
    if isinstance(value, dict) and "guids" in value:
        # 原生 Guid[]（标记 0x06）：u16 数量 + 每个 16 字节，元素没有标记。
        guids = value["guids"]
        out = bytearray(b"\x06" + struct.pack("<H", len(guids)))
        for guid in guids:
            raw = bytes(guid)
            if len(raw) != 16:
                raise ValueError("Guid 必须是 16 字节")
            out += raw
        return bytes(out)
    if isinstance(value, dict) and "ints" in value:
        # 原生 Int32[]（标记 0x05）：u16 数量 + 每个 4 字节，元素没有标记。
        ints = value["ints"]
        return bytes(b"\x05" + struct.pack("<H", len(ints))
                     + b"".join(int(x).to_bytes(4, "little", signed=True) for x in ints))
    if isinstance(value, dict) and "type" in value:
        return (
            b"\x01"
            + struct.pack("<I", value["type"])
            + encode_body(lay, value["type"], value["fields"])
        )
    if isinstance(value, dict) and "name" in value:
        name = value["name"].encode("ascii")
        body = b"\x03" + bytes((len(name),)) + name + struct.pack("<H", len(value["items"]))
        body += b"".join(encode_value(lay, it) for it in value["items"])
        return body
    raise ValueError(f"无法编码 {value!r}")


def encode_body(lay: Layouts, tid: int, values: dict) -> bytes:
    layout = lay.get(tid)
    if layout is None:
        raise ValueError(f"没有类型 {tid} 的布局")
    out = bytearray()
    for f in layout["fields"]:
        kind = f["kind"]
        v = values.get(f["name"])
        if kind == "val":
            size = f["size"]
            if f["ctype"] == "System.Single":
                out += struct.pack("<f", float(v or 0.0))
            elif f["ctype"] == "System.Double":
                out += struct.pack("<d", float(v or 0.0))
            elif f["ctype"] == "System.Boolean":
                out += bytes((1 if v else 0,))
            else:
                out += int(v or 0).to_bytes(size, "little", signed=True)
        elif kind == "guidraw":
            out += v if v else b"\x00" * 16
        elif kind == "guid":
            out += (b"\x01" + v) if v else b"\x00"
        elif kind == "str8":
            if v is None:
                out += bytes((0xFF,))
            else:
                raw = v.encode("utf-8")
                out += bytes((len(raw),)) + raw
        elif kind == "str32":
            if v is None:
                out += struct.pack("<I", 0x7FFFFFFF)
            else:
                raw = v.encode("utf-8")
                out += struct.pack("<I", len(raw)) + raw
        else:
            out += encode_value(lay, v)
    return bytes(out)
