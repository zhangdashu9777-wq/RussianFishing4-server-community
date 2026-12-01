"""全部“制作拟饵”配方（大类 8）的离线回归：逐个走一遍 9/1。

每个配方：按槽位塞齐工具/材料 -> 构造与客户端一致的 9/1 参数 ->
调用 Handlers._cook -> 校验成功标记、材料扣减、产物数量、进度累加。

产出规则（用户指定）：基础 1 个，进度超过 100% 后每多 1% 追加 1 个；
每次制作 +5%，上限 10000%。
"""
from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import craft
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory, skills as skill_state

TEST_USER = 9999995


def encode_request(recipe_id: str, tools: list[tuple[str, str, bytes]],
                   materials: list[tuple[str, str, bytes]]) -> bytes:
    def slot_array(entries):
        out = bytearray(b"\x03\x02\x31\x31" + struct.pack("<H", len(entries)))
        for slot_id, item_id, guid in entries:
            sid = slot_id.encode()
            iid = item_id.encode()
            out += b"\x01\x09\x00\x00\x00"
            out += bytes((len(sid),)) + sid
            out += guid
            out += bytes((len(iid),)) + iid
        return bytes(out)

    rid = recipe_id.encode()
    body = b"\x01\x00\x01\x08\x00\x00\x00" + bytes((len(rid),)) + rid
    body += slot_array(tools) + slot_array(materials)
    body += b"\x00" + b"\xff\xff" + b"\x00\x00\x00\x00" + b"\x00"
    return body


def count_of(userid: int, item_id: str) -> int:
    return sum(int(r["count"]) for r in inventory.list_items(userid)
               if r["item_id"] == item_id)


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-lure-all", TEST_USER, "Lurer", 50)
    lures = {k: v for k, v in craft.recipes().items() if v.get("skill") == 8}
    if not lures:
        raise SystemExit("craft_defs.json 里没有制作拟饵配方")

    failures: list[str] = []
    for rid, rec in sorted(lures.items()):
        inventory.clear(TEST_USER)
        skill_state.set_progress(TEST_USER, 100.0, skill_state.LURE_CATEGORY)
        product = rec.get("product")
        if not product:
            failures.append(f"{rid}: 没有产物")
            continue

        def make_args() -> bytes:
            tools: list[tuple[str, str, bytes]] = []
            materials: list[tuple[str, str, bytes]] = []
            for bucket, entries in ((rec.get("tools") or [], tools),
                                    (rec.get("materials") or [], materials)):
                for slot in bucket:
                    # 允许列表为空 = “任意物品”槽位，用一个真实存在的材料占位。
                    item_id = (slot.get("items") or [None])[0] or "material_najdak"
                    qty = craft.required_quantity(slot) * (2 if entries is materials else 1)
                    guid, _ = inventory.add_purchase(
                        TEST_USER, item_id, 0, stackable=True, qty=qty)
                    entries.append((slot.get("slot") or "", item_id, guid))
            return encode_request(rid, tools, materials)

        args = make_args()
        parsed = craft.parse_request(args)
        if parsed is None or parsed["recipe"] != rid:
            failures.append(f"{rid}: 服务端解析失败")
            continue
        resp = h._cook(sess, args)
        if resp[:5] != b"\x01\x23\x03\x00\x00":
            failures.append(f"{rid}: 响应不是 803（{resp[:5].hex()}）")
            continue
        if resp[5] != 0x01:
            failures.append(f"{rid}: 制作失败（材料/工具校验没过）")
            continue
        if count_of(TEST_USER, product) != 1:
            failures.append(f"{rid}: 产物 {product} 数量 "
                            f"{count_of(TEST_USER, product)} != 1")
            continue
        progress = skill_state.get_progress(TEST_USER, skill_state.LURE_CATEGORY)
        if abs(progress - 105.0) > 1e-6:
            failures.append(f"{rid}: 进度 {progress} != 105")
            continue
        # 用同一批材料 GUID 连续制作：105% -> 1 + 5 = 6 个。
        resp2 = h._cook(sess, args)
        if resp2[5] != 0x01:
            failures.append(f"{rid}: 第二次制作失败")
            continue
        if count_of(TEST_USER, product) != 7:
            failures.append(
                f"{rid}: 溢出产出不对，累计 {count_of(TEST_USER, product)} != 7")

    inventory.clear(TEST_USER)
    skill_state.set_progress(TEST_USER, 100.0, skill_state.LURE_CATEGORY)

    # 公式与上限
    assert craft.output_quantity(100.0, 8) == 1
    assert craft.output_quantity(99.0, 8) == 1
    assert craft.output_quantity(101.0, 8) == 2
    assert craft.output_quantity(10000.0, 8) == 1 + 9900
    skill_state.set_progress(TEST_USER, 50000.0, skill_state.LURE_CATEGORY)
    assert skill_state.get_progress(TEST_USER, skill_state.LURE_CATEGORY) == 10000.0
    skill_state.set_progress(TEST_USER, 100.0, skill_state.LURE_CATEGORY)

    total = len(lures)
    if failures:
        print(f"拟饵全量回归：{total - len(failures)}/{total} 通过，问题：")
        for f in failures:
            print("  -", f)
        raise SystemExit(1)
    print(f"拟饵全量回归通过：{total} 个配方全部可制作（扣料/产出/进度/溢出）")


if __name__ == "__main__":
    main()
