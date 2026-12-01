"""Level transitions use the configured formula and isolated account databases."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4state import accounts, dbutil, progression


class LevelUpProgressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-levelup-test-")
        self.patch = patch.object(accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.patch.start()
        self.uid = accounts.create("levelup-player", level=1)

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.temp.cleanup()

    def award(self, weight_g, guid=None, **callbacks):
        # Existing rules: this ordinary carp is 5 silver/kg * 1000 XP/silver.
        return progression.award_catch(self.uid, guid or uuid.uuid4().bytes,
                                       "c.carp", weight_g, place="level_001_lake", now=100,
                                       **callbacks)

    def test_exact_single_level_boundary_reports_one_transition(self):
        result = self.award(60)
        self.assertEqual((result["gain"], result["total"]), (300, 300))
        self.assertEqual((result["previous_level"], result["level"], result["levels_gained"]),
                         (1, 2, 1))
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], 2)

    def test_one_catch_can_cross_multiple_levels(self):
        result = self.award(140)
        self.assertEqual((result["gain"], result["total"]), (700, 700))
        self.assertEqual((result["previous_level"], result["level"], result["levels_gained"]),
                         (1, 3, 2))
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], 3)

    def test_gain_below_boundary_has_no_transition(self):
        result = self.award(50)
        self.assertEqual(result["gain"], 250)
        self.assertEqual((result["previous_level"], result["level"], result["levels_gained"]),
                         (1, 1, 0))

    def test_replay_keeps_original_catch_xp_without_repeating_levelup(self):
        guid = uuid.uuid4().bytes
        first = self.award(60, guid)
        second = self.award(120)
        self.assertEqual(second["level"], 3)
        dbutil.close_cached()
        replay = self.award(60, guid)
        self.assertFalse(replay["awarded"])
        self.assertEqual((replay["gain"], replay["catch_xp"], replay["total"]), (0, 300, 900))
        self.assertEqual((replay["previous_level"], replay["level"], replay["levels_gained"]),
                         (3, 3, 0))
        self.assertEqual(replay["breakdown"], first["breakdown"])
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 2)

    def test_legacy_level_baseline_does_not_create_a_fake_levelup_or_fish_xp(self):
        accounts.set_level(self.uid, 2)
        result = self.award(1)
        self.assertEqual((result["gain"], result["catch_xp"], result["total"]), (5, 5, 305))
        self.assertEqual(result["breakdown"]["baseline_adjustment"], 300)
        self.assertEqual((result["previous_level"], result["level"], result["levels_gained"]),
                         (2, 2, 0))

    def test_configured_maximum_and_manually_granted_levels_do_not_fake_upgrade(self):
        for level in (60, 100):
            with self.subTest(level=level):
                accounts.set_level(self.uid, level)
                result = self.award(1)
                self.assertEqual((result["previous_level"], result["level"], result["levels_gained"]),
                                 (level, level, 0))
                self.assertEqual(result["catch_xp"], 5)
                self.assertIsNone(result["next_level_xp"])

    def test_result_callback_sees_updated_account_ledger_and_award_changes(self):
        c = progression.conn()
        c.execute("CREATE TABLE callback_effects (value INTEGER)")
        guid, events, seen = uuid.uuid4().bytes, [], []

        def on_award(connection):
            self.assertIs(connection, c)
            self.assertTrue(connection.in_transaction)
            connection.execute("INSERT INTO callback_effects VALUES(7)")
            events.append("award")

        def on_result(connection, result):
            self.assertIs(connection, c)
            self.assertTrue(connection.in_transaction)
            account = connection.execute("SELECT exp,level FROM accounts WHERE userid=?",
                                         (self.uid,)).fetchone()
            self.assertEqual(tuple(account), (300, 2))
            self.assertEqual(connection.execute(
                "SELECT xp FROM catch_xp_awards WHERE userid=? AND guid=?",
                (self.uid, guid)).fetchone()[0], 300)
            self.assertEqual(connection.execute("SELECT value FROM callback_effects").fetchone()[0], 7)
            events.append("result")
            seen.append(result)
            return "ignored"

        result = self.award(60, guid, on_award=on_award, on_result=on_result)
        self.assertEqual(events, ["award", "result"])
        self.assertEqual(seen, [result])
        self.assertEqual((result["gain"], result["levels_gained"]), (300, 1))
        self.assertFalse(c.in_transaction)

    def test_result_callback_failure_rolls_back_account_ledger_and_award_changes(self):
        c = progression.conn()
        c.execute("CREATE TABLE callback_effects (value INTEGER)")
        guid = uuid.uuid4().bytes

        def on_award(connection):
            connection.execute("INSERT INTO callback_effects VALUES(7)")

        def fail_result(connection, result):
            self.assertTrue(connection.in_transaction)
            self.assertEqual(result["total"], 300)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM callback_effects").fetchone()[0], 1)
            raise ValueError("cannot encode result")

        with self.assertRaisesRegex(ValueError, "cannot encode result"):
            self.award(60, guid, on_award=on_award, on_result=fail_result)
        account = accounts.get_by_userid(self.uid)
        self.assertEqual((account["exp"], account["level"]), (0, 1))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM catch_xp_awards").fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM callback_effects").fetchone()[0], 0)
        self.assertFalse(c.in_transaction)
        # A failed response did not consume the GUID or suppress a later retry.
        retry = self.award(60, guid)
        self.assertTrue(retry["awarded"])
        self.assertEqual((retry["gain"], retry["levels_gained"]), (300, 1))

    def test_replay_result_callback_sees_current_profile_and_zero_level_delta(self):
        guid = uuid.uuid4().bytes
        first = self.award(60, guid)
        self.award(120)
        seen = []

        def on_result(connection, result):
            self.assertTrue(connection.in_transaction)
            account = connection.execute("SELECT exp,level FROM accounts WHERE userid=?",
                                         (self.uid,)).fetchone()
            self.assertEqual(tuple(account), (900, 3))
            self.assertEqual((result["total"], result["level"], result["gain"]), (900, 3, 0))
            self.assertEqual((result["previous_level"], result["levels_gained"]), (3, 0))
            self.assertEqual(result["catch_xp"], first["catch_xp"])
            self.assertEqual(result["breakdown"], first["breakdown"])
            self.assertFalse(result["awarded"])
            seen.append(result)

        replay = self.award(60, guid, on_result=on_result,
                            on_award=lambda _: self.fail("replay called on_award"))
        self.assertEqual(seen, [replay])
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
