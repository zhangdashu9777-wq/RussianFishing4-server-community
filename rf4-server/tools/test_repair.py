"""工作坊维修（21/1、21/2）的离线回归。

背景：旧实现把官服抓包里的 21/1/21/2 原样回放（固定 3 个别人的装备
guid）。玩家把这些物品丢弃后 4/4 不再下发，客户端没有物品对象，点进
维修明细时 `RUIWorkshopRepairItemExplorerPanel.ifgjmdchckd` /
`RUIRepairFooter.OnInvalidate` 抛 NullReferenceException，界面无限转圈。

本脚本验证修复后的动态响应：
1. 21/1 只列当前账号真实存在、且属于维修类别（3 竿 / 6 轮）的装备；
2. 21/1 每个元素 36 字节，与官服 21/1 抓包逐字节同构；
3. 21/2 的 503 外层 guid 等于请求 guid，504 部件 guid 全部是该物品
   DTO 里真实存在的嵌套子件（客户端才能按 guid 查到部件）；
4. 请求已丢弃/不存在的 guid 时返回空部件数组，不抛异常。

用法：python tools/test_repair.py
"""

from __future__ import annotations

import json
import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server.fixtureids import fixture_id
from rf4server import dtomodel, items, repair_protocol  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import inventory, wear  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  OK   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def parse_505_list(payload: bytes) -> list[dict]:
    """解析 21/1 响应：03 03 "144" u16 n + n×505 元素。"""
    if payload[:5] != b'\x03\x03' + b"144":
        raise ValueError("21/1 头不是 03 03 '144'")
    count = struct.unpack_from("<H", payload, 5)[0]
    pos = 7
    out = []
    for _ in range(count):
        if payload[pos] != 0x01:
            raise ValueError(f"元素 {pos} 不是对象标记")
        tid = struct.unpack_from("<I", payload, pos + 1)[0]
        if tid != items.REPAIR_LIST_TYPE:
            raise ValueError(f"元素类型 {tid} != 505")
        guid = payload[pos + 5:pos + 21]
        cond = struct.unpack_from("<f", payload, pos + 21)[0]
        level = struct.unpack_from("<i", payload, pos + 25)[0]
        tail = payload[pos + 29:pos + 36]
        if tail != b"\x07\x03" + b"293" + b"\x00\x00":
            raise ValueError(f"505 枚举数组尾 {tail.hex()} 不对")
        out.append({"guid": guid, "cond": cond, "level": level})
        pos += 36
    if pos != len(payload):
        raise ValueError(f"21/1 剩余 {len(payload) - pos} 字节未解析")
    return out


def parse_503(payload: bytes) -> tuple[bytes, list[dict]]:
    """解析 21/2 响应：01 <503> guid 03 03 "143" u16 n + n×504。"""
    if payload[0] != 0x01:
        raise ValueError("21/2 不是对象")
    tid = struct.unpack_from("<I", payload, 1)[0]
    if tid != items.REPAIR_ORDER_TYPE:
        raise ValueError(f"21/2 类型 {tid} != 503")
    guid = payload[5:21]
    if payload[21:26] != b'\x03\x03' + b"143":
        raise ValueError("21/2 数组头不是 03 03 '143'")
    count = struct.unpack_from("<H", payload, 26)[0]
    pos = 28
    out = []
    for _ in range(count):
        start = pos
        if payload[pos] != 0x01:
            raise ValueError(f"部件 {pos} 不是对象")
        ptid = struct.unpack_from("<I", payload, pos + 1)[0]
        if ptid != items.REPAIR_PART_TYPE:
            raise ValueError(f"部件类型 {ptid} != 504")
        part_guid = payload[pos + 5:pos + 21]
        cond = struct.unpack_from("<f", payload, pos + 21)[0]
        level = struct.unpack_from("<i", payload, pos + 25)[0]
        silver = struct.unpack_from("<q", payload, pos + 34)[0]
        gold = struct.unpack_from("<q", payload, pos + 42)[0]
        pos += 50  # 到 17497 结束
        restriction = payload[pos]
        pos += 1   # fopghcfbnnb
        # 替换件数组：03 03 "146" u16 n + n×(507 元素)
        if payload[pos] != 0x03:
            raise ValueError(f"部件 {start} 替换件数组标记 {payload[pos]:#x}")
        name_len = payload[pos + 1]
        pos += 2 + name_len
        replace_count = struct.unpack_from("<H", payload, pos)[0]
        pos += 2
        replace = []
        for _ in range(replace_count):
            if payload[pos] != 0x01:
                raise ValueError("507 元素不是对象")
            rtid = struct.unpack_from("<I", payload, pos + 1)[0]
            if rtid != items.REPAIR_REPLACE_TYPE:
                raise ValueError(f"507 元素类型 {rtid}")
            p = pos + 5
            slen = payload[p]
            sid = payload[p + 1:p + 1 + slen].decode("ascii", "replace")
            p += 1 + slen
            p += 5  # 17497#1 对象头（手工费）
            work_silver = struct.unpack_from("<q", payload, p)[0]
            work_gold = struct.unpack_from("<q", payload, p + 8)[0]
            p += 16
            p += 5  # 17497#2 对象头（新零件材料费）
            part_silver = struct.unpack_from("<q", payload, p)[0]
            part_gold = struct.unpack_from("<q", payload, p + 8)[0]
            p += 16
            hours = struct.unpack_from("<i", payload, p)[0]
            p += 4
            replace.append({"system_id": sid, "work_silver": work_silver,
                            "work_gold": work_gold,
                            "part_silver": part_silver,
                            "part_gold": part_gold, "hours": hours})
            pos = p
        out.append({"guid": part_guid, "cond": cond, "level": level,
                    "silver": silver, "gold": gold, "replace": replace,
                    "restriction": restriction})
    if pos != len(payload):
        raise ValueError(f"21/2 剩余 {len(payload) - pos} 字节未解析")
    return guid, out


def backpack_guids(userid: int) -> set[bytes]:
    """客户端当前能看到的背包 guid：模板 4/4 - 已丢弃 + 已购物品。"""
    tpl = Templates()
    page = tpl.get("4/4")
    n = struct.unpack_from("<H", page, 1)[0]
    out = {page[3 + i * 16:3 + (i + 1) * 16] for i in range(n)}
    out -= inventory.discarded_guids(userid)
    with inventory.conn() as c:
        rows = c.execute("SELECT guid FROM inventory WHERE userid=?", (userid,))
        out |= {bytes(r[0]) for r in rows}
    return out


def order_args(guid: bytes, parts: list[dict], *, gold: bool = False,
               total: int = 0) -> bytes:
    """Encode the native class/name rows, independently of the request parser."""
    rows = [{"type": 17509, "fields": {
        "nahhmhnnibl": items.item_definition(part["system_id"])[1],
        "plimblkibon": part["system_id"],
    }} for part in parts]
    order = {"type": 17510, "fields": {
        "mphhpeldcil": guid, "kifjgajijkb": {"name": "503", "items": rows},
        "hljfpolpjeg": gold, "obcephkkfhi": total,
    }}
    shop = b"workshop_19"
    return (b"\x02\x00\x14" + bytes((len(shop),)) + shop
            + dtomodel.encode_value(items.layouts(), order) + b"\x00")


def check_item_reply(label: str, payload: bytes, guid: bytes, type_id: int) -> None:
    kind, value, end = dtomodel.decode_value(items.layouts(), payload)
    check(label, kind == "obj" and value["type"] == type_id
          and value["fields"][dtomodel.FIELD_GUID] == guid and end == len(payload),
          f"type={value['type']} bytes={len(payload)}")


def main() -> int:
    # Direct execution must use exactly the same disposable DB runner as CI.
    # Merely importing state modules does not initialize or migrate a database.
    default_db = os.path.join(ROOT, "data", "accounts.db")
    if os.path.realpath(inventory.DB) == os.path.realpath(default_db):
        from tools.run_tests import run_one
        result = run_one("tools/test_repair.py", 180)
        print(result["output"], end="")
        return result["exit_code"]
    tpl = Templates()
    h = Handlers(tpl)
    sess = PlayerSession("test-token", 1000001, "tester", 1)

    print("21/1 可维修装备列表")
    payload = h._repair_list(sess)
    items_list = parse_505_list(payload)
    check("至少返回 1 件装备", len(items_list) > 0, f"{len(items_list)} 件")
    owned = backpack_guids(sess.userid)
    for row in items_list:
        check(f"guid {row['guid'].hex()[:8]} 在当前背包里", row["guid"] in owned)
        el = h._element_for_guid(sess, row["guid"])
        check(f"guid {row['guid'].hex()[:8]} 有物品元素", el is not None)
        check(f"guid {row['guid'].hex()[:8]} 类别可维修",
              h._item_class_of(sess, row["guid"]) in h.REPAIR_CLASSES,
              str(h._item_class_of(sess, row["guid"])))
        check(f"guid {row['guid'].hex()[:8]} 状况/档位范围",
              0.0 <= row["cond"] <= 1.0 and 1 <= row["level"] <= 5,
              f"cond={row['cond']:.4f} level={row['level']}")

    print("21/2 单件部件明细")
    for row in items_list:
        args = (b"\x02\x00\x14\x0b" + b"workshop_01" + b"\x0c"
                + row["guid"] + b"\x00")
        resp = h._repair_parts(sess, args)
        got_guid, parts = parse_503(resp)
        name = row["guid"].hex()[:8]
        check(f"{name} 外层 guid 回显", got_guid == row["guid"])
        el = h._element_for_guid(sess, row["guid"])
        real = wear.repair_parts(el)
        check(f"{name} 部件数 {len(parts)} 与元素一致", len(parts) == len(real))
        check(f"{name} 部件 guid 与元素子件一致",
              [p["guid"] for p in parts] == [p["guid"] for p in real])
        # 2026-11-18：restriction=1 会把整行锁死（实机确认「无法修理的零件」，
        # 没有「更改」按钮）。竿完好时杆坯行必须是 0 才能换通用杆胚；它仍然
        # 不能修，靠 silver=0 + 不列已安装件保证。
        check(f"{name} 杆胚可换但不可修（restriction=0 + 有替代品）",
              all((p["restriction"] == 0 and p["replace"])
                  if source["part"] in wear.NON_REPAIRABLE_PARTS
                  else p["restriction"] == 0 for p, source in zip(parts, real)))
        # 杆坯行没有「已安装件维修」项，第一项就是替代品，不能按维修价断言。
        paired = [(p, s) for p, s in zip(parts, real)
                  if s["part"] not in wear.NON_REPAIRABLE_PARTS]
        parts = [p for p, _ in paired if not p["restriction"]]
        # 满耐久部件给 1 分象征价（客户端把 0 价条目标成「在库房没有」），
        # 实收仍为 0；需要修的部件是 100 银工时 + 损耗比例 × 100 银。
        expected = [10000 + int(max(0.0, 1 - p["cond"]) * 10000)
                    if 1 - p["cond"] > .0005 else 1 for p in parts]
        check(f"{name} 仅需修部件带 100 银手工费（507 第一项）",
              all(p["replace"] and p["replace"][0]["work_silver"]
                  == (10000 if cost > 1 else 0)
                  for p, cost in zip(parts, expected)),
              str([(p["replace"][0]["work_silver"] if p["replace"] else None)
                   for p in parts]))
        got = [p["replace"][0]["part_silver"] if p["replace"] else None
               for p in parts]
        # 每行的第二项 = 零件费 + 100 银手工费
        check(f"{name} 新零件费按损耗比例 + 每行手工费",
              got == expected, str(list(zip(expected, got))))
        check(f"{name} 每个部件都有可替换件（空数组会让维修按钮置灰）",
              all(p["replace"] and p["replace"][0]["system_id"] for p in parts),
              str([(p["replace"][0]["system_id"] if p["replace"] else None)
                   for p in parts]))
        check(f"{name} 金币最小单位逐行按原规则折算（不作为库存）",
              all(p["replace"][0]["part_gold"] == (max(1, round(cost / 10000)) if cost else 0)
                  and p["replace"][0]["work_gold"] == 0
                  and p["silver"] == 0 and p["gold"] == 0
                  for p, cost in zip(parts, expected)),
              str([(p["replace"][0]["part_silver"], p["replace"][0]["part_gold"])
                   for p in parts]))
        check(f"{name} 没有摇柄行（reel.knobs 无耐久）",
              all(p["part"] != "reel.knobs" for p in real),
              str([p["part"] for p in real]))
        allowed = [p for p in real if p["part"] not in wear.NON_REPAIRABLE_PARTS]
        preview = h.handle("21/3", order_args(row["guid"], allowed), sess)
        check_item_reply(f"{name} 预览回完整裸装备", preview, row["guid"],
                         wear.owner_of_element(el))
        for part in parts:
            check(f"{name} 部件 {part['guid'].hex()[:8]} 状况/档位",
                  0.0 <= part["cond"] <= 1.0 and 1 <= part["level"] <= 5,
                  f"cond={part['cond']:.4f} level={part['level']}")
            check(f"{name} 部件 {part['guid'].hex()[:8]} 价格非负",
                  part["silver"] >= 0 and part["gold"] >= 0,
                  f"silver={part['silver']} gold={part['gold']}")

    print("21/3 更新选择、21/4 银币维修（原生订单和裸物品回包）")
    from rf4state import accounts
    test_user = 1999999
    if not accounts.get_by_userid(test_user):
        test_user = int(accounts.create("RepairTest"))
    tsess = PlayerSession("repair-test", test_user, "repair", 1)
    # 用模板里的卷线器（所有账号都能构造元素），人为制造 10% 磨损。
    reel = fixture_id("REEL", 20)
    wear.tick(test_user, reel, "reel.spool", wear.LIMITS["reel.spool"] * 0.1)   # 10% wear using current limits
    before = wear.cond(test_user, reel, "reel.spool")
    check("测试前 reel.spool 有磨损", before < 0.95, f"cond={before:.4f}")
    accounts.set_money(test_user, 100000)
    rows = wear.repair_parts(h._element_for_guid(tsess, reel))
    selected = [part for part in rows if part["part"] == "reel.spool"]
    quote_args = b"\x02\x00\x14\x0bworkshop_19\x0c" + reel + b"\x00"
    _guid, quoted = parse_503(h.handle("21/2", quote_args, tsess))
    quote = next(part["replace"][0] for part in quoted
                 if part["guid"] == selected[0]["guid"])
    check("损耗部件报价100银工时与110银总价分开且金币一致",
          (quote["work_silver"], quote["part_silver"], quote["part_gold"]) == (10000, 11000, 1))
    order = order_args(reel, selected, total=11000)
    decoded = repair_protocol.parse_order(order)
    check("订单解析物品 guid", decoded.item_guid == reel)
    check("订单行解析真实类别与 systemId", decoded.rows == tuple(
        repair_protocol.RepairRow(items.item_definition(part["system_id"])[1], part["system_id"])
        for part in selected))
    check("付款字段为币种与总价", decoded.flag is False and decoded.amount == 11000)
    pending = order_args(reel, selected)
    resp = h.handle("21/3", pending, tsess)
    check_item_reply("21/3 更改回裸卷线器149", resp, reel, 149)
    check("21/3 更改不修耐久", wear.cond(test_user, reel, "reel.spool") < 0.95,
          f"cond={wear.cond(test_user, reel, 'reel.spool'):.4f}")
    check("21/3 更改不扣钱", accounts.get_money(test_user) == 100000,
          str(accounts.get_money(test_user)))
    resp = h.handle("21/4", order, tsess)
    check_item_reply("21/4 银币响应是裸卷线器149", resp, reel, 149)
    after = wear.cond(test_user, reel, "reel.spool")
    check("维修后耐久恢复 100%", after >= 0.9999, f"cond={after:.4f}")
    money = accounts.get_money(test_user)
    # 10% 损耗：100 银工时 + 10 银 = 11000 分
    check("扣费 = 100 银工作费 + 按损耗加价", money == 100000 - 11000,
          f"balance={money}")
    # 再发一次：已经满耐久，不应再扣钱
    resp = h.handle("21/4", order, tsess)
    check("满耐久重复维修不扣费", accounts.get_money(test_user) == money,
          str(accounts.get_money(test_user)))
    check_item_reply("满耐久维修仍回裸卷线器149", resp, reel, 149)
    wear.repair_all(test_user, reel)
    accounts.set_money(test_user, 0)

    print("21/4 金币维修（「共计」里的金币按钮）")
    wear.tick(test_user, reel, "reel.oil", wear.LIMITS["reel.oil"] * 0.1)
    accounts.set_gold(test_user, 100)
    selected = [part for part in wear.repair_parts(h._element_for_guid(tsess, reel))
                if part["part"] == "reel.oil"]
    resp = h.handle("21/4", order_args(reel, selected, gold=True, total=1), tsess)
    check_item_reply("21/4 金币响应是裸卷线器149", resp, reel, 149)
    check("金币维修后耐久恢复", wear.cond(test_user, reel, "reel.oil") >= 0.9999)
    # 保留原换算：11000 银币分 -> 1 金币最小单位（客户端显示0.01金）。
    check("扣 1 金币最小单位", accounts.get_gold(test_user) == 99,
          str(accounts.get_gold(test_user)))
    check("金币维修不动银币余额", accounts.get_money(test_user) == 0,
          str(accounts.get_money(test_user)))
    wear.repair_all(test_user, reel)
    accounts.set_gold(test_user, 0)

    print("21/4 按真实类别与 systemId 只修选中的部件")
    # 部件 systemId 随型号不同（Reef / EF / Beluga…），从元素动态取，
    # 不能写死 —— 测试重点是「只修勾选的部件、只按勾选收费」。
    rows = wear.repair_parts(h._element_for_guid(tsess, reel))
    wanted = {r["part"]: r["system_id"] for r in rows
              if r["part"] in ("reel.oil", "reel.gear") and r["system_id"]}
    check("元素里能取到部件 systemId", len(wanted) == 2, str(wanted))
    wear.tick(test_user, reel, "reel.oil", wear.LIMITS["reel.oil"] * 0.1)     # 10% wear using current limits
    wear.tick(test_user, reel, "reel.gear", wear.LIMITS["reel.gear"] * 0.1)    # 10% wear using current limits
    wear.tick(test_user, reel, "reel.bearing", wear.LIMITS["reel.bearing"] * 0.1)  # 10% wear using current limits

    chosen_names = [wanted["reel.oil"], wanted["reel.gear"]]
    selected = [next(part for part in rows if part["system_id"] == name)
                for name in chosen_names]
    chosen = order_args(reel, selected, total=22000)
    check("订单行保留选择的 systemId",
          [part.system_id for part in repair_protocol.parse_order(chosen).rows] == chosen_names)
    accounts.set_money(test_user, 100000)
    resp = h.handle("21/4", chosen, tsess)
    check_item_reply("勾选维修回裸卷线器149", resp, reel, 149)
    check("润滑油已修好", wear.cond(test_user, reel, "reel.oil") >= 0.9999)
    check("主动齿轮已修好", wear.cond(test_user, reel, "reel.gear") >= 0.9999)
    check("未勾选的轴承保持磨损", wear.cond(test_user, reel, "reel.bearing") < 0.95,
          f"cond={wear.cond(test_user, reel, 'reel.bearing'):.4f}")
    # 两个部件各 10% 损耗：每个 100 银手工费 + 10 银零件费 = 22000 分
    check("只按勾选部件收费", accounts.get_money(test_user) == 100000 - 22000,
          f"balance={accounts.get_money(test_user)}")
    wear.repair_all(test_user, reel)
    accounts.set_money(test_user, 0)

    print("工作坊更换配件（21/2 候选 / 21/3 预览 / 21/4 付款）")
    from rf4proto.wire import RpcError
    from rf4state import partoverride
    base_el = h._element_for_guid(tsess, reel)
    host_sid = items.element_system_id(base_el)
    check("卷线器能反查 systemId", bool(host_sid), str(host_sid))
    _quote_guid, quoted = parse_503(h.handle("21/2", quote_args, tsess))
    base_rows = {row["guid"]: row for row in quoted}
    source_parts = wear.repair_parts(base_el)
    brake = next(p for p in source_parts if p["part"] == "reel.brake")
    brake_row = base_rows[brake["guid"]]
    check("21/2 摩擦片给出多个替代型号", len(brake_row["replace"]) > 1,
          str([r["system_id"] for r in brake_row["replace"]]))
    check("21/2 首条仍是已安装件（维修价）",
          brake_row["replace"][0]["system_id"] == brake["system_id"],
          str(brake_row["replace"][0]))
    swap = next(r for r in brake_row["replace"][1:])
    check("替代件工时费 = 100 银、总价 = 工时 + 材料",
          swap["work_silver"] == 10000 and swap["part_silver"] > 10000
          and swap["part_gold"] >= 1, str(swap))
    swap_order = order_args(reel, [{"system_id": swap["system_id"]}],
                            total=swap["part_silver"])
    accounts.set_money(test_user, 100000)
    wear.tick(test_user, reel, "reel.brake", wear.LIMITS["reel.brake"] * 0.1)
    before_money = accounts.get_money(test_user)
    preview = h.handle("21/3", swap_order, tsess)
    check_item_reply("21/3 换件预览回裸卷线器149", preview, reel, 149)
    preview_brake = next(p for p in wear.repair_parts(preview)
                         if p["part"] == "reel.brake")
    check("21/3 预览里摩擦片是替代型号",
          preview_brake["system_id"] == swap["system_id"],
          str(preview_brake["system_id"]))
    saved_brake = next(p for p in wear.repair_parts(h._element_for_guid(tsess, reel))
                       if p["part"] == "reel.brake")
    check("21/3 换件预览不落库", saved_brake["system_id"] == brake["system_id"],
          str(saved_brake["system_id"]))
    check("21/3 换件预览不扣钱", accounts.get_money(test_user) == before_money)
    check("21/3 换件预览不清旧件磨损",
          wear.cond(test_user, reel, "reel.brake") < 0.95,
          f"cond={wear.cond(test_user, reel, 'reel.brake'):.4f}")
    # 伪造型号：同品类但不在 21/2 候选里，服务端必须拒绝且不扣钱。
    allowed = {r["system_id"] for r in brake_row["replace"]}
    fake = next(sid for sid, info in items._load_defs().items()
                if int(info[1]) == 9 and sid not in allowed)
    try:
        h.handle("21/4", order_args(reel, [{"system_id": fake}],
                                    total=swap["part_silver"]), tsess)
        forged = False
    except RpcError:
        forged = True
    check("伪造替代型号被拒绝", forged)
    check("伪造型号不扣钱", accounts.get_money(test_user) == before_money)
    resp = h.handle("21/4", swap_order, tsess)
    check_item_reply("21/4 换件回裸卷线器149", resp, reel, 149)
    paid_brake = next(p for p in wear.repair_parts(resp) if p["part"] == "reel.brake")
    check("21/4 换件后元素里是替代型号",
          paid_brake["system_id"] == swap["system_id"], str(paid_brake["system_id"]))
    _kind, paid_obj, _end = dtomodel.decode_value(items.layouts(), resp)
    brake_sub = paid_obj["fields"]["mlfjkaoicdn"]["fields"]
    new_def = items.item_definition(swap["system_id"])[0]
    expect_kg = items.def_float(new_def, 0)
    check("换件后摩擦片制动力取新件定义（未被 apply_strength 抹回）",
          expect_kg is not None
          and abs(float(brake_sub[items.FRICBRAKE_FIELD]) - expect_kg) < 1e-4,
          f"{brake_sub.get(items.FRICBRAKE_FIELD)} vs {expect_kg}")
    check("换件后该部件耐久 100%", wear.cond(test_user, reel, "reel.brake") >= 0.9999)
    check("换件扣费 = 100 银工时 + 材料费",
          accounts.get_money(test_user) == before_money - swap["part_silver"],
          f"balance={accounts.get_money(test_user)}")
    _q, requoted = parse_503(h.handle("21/2", quote_args, tsess))
    # 换件后子件 guid 会按新型号重新派生，不能再按旧 guid 找行；
    # 21/2 的行顺序与 wear.repair_parts 一致，按槽位对应即可。
    requote_by_part = {src["part"]: row
                       for src, row in zip(source_parts, requoted)}
    requote_brake = requote_by_part["reel.brake"]
    check("重新打开 21/2 显示替代型号（持久化）",
          requote_brake["replace"][0]["system_id"] == swap["system_id"],
          str(requote_brake["replace"][0]["system_id"]))
    check("换件后当前件条目仍有非 0 象征价（否则显示在库房没有）",
          requote_brake["replace"][0]["part_silver"] >= 1,
          str(requote_brake["replace"][0]))
    check("换件后 507 里仍有 BOM 原厂件（可换回）",
          any(row["system_id"] == brake["system_id"]
              for row in requote_brake["replace"][1:]),
          str([row["system_id"] for row in requote_brake["replace"]]))
    # 换回 BOM 原厂件：21/2 与 21/4 必须用同一份候选，否则客户端点
    # 「原件」会被服务端判成不匹配（实机表现为弹「发生内部错误」）。
    back_price = 10000 + items.part_price_cents(brake["system_id"], 9)
    back_order = order_args(reel, [{"system_id": brake["system_id"]}],
                            total=back_price)
    accounts.set_money(test_user, 100000)
    resp = h.handle("21/4", back_order, tsess)
    check_item_reply("换回 BOM 原厂件回裸卷线器149", resp, reel, 149)
    back_parts = {p["part"]: p for p in wear.repair_parts(resp)}
    check("换回原厂件后元素里是原厂型号",
          back_parts["reel.brake"]["system_id"] == brake["system_id"],
          str(back_parts["reel.brake"]["system_id"]))
    check("换回原厂件扣费 = 100 银工时 + 材料费",
          accounts.get_money(test_user) == 100000 - back_price,
          f"balance={accounts.get_money(test_user)}")
    # 混合订单：齿轮换件 + 润滑油维修，两种动作同单结算。
    gear = next(p for p in source_parts if p["part"] == "reel.gear")
    gear_row = requote_by_part["reel.gear"]
    gear_swap = gear_row["replace"][1] if len(gear_row["replace"]) > 1 else None
    check("21/2 齿轮也给出替代型号", gear_swap is not None,
          str([r["system_id"] for r in gear_row["replace"]]))
    if gear_swap:
        wear.tick(test_user, reel, "reel.oil", wear.LIMITS["reel.oil"] * 0.1)
        oil = next(p for p in wear.repair_parts(h._element_for_guid(tsess, reel))
                   if p["part"] == "reel.oil")
        oil_price = 10000 + 1000          # 10% 磨损：100 银工时 + 10 银材料
        total = gear_swap["part_silver"] + oil_price
        mixed = order_args(reel, [{"system_id": gear_swap["system_id"]},
                                  {"system_id": oil["system_id"]}], total=total)
        accounts.set_money(test_user, 100000)
        money_before = accounts.get_money(test_user)
        resp = h.handle("21/4", mixed, tsess)
        check_item_reply("混合订单回裸卷线器149", resp, reel, 149)
        after = {p["part"]: p for p in wear.repair_parts(resp)}
        check("混合订单：齿轮换成替代型号",
              after["reel.gear"]["system_id"] == gear_swap["system_id"],
              str(after["reel.gear"]["system_id"]))
        check("混合订单：润滑油已修好",
              wear.cond(test_user, reel, "reel.oil") >= 0.9999)
        check("混合订单扣费 = 换件 + 维修",
              accounts.get_money(test_user) == money_before - total,
              f"balance={accounts.get_money(test_user)}")
    partoverride.clear(test_user, reel)
    wear.repair_all(test_user, reel)
    accounts.set_money(test_user, 0)

    print("已丢弃 / 不存在的 guid")
    dropped = inventory.discarded_guids(sess.userid)
    if dropped:
        guid = sorted(dropped)[0]
        args = b"\x02\x00\x14\x0b" + b"workshop_01" + b"\x0c" + guid + b"\x00"
        got_guid, parts = parse_503(h._repair_parts(sess, args))
        check("已丢弃 guid 回显且无部件",
              got_guid == guid and parts == [], f"{len(parts)} 个部件")
    else:
        print("  (账号没有丢弃记录，跳过)")
    ghost = b"\xAA" * 16
    args = b"\x02\x00\x14\x0b" + b"workshop_01" + b"\x0c" + ghost + b"\x00"
    got_guid, parts = parse_503(h._repair_parts(sess, args))
    check("不存在的 guid 回显且无部件",
          got_guid == ghost and parts == [], f"{len(parts)} 个部件")

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)} 项")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
