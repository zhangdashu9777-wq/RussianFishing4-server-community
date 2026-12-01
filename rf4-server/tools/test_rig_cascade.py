"""钓组配件级联卸载与持久化的离线回归（2026-10-28）。

覆盖用户报告的三个线上问题：

1. 进图后配件“突然清空”，切换钓组又回来。
   根因是 `_schedule_inventory_sync` 用 `build_push_payload` 补推已购物品，
   鱼竿元素带的是默认空钓组（组件 0、线/轮 null），时间戳又是最新的，
   客户端 `eegjkjenhoe.ppcleebjjpk` 按时间戳覆盖后就清空了钓组。
   现在补推统一走 `_element_for_guid`，必须带 rod_rigs 里的真实状态。
2. 手动拆其它装备误卸饵（2026-11-05 用户修订）。
   只有实际拆下主钩250才同时卸下它的鱼饵350/351；
   拆轮/线等其它装备保留钩和饵，方便更换装备后继续使用。
3. 服务器要记住每根竿的钓组选择和最近手持竿。
   rod_rigs 已有；新增 held_rod 表记录“玩家上次手持的竿”。

用法：
    python tools/test_rig_cascade.py
"""
from __future__ import annotations

import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server.fixtureids import fixture_id
from rf4server import dtomodel, items  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import equipment, inventory, rigs  # noqa: E402

USERID = 9_999_992
ROD = fixture_id("ROD", 10)
REEL = fixture_id("REEL", 20)
LINE = fixture_id("LINE", 3)
LINE2 = fixture_id("SECOND_LINE", 18)  # 另一条线，给第二根竿
FLOAT = fixture_id("FLOAT", 14)  # 模板背包 bob_25164
HOOK = fixture_id("HOOK", 1)  # 模板背包 orig_20008_14
HOOK2 = fixture_id("SECOND_HOOK", 9)  # 另一件钩，给第二根竿
BAIT1 = fixture_id("BLOODWORM", 7)  # 模板背包 bloodworm
BAIT2 = fixture_id("BREAD", 16)  # 模板背包 bread
LURE = fixture_id("SPINNERBAIT", 0)  # 模板背包 spinnerbaits_1118

LAY = items.layouts()


def args_17(*params) -> bytes:
    """按客户端参数编码拼 17/x 请求：count, flag, 类型化参数…, tail。"""
    out = bytearray((len(params), 0))
    for value in params:
        if isinstance(value, int):
            out.append(0x10)  # u32
            out += struct.pack("<I", value)
        else:
            out.append(0x0C)  # guid
            out += bytes(value)
    out.append(0)
    return bytes(out)


def decode_reply(payload: bytes) -> list[dict]:
    """800 回执 -> pbhkmflbgfb 元素（含竿和配件）。"""
    assert struct.unpack_from("<I", payload, 1)[0] == 800
    pos = 5
    out: list[dict] = []
    for _ in range(2):
        if payload[pos] == 0:
            pos += 1
            continue
        _k, arr, pos = dtomodel.decode_value(LAY, payload, pos)
        out.extend(arr["items"])
    return out


def element_by_guid(elements: list[dict], guid: bytes) -> dict | None:
    for el in elements:
        if (el.get("fields") or {}).get("cahhdnicmbn") == guid:
            return el
    return None


def rod_state() -> dict:
    return {
        "type": 5,
        "name": "rig_Lure",
        "comps": [
            [28, FLOAT, 125],
            [12, HOOK, 250],
            [17, LURE, 300],
            [27, BAIT1, 350],
            [27, BAIT2, 351],
        ],
        "line": LINE,
        "reel": REEL,
    }


def restore_rod():
    """Re-mount real pieces after prior cases returned their old GUID to stock."""
    global BAIT1, BAIT2
    current = []
    for guid in (BAIT1, BAIT2):
        if inventory.find_by_guid(USERID, guid) is None:
            stock = inventory.resolve_merged_guid(USERID, guid)
            assert stock is not None, "merged bait stock vanished"
            guid = inventory.split_one(USERID, stock) or stock
        current.append(guid)
    BAIT1, BAIT2 = current
    rigs.save(USERID, ROD, rod_state())


def assert_detached(reply, elements, guid):
    element = element_by_guid(elements, guid)
    if element is None:
        target = inventory.resolve_merged_guid(USERID, guid)
        assert target is not None and target != guid, "detached item was neither returned nor merged"
        pos = 5
        for _ in range(2):
            _kind, _value, pos = dtomodel.decode_value(LAY, reply, pos)
        assert reply[pos] == 6
        count = struct.unpack_from("<H", reply, pos + 1)[0]
        removed = [reply[pos + 3 + 16*i:pos + 19 + 16*i] for i in range(count)]
        assert guid in removed, "merged item's obsolete card was not deleted"
        assert pos + 3 + count * 16 == len(reply), "invalid deletion array length"
        element = element_by_guid(elements, target)
    assert element is not None and element["fields"].get("odflendafcg") is None


def cleanup() -> None:
    inventory.clear(USERID)
    with rigs.conn() as c:
        c.execute("DELETE FROM rod_rigs WHERE userid=?", (USERID,))
        c.execute("DELETE FROM equipment_slots WHERE userid=?", (USERID,))
        c.execute("DELETE FROM held_rod WHERE userid=?", (USERID,))


def main() -> None:
    cleanup()
    sess = PlayerSession("cascade-test", USERID, "cascade", 1)
    h = Handlers(Templates())
    equipment.set_slot(USERID, 4, ROD)
    equipment.remember_rod(USERID, ROD)

    # --- 1. 补推元素必须带真实钓组（旧路径会是空组件/null 线轮） ----------
    rigs.save(USERID, ROD, rod_state())
    h._prepare_baits(sess)
    original_bait_totals = {sid: sum(row["count"] for row in inventory.list_items(USERID)
                                    if row["item_id"] == sid)
                           for sid in ("bloodworm", "bread")}
    el = h._element_for_guid(sess, ROD, touch=True)
    state = items.read_rig(el)
    assert state is not None
    assert len(state["comps"]) == 5, state
    assert state["line"] == LINE and state["reel"] == REEL, state
    # 对照：旧的 build_push_payload 路径（无 rig 参数）必然是空钓组
    old = items.build_push_payload("cast_10162_M88MH", ROD)
    old_state = items.read_rig(old[6:])
    assert old_state is not None and not old_state["comps"], old_state
    print("[ok] 登录补推使用 _element_for_guid：竿带 5 件组件 + 线/轮")

    # 已购鱼竿走 inventory 构造路径，同样必须带 rig（补推清空就发生在这里）
    rod2, _cnt = inventory.add_purchase(USERID, "tele_10112_4", price=4080)
    rigs.save(USERID, rod2, {
        "type": 1, "name": "rig_FloatSimple",
        "comps": [[12, HOOK2, 250]], "line": LINE2, "reel": None,
    })
    el2 = h._element_for_guid(sess, rod2, touch=True)
    state2 = items.read_rig(el2)
    assert state2 is not None and len(state2["comps"]) == 1, state2
    assert bytes(state2["comps"][0][1]) == HOOK2 and state2["line"] == LINE2
    push = (items.PUSH_HEAD + struct.pack("<H", 1) + el2 + items.PUSH_TAIL)
    assert push[:4] == b"\x03\x02\x36\x31" and push[-1:] == b"\x01"
    print("[ok] 已购鱼竿补推元素带钓组组件与鱼线")

    # --- 2. 卸钩（12）连带两个鱼饵（27），线/轮/前导/漂/拟饵保留 ----------
    reply = h._rig_action(sess, "17/3", args_17(0, ROD, 12, HOOK, 250))
    elements = decode_reply(reply)
    state = rigs.load(USERID, ROD)
    classes = sorted(c[0] for c in state["comps"])
    assert classes == [17, 28], classes
    for bait in (BAIT1, BAIT2):
        assert_detached(reply, elements, bait)
    assert state["line"] == LINE and state["reel"] == REEL
    print("[ok] 卸钩：两个鱼饵一起回仓库，线/轮保留")

    # --- 3. 卸线（11）只清主线，钩/饵和卷线器保留 ------------------------
    restore_rod()
    reply = h._rig_action(sess, "17/3", args_17(0, ROD, 11, LINE, 0))
    elements = decode_reply(reply)
    state = rigs.load(USERID, ROD)
    assert state["line"] is None and state["comps"] == rod_state()["comps"], state
    assert state["reel"] == REEL, "卸线不应带走卷线器"
    assert_detached(reply, elements, LINE)
    print("[ok] 卸线：钩、饵、其它组件和卷线器保留")

    # --- 4. 卸卷线器（6）只清卷线器 --------------------------------------
    restore_rod()
    reply = h._rig_action(sess, "17/3", args_17(0, ROD, 6, REEL, 0))
    elements = decode_reply(reply)
    state = rigs.load(USERID, ROD)
    assert state["reel"] is None and state["line"] == LINE and state["comps"] == rod_state()["comps"]
    rod_el = next(e for e in elements if e["type"] == items.ROD_TYPE)
    assert rod_el["fields"].get("neangpifoka") is None
    assert rod_el["fields"].get("bghbekmllgp") == LINE
    assert_detached(reply, elements, REEL)
    print("[ok] 卸轮：线、钩、饵和其它钓组配件保留")

    # --- 5. 17/4 与卸轮同义 ----------------------------------------------
    restore_rod()
    h._rig_action(sess, "17/4", args_17(0, ROD))
    state = rigs.load(USERID, ROD)
    assert state["reel"] is None and state["line"] == LINE and state["comps"] == rod_state()["comps"]
    print("[ok] 17/4 同样只卸卷线器")

    # --- 6. 只卸一个鱼饵（27）保留钩和另一个饵 ----------------------------
    restore_rod()
    h._rig_action(sess, "17/3", args_17(0, ROD, 27, BAIT1, 350))
    state = rigs.load(USERID, ROD)
    guids = [bytes(c[1]) for c in state["comps"]]
    assert BAIT1 not in guids and BAIT2 in guids and HOOK in guids, guids
    print("[ok] 卸载单个鱼饵：只移除该实例")

    # --- 7. 最近手持竿持久化：槽 4 明确卸下后仍记得 ------------------------
    equipment.set_slot(USERID, 4, None)
    h._held_rod = None
    assert h._held_rod_guid(sess) == ROD, "槽 4 卸下后没有回退到 held_rod"
    # 下次会话（新实例）也只靠表恢复
    assert Handlers(Templates())._held_rod_guid(sess) == ROD
    equipment.forget_rod(USERID, ROD)
    assert h._held_rod_guid(sess) is None
    print("[ok] held_rod 表记住最近手持竿（跨会话）")

    # --- 8. 17/1 切钓组类型不丢配件 --------------------------------------
    equipment.set_slot(USERID, 4, ROD)
    restore_rod()
    h._rig_action(sess, "17/1", args_17(0, ROD, 6))
    state = rigs.load(USERID, ROD)
    assert state["type"] == 6
    assert len(state["comps"]) == 5 and state["line"] == LINE and state["reel"] == REEL
    for sid, count in original_bait_totals.items():
        assert sum(row["count"] for row in inventory.list_items(USERID)
                   if row["item_id"] == sid) == count, "repeated cascading detach minted/lost bait"
    print("[ok] 切换钓组类型保留配件与线/轮")

    cleanup()
    print("全部通过")


if __name__ == "__main__":
    main()
