"""Trophy-table persistence, account/place isolation and independent wire checks."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, trophytables as protocol
from rf4state import accounts, corf, dbutil, playerrecords, trophytables
from test_playerrecords_protocol import WireReader


CATALOGUE = {"level_001_lake": ("c.carp", "frog"),
             "level_002_lake": ("c.carp", "crucian")}


class TrophyTableTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-trophy-tables-")
        db = str(Path(self.temp.name) / "accounts.db")
        self.patches = [patch.object(accounts, "DB", db), patch.object(corf, "DB", db),
                        patch.object(trophytables, "definitions", return_value=CATALOGUE)]
        for p in self.patches:
            p.start()
        self.uid = accounts.create("Trophy angler", level=1)
        self.other = accounts.create("Other angler", level=1)
        self.c = playerrecords.conn()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def caught(self, number, *, userid=None, species="c_carp", place="level_001_lake",
               grade=3, weight=1000, caught=100.125, rarity=0, connection=None):
        c = self.c if connection is None else connection
        c.execute("""INSERT INTO catch_history(userid,guid,species,weight_g,length_m,
            grade,rarity,bait,place,caught_at,xp,fishing_method,source)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.uid if userid is None else userid, number.to_bytes(16, "big"), species,
             weight, .4, grade, rarity, "worm_01", place, caught, 123, "float", "live"))
        if connection is None:
            c.commit()

    def test_empty_and_missing_account(self):
        self.assertEqual(trophytables.tables(self.uid), [])
        with self.assertRaises(LookupError):
            trophytables.tables(self.other + 100)
        for value in (True, 0, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                trophytables.tables(value)

    def test_only_recorded_trophy_grades_fill_native_waterbody_cells(self):
        self.caught(1, grade=2, rarity=2, weight=99999)
        self.caught(2, grade=None, rarity=2)
        self.caught(3, grade=3, rarity=0, weight=2000)
        self.caught(4, grade=4, rarity=0, weight=1500, caught=200.25)
        self.caught(5, grade=4, place="level_002_lake", weight=3000)
        self.caught(6, grade=4, species="unlisted")
        self.caught(7, grade=4, place="unknown_place")
        self.caught(8, grade=4, place=None)
        self.caught(9, grade=4, userid=self.other, weight=99999)
        tables = trophytables.tables(self.uid)
        self.assertEqual([t["place"] for t in tables], list(CATALOGUE))
        first = tables[0]["fish"]
        self.assertEqual(len(first), 1)
        self.assertEqual((first[0]["total_count"], first[0]["trophy_count"],
                          first[0]["super_count"]), (2, 1, 1))
        self.assertEqual(first[0]["best_catch"]["guid"], (4).to_bytes(16, "big"))
        self.assertEqual(first[0]["first_trophy_at"], 100.125)
        self.assertEqual(first[0]["first_super_at"], 200.25)
        self.assertEqual(tables[1]["fish"][0]["best_catch"]["weight_g"], 3000)

    def test_deterministic_best_catch_and_persistence_after_restart(self):
        self.caught(3, grade=4, caught=101)
        self.caught(2, grade=4, caught=100)
        self.caught(1, grade=4, caught=100)
        result = trophytables.tables(self.uid)
        self.assertEqual(result[0]["fish"][0]["best_catch"]["guid"], (1).to_bytes(16, "big"))
        with corf.conn() as c:
            c.execute("DELETE FROM corf WHERE userid=?", (self.uid,))
            c.execute("DELETE FROM catch_pending WHERE userid=?", (self.uid,))
        dbutil.close_cached()
        self.assertEqual(trophytables.tables(self.uid), result)

    def test_external_transaction_sees_catch_and_keeps_rollback_owned_by_caller(self):
        with self.assertRaises(ValueError):
            trophytables.tables(self.uid, connection=self.c)
        self.c.execute("BEGIN")
        self.caught(1, connection=self.c)
        with patch.object(playerrecords, "conn", side_effect=AssertionError("second connection")):
            result = trophytables.tables(self.uid, connection=self.c)
        self.assertEqual(len(result[0]["fish"]), 1)
        self.assertTrue(self.c.in_transaction)
        self.c.rollback()
        self.assertEqual(trophytables.tables(self.uid), [])

    def test_native_323_and_320_wire_has_real_ids_counts_and_capture_metadata(self):
        self.caught(1, grade=3)
        self.caught(2, grade=4, weight=2000, caught=200.25)
        objects = protocol.tables(self.uid)
        self.assertEqual(len(objects), 1)
        reader = WireReader(dtomodel.encode_value(dtomodel.Layouts(), objects[0]))
        table = reader.value()
        reader.finish()
        self.assertEqual(table["type"], 323)
        self.assertEqual(table["place"], "level_001_lake")
        self.assertEqual(table["fish"]["alias"], "129")
        fish = table["fish"]["items"][0]
        self.assertEqual((fish["species"], fish["grade"], fish["weight_g"]), ("c.carp", 4, 2000))
        self.assertEqual((fish["total_count"], fish["trophy_count"], fish["super_count"]), (2, 1, 1))
        self.assertEqual((fish["place"], fish["bait"], fish["xp"]), ("level_001_lake", "worm_01", 123))
        self.assertEqual(fish["caught_filetime"], 116444738002500000)


if __name__ == "__main__":
    unittest.main()
