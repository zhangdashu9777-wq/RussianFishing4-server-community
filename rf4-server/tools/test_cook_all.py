"""全部烹调配方（大类 6）的离线回归：逐个走一遍 9/1。

对每个配方：按槽位塞齐工具/材料 -> 构造与客户端一致的 9/1 参数 ->
调用 Handlers._cook -> 校验成功标记、材料扣减、产物入库、进度累加。

用法：
    python tools/test_cook_all.py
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

TEST_USER = 9999996


def encode_request(recipe_id: str, tools: list[tuple[str, str, bytes]],
                   materials: list[tuple[str, str, bytes]],
                   flag: bool = False) -> bytes:
    """按客户端 omnkladbina 布局编码 9/1 参数。"""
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
    body += b"\x01" if flag else b"\x00"
    body += b"\xff\xff" + b"\x00\x00\x00\x00" + b"\x00"
    return body


def count_of(userid: int, item_id: str) -> int:
    return sum(int(r["count"]) for r in inventory.list_items(userid)
               if r["item_id"] == item_id)


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-cook-all", TEST_USER, "Chef", 50)
    cooks = {k: v for k, v in craft.recipes().items() if v.get("skill") == 6}
    if not cooks:
        raise SystemExit("craft_defs.json 里没有烹调配方，先跑 dump_craft_defs.py")

    failures: list[str] = []
    per_recipe_progress = 5.0
    for rid, rec in sorted(cooks.items()):
        inventory.clear(TEST_USER)
        skill_state.set_progress(TEST_USER, 100.0, skill_state.COOK_CATEGORY)
        product = rec.get("product")
        if not product:
            failures.append(f"{rid}: 没有产物")
            continue

        tools: list[tuple[str, str, bytes]] = []
        need_tools = []
        for slot in rec.get("tools") or []:
            item_id = (slot.get("items") or [None])[0]
            if not item_id:
                failures.append(f"{rid}: 工具槽 {slot.get('slot')} 没有可接受物品")
                break
            guid, _ = inventory.add_purchase(TEST_USER, item_id, 0)
            tools.append((slot.get("slot") or "", item_id, guid))
            need_tools.append((slot.get("slot"), item_id))
        else:
            materials: list[tuple[str, str, bytes]] = []
            for slot in rec.get("materials") or []:
                # 允许列表为空 = “任意物品”槽位（如 bait_fishForCut 任意鱼），
                # 用一条鱼模拟客户端的真实请求。
                item_id = (slot.get("items") or [None])[0] or "bream"
                if not item_id:
                    failures.append(f"{rid}: 材料槽 {slot.get('slot')} 没有可接受物品")
                    break
                qty = craft.required_quantity(slot)
                guid, _ = inventory.add_purchase(
                    TEST_USER, item_id, 0, stackable=True, qty=qty)
                materials.append((slot.get("slot") or "", item_id, guid))
            else:
                args = encode_request(rid, tools, materials)
                parsed = craft.parse_request(args)
                if parsed is None or parsed["recipe"] != rid:
                    failures.append(f"{rid}: 服务端解析失败")
                    continue
                if len(parsed["tools"]) != len(tools) or \
                        len(parsed["materials"]) != len(materials):
                    failures.append(
                        f"{rid}: 槽位数量解析不一致 "
                        f"tools {len(parsed['tools'])}/{len(tools)} "
                        f"mats {len(parsed['materials'])}/{len(materials)}")
                    continue
                resp = h._cook(sess, args)
                if resp[:5] != b"\x01\x23\x03\x00\x00":
                    failures.append(f"{rid}: 响应不是 803（{resp[:5].hex()}）")
                    continue
                if resp[5] != 0x01:
                    failures.append(f"{rid}: 制作失败（材料/工具校验没过）")
                    continue
                if count_of(TEST_USER, product) != 10:
                    failures.append(
                        f"{rid}: 产物 {product} 数量 "
                        f"{count_of(TEST_USER, product)} != 10")
                    continue
                for slot, item_id, guid in materials:
                    need = craft.required_quantity(
                        next(s for s in rec["materials"] if s["slot"] == slot))
                    if inventory.find_by_guid(TEST_USER, guid) is not None:
                        failures.append(f"{rid}: 材料 {item_id} 未被扣完")
                        break
                progress = skill_state.get_progress(
                    TEST_USER, skill_state.COOK_CATEGORY)
                if abs(progress - (100.0 + per_recipe_progress)) > 1e-6:
                    failures.append(f"{rid}: 进度 {progress} != 105")
                continue

    inventory.clear(TEST_USER)
    skill_state.set_progress(TEST_USER, 100.0, skill_state.COOK_CATEGORY)
    total = len(cooks)
    if failures:
        print(f"烹调全量回归：{total - len(failures)}/{total} 通过，问题：")
        for f in failures:
            print("  -", f)
        raise SystemExit(1)
    print(f"烹调全量回归通过：{total} 个配方全部可制作（扣料/产出/进度）")


if __name__ == "__main__":
    main()
