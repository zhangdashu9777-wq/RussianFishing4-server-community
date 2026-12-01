"""Catch XP regression tests; all account writes use isolated temporary saves."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4server import experience
from rf4state import accounts, dbutil, progression


def legacy_rules():
    """A fixed old-config fixture; production now defaults to price_weight."""
    rules = experience.load_rules()
    rules.update(
        mode="legacy_estimate", formula_source="local_estimate; legacy test fixture",
        default_xp_per_kg=100,
        species_xp_per_kg={"c.carp": 80, "crucian": 70, "perch": 100,
                           "bream": 120, "n.pike": 200, "tench": 160,
                           "c.roach": 80, "s.orfe": 150},
        weight_brackets=[{"min_weight_g": 0, "multiplier": 1},
                         {"min_weight_g": 1000, "multiplier": 1.1},
                         {"min_weight_g": 5000, "multiplier": 1.25},
                         {"min_weight_g": 20000, "multiplier": 1.5}],
        method_multipliers={"float": 1.1, "spin": 1.05, "bottom": 1, "sea": 1})
    return rules


class ExperienceFormulaTests(unittest.TestCase):
    def setUp(self):
        self.rules = legacy_rules()

    def test_species_weight_and_method_affect_xp_separately(self):
        plain = experience.calculate("c.carp", 500, rules=self.rules)
        self.assertEqual(plain["xp"], 40)
        self.assertEqual(experience.calculate("c.carp", 1000, rules=self.rules)["xp"], 88)
        self.assertEqual(experience.calculate("n.pike", 500, rules=self.rules)["xp"], 100)
        self.assertEqual(experience.calculate("c.carp", 500, fishing_method="float", rules=self.rules)["xp"], 44)
        self.assertEqual(experience.calculate("c.carp", 500, fishing_method="spin", rules=self.rules)["xp"], 42)
        self.assertEqual(experience.calculate("unknown-species", 500, rules=self.rules)["xp"], 50)
        self.assertIn("local_estimate", plain["formula_source"])

    def test_documented_premium_and_happy_hour_stack(self):
        self.assertEqual(experience.calculate("c.carp", 500, premium=True, rules=self.rules)["xp"], 80)
        self.assertEqual(experience.calculate("c.carp", 500, premium=True, happy_hour=True, rules=self.rules)["xp"], 160)

    def test_equipment_only_server_allowlist_and_duplicates_once(self):
        self.rules["equipment_multipliers"] = {"verified-light-rod": 1.5}
        result = experience.calculate("c.carp", 500,
            equipment_ids=["fake-100x", "verified-light-rod", "verified-light-rod"], rules=self.rules)
        self.assertEqual(result["xp"], 60)
        self.assertEqual(result["equipment"], {"verified-light-rod": 1.5})

    def test_invalid_fish_and_unsafe_rules_rejected(self):
        for bad in (0, -1, True, 0.5, float("nan"), float("inf"), 1 << 31):
            with self.subTest(weight=bad), self.assertRaises(ValueError):
                experience.calculate("perch", bad, rules=self.rules)
        for key, value in (("premium_multiplier", -2), ("default_xp_per_kg", "nan")):
            bad = deepcopy(self.rules)
            bad[key] = value
            with self.assertRaises(ValueError):
                experience.validate_rules(bad)
        bad = deepcopy(self.rules)
        bad["level_thresholds"][2]["total_xp"] = 100
        with self.assertRaises(ValueError):
            experience.validate_rules(bad)

    def test_level_boundaries_and_manual_level_preservation(self):
        self.assertEqual(experience.level_progress(299, 1, rules=self.rules)["level"], 1)
        self.assertEqual(experience.level_progress(300, 1, rules=self.rules)["level"], 2)
        self.assertEqual(experience.level_progress(700, 1, rules=self.rules)["level"], 3)
        legacy = experience.level_progress(0, 40, rules=self.rules)
        self.assertEqual(legacy["level"], 40)
        self.assertEqual(legacy["progress"], 0)
        manual = experience.level_progress(0, 100, rules=self.rules)
        self.assertEqual(manual["level"], 100)
        self.assertIsNone(manual["next_level_xp"])


class ExperiencePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-xp-test-")
        self.db_patch = patch.object(accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.db_patch.start()
        self.uid = accounts.create("xp-player", level=1)
        self.rules = legacy_rules()

    def tearDown(self):
        with progression._online_lock:
            for key in list(progression._online):
                if key[0] == str(Path(accounts.DB).resolve()):
                    progression._online.pop(key)
        dbutil.close_cached()
        self.db_patch.stop()
        self.temp.cleanup()

    def award(self, guid=None, **kwargs):
        return progression.award_catch(self.uid, guid or uuid.uuid4().bytes,
                                      "c.carp", 500, rules=self.rules, **kwargs)

    def parallel(self, callback, n=24):
        def run(i):
            try:
                return callback(i)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(run, range(n)))

    def test_duplicate_guid_is_stable_across_restart_and_rule_changes(self):
        guid = uuid.uuid4().bytes
        first = self.award(guid)
        self.assertEqual(first["gain"], 40)
        dbutil.close_cached()
        self.rules["species_xp_per_kg"]["c.carp"] = 900
        duplicate = self.award(guid)
        self.assertFalse(duplicate["awarded"])
        self.assertEqual(duplicate["gain"], 0)
        self.assertEqual(duplicate["catch_xp"], 40)
        self.assertEqual(duplicate["breakdown"], first["breakdown"])
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 40)

    def test_concurrent_duplicate_awarded_once(self):
        guid = uuid.uuid4().bytes
        results = self.parallel(lambda _: self.award(guid))
        self.assertEqual(sum(r["awarded"] for r in results), 1)
        self.assertEqual(sum(r["gain"] for r in results), 40)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 40)

    def test_concurrent_distinct_catches_keep_every_increment(self):
        results = self.parallel(lambda _: self.award())
        self.assertEqual(sum(r["gain"] for r in results), 24 * 40)
        self.assertEqual(progression.snapshot(self.uid)["total"], 24 * 40)
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], 3)

    def test_pending_callback_and_xp_rollback_together(self):
        c = progression.conn()
        c.execute("CREATE TABLE test_pending(guid BLOB PRIMARY KEY)")
        def failing_callback(conn):
            conn.execute("INSERT INTO test_pending VALUES(?)", (b"test",))
            raise RuntimeError("injected pending registration failure")
        guid = uuid.uuid4().bytes
        with self.assertRaisesRegex(RuntimeError, "injected"):
            self.award(guid, on_award=failing_callback)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM test_pending").fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM catch_xp_awards").fetchone()[0], 0)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
        def register(conn):
            conn.execute("INSERT INTO test_pending VALUES(?)", (guid,))
        self.assertTrue(self.award(guid, on_award=register)["awarded"])
        self.assertFalse(self.award(guid, on_award=register)["awarded"])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM test_pending").fetchone()[0], 1)

    def test_legacy_level_baseline_and_existing_xp_are_preserved(self):
        accounts.set_level(self.uid, 2)
        result = self.award()
        self.assertEqual(result["total"], 340)
        self.assertEqual(result["breakdown"]["baseline_adjustment"], 300)
        self.assertEqual(self.award()["total"], 380)
        accounts.set_level(self.uid, 100)
        result = self.award()
        self.assertEqual(result["level"], 100)
        self.assertEqual(result["total"], 420)

    def test_server_entitlements_expire_and_persist(self):
        progression.set_entitlements(self.uid, premium_until=200, happy_hour_until=150)
        dbutil.close_cached()
        self.assertEqual(self.award(now=100)["gain"], 160)
        self.assertEqual(self.award(now=150)["gain"], 80)
        self.assertEqual(self.award(now=200)["gain"], 40)

    def test_same_guid_is_independent_between_accounts(self):
        guid = uuid.uuid4().bytes
        other = accounts.create("other", level=1)
        self.assertTrue(self.award(guid)["awarded"])
        result = progression.award_catch(other, guid, "c.carp", 500, rules=self.rules)
        self.assertTrue(result["awarded"])
        self.assertEqual(accounts.get_by_userid(other)["exp"], 40)

    def test_happy_hour_activates_on_activity_and_counts_online_only(self):
        progression.set_entitlements(self.uid, premium_until=100000, now=100)
        progression.session_open(self.uid, "first", now=100)
        self.assertFalse(progression.session_touch(self.uid, now=200)["activated"])
        self.assertEqual(self.award(now=200)["gain"], 80)
        self.assertTrue(progression.activate_happy_hour(self.uid, now=200))
        self.assertEqual(self.award(now=210)["gain"], 160)
        progression.session_close(self.uid, "first", now=1200)
        dbutil.close_cached()
        progression.session_open(self.uid, "second", now=5000)
        state = progression.session_touch(self.uid, now=5100)
        self.assertEqual(state["used_seconds"], 1100)
        # 欢乐时光按现实墙钟计时，并在日终（00:00 UTC = 北京 08:00）刷新：
        # now=200 激活的窗口截到当天 86400，剩余 81300 秒。
        self.assertEqual(state["remaining_seconds"],
                         min(200 + progression.HAPPY_HOUR_SECONDS, 86400) - 5100)
        # 额度改为 24 小时后，同一天内的在线时长不会耗尽它。
        self.assertEqual(self.award(now=7600)["gain"], 160)
        self.assertTrue(progression.activate_happy_hour(self.uid, now=7600))

    def test_happy_hour_multiple_sessions_use_union_of_online_time(self):
        progression.set_entitlements(self.uid, premium_until=100000, now=0)
        progression.session_open(self.uid, "a", now=100)
        progression.activate_happy_hour(self.uid, now=100)
        progression.session_open(self.uid, "b", now=200)
        progression.session_close(self.uid, "a", now=300)
        progression.session_close(self.uid, "b", now=400)
        self.assertEqual(progression.session_touch(self.uid, now=900)["used_seconds"], 300)

    def test_happy_hour_resets_at_utc_midnight(self):
        progression.set_entitlements(self.uid, premium_until=300000, now=0)
        progression.session_open(self.uid, "a", now=86300)
        self.assertTrue(progression.activate_happy_hour(self.uid, now=86300))
        # 00:00 UTC（北京时间 08:00）刷新：昨天那一段只到日终，不跨天延续。
        self.assertEqual(progression.session_touch(self.uid, now=86350)["remaining_seconds"], 50)
        state = progression.session_touch(self.uid, now=86500)
        self.assertFalse(state["activated"])
        self.assertEqual(state["remaining_seconds"], progression.HAPPY_HOUR_SECONDS)
        self.assertEqual(self.award(now=86500)["gain"], 80)
        # 新的一天可以重新激活，窗口截到当天 24:00 UTC。
        self.assertTrue(progression.activate_happy_hour(self.uid, now=86500))
        self.assertEqual(progression.session_touch(self.uid, now=86600)["used_seconds"], 100)
        state = progression.session_touch(self.uid, now=86600)
        self.assertEqual(state["remaining_seconds"],
                         2 * 86400 - 86600)
        previous = progression.conn().execute("SELECT used_seconds FROM xp_happy_hour WHERE userid=? AND utc_day=0", (self.uid,)).fetchone()[0]
        self.assertEqual(previous, 100)

    def test_happy_hour_premium_expiry_and_clock_rollback(self):
        progression.set_entitlements(self.uid, premium_until=300, now=0)
        progression.session_open(self.uid, "a", now=100)
        progression.activate_happy_hour(self.uid, now=100)
        self.assertEqual(progression.session_touch(self.uid, now=250)["used_seconds"], 150)
        self.assertEqual(progression.session_touch(self.uid, now=200)["used_seconds"], 150)
        self.assertEqual(progression.session_touch(self.uid, now=500)["used_seconds"], 400)
        # Activated HH continues after premium expires (official 2023 fix),
        # while the separate premium x2 multiplier ends at its expiry.
        self.assertEqual(self.award(now=500)["gain"], 80)

    def test_happy_hour_no_premium_no_session_no_activation(self):
        self.assertFalse(progression.activate_happy_hour(self.uid, now=100))
        progression.session_open(self.uid, "a", now=100)
        self.assertFalse(progression.activate_happy_hour(self.uid, now=100))
        progression.set_entitlements(self.uid, premium_until=900, now=200)
        self.assertTrue(progression.activate_happy_hour(self.uid, now=200))
        self.assertEqual(progression.session_touch(self.uid, now=300)["used_seconds"], 100)

    def test_invalid_account_guid_and_overflow_leave_no_awards(self):
        with self.assertRaises(LookupError):
            progression.award_catch(-999, uuid.uuid4().bytes, "perch", 100)
        for guid in (b"", bytes(16), "a" * 16):
            with self.assertRaises(ValueError):
                progression.award_catch(self.uid, guid, "perch", 100)
        with accounts.conn() as c:
            c.execute("UPDATE accounts SET exp=? WHERE userid=?", (experience.MAX_TOTAL, self.uid))
        with self.assertRaises(OverflowError):
            self.award()
        self.assertEqual(progression.conn().execute("SELECT COUNT(*) FROM catch_xp_awards").fetchone()[0], 0)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], experience.MAX_TOTAL)


if __name__ == "__main__":
    unittest.main()
