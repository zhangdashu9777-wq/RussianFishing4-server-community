"""Fishing skill receipts share the caller's catch transaction and replay key."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4state import dbutil, skills


class CatchSkillStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-catch-skills-")
        self.path = str(Path(self.temp.name) / "save.db")
        self.c = self.connect()
        skills._init_conn(self.c)
        self.uid = 91
        self.guid = uuid.uuid4().bytes

    def tearDown(self):
        self.c.close()
        self.temp.cleanup()

    def connect(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def progress(self, category):
        row = self.c.execute("SELECT progress FROM skill_state WHERE userid=? AND category=?",
                             (self.uid, category)).fetchone()
        return row[0] if row else None

    def seed(self, category, value):
        with self.c:
            self.c.execute("INSERT INTO skill_state VALUES(?,?,?)", (self.uid, category, value))

    def test_all_fishing_categories_keep_existing_gain_and_deduplicate_category(self):
        with dbutil.write_transaction(self.c):
            changes = skills.award_catch_in_transaction(
                self.c, self.uid, self.guid, [1, 2, 3, 11, 1])
        self.assertEqual([x["category"] for x in changes], [1, 2, 3, 11])
        for change in changes:
            self.assertEqual(change, {"category": change["category"], "before": 0.0,
                                     "after": .1, "gain": .1, "unlocks": [], "awarded": True})
            self.assertEqual(self.progress(change["category"]), .1)

    def test_threshold_crossing_unlocks_once_and_ignores_already_unlocked_skill(self):
        self.seed(1, 14.8)
        thresholds = {1: {501: 0.0, 502: 14.8, 506: 15.0, 509: 15.0, 507: 20.0}}
        with dbutil.write_transaction(self.c):
            first = skills.award_catch_in_transaction(self.c, self.uid, self.guid, [1], thresholds)
            second = skills.award_catch_in_transaction(self.c, self.uid, uuid.uuid4().bytes, [1], thresholds)
        self.assertEqual(first[0]["unlocks"], [])
        self.assertEqual(second[0]["after"], 15.0)
        self.assertEqual(second[0]["gain"], .1)
        self.assertEqual(second[0]["unlocks"], [506, 509])

    def test_gain_uses_actual_remaining_progress_at_cap(self):
        self.seed(3, 199.95)
        self.seed(11, 200.0)
        with dbutil.write_transaction(self.c):
            changes = skills.award_catch_in_transaction(self.c, self.uid, self.guid, [3, 11])
        self.assertEqual([x["after"] for x in changes], [200.0, 200.0])
        self.assertEqual([x["gain"] for x in changes], [.05, 0.0])

    def test_premium_and_happy_hour_multiplier_scales_each_catch(self):
        with dbutil.write_transaction(self.c):
            plain = skills.award_catch_in_transaction(
                self.c, self.uid, self.guid, [1])
            boosted = skills.award_catch_in_transaction(
                self.c, self.uid, uuid.uuid4().bytes, [1], multiplier=4)
        self.assertEqual(plain[0]["gain"], .1)
        self.assertEqual(boosted[0]["before"], .1)
        self.assertEqual(boosted[0]["gain"], .4)
        self.assertAlmostEqual(self.progress(1), .5)

    def test_multiplier_still_respects_category_cap(self):
        self.seed(1, 199.9)
        with dbutil.write_transaction(self.c):
            change = skills.award_catch_in_transaction(
                self.c, self.uid, self.guid, [1], multiplier=4)
        self.assertEqual(change[0]["after"], 200.0)
        self.assertAlmostEqual(change[0]["gain"], .1)

    def test_invalid_multiplier_is_rejected(self):
        for value in (0, -1, float("nan"), "4"):
            with self.assertRaises(ValueError):
                with dbutil.write_transaction(self.c):
                    skills.award_catch_in_transaction(
                        self.c, self.uid, self.guid, [1], multiplier=value)

    def test_replay_cannot_award_another_category_and_reads_current_totals(self):
        self.seed(1, 14.9)
        with dbutil.write_transaction(self.c):
            skills.award_catch_in_transaction(self.c, self.uid, self.guid, [1], {1: {506: 15}})
            skills.award_catch_in_transaction(self.c, self.uid, uuid.uuid4().bytes, [1])
            replay = skills.award_catch_in_transaction(self.c, self.uid, self.guid, [2, 11])
            snapshot = skills.snapshot_in_transaction(self.c, self.uid)
        self.assertEqual(replay, [{"category": 1, "before": 14.9, "after": 15.0,
                                  "gain": 0.0, "unlocks": [], "awarded": False}])
        self.assertEqual(snapshot[1]["progress"], 15.1)
        self.assertIsNone(self.progress(2))
        self.assertIsNone(self.progress(11))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM catch_skill_awards").fetchone()[0], 2)

    def test_craft_and_dig_progress_scale_by_multiplier(self):
        # 制作/烹调/配置诱饵/挖饵共用 add_progress，会员+欢乐时光同样 ×4。
        with patch.object(skills, "conn", return_value=self.c):
            self.assertEqual(skills.cook_progress(self.uid, multiplier=4), 20.0)
            self.assertEqual(skills.lure_progress(self.uid, multiplier=4), 20.0)
            self.assertEqual(skills.feed_progress(self.uid, multiplier=4), 20.0)
            self.assertEqual(
                skills.add_progress(self.uid, skills.GAIN_PER_DIG,
                                    skills.BAIT_CATEGORY, multiplier=4), 20.0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM skill_state").fetchone()[0], 4)
        rows = dict(self.c.execute("SELECT category,progress FROM skill_state").fetchall())
        self.assertEqual(rows, {skills.COOK_CATEGORY: 20.0,
                                skills.LURE_CATEGORY: 20.0,
                                skills.FEED_CATEGORY: 20.0,
                                skills.BAIT_CATEGORY: 20.0})

    def test_old_xp_receipt_without_skill_receipt_does_not_backfill_reward(self):
        with dbutil.write_transaction(self.c):
            self.assertEqual(skills.award_catch_in_transaction(
                self.c, self.uid, self.guid, [1], award=False), [])
        self.assertIsNone(self.progress(1))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM catch_skill_awards").fetchone()[0], 0)

    def test_snapshot_uses_same_connection_and_sees_uncommitted_capped_points(self):
        with patch.object(skills, "conn", side_effect=AssertionError("independent connection")):
            with dbutil.write_transaction(self.c):
                skills.award_catch_in_transaction(self.c, self.uid, self.guid, [1])
                self.c.executemany("INSERT INTO skill_points VALUES(?,?,?,?)",
                                   [(self.uid, 1, 501, 100), (self.uid, 1, 532, 100),
                                    (self.uid, 3, 301, 2)])
                snapshot = skills.snapshot_in_transaction(self.c, self.uid)
                self.assertTrue(self.c.in_transaction)
                self.assertEqual(snapshot[1], {"progress": .1, "points": {501: 7}})
                self.assertEqual(snapshot[3], {"progress": 0.0, "points": {301: 2}})
                self.assertEqual(set(snapshot), set(skills.ALL_CATEGORIES))
                with closing(self.connect()) as other:
                    self.assertIsNone(other.execute("SELECT progress FROM skill_state").fetchone())

    def test_response_failure_rolls_back_skills_receipt_and_other_catch_writes(self):
        self.seed(3, 60.0)
        self.c.execute("CREATE TABLE catch_result(guid BLOB PRIMARY KEY, xp INTEGER)")
        with self.assertRaisesRegex(RuntimeError, "encode failure"):
            with dbutil.write_transaction(self.c):
                self.c.execute("INSERT INTO catch_result VALUES(?,?)", (self.guid, 1000))
                skills.award_catch_in_transaction(self.c, self.uid, self.guid, [3])
                raise RuntimeError("encode failure")
        self.assertEqual(self.progress(3), 60.0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM catch_skill_awards").fetchone()[0], 0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM catch_result").fetchone()[0], 0)
        with dbutil.write_transaction(self.c):
            retry = skills.award_catch_in_transaction(self.c, self.uid, self.guid, [3])
        self.assertTrue(retry[0]["awarded"])
        self.assertEqual(self.progress(3), 60.1)

    def test_concurrent_replays_share_one_receipt(self):
        def award(_):
            c = self.connect()
            try:
                with dbutil.write_transaction(c):
                    return skills.award_catch_in_transaction(c, self.uid, self.guid, [1, 2])
            finally:
                c.close()
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(award, range(5)))
        self.assertEqual(sum(bool(r[0]["awarded"]) for r in results), 1)
        self.assertEqual(self.progress(1), .1)
        self.assertEqual(self.progress(2), .1)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM catch_skill_awards").fetchone()[0], 1)

    def test_missing_transaction_and_invalid_input_do_not_write(self):
        with self.assertRaises(RuntimeError):
            skills.award_catch_in_transaction(self.c, self.uid, self.guid, [1])
        with self.assertRaises(RuntimeError):
            skills.snapshot_in_transaction(self.c, self.uid)
        for guid, categories, thresholds in [
            (b"short", [1], {}), (self.guid, [1, 4], {}),
            (self.guid, [True], {}), (self.guid, [1], {1: {506: float("nan")}}),
        ]:
            with self.subTest(categories=categories, thresholds=thresholds):
                with self.assertRaises(ValueError):
                    with dbutil.write_transaction(self.c):
                        skills.award_catch_in_transaction(self.c, self.uid, guid, categories, thresholds)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM skill_state").fetchone()[0], 0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM catch_skill_awards").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
