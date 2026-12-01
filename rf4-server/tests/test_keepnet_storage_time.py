"""Catch age and ordering regressions using disposable SQLite saves only."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rf4state import corf, dbutil


class KeepnetStorageTimeTests(unittest.TestCase):
    NOW = 1_700_000_500.0
    CAUGHT = 1_700_000_000.0

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-keepnet-time-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.db_patch = patch.object(corf, "DB", self.db)
        self.clock_patch = patch("rf4state.corf.time.time", return_value=self.NOW)
        self.db_patch.start()
        self.clock = self.clock_patch.start()
        self.uid = 123

    def tearDown(self):
        dbutil.close_cached()
        self.clock_patch.stop()
        self.db_patch.stop()
        self.temp.cleanup()

    @staticmethod
    def guid(n):
        return bytes([n]) * 16

    def remember(self, n, caught_at):
        corf.remember_catch(self.uid, self.guid(n), "c.carp", 1000, 0.3,
                            caught_at=caught_at)

    def order(self, newest_first=True):
        return [row["guid"][0] for row in corf.list_all(self.uid, newest_first)]

    def test_same_second_reverse_keep_order_uses_actual_catch_time(self):
        self.remember(1, self.CAUGHT + 0.125)
        self.remember(2, self.CAUGHT + 0.875)
        corf.keep_pending(self.uid, self.guid(2))
        corf.keep_pending(self.uid, self.guid(1))

        self.assertEqual(self.order(), [2, 1])
        self.assertEqual(self.order(False), [1, 2])
        self.assertEqual(corf.find(self.uid, self.guid(1))["caught_at"],
                         self.CAUGHT + 0.125)

    def test_failed_reply_keeps_fish_pending_for_retry(self):
        self.remember(1, self.CAUGHT)
        guid = self.guid(1)

        def fail_reply(row):
            raise ValueError("invalid fish DTO")

        with self.assertRaisesRegex(ValueError, "invalid fish DTO"):
            corf.keep_pending(self.uid, guid, prepare=fail_reply)
        self.assertIsNone(corf.find(self.uid, guid))
        self.assertIsNotNone(corf.pending(self.uid, guid))
        self.assertEqual(corf.keep_pending(self.uid, guid)["guid"], guid)

    def test_default_capture_preserves_subsecond_time(self):
        self.clock.return_value = self.NOW + 0.375
        corf.remember_catch(self.uid, self.guid(1), "c.carp", 1000, 0.3)
        self.assertEqual(corf.pending(self.uid, self.guid(1))["caught_at"],
                         self.NOW + 0.375)
        self.clock.return_value = self.NOW + 50
        kept = corf.keep_pending(self.uid, self.guid(1))
        self.assertEqual(kept["caught_at"], self.NOW + 0.375)
        self.assertEqual(corf.keep_pending(self.uid, self.guid(1)), kept)

    def test_duplicate_catch_preserves_original_time_and_attributes(self):
        corf.remember_catch(self.uid, self.guid(1), "c.carp", 1000, 0.3,
                            fish_size=2, place="lake", bait="worm", rarity=1,
                            caught_at=self.CAUGHT + 0.125)
        original = corf.pending(self.uid, self.guid(1))
        self.clock.return_value += 100
        corf.remember_catch(self.uid, self.guid(1), "pike", 9000, 0.9,
                            fish_size=4, place="river", bait="spinner", rarity=2)
        self.assertEqual(corf.pending(self.uid, self.guid(1)), original)

    def test_duplicate_catch_after_keep_does_not_create_new_pending_row(self):
        self.remember(1, self.CAUGHT + 0.625)
        original = corf.keep_pending(self.uid, self.guid(1))
        corf.remember_catch(self.uid, self.guid(1), "pike", 9000, 0.9)
        self.assertIsNone(corf.pending(self.uid, self.guid(1)))
        self.assertEqual(corf.find(self.uid, self.guid(1)), original)

    def test_explicit_import_time_and_duplicate_add_preserve_age(self):
        caught = self.CAUGHT - 172800 + 0.625
        self.assertTrue(corf.add(self.uid, self.guid(1), "c.carp", 1000, 0.3,
                                 caught_at=caught))
        original = corf.find(self.uid, self.guid(1))
        self.assertEqual(original["caught_at"], caught)
        self.assertFalse(corf.add(self.uid, self.guid(1), "pike", 9000, 0.9,
                                  caught_at=self.NOW))
        self.assertEqual(corf.find(self.uid, self.guid(1)), original)

    def test_exact_time_ties_are_stable_across_reopen_and_insert_order(self):
        for n in (3, 1, 2):
            corf.add(self.uid, self.guid(n), "c.carp", 1000, 0.3,
                     caught_at=self.CAUGHT)
        self.assertEqual(self.order(), [1, 2, 3])
        self.assertEqual(self.order(False), [1, 2, 3])
        dbutil.close_cached()
        self.assertEqual(self.order(), [1, 2, 3])

    def test_old_integer_columns_accept_fractions_without_rebuilding_rows(self):
        c = sqlite3.connect(self.db)
        try:
            for table in ("corf", "catch_pending"):
                c.execute(f"""CREATE TABLE {table} (
                    userid INTEGER NOT NULL, guid BLOB NOT NULL,
                    system_id TEXT NOT NULL, weight_g INTEGER NOT NULL,
                    length_m REAL NOT NULL, fish_size INTEGER NOT NULL DEFAULT 0,
                    place TEXT, caught_at INTEGER NOT NULL,
                    PRIMARY KEY(userid, guid))""")
            c.execute("INSERT INTO corf VALUES(?,?,?,?,?,?,?,?)",
                      (self.uid, self.guid(1), "c.carp", 1000, 0.3, 2,
                       "lake", int(self.CAUGHT)))
            c.commit()
        finally:
            c.close()

        self.remember(2, self.CAUGHT + 0.625)
        corf.keep_pending(self.uid, self.guid(2))
        self.assertEqual(self.order(), [2, 1])
        old_row = corf.find(self.uid, self.guid(1))
        self.assertIsInstance(old_row["caught_at"], int)
        self.assertEqual(old_row["caught_at"], int(self.CAUGHT))
        dbutil.close_cached()
        self.assertEqual(self.order(), [2, 1])
        self.assertEqual(corf.find(self.uid, self.guid(2))["caught_at"],
                         self.CAUGHT + 0.625)

    def test_external_transaction_preserves_exact_time_and_rollback(self):
        c = corf.conn()
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with dbutil.write_transaction(c):
                corf.remember_catch(self.uid, self.guid(1), "c.carp", 1000, 0.3,
                                    caught_at=self.CAUGHT + 0.125, connection=c)
                row = c.execute("SELECT caught_at FROM catch_pending").fetchone()
                self.assertEqual(row["caught_at"], self.CAUGHT + 0.125)
                raise RuntimeError("rollback")
        self.assertIsNone(corf.pending(self.uid, self.guid(1)))

    def test_invalid_import_times_do_not_create_fish(self):
        for bad in (0, -1, float("nan"), float("inf"), float("-inf"),
                    253402300800, 1e100, "not a time"):
            with self.subTest(caught_at=bad):
                with self.assertRaises(ValueError):
                    self.remember(1, bad)
                with self.assertRaises(ValueError):
                    corf.add(self.uid, self.guid(1), "c.carp", 1000, 0.3,
                             caught_at=bad)
        self.assertIsNone(corf.pending(self.uid, self.guid(1)))
        self.assertEqual(corf.list_all(self.uid), [])


if __name__ == "__main__":
    unittest.main()
