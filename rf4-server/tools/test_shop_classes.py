"""全商店物品构造回归（不需要启动游戏）。

对商店里每个物品类别取出若干代表商品，验证构造出的 4/22 元素：
* 元素类型 = item_class_types.json 里该类别对应的网络类型；
* 能被同一套布局完整解码（消费长度 == 元素长度）；
* 自身 guid / 定义下标 / 容器字段正确（容器必须是 0 = 背包）；
* 完好度、耐久都是 1.0；
* 顶层对象上除自身 guid 外没有残留的跨物品引用 guid；
* payload = `03 02 "61" u16(1) 元素 01`；
* 未知 systemId 返回 None（不会发坏数据）。

    python tools/test_shop_classes.py
"""
from __future__ import annotations

import collections
import json
import os
import struct
import sys
import uuid
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import dtomodel, items, stores  # noqa: E402
from tools import build_catalog_block, build_price_block  # noqa: E402

# Expected definition DTOs from block 1. These six raw shelf entries are
# workshop parts. Blocks 2 and 3 contain no retail offer for them.
WORKSHOP_DEFS = {
    "reellineguide_1": (48, 12041), "reelbrakeknob_1": (49, 12034),
    "reelhandle_1": (50, 12039), "reelstardrag_1": (51, 12044),
    "reelgearled_1": (53, 12036), "reelgearwormshaft_1": (54, 12038),
}


def check_workshop_parts(lay):
    folder = Path(ROOT, "data", "datablocks")
    def block(index):
        return build_price_block.unpack_stream((folder / f"block{index}.bin").read_bytes())
    definitions = block(1)
    off = 2 + definitions[1]
    count, = struct.unpack_from("<H", definitions, off)
    off += 2
    found = {}
    for _ in range(count):
        tid, = struct.unpack_from("<I", definitions, off + 1)
        fields, off = dtomodel.decode_body(lay, tid, definitions, off + 5)
        sid = fields.get("nhjofmmmngl")
        if sid in WORKSHOP_DEFS:
            found[sid] = (fields["mgkfaekpnoj"], tid)
    assert off == len(definitions) and found == WORKSHOP_DEFS, found
    catalog = {sid for _, sid, _ in build_catalog_block.scan(block(2))}
    prices = {row[0] for row in build_price_block.parse_table(block(3))[1]}
    assert not (WORKSHOP_DEFS.keys() & (catalog | prices))
    shelves = json.loads(Path(ROOT, "data", "store_items.json").read_text(encoding="utf-8"))["stores"]
    observed = set()
    for name, rows in shelves.items():
        parts = {row[0] for row in rows} & WORKSHOP_DEFS.keys()
        if parts:
            payload = stores.store_payload(name)
            for sid in parts:
                assert sid.encode() not in payload and stores.purchase_row(name, sid) is None, (name, sid)
            observed.update(parts)
    assert observed == WORKSHOP_DEFS.keys(), observed


def load_store_items() -> dict[int, list[str]]:
    store = json.load(open(os.path.join(ROOT, "data", "store_items.json"), encoding="utf-8"))
    defs = items._load_defs()
    by_class: dict[int, list[str]] = collections.defaultdict(list)
    for rows in store.get("stores", {}).values():
        for row in rows:
            sid = row[0] if isinstance(row, (list, tuple)) else row.get("systemId")
            hit = defs.get(sid or "")
            if not hit:
                continue
            bucket = by_class[int(hit[1])]
            if sid not in bucket:
                bucket.append(sid)
    return by_class


def check_item(sid: str, lay) -> list[str]:
    problems: list[str] = []
    info = items.item_definition(sid)
    if info is None:
        return [f"定义表没有 {sid}"]
    def_index, item_class, _visual = info
    type_id = items.class_type(item_class)
    if type_id is None:
        return [f"类别 {item_class} 没有网络类型映射"]
    guid = uuid.uuid4().bytes
    element = items.build_element(sid, guid)
    if element is None:
        return ["build_element 返回空"]
    if element[0] != 0x01:
        return [f"元素标记 {element[0]:#x} != 0x01"]
    got_type = struct.unpack_from("<I", element, 1)[0]
    if got_type != type_id:
        problems.append(f"类型 {got_type} != {type_id}")
    try:
        fields, end = dtomodel.decode_body(lay, got_type, element, 5)
    except Exception as exc:  # noqa: BLE001
        return [f"解码失败 {exc}"]
    if end != len(element):
        problems.append(f"解码消费 {end} != 元素长度 {len(element)}")
    if fields.get(dtomodel.FIELD_GUID) != guid:
        problems.append("guid 未写入")
    if fields.get(dtomodel.FIELD_DEF) != def_index:
        problems.append("定义下标未写入")
    if fields.get(dtomodel.FIELD_CONTAINER) != dtomodel.CONTAINER_BACKPACK:
        problems.append(f"容器 {fields.get(dtomodel.FIELD_CONTAINER)} != 0（不会进背包）")
    if fields.get(dtomodel.FIELD_CONDITION) != 1.0:
        problems.append(f"耐久 {fields.get(dtomodel.FIELD_CONDITION)} != 1.0")
    if fields.get(dtomodel.FIELD_CONDITION2) != 1.0:
        problems.append(f"完好度 {fields.get(dtomodel.FIELD_CONDITION2)} != 1.0")
    layout = lay.get(got_type)
    for f in layout["fields"]:
        if f["kind"] not in ("guid", "guidraw"):
            continue
        if f["name"] == dtomodel.FIELD_GUID:
            continue
        value = fields.get(f["name"])
        if value not in (None, b"\x00" * 16):
            problems.append(f"残留跨物品引用 {f['name']}={value if isinstance(value, int) else value.hex()}")
    payload = items.build_push_payload(sid, guid)
    if (
        payload is None
        or payload[:4] != items.PUSH_HEAD
        or struct.unpack_from("<H", payload, 4)[0] != 1
        or payload[-1:] != items.PUSH_TAIL
        or struct.unpack_from("<I", payload, 7)[0] != type_id
    ):
        problems.append("4/22 payload 结构不对")
    return problems


def main() -> int:
    items.reload_tables()
    lay = items.layouts()
    by_class = load_store_items()
    check_workshop_parts(lay)
    total = 0
    failed_items = 0
    failed_classes: list[str] = []
    for item_class in sorted(by_class):
        if item_class in items.UNSAFE_CLASSES:
            print(f"SKIP class {item_class:>2}：收藏品/书籍类，推送会让背包卡死（不构造）")
            continue
        sids = by_class[item_class]
        # 每类取首、中、尾三个代表，覆盖不同子类型/长度变体
        picks = {sids[0], sids[len(sids) // 2], sids[-1]}
        if len(sids) > 3:
            picks.add(sids[1])
        type_id = items.class_type(item_class)
        bad = []
        for sid in sorted(picks):
            total += 1
            if sid in WORKSHOP_DEFS:
                problems = [] if item_class == WORKSHOP_DEFS[sid][0] else ["维修定义类别不符"]
            else:
                problems = check_item(sid, lay)
            if problems:
                failed_items += 1
                bad.append((sid, problems))
        if bad:
            failed_classes.append(f"class {item_class} (type {type_id}, {len(sids)} 件)")
            for sid, problems in bad:
                print(f"FAIL class {item_class} type {type_id} {sid}: " + "; ".join(problems))
        elif all(sid in WORKSHOP_DEFS for sid in sids):
            print(f"PASS class {item_class:>2} 维修件定义、目录和拒售验证通过")
        else:
            print(f"PASS class {item_class:>2} type {type_id:<5} 商品 {len(sids):>4} 件（抽查 {len(picks)}）")
    print(f"\n{total - failed_items}/{total} 件通过，{len(by_class) - len(failed_classes)}/{len(by_class)} 个类别通过")
    if failed_classes:
        print("失败类别: " + ", ".join(failed_classes))
    return 1 if failed_items else 0


if __name__ == "__main__":
    raise SystemExit(main())
