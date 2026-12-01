"""3/30 钓组集合与配件归属的离线回归。

覆盖 2026-10-28 的两个线上问题：
1. 3/30 原样回放官服模板，会把模板里别人的 ``tele_10012_tl16`` 重新创建
   出来（丢弃过的 TL16「突然多出来」），并把它 3 个组件的父物品改到 TL16
   上（手里那根竿的配件「消失」，重登又恢复）。
2. 同一件配件被两根竿的 rod_rigs 同时引用时，4/22 推送只能写出一个
   父物品，另一根竿的配件在客户端被移走。17/2 装到新竿必须从旧竿摘掉。

用法：
    python tools/test_rig_collection.py
"""
from __future__ import annotations

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server.fixtureids import fixture_id
from rf4proto import phoenix  # noqa: E402
from rf4server import dtomodel, handlers, items  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import equipment, inventory, rigs  # noqa: E402

LAY = items.layouts()
DM = items.def_index_map()
TEST_USER = 9_999_991
TL16_DEF = 15133
TL16_GUID = bytes.fromhex("01f00000000000000000000000000000")


class Session:
    userid = TEST_USER
    nickname = "离线测试"
    level = 2
    token = "offline-test"


def def_of(el: bytes) -> int:
    tid = struct.unpack_from("<I", el, 1)[0]
    fields, _end = dtomodel.decode_body(LAY, tid, el, 5)
    return int(fields.get(dtomodel.FIELD_DEF) or 0)


def elements_of(payload: bytes) -> tuple[list[bytes], list[bytes]]:
    fields, end = dtomodel.decode_body(LAY, 800, payload, 5)
    assert end == len(payload), f"3/30 长度不符 {end}/{len(payload)}"

    def arr(name: str) -> list[bytes]:
        value = fields.get(name)
        if not isinstance(value, dict):
            return []
        return [dtomodel.encode_value(LAY, it) for it in value.get("items") or []
                if isinstance(it, dict) and it.get("type")]

    return arr("iingicaldbk"), arr("pbhkmflbgfb")


def cleanup() -> None:
    rigs.delete(TEST_USER, bytes(16))
    equipment.set_slot(TEST_USER, 4, None)
    with rigs.conn() as c:
        c.execute("DELETE FROM rod_rigs WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM equipment_slots WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM held_rod WHERE userid=?", (TEST_USER,))


def main() -> None:
    h = handlers.Handlers(Templates())
    sess = Session()
    cleanup()

    # --- 1. 没有手持竿：兜底模板必须剔除 TL16 -------------------------------
    payload = h._rig_collection(sess)
    assert payload is not None, "3/30 不应为空"
    a, b = elements_of(payload)
    defs = [def_of(el) for el in a + b]
    assert TL16_DEF not in defs, "3/30 兜底仍在下发 tele_10012_tl16"
    for el in a + b:
        fields, _e = dtomodel.decode_body(LAY, struct.unpack_from("<I", el, 1)[0], el, 5)
        parent = fields.get("odflendafcg")
        assert parent != TL16_GUID, "3/30 兜底仍有配件的父物品指向 TL16"
    print(f"[ok] 无手持竿：3/30 兜底 {len(a)}+{len(b)} 件，不含 TL16/悬空父引用")

    # --- 2. 有手持竿：只下发账号自己的竿和配件 ------------------------------
    rod = fixture_id("ROD", 10)  # 模板背包里的 spin
    line = fixture_id("SECOND_LINE", 18)
    bob = fixture_id("FLOAT", 14)
    equipment.set_slot(TEST_USER, 4, rod)
    rigs.save(TEST_USER, rod, {
        "type": 5, "name": "rig_Lure",
        "comps": [[28, bob, 125]],
        "line": line, "reel": None,
    })
    payload = h._rig_collection(sess)
    a, b = elements_of(payload)
    guids = []
    for el in a:
        fields, _e = dtomodel.decode_body(LAY, struct.unpack_from("<I", el, 1)[0], el, 5)
        guids.append(fields.get(dtomodel.FIELD_GUID))
    assert rod in guids, "3/30 没带手持竿"
    assert bob in guids and line in guids, "3/30 没带钓组配件"
    assert TL16_GUID not in guids, "3/30 带了模板 TL16"
    assert len(b) == 1 and def_of(b[0]) != TL16_DEF, "3/30 第二数组应只有手持竿"
    print(f"[ok] 有手持竿：3/30 下发 {len(a)} 件（竿+漂+线），不含 TL16")

    # --- 3. 同一配件装到第二根竿：旧竿必须被摘掉 ----------------------------
    rod2 = fixture_id("SECOND_ROD")
    rigs.save(TEST_USER, rod2, {
        "type": 1, "name": "rig_FloatSimple",
        "comps": [[28, bob, 125]], "line": None, "reel": None,
    })
    owners = h._rig_owners(sess)
    assert owners[bob] == rod2 or owners[bob] == rod, "owner 映射缺失"
    changed = rigs.release(TEST_USER, bob, except_rod=rod2)
    assert rod in changed, f"release 没有摘掉旧竿 {rod.hex()}"
    state_old = rigs.load(TEST_USER, rod)
    state_new = rigs.load(TEST_USER, rod2)
    assert all(bytes(c[1]) != bob for c in state_old["comps"]), "旧竿仍引用浮漂"
    assert any(bytes(c[1]) == bob for c in state_new["comps"]), "新竿丢了浮漂"
    owners = h._rig_owners(sess)
    assert owners[bob] == rod2, "release 后 owner 不是新竿"
    print("[ok] 同一浮漂换到第二根竿：旧竿引用已清除，owner 唯一")

    # --- 4. 17/7 不带 guid：回账号手持竿，不回模板 TL16 ----------------------
    equipment.set_slot(TEST_USER, 4, rod2)
    h._held_rod = None
    resp = h.handle("17/7", b"\x00\x00\x00", sess)
    assert resp is not None
    assert TL16_GUID not in resp, "17/7 无 guid 时仍回了模板 TL16"
    assert rod2 in resp, "17/7 没有回显账号手持竿"
    print("[ok] 17/7 无 guid：回显装备槽里的手持竿")

    # --- 5. 14/2 抛竿、14/4 收线：模板里的 TL16 必须换掉 ---------------------
    equipment.set_slot(TEST_USER, 4, rod)
    h._held_rod = None
    for cmd in ("14/2", "14/4"):
        raw = h.tpl.get(cmd)
        assert raw, f"{cmd} 模板缺失"
        fixed = h._sanitize_rig_arrays(raw, sess)
        assert fixed is not None
        assert TL16_GUID not in fixed, f"{cmd} 仍在推模板 TL16"
        assert rod in fixed, f"{cmd} 没有换成本账号手持竿"
        # 物品数组必须仍然能完整解析（14/4 的数组挂在 801 里，不按 800 解释）
        idx = fixed.find(b"\x03\x02\x36\x31")
        assert idx >= 0
        count = struct.unpack_from("<H", fixed, idx + 4)[0]
        pos = idx + 6
        for _ in range(count):
            _k, _v, pos = dtomodel.decode_value(LAY, fixed, pos)
        assert pos <= len(fixed), f"{cmd} 数组解析越界"
    print("[ok] 14/2 抛竿、14/4 收线：TL16 已换成本账号手持竿")

    # --- 5b. 14/4 未上鱼时回的那份 reel_state（471B）也必须换掉 TL16 --------
    # 它不走 14/4 模板分支，之前原样回放：客户端把 TL16 登记成 container=0
    # 的背包物品 → 渔竿列表多出一根重登就消失、抛竿后又出现的幽灵竿。
    reel = h._reel_state
    assert reel, "reel_state.hex 缺失"
    fixed = h._sanitize_rig_arrays(reel, sess)
    assert fixed is not None
    assert TL16_GUID not in fixed, "reel_state 仍在推模板 TL16"
    assert rod in fixed, "reel_state 没有换成本账号手持竿"
    idx = fixed.find(b"\x03\x02\x36\x31")
    assert idx >= 0
    count = struct.unpack_from("<H", fixed, idx + 4)[0]
    pos = idx + 6
    for _ in range(count):
        _k, _v, pos = dtomodel.decode_value(LAY, fixed, pos)
    assert pos <= len(fixed), "reel_state 数组解析越界"
    print("[ok] 14/4 收线状态（reel_state 471B）：TL16 已换成本账号手持竿")

    # --- 6. 14/1 当前钓组：不带 guid 时回手持竿 -----------------------------
    resp = h.handle("14/1", b"\x00\x00\x00", sess)
    assert resp is not None and TL16_GUID not in resp and rod in resp
    print("[ok] 14/1 无 guid：回显账号手持竿")

    # --- 7. 4/4/4/5 模板背包不能再出现 TL16 --------------------------------
    p4 = h.tpl.get("4/4")
    p5 = h.tpl.get("4/5")
    n4 = struct.unpack_from("<H", p4, 1)[0]
    n5 = struct.unpack_from("<H", p5, 4)[0]
    assert n4 == n5, f"4/4 与 4/5 数量不再对应 {n4}/{n5}"
    g4 = [p4[3 + i * 16: 3 + (i + 1) * 16] for i in range(n4)]
    assert bytes.fromhex("00f00000000000000000000000000000") not in g4, \
        "4/4 模板仍含 TeleStick TL16"
    pos5 = 6
    for i in range(n5):
        start = pos5
        _k, val, pos5 = dtomodel.decode_value(LAY, p5, pos5)
        assert val["fields"].get(dtomodel.FIELD_GUID) == g4[i], \
            f"4/4 第 {i} 项与 4/5 元素错位"
    print(f"[ok] 4/4/4/5 模板：{n4} 件，无 TL16，guid 顺序仍一一对应")

    # --- 8. 跳图响应后缀的装备槽不能再是模板 TL16 -------------------------
    place = h.tpl.get("1/17")
    fixed = h._fix_place_slots(place, sess)
    assert fixed is not None
    assert bytes.fromhex("00f00000000000000000000000000000") not in fixed, \
        "1/17 后缀仍在槽 4 里装模板 TL16"
    idx = fixed.find(b"\x03\x02\x36\x35")
    cnt = struct.unpack_from("<H", fixed, idx + 4)[0]
    s4 = None
    for i in range(cnt):
        p = idx + 6 + i * 23
        assert fixed[p] == 0x01
        if struct.unpack_from("<H", fixed, p + 5)[0] == 4:
            s4 = fixed[p + 7:p + 23]
    assert s4 == rod, "跳图后缀槽 4 不是账号手持竿"
    print("[ok] 1/17 跳图后缀：槽 4 已换成账号手持竿")

    cleanup()
    print("\n全部通过")


if __name__ == "__main__":
    # Direct invocation must be just as isolated as tools/run_tests.py.
    # run_one redirects every state DB before executing this file again.
    default_db = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "accounts.db"))
    if any(os.path.abspath(module.DB) == default_db for module in (equipment, inventory, rigs)):
        from tools.run_tests import run_one
        result = run_one("tools/test_rig_collection.py", 180)
        print(result["output"], end="")
        raise SystemExit(0 if result["status"] == "PASS" else 1)
    main()
