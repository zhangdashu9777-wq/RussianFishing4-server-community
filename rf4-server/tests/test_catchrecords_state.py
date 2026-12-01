"""Public record reset boundaries without losing personal catch history."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4state import accounts, catchrecords, dbutil, playerrecords, progression


class CatchRecordsStateTests(unittest.TestCase):
    MONDAY = int(datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp())
    PLACE_A = "level_001_lake"
    PLACE_B = "level_003_viiveri_lake"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-catchrecords-")
        self.patch = patch.object(accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.patch.start()
        self.uid = accounts.create("record-one", level=1)
        self.other = accounts.create("record-two", level=1)

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.temp.cleanup()

    def catch(self, weight, *, userid=None, species="c.carp", place=PLACE_A, at=None, guid=None):
        with progression.conn() as c:
            cursor = c.execute("INSERT INTO catch_xp_awards "
                "(userid,guid,species,weight_g,xp,total_after,level_after,breakdown_json,place,awarded_at) "
                "VALUES(?,?,?,?,0,0,1,'{}',?,?)",
                (self.uid if userid is None else userid, guid or uuid.uuid4().bytes,
                 species, weight, place, self.MONDAY if at is None else at))
        return cursor.lastrowid

    def ranges(self, *, userid=None, species="c.carp", place=PLACE_A, now=None, connection=None,
               exclude_catch=None):
        return catchrecords.ranges(self.uid if userid is None else userid, species, place,
                                   self.MONDAY + 100 if now is None else now,
                                   connection=connection, exclude_catch=exclude_catch)

    def test_initialization_clears_public_records_but_preserves_old_ledger_and_history(self):
        self.catch(2000)
        cutoff = self.catch(9000, userid=self.other)
        with progression.conn() as c:
            playerrecords._schema(c)
            c.execute("INSERT INTO catch_history(userid,guid,species,weight_g,source) VALUES(?,?,?,?,?)",
                      (self.uid, uuid.uuid4().bytes, "c_carp", 3000, "legacy_corf"))
        self.assertEqual(catchrecords.epoch_rowid(), cutoff)
        self.assertEqual(self.ranges(), dict(personal_g=3000, weekly_g=0, pond_g=0, absolute_g=0))
        self.assertEqual(progression.conn().execute("SELECT COUNT(*) FROM catch_xp_awards").fetchone()[0], 2)
        self.assertEqual(progression.conn().execute("SELECT COUNT(*) FROM catch_history").fetchone()[0], 1)

    def test_new_public_records_use_all_accounts_but_personal_best_stays_private(self):
        self.catch(5000)
        catchrecords.conn()
        self.catch(400, place=self.PLACE_A)
        self.catch(800, userid=self.other, place=self.PLACE_B)
        self.catch(600, userid=self.other, place=self.PLACE_A)
        self.assertEqual(self.ranges(), dict(personal_g=5000, weekly_g=800, pond_g=600, absolute_g=800))
        self.assertEqual(self.ranges(userid=self.other, place=self.PLACE_B),
                         dict(personal_g=800, weekly_g=800, pond_g=800, absolute_g=800))
        self.assertEqual(self.ranges(place=None)["pond_g"], 0)

    def test_weekly_boundary_is_utc_monday_and_excludes_future_seconds(self):
        catchrecords.conn()
        self.catch(9000, at=self.MONDAY - 1)
        self.catch(1000, at=self.MONDAY)
        self.catch(2000, at=self.MONDAY + 100)
        self.catch(8000, at=self.MONDAY + 101)
        self.assertEqual(self.ranges(now=self.MONDAY)["weekly_g"], 1000)
        self.assertEqual(self.ranges(now=self.MONDAY + 100.75)["weekly_g"], 2000)
        self.assertEqual(self.ranges(now=self.MONDAY + 7 * 86400)["weekly_g"], 0)
        self.assertEqual(self.ranges()["absolute_g"], 9000)

    def test_reopening_does_not_reset_records_again(self):
        cutoff = self.catch(2000)
        catchrecords.conn()
        self.catch(4000)
        expected = self.ranges()
        for _ in range(2):
            dbutil.close_cached()
            self.assertEqual(catchrecords.epoch_rowid(), cutoff)
            self.assertEqual(self.ranges(), expected)
        self.assertEqual(catchrecords.conn().execute("SELECT COUNT(*) FROM record_epoch").fetchone()[0], 1)

    def test_caller_transaction_sees_new_award_and_rollback_removes_it(self):
        catchrecords.conn()
        seen = []

        def reject_result(connection, result):
            with patch.object(catchrecords, "conn", side_effect=AssertionError("opened another connection")):
                seen.append(self.ranges(connection=connection))
            self.assertTrue(connection.in_transaction)
            raise ValueError("result failed")

        with self.assertRaisesRegex(ValueError, "result failed"):
            progression.award_catch(self.uid, uuid.uuid4().bytes, "c.carp", 1000,
                place=self.PLACE_A, now=self.MONDAY, on_result=reject_result)
        self.assertEqual(seen, [dict(personal_g=1000, weekly_g=1000, pond_g=1000, absolute_g=1000)])
        self.assertEqual(self.ranges(), dict(personal_g=0, weekly_g=0, pond_g=0, absolute_g=0))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)

    def test_external_initialization_uses_and_rolls_back_with_the_same_transaction(self):
        cutoff = self.catch(2000)
        c = progression.conn()
        with self.assertRaisesRegex(ValueError, "rollback"):
            with dbutil.write_transaction(c):
                with patch.object(catchrecords, "conn", side_effect=AssertionError("opened another connection")):
                    self.assertEqual(catchrecords.epoch_rowid(connection=c), cutoff)
                    self.assertEqual(self.ranges(connection=c)["absolute_g"], 0)
                raise ValueError("rollback")
        self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='record_epoch'").fetchone())
        self.assertEqual(catchrecords.epoch_rowid(), cutoff)

    def test_dot_and_underscore_species_share_records_without_mixing_other_fish(self):
        catchrecords.conn()
        self.catch(1000, species="c.carp")
        self.catch(2000, species="c_carp")
        self.catch(9000, species="other.fish")
        self.assertEqual(self.ranges(species="c.carp"), self.ranges(species="c_carp"))
        self.assertEqual(self.ranges(), dict(personal_g=2000, weekly_g=2000, pond_g=2000, absolute_g=2000))
        self.assertEqual(self.ranges(species="absent"), dict(personal_g=0, weekly_g=0, pond_g=0, absolute_g=0))

    def test_excluded_current_catch_uses_prior_ledger_and_history_in_award_transaction(self):
        catchrecords.conn()
        self.catch(2000)
        guid = uuid.uuid4().bytes
        seen = []

        def add_history(c):
            playerrecords._schema(c)
            c.execute("INSERT INTO catch_history(userid,guid,species,weight_g,source) VALUES(?,?,?,?,?)",
                      (self.uid, guid, "c_carp", 10000, "catch"))

        def read_result(c, result):
            with patch.object(catchrecords, "conn", side_effect=AssertionError("opened another connection")):
                seen.append(self.ranges(connection=c, exclude_catch=(self.uid, guid)))
                self.assertEqual(self.ranges(connection=c)["personal_g"], 10000)
            self.assertTrue(c.in_transaction)

        progression.award_catch(self.uid, guid, "c.carp", 10000, place=self.PLACE_A,
                                now=self.MONDAY, on_award=add_history, on_result=read_result)
        expected = dict(personal_g=2000, weekly_g=2000, pond_g=2000, absolute_g=2000)
        self.assertEqual(seen, [expected])
        self.assertEqual(self.ranges(exclude_catch=(self.uid, guid)), expected)
        self.assertEqual(self.ranges()["absolute_g"], 10000)
        # Replayed results can still see other fish added after this catch.
        self.catch(3000, userid=self.other)
        replay = self.ranges(exclude_catch=(self.uid, guid))
        self.assertEqual(replay, dict(personal_g=2000, weekly_g=3000, pond_g=3000, absolute_g=3000))

    def test_exclusion_matches_owner_and_guid_together_and_validates_before_queries(self):
        catchrecords.conn()
        guid = uuid.uuid4().bytes
        self.catch(10000, guid=guid)
        self.catch(4000, guid=guid, userid=self.other)
        expected = dict(personal_g=0, weekly_g=4000, pond_g=4000, absolute_g=4000)
        self.assertEqual(self.ranges(exclude_catch=(self.uid, guid)), expected)
        for invalid in ((True, guid), (0, guid), (self.uid, b"bad"), (self.uid,), guid):
            with self.subTest(excluded=invalid), self.assertRaises(ValueError):
                self.ranges(exclude_catch=invalid)

    def test_invalid_identifiers_and_times_cannot_change_the_epoch(self):
        catchrecords.conn()
        for change in ({"userid": True}, {"userid": 0}, {"species": ""}, {"species": None},
                       {"place": ""}, {"now": float("nan")}, {"now": -1}, {"now": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                values = dict(userid=self.uid, species="c.carp", place=self.PLACE_A, now=self.MONDAY)
                values.update(change)
                catchrecords.ranges(**values)
        self.assertEqual(catchrecords.epoch_rowid(), 0)


if __name__ == "__main__":
    unittest.main()
