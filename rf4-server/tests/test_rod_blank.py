"""通用杆胚改装与断杆报废（2026-11-18 用户口径）。

覆盖：
* 竿完好时换杆胚：换件落库 + 下发元素里竿的强度按杆胚承重改写；
* 换回原厂杆坯：强度回到商店购买的原厂值（杆坯定义没有强度字段）；
* 断杆后：整根竿禁止任何维修与换件（含换杆胚）；
* 21/2 候选：竿坯只列自定义通用杆胚，不列官方 800+ 型号。

用法::

    python -X utf8 -m pytest tests/test_rod_blank.py -q
"""

from __future__ import annotations

import importlib
import json
import struct
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4server import customparts, dtomodel, handlers, items, repair_protocol
from rf4state import accounts, dbutil, partoverride, wear

ROOT = Path(__file__).resolve().parents[1]
BLANK_CUSTOM = "custom_blank_9500"      # 950kg 通用杆胚
BLANK_SMALL = "custom_blank_030"        # 3kg 通用杆胚


def load_rod_element() -> bytes:
    """官服 4/5 模板里的鱼竿元素（tele_10012_tl16）。"""
    raw = json.load(open(ROOT / "data" / "templates" / "full.json",
                         encoding="utf-8"))["templates"]["4/5"]
    data = bytes.fromhex(raw["payload"])
    lay = items.layouts()
    count = struct.unpack_from("<H", data, 4)[0]
    pos = 6
    for _ in range(count):
        _kind, value, pos = dtomodel.decode_value(lay, data, pos)
        if isinstance(value, dict) and value["type"] == items.ROD_TYPE:
            fields = {k: v for k, v in value["fields"].items() if k != "_off"}
            return (b"\x01" + struct.pack("<I", value["type"])
                    + dtomodel.encode_body(lay, value["type"], fields))
    raise AssertionError("模板里没有鱼竿元素")


def rod_fields(element: bytes) -> dict:
    lay = items.layouts()
    tid = struct.unpack_from("<I", element, 1)[0]
    fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    fields.pop("_off", None)
    return fields


def order_args(guid: bytes, rows, *, amount: int = 0,
               use_gold: bool = False) -> bytes:
    """按 repair_protocol.parse_order 的读序构造 21/4 订单。"""
    out = b"\x02\x00\x14" + b"\xff"
    out += b"\x01" + struct.pack("<I", 17510) + guid
    out += b"\x03\x03" + b"503" + struct.pack("<H", len(rows))
    for part_class, sid in rows:
        out += b"\x01" + struct.pack("<I", 17509) + bytes((part_class,))
        if sid is None:
            out += b"\xff"
        else:
            raw = sid.encode()
            out += bytes((len(raw),)) + raw
    out += b"\x01" if use_gold else b"\x00"
    out += struct.pack("<q", amount)
    return out


class RodBlankTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-rod-blank-")
        self.patches = []
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB",
                                      str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("rod-blank")
        accounts.set_money(self.uid, 10_000_000)
        self.raw = load_rod_element()
        self.guid = rod_fields(self.raw)["cahhdnicmbn"]
        self.host_sid = items.element_system_id(self.raw)
        self.oem_blank = items.bom_part_system_id(self.host_sid, 36)
        self.base = items.apply_strength(self.raw)

    def tearDown(self) -> None:
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def test_swap_blank_rewrites_rod_strength(self) -> None:
        """换杆胚后竿根强度 = 杆胚承重（客户端详情/力度条/断裂判定同源）。"""
        out = items.apply_part_overrides(
            self.base, {"rod.blank": BLANK_CUSTOM})
        self.assertIsNotNone(out)
        fields = rod_fields(out)
        self.assertAlmostEqual(fields["nlmnpekipjc"], 950.0, places=4)
        blank = fields["ajkflmejnih"]["fields"]
        self.assertEqual(blank["iofbjlaadfg"],
                         customparts.def_index(BLANK_CUSTOM))

    def test_swap_back_to_oem_keeps_purchased_strength(self) -> None:
        """换回原厂杆坯：官方杆坯没有强度表条目，保留竿的原厂强度。"""
        before = rod_fields(self.base)["nlmnpekipjc"]
        out = items.apply_part_overrides(
            self.base, {"rod.blank": self.oem_blank})
        self.assertIsNotNone(out)
        self.assertAlmostEqual(rod_fields(out)["nlmnpekipjc"],
                               float(before), places=4)

    def test_swap_points_element_at_variant_definition(self) -> None:
        """详情页读定义强度：换杆胚后元素定义下标指向「竿×杆胚」变体。"""
        out = items.apply_part_overrides(
            self.base, {"rod.blank": BLANK_CUSTOM})
        fields = rod_fields(out)
        vsid = customparts.variant_sid(self.host_sid, BLANK_CUSTOM)
        self.assertIsNotNone(vsid)
        expect = customparts.variant_defs()[vsid][0]
        self.assertEqual(fields["iofbjlaadfg"], expect)
        # 变体定义里的强度就是杆胚承重（客户端详情页读它）
        self.assertEqual(customparts.variant_defs()[vsid][1], 3)
        self.assertEqual(items.item_definition(vsid)[0], expect)

    def test_swap_back_restores_original_definition(self) -> None:
        out = items.apply_part_overrides(
            self.base, {"rod.blank": self.oem_blank})
        fields = rod_fields(out)
        self.assertEqual(fields["iofbjlaadfg"],
                         items.item_definition(self.host_sid)[0])

    def test_variant_host_still_finds_oem_bom_part(self) -> None:
        vsid = customparts.variant_sid(self.host_sid, BLANK_CUSTOM)
        self.assertEqual(items.bom_part_system_id(vsid, 36), self.oem_blank)

    def test_paid_swap_persists_override(self) -> None:
        paid = wear.repair_and_swap_paid(
            self.uid, self.guid, [], {"rod.blank": BLANK_CUSTOM},
            silver_cents=100, gold=0)
        self.assertTrue(paid)
        self.assertEqual(partoverride.load_cached(self.uid, self.guid),
                         {"rod.blank": BLANK_CUSTOM})

    def test_broken_rod_rejects_blank_swap(self) -> None:
        wear.break_rod_blank(self.uid, self.guid)
        with self.assertRaisesRegex(ValueError, "broken rod"):
            wear.repair_and_swap_paid(
                self.uid, self.guid, [], {"rod.blank": BLANK_SMALL},
                silver_cents=100, gold=0)

    def test_broken_rod_rejects_every_workshop_order(self) -> None:
        """断杆报废：连导环/手柄也不能再修，整根竿只能丢弃。"""
        wear.break_rod_blank(self.uid, self.guid)
        with self.assertRaisesRegex(ValueError, "broken rod"):
            wear.repair_and_swap_paid(
                self.uid, self.guid, ["rod.rings"], {},
                silver_cents=100, gold=0)
        with self.assertRaisesRegex(ValueError, "rod blanks"):
            wear.repair_paid(self.uid, self.guid, ["rod.blank"],
                             silver_cents=100, gold=0)

    def test_alternatives_only_list_custom_blanks(self) -> None:
        alts = items.part_alternatives(self.host_sid, 36, self.oem_blank)
        self.assertTrue(alts)
        self.assertTrue(all(sid.startswith("custom_blank_") for sid in alts))
        # 原厂件由 part_candidates 补「原件」，仍可换回
        cands = items.part_candidates(self.host_sid, 36, BLANK_CUSTOM)
        self.assertIn(self.oem_blank, cands)

    def _handlers(self, element: bytes, guid: bytes | None = None):
        obj = object.__new__(handlers.Handlers)
        guids = [self.guid if guid is None else guid]
        obj._repair_guids = lambda sess: guids
        obj._item_class_of = lambda sess, g: 3
        obj._element_for_guid = lambda sess, g, **kw: element
        sess = types.SimpleNamespace(userid=self.uid)
        return obj, sess

    def test_custom_shop_rod_workshop_is_locked(self) -> None:
        """自定义商店鱼竿：只有竿坯锁死，导环/手柄仍可修。"""
        self.assertTrue(items.is_custom_shop_rod("boatr_10222_850"))
        self.assertFalse(items.is_custom_shop_rod("tele_10012_tl16"))
        self.assertFalse(items.is_custom_shop_rod(BLANK_CUSTOM))
        guid = b"S" * 16
        element = items.build_element("boatr_10222_850", guid, keep_nested=True)
        self.assertIsNotNone(element)
        obj, sess = self._handlers(element, guid)
        # 竿坯订单被拒
        with self.assertRaisesRegex(handlers.RpcError, "竿坯不支持"):
            obj._repair_selection(sess, order_args(guid, [(36, BLANK_CUSTOM)]))
        # 导环维修（同型号 = 维修）放行
        _o, _e, repairs, swaps = obj._repair_selection(
            sess, order_args(guid, [(5, None)]))
        self.assertEqual([p["part"] for p in repairs], ["rod.rings"])
        self.assertEqual(swaps, [])

    def test_order_allows_blank_swap_when_intact(self) -> None:
        obj, sess = self._handlers(self.base)
        args = order_args(self.guid, [(36, BLANK_CUSTOM)])
        order, _element, repairs, swaps = obj._repair_selection(sess, args)
        self.assertEqual(repairs, [])
        self.assertEqual([(p["part"], sid) for p, sid in swaps],
                         [("rod.blank", BLANK_CUSTOM)])
        self.assertEqual(order.item_guid, self.guid)

    def test_order_rejects_blank_repair_when_intact(self) -> None:
        obj, sess = self._handlers(self.base)
        args = order_args(self.guid, [(36, self.oem_blank)])
        with self.assertRaisesRegex(handlers.RpcError, "杆胚不允许维修"):
            obj._repair_selection(sess, args)

    def test_order_rejects_anything_after_break(self) -> None:
        wear.break_rod_blank(self.uid, self.guid)
        obj, sess = self._handlers(self.base)
        for rows in ([(36, BLANK_CUSTOM)], [(5, None)]):
            with self.subTest(rows=rows), \
                    self.assertRaisesRegex(handlers.RpcError, "已折断"):
                obj._repair_selection(sess, order_args(self.guid, rows))


if __name__ == "__main__":
    unittest.main()
