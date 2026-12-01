import concurrent.futures
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, dbutil, travel


class TravelStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(accounts, "DB", os.path.join(self.temp.name, "accounts.db"))
        self.db_patch.start()
        self.userid = accounts.create("travel-test")

    def tearDown(self):
        dbutil.close_cached()
        self.db_patch.stop()
        self.temp.cleanup()

    def last_place(self, userid=None):
        row = travel.conn().execute(
            "SELECT place FROM last_place WHERE userid=?",
            (self.userid if userid is None else userid,),
        ).fetchone()
        return row["place"] if row else None

    def parallel(self, action, count=24):
        def call(_):
            try:
                return action()
            finally:
                dbutil.close_cached()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(call, range(count)))

    def test_entry_charges_and_repeated_entry_does_not(self):
        first = travel.enter(self.userid, "lake", 1200)
        repeated = travel.enter(self.userid, "lake", 1200)
        self.assertTrue(first["allowed"])
        self.assertEqual((first["charged"], first["balance"]), (1200, 3800))
        self.assertEqual((repeated["charged"], repeated["reason"]), (0, "same_place"))
        self.assertEqual(self.last_place(), "lake")
        self.assertEqual(accounts.get_money(self.userid), 3800)

    def test_parallel_entry_charges_once(self):
        results = self.parallel(lambda: travel.enter(self.userid, "lake", 1200))
        self.assertTrue(all(r["allowed"] for r in results))
        self.assertEqual(sum(r["charged"] for r in results), 1200)
        self.assertEqual(accounts.get_money(self.userid), 3800)
        self.assertEqual(self.last_place(), "lake")

    def test_parallel_purchase_grants_and_charges_once(self):
        results = self.parallel(lambda: travel.purchase(self.userid, "lake", "permanent", 1600))
        self.assertTrue(all(r["allowed"] and r["owned"] for r in results))
        self.assertEqual(sum(r["charged"] for r in results), 1600)
        self.assertEqual(sum(r["reason"] == "purchased" for r in results), 1)
        self.assertEqual(accounts.get_money(self.userid), 3400)
        self.assertEqual(travel.ownership(self.userid, "lake"), {"permanent": True, "house": False})

    def test_insufficient_entry_does_not_change_place_or_rights(self):
        travel.enter(self.userid, "home", 0)
        before = travel.owned_places(self.userid)
        denied = travel.enter(self.userid, "lake", 5001)
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["reason"], "insufficient_funds")
        self.assertEqual(self.last_place(), "home")
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(travel.owned_places(self.userid), before)

    def test_insufficient_purchase_does_not_change_wallet_place_or_rights(self):
        travel.enter(self.userid, "home", 0)
        denied = travel.purchase(self.userid, "lake", "house", 5001)
        self.assertFalse(denied["allowed"])
        self.assertFalse(denied["owned"])
        self.assertEqual(denied["reason"], "insufficient_funds")
        self.assertEqual(self.last_place(), "home")
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(travel.owned_places(self.userid), {})

    def test_permanent_and_house_independently_grant_free_entry(self):
        for kind in ("permanent", "house"):
            with self.subTest(kind=kind):
                travel.purchase(self.userid, kind, kind, 100)
                result = travel.enter(self.userid, kind, 10000)
                self.assertEqual((result["allowed"], result["charged"], result["reason"]), (True, 0, "owned"))
                self.assertEqual(travel.ownership(self.userid, kind)[kind], True)
        self.assertEqual(accounts.get_money(self.userid), 4800)
        self.assertEqual(travel.owned_places(self.userid), {
            "house": {"permanent": False, "house": True},
            "permanent": {"permanent": True, "house": False},
        })

    def test_gold_purchase_does_not_debit_money_and_duplicate_currency_is_free(self):
        accounts.set_gold(self.userid, 70)
        result = travel.purchase(self.userid, "lake", "house", 60, "gold")
        self.assertEqual((result["charged"], result["balance"]), (60, 10))
        duplicate = travel.purchase(self.userid, "lake", "house", 4500, "money")
        self.assertEqual((duplicate["charged"], duplicate["reason"]), (0, "already_owned"))
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(accounts.get_gold(self.userid), 10)

    def test_insufficient_gold_does_not_use_silver(self):
        result = travel.purchase(self.userid, "lake", "house", 1, "gold")
        self.assertFalse(result["allowed"])
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(travel.owned_places(self.userid), {})

    def test_ownership_and_place_survive_connection_reopen(self):
        travel.purchase(self.userid, "lake", "house", 1000)
        travel.enter(self.userid, "lake", 500)
        dbutil.close_cached()
        self.assertEqual(travel.ownership(self.userid, "lake"), {"permanent": False, "house": True})
        self.assertEqual(self.last_place(), "lake")
        self.assertEqual(accounts.get_money(self.userid), 4000)

    def test_account_missing_cannot_enter_or_acquire_free_right(self):
        missing = self.userid + 100
        self.assertEqual(travel.enter(missing, "lake", 0)["reason"], "account_missing")
        self.assertEqual(travel.purchase(missing, "lake", "permanent", 0)["reason"], "account_missing")
        self.assertIsNone(self.last_place(missing))
        self.assertEqual(travel.owned_places(missing), {})

    def test_failed_place_write_rolls_back_debit(self):
        travel.enter(self.userid, "home", 0)
        with travel.conn() as c:
            c.execute("""CREATE TRIGGER reject_place BEFORE UPDATE ON last_place
                         BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            travel.enter(self.userid, "lake", 100)
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(self.last_place(), "home")

    def test_failed_ownership_write_rolls_back_debit(self):
        with travel.conn() as c:
            c.execute("""CREATE TRIGGER reject_ownership BEFORE INSERT ON travel_ownership
                         BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            travel.purchase(self.userid, "lake", "permanent", 100)
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(travel.owned_places(self.userid), {})

    def test_database_follows_accounts_db_without_places_override(self):
        travel.purchase(self.userid, "lake", "permanent", 100)
        with patch.object(accounts, "DB", os.path.join(self.temp.name, "second.db")):
            other = accounts.create("second")
            self.assertEqual(other, self.userid)
            self.assertEqual(travel.owned_places(other), {})
            travel.enter(other, "other", 200)
            self.assertEqual(accounts.get_money(other), 4800)
        self.assertEqual(accounts.get_money(self.userid), 4900)
        self.assertIsNone(self.last_place())
        self.assertTrue(travel.ownership(self.userid, "lake")["permanent"])

    def test_invalid_prices_kinds_and_currencies_fail_before_mutation(self):
        for price in (-1, 1.5, True, "10", 2 ** 63):
            with self.subTest(price=price):
                with self.assertRaises(ValueError):
                    travel.enter(self.userid, "lake", price)
                with self.assertRaises(ValueError):
                    travel.purchase(self.userid, "lake", "house", price)
        with self.assertRaises(ValueError):
            travel.purchase(self.userid, "lake", "unknown", 100)
        with self.assertRaises(ValueError):
            travel.purchase(self.userid, "lake", "house", 100, "unknown")
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(travel.owned_places(self.userid), {})
        self.assertIsNone(self.last_place())


if __name__ == "__main__":
    unittest.main()
