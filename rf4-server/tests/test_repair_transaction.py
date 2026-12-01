"""Workshop payment and selected wear updates share one disposable transaction."""
import importlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, dbutil, wear


class RepairTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-repair-payment-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("repair-payment")
        self.guid = b"R" * 16
        accounts.set_money(self.uid, 50000)
        accounts.set_gold(self.uid, 12)

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def repair(self, parts=None, **kwargs):
        params = {"silver_cents": 15000, "gold": 3}
        params.update(kwargs)
        return wear.repair_paid(self.uid, self.guid,
                                ["reel.gear"] if parts is None else parts, **params)

    def damage(self):
        wear.break_gear(self.uid, self.guid, "reel.gear")
        wear.tick(self.uid, self.guid, "reel.oil", wear.LIMITS["reel.oil"] / 2)

    def test_silver_repair_only_resets_selected_part(self):
        self.damage()
        wear.tick(self.uid, b"X" * 16, "reel.gear", 20)
        self.assertTrue(self.repair())
        self.assertEqual(accounts.get_money(self.uid), 35000)
        self.assertEqual(accounts.get_gold(self.uid), 12)
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.gear"), 1)
        self.assertFalse(wear.is_broken(self.uid, self.guid, "reel.gear"))
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.oil"), .5)
        self.assertEqual(wear.used(self.uid, b"X" * 16, "reel.gear"), 20)

    def test_gold_repair_debits_only_gold_and_repairs_all_selected_parts(self):
        self.damage()
        self.assertTrue(self.repair(["reel.gear", "reel.oil"], use_gold=True))
        self.assertEqual(accounts.get_money(self.uid), 50000)
        self.assertEqual(accounts.get_gold(self.uid), 9)
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.gear"), 1)
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.oil"), 1)

    def test_insufficient_selected_currency_does_not_change_wear_or_other_wallet(self):
        self.damage()
        before = wear.snapshot(self.uid, self.guid)
        for use_gold, silver, gold in ((False, 50001, 1), (True, 1, 13)):
            with self.subTest(use_gold=use_gold):
                self.assertFalse(self.repair(["reel.gear", "reel.oil"],
                    silver_cents=silver, gold=gold, use_gold=use_gold))
                self.assertEqual(wear.snapshot(self.uid, self.guid), before)
                self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), (50000, 12))

    def test_exact_balance_is_allowed_without_overdraft(self):
        self.damage()
        accounts.set_money(self.uid, 15000)
        self.assertTrue(self.repair())
        self.assertEqual(accounts.get_money(self.uid), 0)
        self.assertFalse(self.repair(["reel.oil"]))
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.oil"), .5)

    def test_failure_on_second_part_rolls_back_first_part_and_payment(self):
        self.damage()
        before = wear.snapshot(self.uid, self.guid)
        with wear.conn() as c:
            c.execute("""CREATE TRIGGER reject_second_repair BEFORE UPDATE ON item_wear
                WHEN NEW.part='reel.oil' AND NEW.used=0
                BEGIN SELECT RAISE(ABORT, 'injected repair failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected repair failure"):
            self.repair(["reel.gear", "reel.oil"])
        self.assertEqual(wear.snapshot(self.uid, self.guid), before)
        self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), (50000, 12))

    def test_failure_in_gold_repair_rolls_back_gold_balance(self):
        self.damage()
        with wear.conn() as c:
            c.execute("""CREATE TRIGGER reject_repair BEFORE UPDATE ON item_wear
                BEGIN SELECT RAISE(ABORT, 'injected gold failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected gold failure"):
            self.repair(use_gold=True)
        self.assertEqual(accounts.get_gold(self.uid), 12)
        self.assertTrue(wear.is_broken(self.uid, self.guid, "reel.gear"))

    def test_cold_connections_reopen_without_locking_and_commit_survives_reconnect(self):
        self.damage()
        dbutil.close_cached()
        self.assertTrue(self.repair(["reel.gear", "reel.oil"]))
        dbutil.close_cached()
        self.assertEqual(accounts.get_money(self.uid), 35000)
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.gear"), 1)
        self.assertEqual(wear.cond(self.uid, self.guid, "reel.oil"), 1)

    def test_cold_wear_schema_is_created_before_payment(self):
        self.assertIsNone(accounts.conn().execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_wear'").fetchone())
        dbutil.close_cached()
        self.assertTrue(self.repair(["rod.rings"]))
        self.assertEqual(accounts.get_money(self.uid), 35000)
        self.assertEqual(wear.cond(self.uid, self.guid, "rod.rings"), 1)

    def test_missing_account_does_not_create_repair_state_even_at_zero_price(self):
        self.assertFalse(wear.repair_paid(self.uid + 1, self.guid, ["reel.gear"],
                                         silver_cents=0, gold=0))
        self.assertEqual(wear.snapshot(self.uid + 1, self.guid), {})

    def test_invalid_prices_parts_and_identity_leave_balance_and_wear_unchanged(self):
        self.damage()
        before = wear.snapshot(self.uid, self.guid)
        for prices in ({"silver_cents": -1}, {"gold": -1}, {"silver_cents": 1.5},
                       {"gold": True}, {"gold": 2**63}, {"use_gold": 1}):
            with self.subTest(prices=prices), self.assertRaises(ValueError):
                self.repair(**prices)
        for parts in ([], ["reel.invalid"], ["reel.gear", "reel.gear"], [None]):
            with self.subTest(parts=parts), self.assertRaises(ValueError):
                self.repair(parts)
        for guid in (b"short", b"\0" * 16):
            with self.subTest(guid=guid), self.assertRaises(ValueError):
                wear.repair_paid(self.uid, guid, ["reel.gear"], silver_cents=1, gold=1)
        self.assertEqual(accounts.get_money(self.uid), 50000)
        self.assertEqual(wear.snapshot(self.uid, self.guid), before)

    def test_separate_wallet_and_wear_databases_are_rejected(self):
        with patch.object(wear, "DB", str(Path(self.temp.name) / "separate.db")):
            with self.assertRaisesRegex(ValueError, "share one database"):
                self.repair()
        self.assertEqual(accounts.get_money(self.uid), 50000)

    def test_paid_transaction_cannot_restore_a_blank_even_in_a_mixed_order(self):
        wear.break_rod_blank(self.uid, self.guid)
        wear.tick(self.uid, self.guid, "rod.rings", wear.LIMITS["rod.rings"] / 4)
        before = wear.snapshot(self.uid, self.guid)
        for parts in (["rod.blank"], ["rod.rings", "rod.blank"]):
            with self.subTest(parts=parts), self.assertRaisesRegex(ValueError, "rod blanks"):
                self.repair(parts)
        self.assertEqual(wear.snapshot(self.uid, self.guid), before)
        self.assertEqual(accounts.get_money(self.uid), 50000)


if __name__ == "__main__":
    unittest.main()
