"""Damage and repair must agree between root equipment and nested parts."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items
from rf4state import dbutil, wear


class WearDamageStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-wear-damage-")
        self.redirect = patch.object(wear, "DB", str(Path(self.temp.name) / "wear.db"))
        self.redirect.start()
        self.uid = 100001
        self.guid = b"R" * 16
        self.reel = items.build_element("spin_5820", self.guid, keep_nested=True)
        self.assertIsNotNone(self.reel)

    def tearDown(self):
        dbutil.close_cached()
        self.redirect.stop()
        self.temp.cleanup()

    def fields(self, element):
        tid = int.from_bytes(element[1:5], "little")
        fields, end = dtomodel.decode_body(items.layouts(), tid, element, 5)
        self.assertEqual(end, len(element))
        return fields

    def injected(self, element=None):
        return self.fields(wear.inject(self.uid, self.guid, element or self.reel))

    def assert_condition(self, fields, value):
        self.assertAlmostEqual(fields[wear.FIELD_COND], value, places=6)
        self.assertAlmostEqual(fields[wear.FIELD_WEAR], value, places=6)
        self.assertEqual(bool(fields[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG), value <= 0)

    def test_broken_gear_disables_root_reel_and_retains_identity(self):
        before = self.fields(self.reel)
        wear.break_gear(self.uid, self.guid, "reel.gear")
        after = self.injected()
        self.assert_condition(after, 0.0)
        self.assert_condition(after["oiaplokhcii"]["fields"], 0.0)
        self.assert_condition(after["dlfjnokncfl"]["fields"], 1.0)
        self.assertEqual(after[wear.FIELD_GUID], before[wear.FIELD_GUID])
        self.assertEqual(after[wear.FIELD_KIND] & ~wear.KIND_BROKEN_FLAG,
                         before[wear.FIELD_KIND] & ~wear.KIND_BROKEN_FLAG)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ("reel.gear",))

    def test_normal_exhaustion_disables_reel_without_explicit_break_flag(self):
        wear.tick(self.uid, self.guid, "reel.spool", wear.LIMITS["reel.spool"])
        self.assertFalse(wear.is_broken(self.uid, self.guid, "reel.spool"))
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ("reel.spool",))
        self.assert_condition(self.injected(), 0.0)

    def test_partial_wear_updates_root_without_marking_broken(self):
        wear.tick(self.uid, self.guid, "reel.oil", wear.LIMITS["reel.oil"] * .25)
        self.assert_condition(self.injected(), .75)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ())

    def test_selective_repair_keeps_other_broken_part_and_complete_repair_clears_root(self):
        for part in ("reel.gear", "reel.bearing"):
            wear.break_gear(self.uid, self.guid, part)
        broken_element = wear.inject(self.uid, self.guid, self.reel)
        wear.repair_gear(self.uid, self.guid, "reel.gear")
        self.assert_condition(self.injected(broken_element), 0.0)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ("reel.bearing",))
        wear.repair_gear(self.uid, self.guid, "reel.bearing")
        self.assert_condition(self.injected(broken_element), 1.0)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ())

    def test_unrelated_account_guid_and_absent_parts_do_not_damage_reel(self):
        wear.break_gear(self.uid + 1, self.guid, "reel.gear")
        wear.break_gear(self.uid, b"X" * 16, "reel.gear")
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ())
        self.assert_condition(self.injected(), 1.0)
        self.assertNotIn("reel.engine", wear.parts_in_element(self.reel))
        wear.break_gear(self.uid, self.guid, "reel.engine")
        self.assert_condition(self.injected(), 1.0)

    def test_damage_and_repair_survive_reconnect(self):
        wear.break_gear(self.uid, self.guid, "reel.gear")
        dbutil.close_cached()
        self.assert_condition(self.injected(), 0.0)
        wear.repair_gear(self.uid, self.guid, "reel.gear")
        dbutil.close_cached()
        self.assert_condition(self.injected(), 1.0)

    def test_lure_body_and_embedded_hook_keep_separate_damage(self):
        lure = items.build_element("spinnerbaits_1002", self.guid, keep_nested=True)
        self.assertIsNotNone(lure)
        wear.break_gear(self.uid, self.guid, "lure.hook.0")
        fields = self.injected(lure)
        self.assert_condition(fields, 1.0)
        self.assert_condition(fields["gpoaffnjbdo"]["items"][0]["fields"], 0.0)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ("lure.hook.0",))
        wear.tick(self.uid, self.guid, "lure.body", wear.LIMITS["lure.body"])
        self.assert_condition(self.injected(lure), 0.0)
        self.assertEqual(wear.unusable_parts(self.uid, self.guid), ("lure.body", "lure.hook.0"))

    def test_live_bait_is_not_given_equipment_wear(self):
        bait = items.build_element("bloodworm", self.guid, count=8)
        self.assertIsNotNone(bait)
        wear.break_gear(self.uid, self.guid, "lure.body")
        self.assertEqual(wear.inject(self.uid, self.guid, bait), bait)
        self.assertEqual(items.element_count(bait), 8)


if __name__ == "__main__":
    unittest.main()
