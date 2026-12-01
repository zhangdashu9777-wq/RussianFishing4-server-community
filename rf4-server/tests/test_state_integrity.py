"""Regression tests isolated from the bundled save: python -m unittest discover -s tests."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import struct
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from rf4server import craft, market
from rf4state import accounts, cafe, corf, dbutil, inventory, skills


class StateIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-state-test-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = [patch.object(module, "DB", self.db)
                        for module in (accounts, cafe, corf, inventory, skills)]
        for p in self.patches:
            p.start()
        self.uid = accounts.create("tester")
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def parallel(self, callback, n=16):
        def run(i):
            try:
                return callback(i)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(run, range(n)))

    def test_money_read_preserves_real_500_balance(self):
        self.assertEqual(accounts.get_money(self.uid), 5000)
        accounts.set_money(self.uid, 500)
        self.assertEqual(accounts.get_money(self.uid), 500)
        self.assertEqual(accounts.get_money(self.uid), 500)
        self.assertEqual(accounts.get_money(-123), 0)

    def test_legacy_default_does_not_change_new_account_grant(self):
        # The shipped database can still have DEFAULT 500 in its table schema.
        old_db = str(Path(self.temp.name) / "old.db")
        with sqlite3.connect(old_db) as c:
            c.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, userid INTEGER UNIQUE, "
                      "name TEXT UNIQUE NOT NULL, level INTEGER DEFAULT 2, exp INTEGER DEFAULT 0, "
                      "money INTEGER DEFAULT 500, created_at INTEGER, last_login INTEGER, steam_id TEXT)")
        c.close()
        with patch.object(accounts, "DB", old_db):
            uid = accounts.create("new-on-old-schema")
            self.assertEqual(accounts.get_money(uid), 5000)

    def test_parallel_create_has_unique_ids_and_same_name_is_idempotent(self):
        ids = self.parallel(lambda i: accounts.create("player-" + str(i)))
        self.assertEqual(len(set(ids)), len(ids))
        shared = self.parallel(lambda _: accounts.create("shared"))
        self.assertEqual(len(set(shared)), 1)

    def test_parallel_debits_never_overspend(self):
        accounts.set_money(self.uid, 500)
        results = self.parallel(lambda _: accounts.try_debit(self.uid, 150))
        self.assertEqual(sum(results), 3)
        self.assertEqual(accounts.get_money(self.uid), 50)
        self.assertFalse(accounts.try_debit(-123, 0))
        with self.assertRaises(ValueError):
            accounts.try_debit(self.uid, -1)

    def test_parallel_credits_do_not_lose_updates(self):
        accounts.set_money(self.uid, 0)
        self.parallel(lambda _: accounts.credit(self.uid, 10))
        self.assertEqual(accounts.get_money(self.uid), 160)

    def test_purchase_debits_and_adds_atomically(self):
        accounts.set_money(self.uid, 500)
        result = self.parallel(lambda _: inventory.purchase(self.uid, "bait", 150, qty=3))
        self.assertEqual(sum(r is not None for r in result), 3)
        self.assertEqual(accounts.get_money(self.uid), 50)
        rows = inventory.list_items(self.uid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 9)

    def test_purchase_gold_and_independent_line_lengths(self):
        accounts.set_gold(self.uid, 10)
        rows = inventory.purchase(self.uid, "line", 3, qty=2,
                                  amount=100, stackable=False, currency="gold")
        self.assertEqual(accounts.get_gold(self.uid), 7)
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.assertEqual([n for _, n in rows], [100, 100])
        self.assertNotEqual(rows[0][0], rows[1][0])

    def test_purchase_rolls_back_partial_delivery_and_charge(self):
        original = inventory.add_purchase
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected delivery failure")
            return original(*args, **kwargs)
        with patch.object(inventory, "add_purchase", side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                inventory.purchase(self.uid, "rod", 200, qty=2, stackable=False)
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_nested_inventory_write_does_not_commit_outer_transaction(self):
        with self.assertRaises(RuntimeError):
            with dbutil.write_transaction(inventory.conn()):
                inventory.add_purchase(self.uid, "bait", stackable=True, qty=5)
                raise RuntimeError("cancel")
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_full_consume_cannot_overdraw_or_double_claim(self):
        guid, _ = inventory.add_purchase(self.uid, "bait", stackable=True, qty=5)
        self.assertIsNone(inventory.try_consume(self.uid, guid, 6))
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 5)
        results = self.parallel(lambda _: inventory.try_consume(self.uid, guid, 1))
        self.assertEqual(sum(r is not None for r in results), 5)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))

    def test_recipe_consumption_is_atomic_and_checks_aggregate_requirements(self):
        a, _ = inventory.add_purchase(self.uid, "material-a", qty=4)
        b, _ = inventory.add_purchase(self.uid, "material-b", qty=2)
        self.assertIsNone(inventory.try_consume_many(self.uid, {a: 1, b: 3}))
        self.assertEqual(inventory.find_by_guid(self.uid, a)["count"], 4)
        results = self.parallel(lambda _: inventory.try_consume_many(self.uid, {a: 2, b: 1}))
        self.assertEqual(sum(r is not None for r in results), 2)
        self.assertIsNone(inventory.find_by_guid(self.uid, a))
        self.assertIsNone(inventory.find_by_guid(self.uid, b))

    def test_different_feed_recipes_are_not_overwritten(self):
        parts_a = {"base": ["corn"], "adds": [], "aroma": []}
        parts_b = {"base": ["wheat"], "adds": [], "aroma": []}
        a = inventory.add_stacked(self.uid, "feed", 10, 60, parts=parts_a)[0][0]
        b = inventory.add_stacked(self.uid, "feed", 20, 60, parts=parts_b)[0][0]
        self.assertNotEqual(a, b)
        self.assertEqual(inventory.find_by_guid(self.uid, a)["count"], 10)
        self.assertEqual(inventory.get_parts(self.uid, a), parts_a)
        self.assertEqual(inventory.get_parts(self.uid, b), parts_b)
        again = inventory.add_stacked(self.uid, "feed", 5, 60, parts=parts_a)
        self.assertEqual(again, [(a, 15, 5)])

    def test_oversized_stacks_keep_original_recipe_when_split(self):
        parts_a, parts_b = {"base": ["corn"]}, {"base": ["wheat"]}
        inventory.add_purchase(self.uid, "feed", qty=130, parts=parts_a)
        inventory.add_stacked(self.uid, "feed", 10, 60, parts=parts_b)
        quantities = {"corn": 0, "wheat": 0}
        for row in inventory.list_items(self.uid):
            self.assertLessEqual(row["count"], 60)
            recipe = inventory.get_parts(self.uid, row["guid"])
            quantities[recipe["base"][0]] += row["count"]
        self.assertEqual(quantities, {"corn": 130, "wheat": 10})

    def test_split_and_merge_preserve_metadata_and_separate_recipes(self):
        a, _ = inventory.add_purchase(self.uid, "feed", qty=3, parts={"base": ["a"]})
        inventory.set_maker(self.uid, a, "tester")
        inventory.set_favorite(self.uid, a, True)
        inventory.set_strength(self.uid, a, 12.5)
        b = inventory.split_one(self.uid, a)
        self.assertEqual(inventory.get_parts(self.uid, b), {"base": ["a"]})
        self.assertEqual(inventory.maker_by_guid(b), "tester")
        self.assertTrue(inventory.favorite(self.uid, b))
        self.assertEqual(inventory.strength_by_guid(b), 12.5)
        other, _ = inventory.add_purchase(self.uid, "feed", parts={"base": ["b"]})
        self.assertIsNone(inventory.merge_one(self.uid, other))
        self.assertEqual(inventory.merge_one(self.uid, b), a)
        self.assertIsNone(inventory.get_parts(self.uid, b))
        self.assertIsNone(inventory.maker_by_guid(b))

    def test_consumption_removes_all_owned_metadata(self):
        guid, _ = inventory.add_purchase(self.uid, "lure", parts={"base": []})
        inventory.set_maker(self.uid, guid, "tester")
        inventory.set_strength(self.uid, guid, 10)
        inventory.set_favorite(self.uid, guid, True)
        inventory.set_leader_mats(self.uid, guid, [{"item": "line"}])
        inventory.set_lure_hook(self.uid, guid, 1, uuid.uuid4().bytes, "hook")
        self.assertEqual(inventory.try_consume(self.uid, guid), 0)
        self.assertIsNone(inventory.get_parts(self.uid, guid))
        self.assertIsNone(inventory.strength_by_guid(guid))
        self.assertIsNone(inventory.maker_by_guid(guid))
        self.assertIsNone(inventory.favorite(self.uid, guid))
        self.assertIsNone(inventory.leader_mats_by_guid(guid))
        self.assertEqual(inventory.lure_hooks(self.uid, guid), [])

    def test_skill_progress_keeps_concurrent_gains(self):
        skills.set_progress(self.uid, 0, skills.COOK_CATEGORY)
        self.parallel(lambda _: skills.add_progress(self.uid, 5, skills.COOK_CATEGORY))
        self.assertEqual(skills.get_progress(self.uid, skills.COOK_CATEGORY), 80)

    def test_pending_catch_can_only_be_taken_once(self):
        guid = uuid.uuid4().bytes
        corf.remember_catch(self.uid, guid, "fish", 1000, 0.5)
        results = self.parallel(lambda _: corf.take_pending(self.uid, guid))
        self.assertEqual(sum(r is not None for r in results), 1)

    def test_duplicate_corf_add_does_not_replace_fish(self):
        guid = uuid.uuid4().bytes
        self.assertTrue(corf.add(self.uid, guid, "fish", 1000, 0.5))
        self.assertFalse(corf.add(self.uid, guid, "other", 9999, 0.8))
        self.assertEqual(corf.find(self.uid, guid)["system_id"], "fish")

    def test_same_fish_can_only_be_sold_once_across_clients(self):
        guid = uuid.uuid4().bytes
        corf.add(self.uid, guid, "fish", 1000, 0.5)
        corf.remember_catch(self.uid, guid, "fish", 1000, 0.5)
        results = self.parallel(lambda _: corf.sell(self.uid, [guid], lambda f: 12))
        self.assertEqual(sum(r[0][2] == "ok" for r in results), 1)
        self.assertEqual(accounts.get_money(self.uid), 6200)
        self.assertIsNone(corf.find(self.uid, guid))
        self.assertIsNone(corf.pending(self.uid, guid))

    def test_keep_pending_normalizes_once_and_cannot_revive_sold_fish(self):
        guid = uuid.uuid4().bytes
        corf.remember_catch(self.uid, guid, "fish", 1000, 0.5)
        def normalize(row):
            row["rarity"] = 2
            row["fish_size"] = 3
            return row
        row = corf.keep_pending(self.uid, guid, normalize)
        self.assertEqual((row["rarity"], row["fish_size"]), (2, 3))
        self.assertIsNone(corf.pending(self.uid, guid))
        self.assertEqual(corf.keep_pending(self.uid, guid), row)
        corf.sell(self.uid, [guid], lambda f: 5)
        self.assertIsNone(corf.keep_pending(self.uid, guid, normalize))
        self.assertIsNone(corf.find(self.uid, guid))

    def test_concurrent_keep_and_sell_do_not_resurrect_fish(self):
        guid = uuid.uuid4().bytes
        corf.remember_catch(self.uid, guid, "fish", 1000, 0.5)
        def act(i):
            return (corf.keep_pending(self.uid, guid) if i % 2
                    else corf.sell(self.uid, [guid], lambda f: 5))
        self.parallel(act)
        self.assertIsNone(corf.pending(self.uid, guid))
        self.assertIsNone(corf.find(self.uid, guid))
        self.assertEqual(accounts.get_money(self.uid), 5500)

    def test_pending_fish_sale_and_price_failure(self):
        a, b = uuid.uuid4().bytes, uuid.uuid4().bytes
        corf.remember_catch(self.uid, a, "fish", 1000, 0.5)
        corf.add(self.uid, b, "unknown", 1000, 0.5)
        rows = corf.sell(self.uid, [a, a, b], lambda f: 5 if f["system_id"] == "fish" else None)
        self.assertEqual(rows, [(a, 5, "ok"), (a, 0, "not_found"), (b, 0, "no_price")])
        self.assertEqual(accounts.get_money(self.uid), 5500)
        self.assertIsNotNone(corf.find(self.uid, b))

    def test_sale_price_error_rolls_back_all_fish(self):
        a, b = uuid.uuid4().bytes, uuid.uuid4().bytes
        corf.add(self.uid, a, "fish", 1000, 0.5)
        corf.add(self.uid, b, "fish", 1000, 0.5)
        def price(fish):
            if fish["guid"] == b:
                raise RuntimeError("injected pricing failure")
            return 5
        with self.assertRaises(RuntimeError):
            corf.sell(self.uid, [a, b], price)
        self.assertEqual(corf.count(self.uid), 2)
        self.assertEqual(accounts.get_money(self.uid), 5000)

    def cafe_order(self):
        guid = uuid.uuid4().bytes
        offer = {"guid": uuid.uuid4().bytes, "place": "lake", "species": "fish",
                 "grade": 2, "weight_g": 1000, "count": 1, "reward_cents": 800,
                 "expires_at": int(time.time()) + 10000, "created_at": int(time.time())}
        with cafe.conn() as c:
            cafe._insert(c, self.uid, "lake", offer)
        corf.add(self.uid, guid, "fish", 1000, 0.5, place="lake")
        return offer, guid

    def test_same_cafe_order_can_only_pay_once(self):
        offer, fish = self.cafe_order()
        with patch.object(cafe, "deliver_reward_cents", return_value=800), \
                patch.object(cafe, "make_offer", return_value=None):
            results = self.parallel(lambda _: cafe.deliver(self.uid, "lake", offer["guid"], [fish]))
        self.assertEqual(sum(r["status"] == "ok" for r in results), 1)
        self.assertEqual(accounts.get_money(self.uid), 5800)
        self.assertIsNone(corf.find(self.uid, fish))
        self.assertIsNone(cafe.find_offer(self.uid, offer["guid"]))

    def test_cafe_wrong_place_and_duplicate_fish_leave_state_unchanged(self):
        offer, fish = self.cafe_order()
        self.assertEqual(cafe.deliver(self.uid, "other", offer["guid"], [fish])["status"], "no_offer")
        self.assertEqual(cafe.deliver(self.uid, "lake", offer["guid"], [fish, fish])["status"], "bad_fish")
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.assertIsNotNone(corf.find(self.uid, fish))
        self.assertIsNotNone(cafe.find_offer(self.uid, offer["guid"]))

    def test_cafe_replacement_failure_rolls_back_fish_reward_and_order(self):
        offer, fish = self.cafe_order()
        with patch.object(cafe, "deliver_reward_cents", return_value=800), \
                patch.object(cafe, "make_offer", side_effect=RuntimeError("injected refresh failure")):
            with self.assertRaises(RuntimeError):
                cafe.deliver(self.uid, "lake", offer["guid"], [fish])
        self.assertEqual(accounts.get_money(self.uid), 5000)
        self.assertIsNotNone(corf.find(self.uid, fish))
        self.assertIsNotNone(cafe.find_offer(self.uid, offer["guid"]))

    def test_concurrent_cafe_requests_do_not_create_extra_orders(self):
        def make(place, grade):
            return {"guid": uuid.uuid4().bytes, "place": place, "species": "fish",
                    "grade": grade, "weight_g": 1000, "count": 1, "reward_cents": 100,
                    "expires_at": int(time.time()) + 10000, "created_at": int(time.time())}
        with patch.object(cafe, "make_offer", side_effect=make):
            results = self.parallel(lambda _: cafe.ensure_offers(self.uid, "lake"))
            self.assertTrue(all(len(r) == 10 for r in results))
            self.assertEqual(len(cafe.list_offers(self.uid, "lake")), 10)
            self.assertIsNone(cafe.refresh_offer(self.uid, "lake", uuid.uuid4().bytes))
            self.assertEqual(len(cafe.list_offers(self.uid, "lake")), 10)


class RequestIntegrityTests(unittest.TestCase):
    @staticmethod
    def craft_request():
        def s(value):
            b = value.encode()
            return bytes([len(b)]) + b
        def arr(slot):
            return (b'\x03\x0211\x01\x00\x01' + struct.pack("<I", 9)
                    + s(slot) + bytes(range(16)) + s("item"))
        return (b"\x01\x00\x01" + struct.pack("<I", 8) + s("recipe")
                + arr("tool") + arr("material") + b"\x00\xff\xff"
                + struct.pack("<i", 0) + b"\x00")

    def test_craft_valid_request_and_every_truncated_prefix(self):
        args = self.craft_request()
        self.assertEqual(craft.parse_request(args)["recipe"], "recipe")
        self.assertEqual(craft.parse_request(args[:-1])["recipe"], "recipe")
        for end in range(len(args) - 1):
            self.assertIsNone(craft.parse_request(args[:end]), end)

    def test_craft_rejects_bad_array_header_and_count(self):
        args = self.craft_request()
        self.assertIsNone(craft.parse_request(args.replace(b'\x03\x0211', b'\x03\x0299', 1)))
        self.assertIsNone(craft.parse_request(args.replace(b'\x03\x0211\x01\x00',
                                                         b'\x03\x0211\x02\x00', 1)))

    def test_market_rejects_partial_guid_arrays_without_partial_sale(self):
        args = b"\x02\x00\x14\x04shop\x06\x02\x00" + bytes(range(16)) * 2 + b"\x00"
        self.assertEqual(market.parse_request(args), ("shop", [bytes(range(16))] * 2))
        for end in range(len(args)):
            self.assertEqual(market.parse_request(args[:end]), ("", []), end)

    def test_market_retains_legacy_double_zero_terminator(self):
        args = b"\x02\x00\x14\x0e" + b"fishmarket_012" + b"\x06" + bytes(4)
        self.assertEqual(market.parse_request(args), ("fishmarket_012", []))


if __name__ == "__main__":
    unittest.main()
