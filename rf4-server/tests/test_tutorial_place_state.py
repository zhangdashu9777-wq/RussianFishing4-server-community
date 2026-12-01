"""Tutorial-map compatibility for isolated old and new SQLite saves."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rf4state import dbutil, places


class TutorialPlaceStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-tutorial-place-")
        self.path = str(Path(self.temp.name) / "accounts.db")
        self.patch = patch.object(places, "DB", self.path)
        self.patch.start()

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.temp.cleanup()

    def legacy_save(self):
        # Deliberately build the old schema without calling current helpers.
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TABLE last_place "
                               "(userid INTEGER PRIMARY KEY,place TEXT NOT NULL,at INTEGER NOT NULL)")
            connection.executemany("INSERT INTO last_place VALUES(?,?,?)", [
                (11, "level_tutorial", 100),
                (12, "level_tutorial", 200),
                (13, "level_003_viiveri_lake", 300),
                (14, "level_deleted", 400),
            ])

    def rows(self):
        return [tuple(row) for row in places.conn().execute(
            "SELECT userid,place,at FROM last_place ORDER BY userid")]

    def test_legacy_initialization_migrates_all_tutorial_rows_without_changing_timestamps(self):
        self.legacy_save()
        self.assertEqual(places.load(11), places.DEFAULT_PLACE)
        self.assertEqual(self.rows(), [
            (11, places.DEFAULT_PLACE, 100),
            (12, places.DEFAULT_PLACE, 200),
            (13, "level_003_viiveri_lake", 300),
            (14, "level_deleted", 400),
        ])

    def test_save_strips_and_normalizes_tutorial_before_persisting(self):
        with patch("rf4state.places.time.time", return_value=1234):
            places.save(11, "  level_tutorial  ")
            places.save(12, "  level_003_viiveri_lake  ")
        self.assertEqual(self.rows(), [
            (11, places.DEFAULT_PLACE, 1234),
            (12, "level_003_viiveri_lake", 1234),
        ])

    def test_missing_or_blank_place_does_not_create_a_default_record(self):
        self.assertIsNone(places.load(11))
        places.save(11, None)
        places.save(12, " \t ")
        self.assertEqual(self.rows(), [])

    def test_load_normalizes_tutorial_inserted_after_cached_connection_initialization(self):
        with places.conn() as connection:
            connection.execute("INSERT INTO last_place VALUES(?,?,?)", (11, "level_tutorial", 456))
        self.assertEqual(places.load(11), places.DEFAULT_PLACE)
        # The defensive read does not touch the saved time or unrelated state.
        self.assertEqual(self.rows()[0][2], 456)

    def test_reopening_migrated_save_is_idempotent(self):
        self.legacy_save()
        expected = self.rows()
        for _ in range(2):
            dbutil.close_cached()
            self.assertEqual(places.load(11), places.DEFAULT_PLACE)
            self.assertEqual(self.rows(), expected)

    def test_normalizer_only_changes_the_exact_tutorial_name(self):
        self.assertEqual(places.normal_place("level_tutorial"), places.DEFAULT_PLACE)
        for value in (None, "", "level_001_lake", "level_003_viiveri_lake",
                      "level_deleted", " level_tutorial ", "level_tutorial_extra"):
            with self.subTest(value=value):
                self.assertEqual(places.normal_place(value), value)


if __name__ == "__main__":
    unittest.main()
