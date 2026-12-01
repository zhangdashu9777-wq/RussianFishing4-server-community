"""购买/制作首推 4/22 的装备耐久回归（2026-11-15）。

背景：804 购买回执里的元素是正确的（`_purchase_response` →
`_element_for_guid`），但延迟 1 秒的 4/22 用 `items.build_push_payload`
的官服样例骨架，样例带着**别人装备的旧耐久**（+0x4c/+0x60）和标称强度。
客户端以 4/22 为准，于是新买的轮子显示 0.1~0.6% 磨损；工作坊 21/2 读
服务端状态（无记录 = 1.0），又提示「零件没有磨损」，只有重登走 4/5 才
恢复一致。

修复：`handlers._durable_push_payload` 对会磨损的类别（竿/轮/线/钩/前导）
改用 `_element_for_guid` 重建，与 4/5 同源。本脚本验证：
1. 旧 payload 确实带样例旧耐久（证明问题存在）；
2. 新 payload 的子件/顶层耐久都是 1.0，强度是标称值；
3. 真实 `_schedule_item_push` 推出去的 4/22 元素与 4/5 一致；
4. 工作坊 21/2 从该元素读到的部件状况同为全新（不再“零件没有磨损”）。

用法：python tools/test_purchase_fresh.py
"""

from __future__ import annotations

import os
import struct
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import dtomodel, items  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import accounts, inventory, wear  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  OK   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def element_of(payload: bytes) -> bytes:
    """从 4/22 payload 拆出唯一元素：03 02 "61" u16 1 + 元素 + 01。"""
    if (payload[:len(items.PUSH_HEAD)] != items.PUSH_HEAD
            or struct.unpack_from("<H", payload, len(items.PUSH_HEAD))[0] != 1):
        raise ValueError("payload 不是单元素 4/22")
    return payload[len(items.PUSH_HEAD) + 2:-len(items.PUSH_TAIL)]


def part_conditions(element: bytes) -> dict[str, float]:
    lay = items.layouts()
    tid = struct.unpack_from("<I", element, 1)[0]
    fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    layout = lay.get(tid)
    if layout is None:
        return {}
    out = {}
    for f in layout["fields"]:
        value = fields.get(f["name"])
        sub = value.get("fields") if isinstance(value, dict) else None
        if isinstance(sub, dict) and dtomodel.FIELD_CONDITION in sub:
            out[f["name"]] = float(sub[dtomodel.FIELD_CONDITION])
    return out


class FakeConn:
    def __init__(self, session: PlayerSession):
        self.session = session
        self.pushes: list[tuple[int, int, bytes]] = []

    def push(self, main: int, sub: int, payload: bytes) -> None:
        self.pushes.append((main, sub, payload))


def main() -> int:
    default_db = os.path.join(ROOT, "data", "accounts.db")
    if os.path.realpath(inventory.DB) == os.path.realpath(default_db):
        from tools.run_tests import run_one
        result = run_one("tools/test_purchase_fresh.py", 120)
        print(result["output"], end="")
        return result["exit_code"]

    h = Handlers(Templates())
    user = int(accounts.create("FreshPurchase"))
    sess = PlayerSession("fresh-purchase", user, "fresh", 1)
    reel_id = "spin_5820"
    guid, _count = inventory.add_purchase(user, reel_id, price=0, qty=1,
                                          stackable=False)

    print("首推元素来源")
    old_payload = items.build_push_payload(reel_id, guid)
    old_el = element_of(old_payload)
    old_parts = part_conditions(old_el)
    check("旧首推（样例骨架）带旧磨损",
          any(cond < 0.999 for cond in old_parts.values()),
          str({k: round(v, 4) for k, v in old_parts.items()}))

    fresh_payload = h._durable_push_payload(sess, guid, reel_id, old_payload)
    fresh_el = element_of(fresh_payload)
    fresh_parts = part_conditions(fresh_el)
    check("新首推所有子件耐久 1.0",
          fresh_parts and all(cond >= 0.9999 for cond in fresh_parts.values()),
          str({k: round(v, 4) for k, v in fresh_parts.items()}))
    lay = items.layouts()
    tid = struct.unpack_from("<I", fresh_el, 1)[0]
    fields, _end = dtomodel.decode_body(lay, tid, fresh_el, 5)
    check("新首推顶层耐久/损耗都是 1.0",
          abs(float(fields.get(dtomodel.FIELD_CONDITION)) - 1.0) < 1e-6
          and abs(float(fields.get(dtomodel.FIELD_CONDITION2)) - 1.0) < 1e-6,
          f"{fields.get(dtomodel.FIELD_CONDITION)}/{fields.get(dtomodel.FIELD_CONDITION2)}")
    expect_kg = items.reel_strength_kg(items.item_definition(reel_id)[0])
    check("新首推强度是标称值（不是样例值）",
          expect_kg is None
          or abs(float(fields.get(items.FIELD_STRENGTH)) - expect_kg) < 1e-4,
          f"{fields.get(items.FIELD_STRENGTH)} vs {expect_kg}")

    print("真实 _schedule_item_push 推送")
    conn = FakeConn(sess)
    h._conn = conn
    h._schedule_item_push(guid, reel_id, delay=0)
    deadline = time.time() + 2.0
    while time.time() < deadline and not conn.pushes:
        time.sleep(0.05)
    check("4/22 已推送", bool(conn.pushes), f"{len(conn.pushes)} 条")
    if conn.pushes:
        _main, _sub, payload = conn.pushes[0]
        pushed = part_conditions(element_of(payload))
        check("推送子件耐久 1.0（客户端不再显示旧磨损）",
              pushed and all(cond >= 0.9999 for cond in pushed.values()),
              str({k: round(v, 4) for k, v in pushed.items()}))
        pushed_el = element_of(payload)
        # 时间戳按当前时刻生成，两次调用可能差 1 个 tick；比较部件型号与耐久即可。
        four_five = h._element_for_guid(sess, guid)
        check("推送元素与 4/5 的部件型号/耐久一致",
              part_conditions(pushed_el) == part_conditions(four_five)
              and items.element_system_id(pushed_el)
              == items.element_system_id(four_five),
              f"{items.element_system_id(pushed_el)}")

    print("工作坊 21/2 与首推一致")
    from test_repair import parse_503
    args = (b"\x02\x00\x14\x0b" + b"workshop_01" + b"\x0c" + guid + b"\x00")
    resp = h._repair_parts(sess, args)
    _part_guid, quads = parse_503(resp)
    check("21/2 部件状况全是 1.0（报价 0，界面无磨损）",
          quads and all(abs(p["cond"] - 1.0) < 1e-5 for p in quads),
          str([round(p["cond"], 4) for p in quads]))
    h._conn = None
    accounts.set_money(user, 0)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
