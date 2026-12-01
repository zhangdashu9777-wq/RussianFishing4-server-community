"""Native level awards and shared point spending against disposable saves."""

from concurrent.futures import ThreadPoolExecutor
import importlib
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, skills as protocol
from rf4server.templates import Templates
from rf4state import accounts, dbutil, skillpoints, skills


class SkillPointFormulaTests(unittest.TestCase):
    def test_level_totals_match_each_native_band_and_boundary(self):
        expected = {-2: 0, 0: 0, 1: 0, 2: 1, 18: 17, 19: 18, 20: 20,
                    29: 38, 30: 41, 39: 68, 40: 72, 41: 76, 60: 152}
        for level, total in expected.items():
            with self.subTest(level=level):
                self.assertEqual(skillpoints.total_for_level(level), total)

    def test_single_and_multiple_level_gains_include_every_crossed_band(self):
        for previous, current, points in ((1, 2, 1), (19, 20, 2), (29, 30, 3),
                                          (39, 40, 4), (18, 21, 5), (28, 31, 8),
                                          (38, 41, 11), (1, 60, 152), (20, 20, 0),
                                          (30, 20, 0)):
            with self.subTest(previous=previous, current=current):
                self.assertEqual(skillpoints.gained(previous, current), points)

    def test_invalid_level_types_are_not_silently_truncated(self):
        for value in (True, 1.5, "20", None):
            with self.subTest(level=value), self.assertRaises(ValueError):
                skillpoints.total_for_level(value)

    def test_extra_initial_points_are_opt_in_configuration(self):
        source = str(Path(skillpoints.__file__))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runpy.run_path(source)["EXTRA_INITIAL_POINTS"], 0)
        for setting, expected in (("7", 7), ("1000", 1000), ("0", 0), ("-3", 0)):
            with self.subTest(setting=setting), patch.dict(
                    os.environ, {"RF4_SPARE_SKILL_POINTS": setting}):
                self.assertEqual(runpy.run_path(source)["EXTRA_INITIAL_POINTS"], expected)


class SkillPointBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-skillpoint-budget-")
        self.patches = []
        database = str(Path(self.temp.name) / "accounts.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", database)
                p.start()
                self.patches.append(p)
        extra = patch.object(skillpoints, "EXTRA_INITIAL_POINTS", 0)
        extra.start()
        self.patches.append(extra)
        self.uid = accounts.register("point-budget", "a" * 40)
        skillpoints.conn()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def world_available(self):
        source = Templates().get("5/1")
        raw = protocol.build_world_state(source, dtomodel.Layouts(), self.uid)
        fields, end = dtomodel.decode_body(dtomodel.Layouts(), 311, raw, 5)
        self.assertEqual(end, len(raw))
        return fields["ifieemgdomp"]

    def test_level_two_account_has_one_shared_point_and_world_agrees(self):
        # 2026-11-17 起新账号默认 1 级（0 点）；本用例验证 2 级的共享点数口径。
        accounts.set_level(self.uid, 2)
        self.assertEqual(skillpoints.available(self.uid), 1)
        self.assertEqual(self.world_available(), 1)
        self.assertEqual(skillpoints.spend(self.uid, 1, 501), 1)
        self.assertEqual(skillpoints.available(self.uid), 0)
        self.assertEqual(self.world_available(), 0)
        self.assertIsNone(skillpoints.spend(self.uid, 2, 702))
        self.assertEqual(skills.get_points(self.uid, 2), {})
        self.assertEqual(skills.total_points(self.uid), 1)

    def test_spending_rejects_missing_account_invalid_category_and_unlock_only_skill(self):
        for uid, category, skill in ((-1, 1, 501), (self.uid, 12, 501),
                                     (self.uid, True, 501), (self.uid, 1, 509),
                                     (self.uid, 1, -1), (self.uid, 1, True)):
            with self.subTest(uid=uid, category=category, skill=skill):
                self.assertIsNone(skillpoints.spend(uid, category, skill))
        self.assertEqual(skillpoints.available(-1), 0)
        self.assertEqual(skills.total_points(self.uid), 0)

    def test_skill_cap_blocks_spending_without_reducing_legacy_overcap_points(self):
        accounts.set_level(self.uid, 60)
        with skills.conn() as c:
            c.execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid, 1, 501, 7))
            c.execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid, 2, 702, 100))
        before = skillpoints.available(self.uid)
        self.assertEqual(before, 45)
        self.assertIsNone(skillpoints.spend(self.uid, 1, 501))
        self.assertIsNone(skillpoints.spend(self.uid, 2, 702))
        self.assertEqual(skillpoints.available(self.uid), before)
        self.assertEqual(skills.get_points(self.uid, 2), {702: 100})

    def test_legacy_over_budget_allocations_survive_until_earned_total_catches_up(self):
        with skills.conn() as c:
            c.execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid, 1, 501, 5))
        self.assertEqual(skillpoints.available(self.uid), 0)
        self.assertIsNone(skillpoints.spend(self.uid, 1, 501))
        self.assertEqual(skills.get_points(self.uid, 1), {501: 5})
        accounts.set_level(self.uid, 6)
        self.assertEqual(skillpoints.available(self.uid), 0)
        accounts.set_level(self.uid, 7)
        self.assertEqual(skillpoints.available(self.uid), 1)
        self.assertEqual(skillpoints.spend(self.uid, 1, 501), 6)
        self.assertEqual(skillpoints.available(self.uid), 0)

    def test_extra_initial_points_add_to_earned_points_and_count_other_categories(self):
        accounts.set_level(self.uid, 2)
        with patch.object(skillpoints, "EXTRA_INITIAL_POINTS", 3):
            self.assertEqual(skillpoints.available(self.uid), 4)
            self.assertEqual(self.world_available(), 4)
            for category, sid in ((1, 501), (2, 702), (3, 302), (11, 1001)):
                self.assertEqual(skillpoints.spend(self.uid, category, sid), 1)
            self.assertEqual(skillpoints.available(self.uid), 0)
            self.assertIsNone(skillpoints.spend(self.uid, 1, 501))

    def test_concurrent_spending_cannot_overdraw_last_shared_point(self):
        accounts.set_level(self.uid, 2)
        def spend(index):
            try:
                return skillpoints.spend(self.uid, 1 if index % 2 else 2,
                                         501 if index % 2 else 702)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(spend, range(16)))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertEqual(skills.total_points(self.uid), 1)
        self.assertEqual(skillpoints.available(self.uid), 0)

    def test_caller_connection_sees_uncommitted_level_and_points_without_committing(self):
        c = skillpoints.conn()
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with dbutil.write_transaction(c):
                c.execute("UPDATE accounts SET level=20 WHERE userid=?", (self.uid,))
                c.execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid, 1, 501, 3))
                with patch.object(skillpoints, "conn", side_effect=AssertionError("separate connection")):
                    self.assertEqual(skillpoints.available(self.uid, connection=c), 17)
                self.assertTrue(c.in_transaction)
                raise RuntimeError("rollback")
        self.assertEqual(skillpoints.available(self.uid), 0)
        self.assertEqual(skills.total_points(self.uid), 0)
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], 1)


if __name__ == "__main__":
    unittest.main()
