"""Line loss is bounded, persistent and atomic with wear."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from rf4state import dbutil, inventory, linebreak, wear


class LineBreakStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-line-break-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.redirects = [patch.object(module, "DB", self.db) for module in (inventory, wear)]
        for redirect in self.redirects:
            redirect.start()
        self.uid = 100001
        self.guid, _ = inventory.add_purchase(self.uid, "mono_15067", amount=100)
        wear.conn()
        self.uniform = patch.object(linebreak.random, "uniform", return_value=1.0)
        self.random = self.uniform.start()

    def tearDown(self):
        self.uniform.stop()
        dbutil.close_cached()
        for redirect in reversed(self.redirects):
            redirect.stop()
        self.temp.cleanup()

    def test_purchased_line_keeps_guid_and_degrades_existing_condition(self):
        wear.tick(self.uid, self.guid, "line", wear.LIMITS["line"] * .2)
        result = linebreak.apply(self.uid, self.guid, 100, 20.0)
        self.assertEqual((result["lost_m"], result["remaining_m"]), (20, 80))
        self.assertAlmostEqual(result["condition"], .64)
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 80)
        self.assertAlmostEqual(wear.used(self.uid, self.guid, "line"), wear.LIMITS["line"] * .36)
        self.assertFalse(wear.is_broken(self.uid, self.guid, "line"))
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ())
        self.assertIsNone(inventory.template_count(self.uid, self.guid))
        self.random.assert_called_once_with(.95, 1.05)

    def test_saved_remaining_length_wins_over_stale_callers_snapshot(self):
        linebreak.apply(self.uid, self.guid, 100, 20)
        result = linebreak.apply(self.uid, self.guid, 100, 20)
        self.assertEqual(result["remaining_m"], 60)
        self.assertAlmostEqual(result["condition"], .6)

    def test_template_loss_survives_reconnect_without_affecting_other_account(self):
        guid = b"T" * 16
        first = linebreak.apply(self.uid, guid, 120, 20)
        self.assertEqual(first["remaining_m"], 100)
        self.assertIsNone(inventory.template_count(self.uid + 1, guid))
        self.assertEqual(wear.cond(self.uid + 1, guid, "line"), 1.0)
        dbutil.close_cached()
        second = linebreak.apply(self.uid, guid, 120, 20)
        self.assertEqual(inventory.template_count(self.uid, guid), 80)
        self.assertAlmostEqual(second["condition"], 80 / 120)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))

    def test_jitter_both_directions_and_one_metre_remainder(self):
        with patch.object(linebreak.random, "uniform", return_value=.95):
            down = linebreak.apply(self.uid, b"D" * 16, 100, 20)
        with patch.object(linebreak.random, "uniform", return_value=1.05):
            up = linebreak.apply(self.uid, b"U" * 16, 100, 20)
        self.assertEqual(down["lost_m"], 19)
        self.assertEqual(up["lost_m"], 21)
        result = linebreak.apply(self.uid, self.guid, 100, 99)
        self.assertEqual(result["remaining_m"], 1)
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 1)
        self.assertAlmostEqual(result["condition"], .01)

    def test_invalid_unknown_or_tiny_distance_loses_at_least_one_metre(self):
        for i, distance in enumerate((None, float("nan"), float("inf"), -1, 0, 121,
                                      10 ** 1000, True, "10", .01)):
            with self.subTest(distance=distance):
                guid = (i + 1).to_bytes(16, "little")
                result = linebreak.apply(self.uid, guid, 100, distance)
                self.assertEqual((result["lost_m"], result["remaining_m"]), (1, 99))
                self.assertAlmostEqual(result["condition"], .99)

    def test_loss_clamps_to_remaining_and_never_replenishes_zero_length(self):
        inventory.set_count(self.uid, self.guid, 1)
        result = linebreak.apply(self.uid, self.guid, 1, 80)
        self.assertEqual(result, {"lost_m": 1, "remaining_m": 0, "condition": 0.0})
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 0)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ("line",))
        with self.assertRaises(ValueError):
            linebreak.apply(self.uid, self.guid, 100, 20)
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 0)
        template = b"Z" * 16
        linebreak.apply(self.uid, template, 1, 20)
        with self.assertRaises(ValueError):
            linebreak.apply(self.uid, template, 120, 20)
        self.assertEqual(inventory.template_count(self.uid, template), 0)

    def test_broken_exhausted_and_discarded_lines_are_not_repaired_or_restored(self):
        wear.break_gear(self.uid, self.guid, "line")
        with self.assertRaises(ValueError):
            linebreak.apply(self.uid, self.guid, 100, 20)
        self.assertTrue(wear.is_broken(self.uid, self.guid, "line"))
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 100)
        wear.repair_gear(self.uid, self.guid, "line")
        wear.tick(self.uid, self.guid, "line", wear.LIMITS["line"])
        with self.assertRaises(ValueError):
            linebreak.apply(self.uid, self.guid, 100, 20)
        template = b"D" * 16
        inventory.discard_template(self.uid, template)
        with self.assertRaises(ValueError):
            linebreak.apply(self.uid, template, 100, 20)
        self.assertIsNone(inventory.template_count(self.uid, template))

    def test_failed_wear_write_rolls_back_the_length_change(self):
        connection = inventory.conn()
        connection.execute("CREATE TEMP TRIGGER reject_wear BEFORE INSERT ON item_wear "
                           "BEGIN SELECT RAISE(ABORT, 'test wear failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            linebreak.apply(self.uid, self.guid, 100, 20)
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 100)
        self.assertEqual(wear.snapshot(self.uid, self.guid), {})
        with self.assertRaises(sqlite3.IntegrityError):
            linebreak.apply(self.uid, b"T" * 16, 120, 20)
        self.assertIsNone(inventory.template_count(self.uid, b"T" * 16))

    def test_outer_transaction_rollback_also_rolls_back_both_changes(self):
        connection = inventory.conn()
        with self.assertRaisesRegex(RuntimeError, "rollback outer"):
            with dbutil.write_transaction(connection):
                linebreak.apply(self.uid, self.guid, 100, 20)
                self.assertEqual(connection.execute("SELECT count FROM inventory WHERE guid=?",
                                                     (self.guid,)).fetchone()[0], 80)
                raise RuntimeError("rollback outer")
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 100)
        self.assertEqual(wear.snapshot(self.uid, self.guid), {})

    def test_first_wear_access_inside_outer_transaction_uses_same_connection(self):
        dbutil.close_cached()
        connection = inventory.conn()
        connection.execute("DROP TABLE item_wear")
        with self.assertRaisesRegex(RuntimeError, "rollback cold"):
            with dbutil.write_transaction(connection):
                with patch.object(wear, "conn", side_effect=AssertionError("second connection")):
                    result = linebreak.apply(self.uid, self.guid, 100, 20)
                self.assertEqual(result["remaining_m"], 80)
                raise RuntimeError("rollback cold")
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 100)
        self.assertEqual(wear.snapshot(self.uid, self.guid), {})

    def test_concurrent_losses_use_latest_length_and_wear_without_lost_updates(self):
        barrier = threading.Barrier(2)

        def lose():
            try:
                inventory.conn()
                wear.conn()
                barrier.wait(timeout=10)
                return linebreak.apply(self.uid, self.guid, 100, 20)
            finally:
                dbutil.close_cached()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: lose(), range(2)))
        self.assertEqual(sorted(r["remaining_m"] for r in results), [60, 80])
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 60)
        self.assertAlmostEqual(wear.cond(self.uid, self.guid, "line"), .6)

    def test_invalid_length_guid_or_split_databases_changes_nothing(self):
        for length in (0, -1, 1.5, True, 1 << 31):
            with self.subTest(length=length), self.assertRaises(ValueError):
                linebreak.apply(self.uid, self.guid, length, 20)
        for guid in (b"", bytes(16), b"x" * 15, "bad"):
            with self.subTest(guid=guid), self.assertRaises(ValueError):
                linebreak.apply(self.uid, guid, 100, 20)
        with patch.object(wear, "DB", str(Path(self.temp.name) / "other.db")), \
                self.assertRaises(ValueError):
            linebreak.apply(self.uid, self.guid, 100, 20)
        self.assertEqual(inventory.find_by_guid(self.uid, self.guid)["count"], 100)
        self.assertEqual(wear.snapshot(self.uid, self.guid), {})


if __name__ == "__main__":
    unittest.main()
