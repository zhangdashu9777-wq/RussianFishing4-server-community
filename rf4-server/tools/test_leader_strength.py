"""9/1 制作引线（类别 13）的强度回归。

规则（用户指定）：除减震引线外，手工引线的成品强度 = 线和辅料（转环/
别针）里较小的那个；减震引线配方只有线，成品强度就是线的强度。
客户端定义里 `leader_crafted_*` 没有强度字段（界面会显示 0 克），强度
必须由服务端在制作时算好、按 guid 记住，并在 4/5、4/22、803 下发时写进
元素的 `nlmnpekipjc`。

离线验证（不需要启动游戏）：
    python tools/test_leader_strength.py
"""

from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory, wear

TEST_USER = 9999995

# 线：mono_15067 出厂 4.8kg（line_defs.json）
WEAK_LINE = ("mono_15067", 4.8)
STRONG_LINE = ("braid_40907", None)  # 具体值运行时从 line_defs 读
# 转环：swlock_40049 = 2.4kg、snap_n_swivel_40057 = 60kg
WEAK_SWIVEL = ("swlock_40049", 2.4)
STRONG_SWIVEL = ("snap_n_swivel_40057", 60.0)


def s8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return bytes([len(raw)]) + raw


def slot(slot_id: str, guid: bytes, item: str) -> bytes:
    return b"\x01" + struct.pack("<I", 9) + s8(slot_id) + guid + s8(item)


def payload(recipe: str, tools: list[tuple], materials: list[tuple]) -> bytes:
    def arr(entries: list[tuple]) -> bytes:
        body = b"".join(slot(*e) for e in entries)
        return b"\x03\x02\x31\x31" + struct.pack("<H", len(entries)) + body

    body = (s8(recipe) + arr(tools) + arr(materials)
            + b"\x00" + b"\xff" + struct.pack("<i", 0) + b"\x00\x00")
    return (b"\x03\x03\x35\x32\x34" + b"\x01\x00"
            + b"\x01" + struct.pack("<I", 8) + body)


def stock(item_id: str) -> bytes:
    # 线（类别 11/15）的数量字段是长度（米），一条记录存整轴；引线配方
    # 按米扣（减震引线 qty=2）。
    amount = None
    if items.length_based(item_id):
        spec = items.line_spec(item_id) or {}
        amount = int(spec.get("m") or 100)
    guid, _n = inventory.add_purchase(
        TEST_USER, item_id, 0, stackable=items.stackable(item_id),
        amount=amount)
    return guid


def make(h: Handlers, sess: PlayerSession, recipe: str,
         materials: list[tuple]) -> bytes:
    """材料是 (槽位, guid, systemId)；返回产物 guid。"""
    pliers = stock("fishing_pliers")
    req = payload(recipe, [("craft_tool_fishing_tool", pliers, "fishing_pliers")],
                  materials)
    resp = h._cook(sess, req[5:])
    assert resp[:5] == b"\x01\x23\x03\x00\x00", resp[:8].hex()
    assert resp[5] == 1, f"{recipe} 制作失败"
    return resp


def product_element(item_id: str, guid: bytes) -> bytes:
    el = items.build_element(item_id, guid)
    assert el is not None, f"{item_id} 构造元素失败"
    return items.apply_strength(el)


def leader_fields(el: bytes) -> dict:
    from rf4server import dtomodel

    fields, _end = dtomodel.decode_body(items.layouts(), items.LEADER_TYPE,
                                        el, 5)
    return fields


def nested_strength(fields: dict, name: str) -> float | None:
    sub = fields.get(name)
    if not isinstance(sub, dict):
        return None
    value = (sub.get("fields") or {}).get(items.FIELD_STRENGTH)
    return float(value) if isinstance(value, (int, float)) else None


def reply_strength(resp: bytes) -> float | None:
    """从 803 回执里取第一件前导线（网络类型 137）的强度字段。"""
    from rf4server import dtomodel

    marker = b"\x01" + struct.pack("<I", items.LEADER_TYPE)
    pos = resp.find(marker)
    if pos < 0:
        return None
    fields, _end = dtomodel.decode_body(items.layouts(), items.LEADER_TYPE,
                                        resp, pos + 5)
    value = fields.get(items.FIELD_STRENGTH)
    return float(value) if isinstance(value, (int, float)) else None


def reply_maker(resp: bytes) -> str | None:
    """803 回执里第一件前导线的制作者名（coaedglnojk）。"""
    from rf4server import dtomodel

    marker = b"\x01" + struct.pack("<I", items.LEADER_TYPE)
    pos = resp.find(marker)
    if pos < 0:
        return None
    fields, _end = dtomodel.decode_body(items.layouts(), items.LEADER_TYPE,
                                        resp, pos + 5)
    return fields.get("coaedglnojk")


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-leader", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)

    # 1) 普通引线：强线 + 弱转环 -> 取转环 2.4kg
    line = stock(WEAK_LINE[0])
    swivel = stock(WEAK_SWIVEL[0])
    resp = make(h, sess, "craft_leader_60",
                [("craft_mat_line", line, WEAK_LINE[0]),
                 ("craft_mat_swivels", swivel, WEAK_SWIVEL[0])])
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "leader_crafted_60"]
    assert len(made) == 1, [r["item_id"] for r in made]
    guid = bytes(made[0]["guid"])
    kg = inventory.strength_by_guid(guid)
    assert kg is not None and abs(kg - WEAK_SWIVEL[1]) < 1e-6, kg
    el = product_element("leader_crafted_60", guid)
    assert abs((wear.element_strength(el) or 0) - WEAK_SWIVEL[1]) < 1e-6, \
        wear.element_strength(el)
    # 内嵌材料：线 = 4.8kg、转环 = 2.4kg（客户端详情页显示的“材料/强度”）
    lf = leader_fields(el)
    assert abs((nested_strength(lf, "baadhdmaonp") or 0) - WEAK_LINE[1]) < 1e-6, \
        nested_strength(lf, "baadhdmaonp")
    assert abs((nested_strength(lf, "lbadjgllglo") or 0) - WEAK_SWIVEL[1]) < 1e-6, \
        nested_strength(lf, "lbadjgllglo")
    assert abs((reply_strength(resp) or 0) - WEAK_SWIVEL[1]) < 1e-6, \
        reply_strength(resp)
    # 制作者名必须换成当前账号，不能是官服样例里的 “ruokeai”
    assert reply_maker(resp) == sess.nickname, reply_maker(resp)
    # 4/5 / 4/22 的重建路径（_element_for_guid -> _finish_element）
    el5 = h._element_for_guid(sess, guid)
    assert abs((wear.element_strength(el5) or 0) - WEAK_SWIVEL[1]) < 1e-6, \
        wear.element_strength(el5)
    from rf4server import dtomodel as _dm
    f5, _e = _dm.decode_body(items.layouts(), items.LEADER_TYPE, el5, 5)
    assert f5.get("coaedglnojk") == sess.nickname, f5.get("coaedglnojk")

    # 1b) 没有精确样例的 carp 引线：骨架是「同类型任意一根引线」，里面
    #     带着 138 编织前导线（5.17kg）；必须清掉，不能当材料显示。
    inventory.clear(TEST_USER)
    line = stock(WEAK_LINE[0])
    swivel = stock(STRONG_SWIVEL[0])
    make(h, sess, "craft_leader_carp_50",
         [("craft_mat_line", line, WEAK_LINE[0]),
          ("craft_mat_swivels", swivel, STRONG_SWIVEL[0])])
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "leader_crafted_carp_50"]
    assert len(made) == 1, [r["item_id"] for r in made]
    guid_carp = bytes(made[0]["guid"])
    # 4/22 推送走 keep_nested=True，最容易把骨架残留带出来
    el_push = items.apply_strength(
        items.build_element("leader_crafted_carp_50", guid_carp,
                            keep_nested=True))
    pf = leader_fields(el_push)
    assert pf.get("mbnambppbom") is None, pf.get("mbnambppbom")
    assert abs((nested_strength(pf, "baadhdmaonp") or 0) - WEAK_LINE[1]) < 1e-6, \
        nested_strength(pf, "baadhdmaonp")
    assert abs((nested_strength(pf, "lbadjgllglo") or 0) - STRONG_SWIVEL[1]) < 1e-6, \
        nested_strength(pf, "lbadjgllglo")

    # 2) 普通引线：弱线 + 强转环 -> 取线 4.8kg
    inventory.clear(TEST_USER)
    line = stock(WEAK_LINE[0])
    swivel = stock(STRONG_SWIVEL[0])
    make(h, sess, "craft_leader_60",
         [("craft_mat_line", line, WEAK_LINE[0]),
          ("craft_mat_swivels", swivel, STRONG_SWIVEL[0])])
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "leader_crafted_60"]
    guid = bytes(made[0]["guid"])
    kg = inventory.strength_by_guid(guid)
    assert kg is not None and abs(kg - WEAK_LINE[1]) < 1e-6, kg

    # 3) 减震引线：配方只有线（槽位 qty=2，从同一条线上扣 2 米），
    #    成品强度就是线的强度（没有辅料参与）。
    inventory.clear(TEST_USER)
    line = stock(WEAK_LINE[0])
    make(h, sess, "craft_leader_shock_200",
         [("craft_mat_line", line, WEAK_LINE[0])])
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "leader_crafted_shock_200"]
    assert len(made) == 1, [r["item_id"] for r in made]
    guid = bytes(made[0]["guid"])
    kg = inventory.strength_by_guid(guid)
    assert kg is not None and abs(kg - WEAK_LINE[1]) < 1e-6, kg

    # 4) 用户实际场景：1200m / 205kg 的编织线做减震引线 -> 205kg
    inventory.clear(TEST_USER)
    line = stock("braid_40907")
    make(h, sess, "craft_leader_shock_200",
         [("craft_mat_line", line, "braid_40907")])
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "leader_crafted_shock_200"]
    guid = bytes(made[0]["guid"])
    kg = inventory.strength_by_guid(guid)
    assert kg is not None and abs(kg - 205.0) < 1e-6, kg
    el = product_element("leader_crafted_shock_200", guid)
    assert abs((wear.element_strength(el) or 0) - 205.0) < 1e-6, \
        wear.element_strength(el)
    # 客户端详情页读的是内嵌线：必须是 205kg 的编织线，不是样例的 121LB 氟碳线
    lf = leader_fields(el)
    assert abs((nested_strength(lf, "baadhdmaonp") or 0) - 205.0) < 1e-6, \
        nested_strength(lf, "baadhdmaonp")
    assert lf.get("mbnambppbom") is None and lf.get("lbadjgllglo") is None, \
        "减震引线只有线，不应有辅料子对象"

    inventory.clear(TEST_USER)
    print("9/1 制作引线强度回归通过：min(线, 辅料)、减震引线取线强度、"
          "产物元素 nlmnpekipjc/制作者名一致")


if __name__ == "__main__":
    main()
