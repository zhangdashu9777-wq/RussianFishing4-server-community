"""全部“捕获鱼饵”制作配方（大类 4）的离线回归。

每配方：按槽位塞材料/工具 -> 构造 9/1 参数 -> 调 _cook -> 校验：
基础 10 份、每次 +5% 进度、加点后按 10×(1+点数) 提升、溢出每 1% +1 份。
"""
from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import craft, dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import corf, inventory, skills as skill_state

TEST_USER = 9999993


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
    sess = PlayerSession("test-token-bait-all", TEST_USER, "Baiter", 50)
    baits = {k: v for k, v in craft.recipes().items() if v.get("skill") == 4}
    if not baits:
        raise SystemExit("craft_defs.json 里没有捕获鱼饵制作配方")

    failures: list[str] = []
    for rid, rec in sorted(baits.items()):
        inventory.clear(TEST_USER)
        skill_state.set_progress(TEST_USER, 100.0, skill_state.BAIT_CATEGORY)
        skill_state.reset_points(TEST_USER, skill_state.BAIT_CATEGORY)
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
                    item_id = (slot.get("items") or [None])[0] or "ff_salt"
                    qty = craft.required_quantity(slot)
                    guid, _ = inventory.add_purchase(
                        TEST_USER, item_id, 0, stackable=True, qty=qty)
                    entries.append((slot.get("slot") or "", item_id, guid))
            return encode_request(rid, tools, materials)

        # 第一次：进度 100、0 点 -> 10 份
        resp = h._cook(sess, make_args())
        if resp[:5] != b"\x01\x23\x03\x00\x00" or resp[5] != 0x01:
            failures.append(f"{rid}: 第一次制作失败")
            continue
        if count_of(TEST_USER, product) != 10:
            failures.append(f"{rid}: 基础产出 {count_of(TEST_USER, product)} != 10")
            continue
        progress = skill_state.get_progress(TEST_USER, skill_state.BAIT_CATEGORY)
        if abs(progress - 105.0) > 1e-6:
            failures.append(f"{rid}: 进度 {progress} != 105")
            continue
        # 第二次：105% -> 10 + 5 = 15 份
        resp2 = h._cook(sess, make_args())
        if resp2[5] != 0x01 or count_of(TEST_USER, product) != 25:
            failures.append(
                f"{rid}: 溢出产出不对，累计 {count_of(TEST_USER, product)} != 25")
            continue
        # 加 1 点该配方的子技能：110% -> 10×2 + 10 = 30 份
        sub = int(rec.get("subskill") or 0)
        if sub:
            skill_state.add_point(TEST_USER, sub, skill_state.BAIT_CATEGORY)
            resp3 = h._cook(sess, make_args())
            if resp3[5] != 0x01 or count_of(TEST_USER, product) != 55:
                failures.append(
                    f"{rid}: 加点后产出不对，累计 "
                    f"{count_of(TEST_USER, product)} != 55（子技能 {sub}）")

    inventory.clear(TEST_USER)
    skill_state.set_progress(TEST_USER, 100.0, skill_state.BAIT_CATEGORY)
    skill_state.reset_points(TEST_USER, skill_state.BAIT_CATEGORY)

    # Real client material GUIDs point to the keepnet, not the backpack.
    # 期望长度/重量按产物类型的客户端标称值（baits.csv）：
    # 活饵保留来源鱼的真实尺寸；青蛙 50g/90mm；鱼块 7g/40mm。
    for rid, original_length, original_weight, expected_weight, expected_length in (
            ("craft_bait_livefish_perch", .174, 159, 159, 174.0),
            ("craft_bait_from_frog", .084, 73, 50, 90.0),
            ("craft_bait_cut_fish", .592, 592, 7, 40.0)):
        rec = craft.recipe(rid)
        material = rec["materials"][0]
        # bait_fishForCut 的允许列表为空 = 任意鱼，用常见鱼种占位。
        species = material["items"][0] if material["items"] else "perch"
        source = bytes([len(species)]) * 16
        assert corf.add(TEST_USER, source, species, original_weight, original_length)
        tools = [(slot["slot"], slot["items"][0],
                  inventory.add_purchase(TEST_USER, slot["items"][0])[0])
                 for slot in rec.get("tools", [])]
        request = encode_request(rid, tools, [(material["slot"], species, source)])
        response = h._cook(sess, request)
        assert response[5] == 1 and corf.find(TEST_USER, source) is None, rid
        assert h._cook(sess, request)[5] == 0, rid
        for row in inventory.list_items(TEST_USER):
            if row["item_id"] != rec["product"]:
                continue
            el = Handlers(Templates())._element_for_guid(sess, bytes(row["guid"]))
            fields, _ = dtomodel.decode_body(items.layouts(), 100, el, 5)
            assert abs(fields["hkgndoipdlc"] - expected_length) < 1e-4, fields
            assert fields["ijbjficbhog"] == expected_weight, fields
        assert count_of(TEST_USER, rec["product"]) >= 10, rid
    inventory.clear(TEST_USER)

    # 公式与子技能 id
    assert craft.output_quantity(100.0, 4, 0) == 10
    assert craft.output_quantity(105.0, 4, 0) == 15
    assert craft.output_quantity(100.0, 4, 1) == 20
    assert craft.output_quantity(110.0, 4, 2) == 40
    rec = craft.recipe("craft_bait_dough_garlic")
    assert rec and rec["product"] == "dough_garlic" and rec["subskill"] == 106, rec

    total = len(baits)
    if failures:
        print(f"鱼饵制作回归：{total - len(failures)}/{total} 通过，问题：")
        for f in failures[:20]:
            print("  -", f)
        raise SystemExit(1)
    print(f"鱼饵制作回归通过：{total} 个配方（基础 10 份 / +5% 进度 / 加点翻倍 / 溢出）")


if __name__ == "__main__":
    main()
