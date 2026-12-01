"""Golden Empire vodka prices and real purchase authorization in disposable saves.

XXIVA_bottle_vdka is the vodka in the supplied four-tier price table.
goldimp_bot[_g] herbal drinks and their native twelve-bottle kits are separate IDs.
"""
import importlib
from contextlib import ExitStack, redirect_stdout
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4server import dtomodel, items, pricetable, stores
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory
from tools import build_price_block as bpb, build_catalog_block as bcb
from tools import fill_liquor_prices as flp


ROOT = Path(__file__).resolve().parents[1]
# One bottle contains two portions. Both currencies are stored in cents.
VODKA_TIERS = (
    ("XXIVA_bottle_vdka", 2, 19920, 29),
    ("box_XXIVA_bottle_vdka_10", 20, 197208, 287),
    ("box_XXIVA_bottle_vdka_20", 40, 390432, 568),
    ("box_XXIVA_bottle_vdka_50", 100, 946200, 1378),
)
# Explicit user prices, 2026-11-16. No gold purchase was requested.
GIFT_PRICES = {"goldimp_bot_g": 88800, "goldimp_12pack_g": 108400}


class GoldEmpirePurchaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        dbutil.close_cached()
        scratch = tempfile.TemporaryDirectory(prefix="rf4-goldempire-purchase-")
        self.addCleanup(scratch.cleanup)
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.enterContext(patch.object(module, "DB", str(Path(scratch.name) / "accounts.db")))
        self.addCleanup(dbutil.close_cached)
        self.enterContext(patch.object(stores, "_STOCK", {}))
        self.uid = accounts.create("goldempire-prices", level=1)
        self.session = PlayerSession("goldempire-prices", self.uid, "prices", 1)
        self.handler = Handlers(self.templates)
        self.handler._conn = Mock()
        # Only outbound notifications are mocked; quote, wallet, inventory and
        # native purchase response construction use production code.
        for name in ("_push_many", "_push_wallet", "_schedule_item_push",
                     "_push_element_refresh", "_schedule_inventory_sync", "_schedule_rig_push"):
            setattr(self.handler, name, Mock())
        self.handler._prepare_baits(self.session)
        accounts.set_money(self.uid, 10_000_000)
        accounts.set_gold(self.uid, 100_000)

    def purchase(self, shop, sid, price, *, gold=False):
        arguments = px.encode_args([px.enc_string(shop), px.enc_string(sid), px.enc_long(price)], tail=0)
        reply = self.handler.handle("22/3" if gold else "22/2",
                                    px.REQUEST_PREFIX + arguments, self.session)
        self.assertEqual(reply[:5], px.enc_object(804, b""))
        fields, end = dtomodel.decode_body(items.layouts(), 804, reply, 5)
        self.assertEqual(end, len(reply))
        return fields

    def wallet(self):
        return accounts.get_money(self.uid), accounts.get_gold(self.uid)

    def rows(self):
        return [dict(row) for row in inventory.list_items(self.uid)]

    def portions(self, sid):
        return sum(row["count"] for row in inventory.list_items(self.uid) if row["item_id"] == sid)

    def test_four_tier_source_prices_match_client_block_and_food_shelves(self):
        source = next(row for row in flp.LIQUOR_ROWS if row[0] == "XXIVA_bottle_vdka")
        compiled = {row[0]: row for row in flp.rows_for(*source)}
        native = json.loads((ROOT / "data/item_defs.json").read_text("utf-8"))
        for sid, portions, silver, gold in VODKA_TIERS:
            with self.subTest(item=sid):
                self.assertIn(sid, native)
                self.assertEqual(compiled[sid][1:3], [silver, gold])
                self.assertEqual(pricetable.row(sid), (silver, gold, 1))
                self.assertEqual(items.delivery_for(sid), ("XXIVA_bottle_vdka", portions))
                for shop in ("foodstore_volhov", "food_store_02"):
                    self.assertEqual(stores.purchase_row(shop, sid)[1:3], (silver, gold))

    def test_silver_rpc_charges_each_tier_and_delivers_exact_portions(self):
        shop = "foodstore_volhov"
        key = stores.resolve_key(shop)
        for sid, portions, silver, _gold in VODKA_TIERS:
            with self.subTest(item=sid):
                before_money, before_gold = self.wallet()
                before_portions = self.portions("XXIVA_bottle_vdka")
                quote = stores.purchase_row(shop, sid)
                before_stock = stores.stock_of(key, sid, quote[3])
                result = self.purchase(shop, sid, silver)
                self.assertEqual(result["lpkikacogfe"], sid)
                self.assertEqual(self.wallet(), (before_money-silver, before_gold))
                self.assertEqual(self.portions("XXIVA_bottle_vdka")-before_portions, portions)
                self.assertEqual(stores.stock_of(key, sid, quote[3]), before_stock-1)

    def test_gold_rpc_preserves_existing_price_and_silver_balance(self):
        before_money, before_gold = self.wallet()
        result = self.purchase("foodstore_volhov", "XXIVA_bottle_vdka", 29, gold=True)
        self.assertEqual(result["lpkikacogfe"], "XXIVA_bottle_vdka")
        self.assertEqual(self.wallet(), (before_money, before_gold-29))
        self.assertEqual(self.portions("XXIVA_bottle_vdka"), 2)

    def test_brand_denial_in_both_currencies_preserves_wallet_items_and_stock(self):
        sid = "XXIVA_bottle_vdka"
        # A valid food-store quote cannot authorize a different branded shop.
        allowed = stores.purchase_row("foodstore_volhov", sid)
        self.assertEqual(allowed[1:3], (19920, 29))
        self.assertIsNone(stores.purchase_row("foodstore_garage", sid))
        for gold, price in ((False, 19920), (True, 29)):
            with self.subTest(gold=gold):
                before = self.wallet(), self.rows(), dict(stores._STOCK)
                result = self.purchase("foodstore_garage", sid, price, gold=gold)
                self.assertFalse(result["lpkikacogfe"])
                self.assertEqual((self.wallet(), self.rows(), stores._STOCK), before)

    def test_stale_silver_price_does_not_charge_or_deliver(self):
        before = self.wallet(), self.rows(), dict(stores._STOCK)
        result = self.purchase("foodstore_volhov", "XXIVA_bottle_vdka", 19919)
        self.assertFalse(result["lpkikacogfe"])
        self.assertEqual((self.wallet(), self.rows(), stores._STOCK), before)

    def test_insufficient_silver_keeps_stock_and_inventory(self):
        accounts.set_money(self.uid, 19919)
        before = self.wallet(), self.rows(), dict(stores._STOCK)
        result = self.purchase("foodstore_volhov", "XXIVA_bottle_vdka", 19920)
        self.assertFalse(result["lpkikacogfe"])
        self.assertEqual((self.wallet(), self.rows(), stores._STOCK), before)

    def test_confirmed_gift_prices_match_shelves_catalog_block_and_cache(self):
        shelves = json.loads((ROOT / "data/store_items.json").read_text("utf-8"))["stores"]
        meta = json.loads((ROOT / "data/datablocks/hashes.json").read_text("utf-8"))
        catalog = bpb.unpack_stream((ROOT / "data/datablocks/block2.bin").read_bytes())
        offsets = {sid: pos for _, sid, pos in bcb.scan(catalog)}
        generated_prices = {row[0]: row for row in bpb.liquor_rows(shelves)}
        for sid, price in GIFT_PRICES.items():
            with self.subTest(item=sid):
                self.assertEqual(generated_prices[sid], [sid, price, 0, 1])
                self.assertEqual(pricetable.row(sid), (price, 0, 1))
                self.assertEqual(catalog[offsets[sid]:offsets[sid]+3], bytes(3))
                self.assertEqual(struct.unpack_from("<i", catalog, offsets[sid]+3)[0], 0)
                for shop, rows in shelves.items():
                    for row in rows:
                        if row[0] == sid:
                            self.assertEqual(row[1:3], [price, 0], shop)
                for shop in flp.FOOD_SHELVES:
                    self.assertEqual(stores.purchase_row(shop, sid)[1:3], (price, 0))
        for index in (2, 3):
            stream = (ROOT / f"data/datablocks/block{index}.bin").read_bytes()
            digest = hashlib.sha1(stream).hexdigest()
            self.assertEqual(digest, meta["hashes"][index-1])
            self.assertEqual(digest, meta["blocks"][str(index)]["sha1"])
            cached = (ROOT / f"data/client_dat/c{index:04d}.dat").read_bytes()
            self.assertEqual(bpb.unshuffle(cached, digest), stream)

    def test_gift_single_bottle_purchase_delivers_two_portions(self):
        before_money, before_gold = self.wallet()
        reply = self.purchase("foodstore_volhov", "goldimp_bot_g", 88800)
        self.assertEqual(reply["lpkikacogfe"], "goldimp_bot_g")
        self.assertEqual(self.wallet(), (before_money-88800, before_gold))
        self.assertEqual(self.portions("goldimp_bot_g"), 2)

    def test_gift_twelve_bottle_purchase_and_native_unpack_deliver_24_portions_once(self):
        before_money, before_gold = self.wallet()
        reply = self.purchase("foodstore_volhov", "goldimp_12pack_g", 108400)
        self.assertEqual(reply["lpkikacogfe"], "goldimp_12pack_g")
        self.assertEqual(self.wallet(), (before_money-108400, before_gold))
        boxes = [row for row in self.rows() if row["item_id"] == "goldimp_12pack_g"]
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0]["count"], 1)
        self.assertEqual(self.portions("goldimp_bot_g"), 0)
        guid = bytes(boxes[0]["guid"])
        arguments = px.REQUEST_PREFIX + px.encode_args([
            bytes((px.T_INT32,)) + px.i32(0), b"\x0c" + guid], tail=0)
        self.handler.handle("4/8", arguments, self.session)
        bottles = [row for row in self.rows() if row["item_id"] == "goldimp_bot_g"]
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        self.assertEqual(len(bottles), 12)
        self.assertEqual([row["count"] for row in bottles], [2]*12)
        self.assertEqual(len({row["guid"] for row in bottles}), 12)
        before_replay = self.wallet(), self.rows()
        self.handler.handle("4/8", arguments, self.session)
        self.assertEqual((self.wallet(), self.rows()), before_replay)

    def test_gift_gold_currency_is_disabled_without_debit_or_delivery(self):
        for sid in GIFT_PRICES:
            with self.subTest(item=sid):
                before = self.wallet(), self.rows(), dict(stores._STOCK)
                reply = self.purchase("foodstore_volhov", sid, 0, gold=True)
                self.assertFalse(reply["lpkikacogfe"])
                self.assertEqual((self.wallet(), self.rows(), stores._STOCK), before)

    def test_confirmed_gift_price_updater_is_targeted_and_idempotent(self):
        sample = {"farmstore_002": [["goldimp_bot_g", 10000, 0, 1000],
                                    ["goldimp_12pack_g", 10000, 0, 1000],
                                    ["goldimp_bot", 19920, 29, 128618]]}
        self.assertEqual(flp.apply_gift_prices(sample), 2)
        self.assertEqual(flp.apply_gift_prices(sample), 0)
        self.assertEqual(sample["farmstore_002"], [["goldimp_bot_g", 88800, 0, 1000],
                                                  ["goldimp_12pack_g", 108400, 0, 1000],
                                                  ["goldimp_bot", 19920, 29, 128618]])

    def test_offline_builders_retain_all_rows_and_confirmed_gift_prices(self):
        """Run only data compilers; all outputs and metadata stay in a temp dir."""
        with tempfile.TemporaryDirectory(prefix="rf4-gift-build-") as scratch, ExitStack() as stack:
            folder = Path(scratch)
            meta = ROOT / "data/datablocks/hashes.json"
            target_meta = folder / "hashes.json"
            target_meta.write_bytes(meta.read_bytes())
            for module, name, value in (
                    (bpb, "TEMP_DIR", str(folder / "no-client-cache")),
                    (bcb.bpb, "TEMP_DIR", str(folder / "no-client-cache")),
                    (bpb, "OUT_DIR", str(folder)), (bpb, "OUT_BLOCK", str(folder / "block3.bin")),
                    (bpb, "OUT_HASHES", str(target_meta)),
                    (bcb, "OUT_DIR", str(folder)), (bcb, "OUT_BLOCK", str(folder / "block2.bin")),
                    (bcb, "HASHES_PATH", str(target_meta))):
                stack.enter_context(patch.object(module, name, value))
            stack.enter_context(patch.object(sys, "argv", ["offline-data-builder"]))
            stack.enter_context(redirect_stdout(io.StringIO()))
            for _ in range(2):
                self.assertEqual(bpb.main(), 0)
                self.assertEqual(bcb.main(), 0)
                prices = bpb.parse_table(bpb.unpack_stream((folder / "block3.bin").read_bytes()))[1]
                expected_prices = bpb.parse_table(bpb.unpack_stream(
                    (ROOT / "data/datablocks/block3.bin").read_bytes()))[1]
                self.assertEqual(Counter(map(tuple, prices)), Counter(map(tuple, expected_prices)))
                for sid in GIFT_PRICES:
                    self.assertEqual(sum(row[0] == sid for row in prices), 1)
                rebuilt = bpb.unpack_stream((folder / "block2.bin").read_bytes())
                packaged = bpb.unpack_stream((ROOT / "data/datablocks/block2.bin").read_bytes())
                def catalog_rows(raw):
                    return {sid: raw[pos:pos+bcb.TAIL_LEN] for _, sid, pos in bcb.scan(raw)}
                self.assertEqual(catalog_rows(rebuilt), catalog_rows(packaged))
                self.assertEqual(len(bcb.scan(rebuilt)), len(catalog_rows(rebuilt)))
                rebuilt_meta = json.loads(target_meta.read_text("utf-8"))
                source_meta = json.loads(meta.read_text("utf-8"))
                for index in (1, 5, 6):
                    self.assertEqual(rebuilt_meta["hashes"][index-1], source_meta["hashes"][index-1])
                    self.assertEqual(rebuilt_meta["blocks"][str(index)], source_meta["blocks"][str(index)])


if __name__ == "__main__":
    unittest.main()
