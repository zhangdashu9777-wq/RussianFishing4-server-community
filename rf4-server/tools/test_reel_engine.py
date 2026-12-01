"""电动卷线器「发动机」部件回归测试（不需要启动游戏）。

背景：Reef 的 Electro Raptor 系列（`elcon_*` / `conv_5710` 等）在客户端
维修/详情面板里会多出一行“发动机”。那一行读的是卷线器 DTO 的
`dfjpnambjcj`（对象偏移 0xa8，网络类型 1470）；普通卷线器该槽为 null。

槽位顺序来自反编译 `knmjphiefdm.jlmdihaeodd`（RVA 0x4f2bb0）：
    0xa8 发动机 → 0x90 主齿轮 → 0xb8 轴承 → 0xd0 摩擦制动器
    → 0xe0 线轴 → 0xd8 润滑油
客户端内存实测（`tools/probe_client_item.py`）里 elcon_6002 其余五槽有值、
0xa8 为空，正是“没有电机、不能自动收线”的状态。

本测试验证：
* 电轮元素 0xa8 非空，类型 1470，定义下标等于 BOM 里的 rengine_*；
* 普通卷线器 0xa8 保持 null，不会无中生有；
* 元素能被布局完整解码（长度一致），且 4/22 payload 同样带发动机。

    python tools/test_reel_engine.py
"""

from __future__ import annotations

import os
import struct
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import dtomodel, items  # noqa: E402

REEL_TYPE = 149
ENGINE_FIELD = "dfjpnambjcj"
ENGINE_TYPE = 1470
ENGINE_CLASS = 81

# Reef 电动轮（定义类别的 BOM 里带 class 81），systemId 来自客户端定义表。
ELECTRIC = [
    "elcon_5968",
    "elcon_5969",
    "elcon_5997",
    "elcon_5998",
    "elcon_5999",
    "elcon_6000",
    "elcon_6001",
    "elcon_6002",
    "elcon_6003",
    "elcon_6004",
    "elcon_6016",
    "elcon_6017",
    "conv_5710",
    "conv_5711",
    "conv_5712",
    "conv_5713",
    "conv_7009",
    "conv_7010",
]
# 普通卷线器：骨架里没有发动机槽，不能给它们补。
PLAIN = ["spin_5069", "bclp_5006", "spin_5820"]


def decode_element(element: bytes) -> dict:
    lay = items.layouts()
    tid = struct.unpack_from("<I", element, 1)[0]
    fields, end = dtomodel.decode_body(lay, tid, element, 5)
    if end != len(element):
        raise AssertionError(f"解码到 {end} != 元素长度 {len(element)}")
    return {"type": tid, "fields": fields}


def engine_part(system_id: str) -> dict | None:
    for part in items.item_bom(system_id):
        if int(part["class"]) == ENGINE_CLASS:
            return part
    return None


def check_electric(sid: str) -> list[str]:
    problems: list[str] = []
    part_def = engine_part(sid)
    if part_def is None:
        return [f"{sid}: item_bom 里没有 class 81"]
    want_def = int(part_def["def"])
    spec = items.engine_spec(str(part_def.get("sys") or ""))
    if not spec:
        return [f"{sid}: engine_defs.json 里没有 {part_def.get('sys')}"]
    guid = uuid.uuid4().bytes
    element = items.build_element(sid, guid, keep_nested=True)
    if element is None:
        return [f"{sid}: build_element 返回 None"]
    obj = decode_element(element)
    if obj["type"] != REEL_TYPE:
        problems.append(f"{sid}: 顶层类型 {obj['type']} != {REEL_TYPE}")
    part = obj["fields"].get(ENGINE_FIELD)
    if not isinstance(part, dict):
        return problems + [f"{sid}: {ENGINE_FIELD} 为空（缺发动机）"]
    if part["type"] != ENGINE_TYPE:
        problems.append(
            f"{sid}: 发动机类型 {part['type']} != {ENGINE_TYPE}")
    pf = part["fields"]
    if pf.get(dtomodel.FIELD_DEF) != want_def:
        problems.append(
            f"{sid}: 发动机定义 {pf.get(dtomodel.FIELD_DEF)} != {want_def}")
    if pf.get(dtomodel.FIELD_CONTAINER) != 4:
        problems.append(
            f"{sid}: 发动机容器 {pf.get(dtomodel.FIELD_CONTAINER)} != 4")
    if pf.get(dtomodel.FIELD_CONDITION) != 1.0:
        problems.append(
            f"{sid}: 发动机耐久 {pf.get(dtomodel.FIELD_CONDITION)} != 1.0")
    if pf.get("odflendafcg") != guid:
        problems.append(f"{sid}: 发动机父引用不是卷线器 guid")
    if pf.get(items.ENGINE_FIELD_SPEED) != spec["speed"]:
        problems.append(
            f"{sid}: 发动机速度 {pf.get(items.ENGINE_FIELD_SPEED)} != {spec['speed']}")
    if pf.get(items.ENGINE_FIELD_POWER) != spec["power"]:
        problems.append(
            f"{sid}: 发动机功率 {pf.get(items.ENGINE_FIELD_POWER)} != {spec['power']}")
    # 4/22 payload = 数组头 + 元素 + 尾字节，必须同样带发动机
    payload = items.build_push_payload(sid, guid, keep_nested=True)
    if payload is None:
        problems.append(f"{sid}: build_push_payload 返回 None")
    else:
        body = payload[6:-1]
        obj2 = decode_element(body)
        if not isinstance(obj2["fields"].get(ENGINE_FIELD), dict):
            problems.append(f"{sid}: 4/22 payload 里缺发动机")
    return problems


def check_plain(sid: str) -> list[str]:
    guid = uuid.uuid4().bytes
    element = items.build_element(sid, guid, keep_nested=True)
    if element is None:
        return [f"{sid}: build_element 返回 None"]
    obj = decode_element(element)
    if obj["fields"].get(ENGINE_FIELD) is not None:
        return [f"{sid}: 普通卷线器被写入了发动机槽"]
    return []


def main() -> int:
    items.reload_tables()
    problems: list[str] = []
    for sid in ELECTRIC:
        problems += check_electric(sid)
    for sid in PLAIN:
        problems += check_plain(sid)
    if problems:
        print("FAIL")
        for p in problems:
            print("  -", p)
        return 1
    print(f"OK：{len(ELECTRIC)} 台电轮都带发动机，"
          f"{len(PLAIN)} 台普通卷线器保持空槽")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
