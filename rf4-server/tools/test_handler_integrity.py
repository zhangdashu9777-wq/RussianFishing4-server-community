"""Offline regressions for purchase validation and malformed requests.

Uses fresh SQLite databases; no game process or network connection is needed.
"""
from __future__ import annotations

import importlib
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rf4server.fixtureids import fixture_id
from rf4server import dtomodel, handlers, items, market, repair_protocol, stores
from rf4server.templates import Templates
from rf4state import accounts, corf, dbutil, inventory, rigs, skills as skill_state, wear


def purchase_args(store, item, total):
    parts = [b"\x03\x00"]
    for value in (store, item):
        raw = value.encode("utf-8")
        parts.append(bytes((0x14, len(raw))) + raw)
    return b"".join(parts) + b"\x11" + struct.pack("<q", total)


class HandlerIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4_integrity_")
        self.original_dbs = []
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.original_dbs.append((module, module.DB))
                module.DB = os.path.join(self.tmp.name, "accounts.db")
        self.uid = accounts.create("integrity")
        accounts.set_money(self.uid, 1_000_000)
        self.sess = handlers.PlayerSession("integrity", self.uid, "integrity", 2)
        self.h = handlers.Handlers(Templates())
        self.h._prepare_baits(self.sess)
        self.initial_inventory = [dict(row) for row in inventory.list_items(self.uid)]
        self.stock = dict(stores._STOCK)

    def tearDown(self):
        stores._STOCK.clear()
        stores._STOCK.update(self.stock)
        cache = getattr(dbutil._local, "conns", {})
        for key in list(cache):
            if key[0].startswith(self.tmp.name):
                cache.pop(key).close()
        for module, previous in self.original_dbs:
            module.DB = previous
        self.tmp.cleanup()

    def test_first_guid_after_fixed_int64_or_false(self):
        guid = bytes(range(16))
        self.assertEqual(handlers.first_arg_guid(
            b"\x02\x00\x11" + struct.pack("<q", 123456) + b"\x0c" + guid), guid)
        self.assertEqual(handlers.first_arg_guid(b"\x02\x00\x0f\x0c" + guid), guid)

    def test_truncated_repair_and_string_are_rejected(self):
        with self.assertRaises(ValueError):
            repair_protocol.parse_order(b"\x02\x00\x14")
        with self.assertRaises(handlers.RpcError):
            self.h.handle("21/4", b"\x02\x00\x14", self.sess)
        self.assertEqual(handlers.parse_typed_args(b"\x01\x00\x14\x05ab"), [])

    def test_purchase_rejects_client_discount_and_unknown_item(self):
        before = accounts.get_money(self.uid)
        for sid in ("bloodworm", "not_a_real_item"):
            self.h.handle("22/2", purchase_args("fishing_store_01", sid, 0), self.sess)
        self.assertEqual(accounts.get_money(self.uid), before)
        self.assertEqual([dict(row) for row in inventory.list_items(self.uid)], self.initial_inventory)

    def test_purchase_uses_catalog_price_and_respects_stock(self):
        sid = "bloodworm"
        row = next(r for r in stores.resolve_store("fishing_store_01") if r[0] == sid)
        price = int(row[1])
        before = accounts.get_money(self.uid)
        initial_count = sum(row["count"] for row in self.initial_inventory if row["item_id"] == sid)
        stores._STOCK[("fishing_store_01", sid)] = 1
        args = purchase_args("fishing_store_01", sid, price)
        self.h.handle("22/2", args, self.sess)
        got = [row for row in inventory.list_items(self.uid) if row["item_id"] == sid]
        self.assertEqual(len(got), 1)
        expected_count = initial_count + items.delivery_for(sid)[1]
        self.assertEqual(got[0]["count"], expected_count)
        self.h.handle("22/2", args, self.sess)
        self.assertEqual(accounts.get_money(self.uid), before - price)
        self.assertEqual(sum(row["count"] for row in inventory.list_items(self.uid)
                             if row["item_id"] == sid), expected_count)

    def test_silver_only_item_cannot_be_bought_with_zero_gold(self):
        self.h.handle("22/3", purchase_args("fishing_store_01", "bloodworm", 0), self.sess)
        self.assertEqual([dict(row) for row in inventory.list_items(self.uid)], self.initial_inventory)

    def test_lost_box_claim_does_not_grant_content(self):
        guid, _ = inventory.add_purchase(self.uid, "box_food_rice_50")
        args = b"\x02\x00\x0d" + struct.pack("<i", 0) + b"\x0c" + guid
        with patch.object(inventory, "try_consume", return_value=None, create=True), \
                patch.object(self.h, "_grant_items", return_value=(guid, 1)) as grant:
            self.h._use_item(self.sess, args)
        grant.assert_not_called()

    def test_open_box_rolls_back_when_delivery_fails(self):
        guid, _ = inventory.add_purchase(self.uid, "box_food_rice_50")
        args = b"\x02\x00\x0d" + struct.pack("<i", 0) + b"\x0c" + guid
        with patch.object(self.h, "_grant_items", side_effect=RuntimeError("delivery failure")):
            with self.assertRaises(RuntimeError):
                self.h._use_item(self.sess, args)
        self.assertIsNotNone(inventory.find_by_guid(self.uid, guid))

    def test_invalid_single_category_reset_preserves_points(self):
        skill_state.add_point(self.uid, 501, 1)
        before = skill_state.total_points(self.uid)
        self.h._reset_skill(self.sess, "5/3", b"\x00\x00")
        self.assertEqual(skill_state.total_points(self.uid), before)

    def test_insufficient_balance_preserves_damaged_gear(self):
        guid = fixture_id("REEL", 20)
        wear.tick(self.uid, guid, "reel.spool", wear.LIMITS["reel.spool"] * 0.1)
        before = wear.cond(self.uid, guid, "reel.spool")
        accounts.set_money(self.uid, 0)
        part = next(row for row in wear.repair_parts(self.h._element_for_guid(self.sess, guid))
                    if row["part"] == "reel.spool")
        native = {"type": 17510, "fields": {
            "mphhpeldcil": guid, "kifjgajijkb": {"name": "503", "items": [
                {"type": 17509, "fields": {
                    "nahhmhnnibl": items.item_definition(part["system_id"])[1],
                    "plimblkibon": part["system_id"],
                }}]}, "hljfpolpjeg": False, "obcephkkfhi": 11000,
        }}
        shop = b"workshop_19"
        args = (b"\x02\x00\x14" + bytes((len(shop),)) + shop
                + dtomodel.encode_value(items.layouts(), native) + b"\x00")
        with self.assertRaises(handlers.RpcError):
            self.h.handle("21/4", args, self.sess)
        self.assertAlmostEqual(wear.cond(self.uid, guid, "reel.spool"), before)
        self.assertEqual(accounts.get_money(self.uid), 0)

    def test_competing_purchases_cannot_exceed_stock_or_balance(self):
        sid = "bloodworm"
        price = int(next(r for r in stores.resolve_store("fishing_store_01")
                         if r[0] == sid)[1])
        args = purchase_args("fishing_store_01", sid, price)

        def buy(_):
            try:
                self.h.handle("22/2", args, self.sess)
            finally:
                cache = getattr(dbutil._local, "conns", {})
                for key in list(cache):
                    cache.pop(key).close()

        for stock, money in ((1, price * 10), (10, price)):
            inventory.clear(self.uid)
            stores._STOCK[("fishing_store_01", sid)] = stock
            accounts.set_money(self.uid, money)
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(buy, range(8)))
            rows = inventory.list_items(self.uid)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["count"], items.delivery_for(sid)[1])
            self.assertEqual(accounts.get_money(self.uid), money - price)
            self.assertEqual(stores._STOCK[("fishing_store_01", sid)], stock - 1)

    def test_unknown_or_discarded_component_cannot_be_mounted(self):
        rod, _ = inventory.add_purchase(self.uid, "tele_10112_4")
        template = next(iter(self.h._backpack_template_map()))
        inventory.discard_template(self.uid, template)
        for guid in (bytes.fromhex("dd" * 16), template):
            args = (b"\x05\x00\x0d" + struct.pack("<i", 0) + b"\x0c" + rod
                    + b"\x0d" + struct.pack("<i", 0) + b"\x0c" + guid
                    + b"\x0d" + struct.pack("<i", 350))
            self.h._rig_action(self.sess, "17/2", args)
            self.assertIsNone(rigs.load(self.uid, rod))

    def test_repeated_fish_guids_are_paid_once(self):
        guid = bytes.fromhex("ab" * 16)
        corf.remember_catch(self.uid, guid, "c.carp", 1000, 0.3, 2, "level_001_lake")
        before = accounts.get_money(self.uid)
        args = b"\x02\x00\x14\x0afmarket_01\x06\x02\x00" + guid + guid + b"\x00"
        self.h._market(self.sess, "20/2", args)
        cents = market.price_cents("level_001_lake", "c.carp", 1000)[0]
        self.assertEqual(accounts.get_money(self.uid), before + cents)
        self.assertIsNone(corf.pending(self.uid, guid))
        self.assertIsNone(corf.find(self.uid, guid))
        self.h._keep_fish(self.sess, b"\x02\x00\x0c" + bytes(16) + b"\x0c" + guid)
        self.assertIsNone(corf.find(self.uid, guid))

    def test_crafting_requires_real_tools_and_successful_material_claim(self):
        from tools.test_cook import build_args
        skill_state.set_progress(self.uid, 100.0, skill_state.COOK_CATEGORY)
        tool, _ = inventory.add_purchase(self.uid, "turka")
        material, _ = inventory.add_purchase(self.uid, "ff_ins_coffe", stackable=True, qty=5)
        args = build_args(tool, material)
        with patch.object(inventory, "try_consume_many", return_value=None):
            response = self.h._cook(self.sess, args)
        self.assertEqual(response[5], 0)
        self.assertFalse(any(row["item_id"] == "thermos_coffee"
                             for row in inventory.list_items(self.uid)))
        # A real GUID with a forged tool name must not pass inventory checks.
        response = self.h._cook(self.sess, build_args(material, material))
        self.assertEqual(response[5], 0)
        self.assertEqual(inventory.find_by_guid(self.uid, material)["count"], 5)


if __name__ == "__main__":
    unittest.main()
