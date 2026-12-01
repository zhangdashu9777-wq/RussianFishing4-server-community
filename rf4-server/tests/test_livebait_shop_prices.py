"""Approved livebait quotes, native packages, real payment and stock units."""
import importlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4server import items, stores
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory
from test_store_capture_import import parse_payload

ROOT = Path(__file__).resolve().parents[1]
FISH = ('bluegill_lf', 'gizshad_lf', 'redsunfish_lf')
# These are approved gold cents, independent of any other bait's current price.
PRICES = ((1, 6), (10, 59), (20, 118), (50, 285))


def args(store, item, price):
    out = bytearray(b'\x03\x00')
    for text in (store, item):
        raw = text.encode()
        out += bytes((0x14, len(raw))) + raw
    return px.REQUEST_PREFIX + out + b'\x11' + struct.pack('<q', price)


def offer(fish, size, price):
    sid = fish if size == 1 else f'box_{fish}_{size}'
    return sid, 0, price, 160000 if size == 1 else 16000


class LivebaitShopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='rf4-livebait-shop-')
        self.addCleanup(self.temp.cleanup)
        for path in (ROOT / 'rf4state').glob('*.py'):
            module = importlib.import_module('rf4state.' + path.stem)
            if hasattr(module, 'DB'):
                p = patch.object(module, 'DB', str(Path(self.temp.name) / 'accounts.db'))
                p.start()
                self.addCleanup(p.stop)
        self.addCleanup(dbutil.close_cached)
        self.uid = accounts.create('livebait-shop')
        # The stale 300-gold quote must fail for its price, not insufficient funds.
        accounts.set_gold(self.uid, 100000)
        accounts.set_money(self.uid, 1000000)
        inventory.clear(self.uid)
        self.h = Handlers(Templates())
        self.h._conn = Mock()
        # Notification timing and starter-bait preparation are outside this test.
        self.h._push_many = Mock()
        self.h._schedule_item_push = Mock()
        self.h._prepare_baits = Mock()
        self.sess = PlayerSession('offline-livebait', self.uid, 'Tester', 2)
        stores.restock_all()
        self.addCleanup(stores.restock_all)

    def wallet(self):
        return accounts.get_gold(self.uid), accounts.get_money(self.uid)

    def test_visible_offers_match_approved_prices_and_all_native_packages(self):
        configs = json.loads((ROOT / 'data/store_configs_all.json').read_text(encoding='utf-8'))
        # Ordinary map shops, not specialty brand stores with separate catalogs.
        shops = {row['store_id'] for row in configs['stores']
                 if row['kind'] == 0 and (row['store_id'].startswith(
                     ('fishing_store', 'fishingstore', 'fishstore'))
                     or row['store_id'] == 'level_004_fishingshop')}
        shops.add('fishingstore_001')  # Legacy map alias resolved by prefix.
        self.assertGreaterEqual(len(shops), 18)
        before = self.wallet()
        for shop in sorted(shops):
            first = stores.store_payload(shop)
            self.assertEqual(stores.store_payload(shop), first)
            rows = {row[0]: row for row in parse_payload(first)}
            for fish in FISH:
                for size, price in PRICES:
                    with self.subTest(store=shop, fish=fish, size=size):
                        expected = offer(fish, size, price)
                        self.assertEqual(rows.get(expected[0]), expected)
                        self.assertEqual(stores.purchase_row(shop, expected[0]), expected)
                        self.assertEqual(items.delivery_for(expected[0]), (fish, size))
        self.assertEqual(self.wallet(), before)
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_farm_configuration_matches_prices_without_expanding_brand_access(self):
        configs = json.loads((ROOT / 'data/store_configs_all.json').read_text(encoding='utf-8'))
        farms = {row['store_id'] for row in configs['stores']
                 if row['store_id'].startswith('farmstore')}
        self.assertGreaterEqual(len(farms), 2)
        for shop in sorted(farms):
            configured = {row[0]: tuple(row) for row in stores.resolve_store(shop)}
            visible = {row[0]: row for row in parse_payload(stores.store_payload(shop))}
            for fish in FISH:
                for size, price in PRICES[1:]:
                    with self.subTest(store=shop, fish=fish, size=size):
                        expected = offer(fish, size, price)
                        self.assertEqual(configured.get(expected[0]), expected)
                        self.assertEqual(stores.purchase_row('fishingstore_012', expected[0]), expected)
                        # The test branch farm whitelist excludes nature-brand
                        # bait. Align stored prices without changing this access
                        # policy; main currently exposes these farm packages.
                        self.assertNotIn(expected[0], visible)
                        self.assertIsNone(stores.purchase_row(shop, expected[0]))
                        before = self.wallet()
                        self.assertGreaterEqual(before[0], price)
                        before_inventory = inventory.list_items(self.uid)
                        key = stores.resolve_key(shop)
                        before_stock = stores.stock_of(key, expected[0], expected[3])
                        self.h.handle('22/3', args(shop, expected[0], price), self.sess)
                        self.assertEqual(self.wallet(), before)
                        self.assertEqual(inventory.list_items(self.uid), before_inventory)
                        self.assertEqual(stores.stock_of(key, expected[0], expected[3]), before_stock)

    def test_real_gold_purchase_delivers_independent_fish_and_restock_recovers(self):
        purchased = []
        for fish in FISH:
            for size, price in PRICES:
                with self.subTest(fish=fish, size=size):
                    sid, _silver, _gold, full = offer(fish, size, price)
                    before = self.wallet()
                    old_guids = {row['guid'] for row in inventory.list_items(self.uid)}
                    reply = self.h.handle('22/3', args('fishingstore_012', sid, price), self.sess)
                    self.assertEqual(reply[:5], b'\x01' + struct.pack('<I', 804))
                    self.assertEqual(self.wallet(), (before[0] - price, before[1]))
                    rows = inventory.list_items(self.uid)
                    added = [row for row in rows if row['guid'] not in old_guids]
                    self.assertEqual(len(rows), len(old_guids) + size)
                    self.assertEqual(len({row['guid'] for row in added}), size)
                    self.assertTrue(all(row['item_id'] == fish and row['count'] == 1 for row in added))
                    self.assertEqual(stores.stock_of('fishingstore_012', sid, full), full - 1)
                    self.assertEqual(stores.stock_of(stores.resolve_key('fishingstore_001'), sid, full), full - 1)
                    purchased.append((sid, full))
        self.assertEqual(len(purchased), 12)
        before_wallet = self.wallet()
        before_inventory = inventory.list_items(self.uid)
        self.assertEqual(stores.restock_all(), 12)
        for sid, full in purchased:
            self.assertEqual(stores.stock_of('fishingstore_012', sid, full), full)
        self.assertEqual(stores.restock_all(), 0)
        self.assertEqual(self.wallet(), before_wallet)
        self.assertEqual(inventory.list_items(self.uid), before_inventory)

    def test_old_gold_or_farm_silver_quotes_do_not_charge_or_consume_stock(self):
        invalid = []
        for fish in FISH:
            invalid.append(('22/3', 'fishingstore_012', fish, 30000, 160000))
            for size, price in PRICES:
                sid, _silver, _gold, full = offer(fish, size, price)
                invalid.append(('22/2', 'fishingstore_012', sid, price, full))
                if size != 1:
                    invalid.append(('22/2', 'farmstore_008', sid, 10000, full))
        for cmd, shop, sid, price, full in invalid:
            with self.subTest(cmd=cmd, store=shop, item=sid, price=price):
                before = self.wallet()
                self.assertGreaterEqual(before[0 if cmd == '22/3' else 1], price)
                before_inventory = inventory.list_items(self.uid)
                key = stores.resolve_key(shop)
                before_stock = stores.stock_of(key, sid, full)
                self.h.handle(cmd, args(shop, sid, price), self.sess)
                self.assertEqual(self.wallet(), before)
                self.assertEqual(inventory.list_items(self.uid), before_inventory)
                self.assertEqual(stores.stock_of(key, sid, full), before_stock)


if __name__ == '__main__':
    unittest.main()
