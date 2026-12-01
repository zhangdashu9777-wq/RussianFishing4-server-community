"""9/1 制作（热咖啡）的离线回归：请求解析、扣材料、烹调加成、803 回执。"""
from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory, skills as st

TEST_USER = 9999996


def s8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return bytes([len(raw)]) + raw


def slot(slot_id: str, guid: bytes, item: str) -> bytes:
    """koelkolmmee（网络类型 9）：槽位 id、物品 guid、物品 systemId。"""
    return b"\x01" + struct.pack("<I", 9) + s8(slot_id) + guid + s8(item)


def payload(recipe: str, tool: tuple, material: tuple) -> bytes:
    """与 packets.log 里真实 9/1 请求逐字节同构。"""
    arr = lambda body: b"\x03\x02\x31\x31" + struct.pack("<H", 1) + body
    body = (s8(recipe) + arr(slot(*tool)) + arr(slot(*material))
            + b"\x00" + b"\xff" + struct.pack("<i", 0) + b"\x00\x00")
    return (b"\x03\x03\x35\x32\x34" + b"\x01\x00"
            + b"\x01" + struct.pack("<I", 8) + body)


def count_of(guid: bytes) -> int:
    row = inventory.find_by_guid(TEST_USER, guid)
    return int(row["count"]) if row is not None else 0


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-9-1", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)
    st.set_progress(TEST_USER, 100.0, st.COOK_CATEGORY)

    tool_guid, _ = inventory.add_purchase(TEST_USER, "turka", 0)
    mat_guid, _ = inventory.add_purchase(
        TEST_USER, "ff_ins_coffe", 0, stackable=True, qty=3)
    req = payload(
        "craft_cook_thermos_coffee",
        ("craft_tool_turka", tool_guid, "turka"),
        ("craft_mat_coffee", mat_guid, "ff_ins_coffe"),
    )

    # 进度 100%：产出 10 份，扣 1 份速溶咖啡，工具不消耗
    resp = h._cook(sess, req[5:])
    assert resp[:5] == b"\x01\x23\x03\x00\x00", resp[:8].hex()
    assert resp[5] == 1, "成功标记"
    assert count_of(mat_guid) == 2, count_of(mat_guid)
    assert count_of(tool_guid) == 1, "工具不应被消耗"
    assert st.get_progress(TEST_USER, st.COOK_CATEGORY) == 105.0
    coffee = next(r for r in inventory.list_items(TEST_USER)
                  if r["item_id"] == "thermos_coffee")
    assert int(coffee["count"]) == 10, coffee["count"]

    # 进度 140%：产出 10 + 10×(140-100) = 410 份
    st.set_progress(TEST_USER, 140.0, st.COOK_CATEGORY)
    req2 = payload(
        "craft_cook_thermos_coffee",
        ("craft_tool_turka", tool_guid, "turka"),
        ("craft_mat_coffee", mat_guid, "ff_ins_coffe"),
    )
    h._cook(sess, req2[5:])
    coffee = next(r for r in inventory.list_items(TEST_USER)
                  if r["item_id"] == "thermos_coffee")
    assert int(coffee["count"]) == 420, coffee["count"]

    # 烹调上限 1000%，挖饵上限仍是 10000%
    assert st.set_progress(TEST_USER, 5000, st.COOK_CATEGORY) == 1000.0
    assert st.set_progress(TEST_USER, 20000, st.BAIT_CATEGORY) == 10000.0

    # 材料不足：成功标记为 false，不扣材料
    st.set_progress(TEST_USER, 140.0, st.COOK_CATEGORY)
    inventory.consume(TEST_USER, mat_guid, 2)
    req3 = payload(
        "craft_cook_thermos_coffee",
        ("craft_tool_turka", tool_guid, "turka"),
        ("craft_mat_coffee", mat_guid, "ff_ins_coffe"),
    )
    resp3 = h._cook(sess, req3[5:])
    assert resp3[:5] == b"\x01\x23\x03\x00\x00", resp3[:8].hex()
    assert resp3[5] == 0, "材料不足应回失败"

    inventory.clear(TEST_USER)
    print("9/1 制作回归通过：解析、扣料、10/410 份加成、1000% 上限、失败回执")


if __name__ == "__main__":
    main()
