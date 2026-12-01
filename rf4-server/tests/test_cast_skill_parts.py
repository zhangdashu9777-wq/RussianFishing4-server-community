"""Cast bonuses resolve purchased and captured backpack parts consistently."""
from contextlib import ExitStack
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4server.fixtureids import fixture_id
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs
from rf4state import skills as state


class CastSkillPartsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-cast-parts-")
        self.patches = ExitStack()
        db = str(Path(self.temp.name) / "accounts.db")
        # Template resolution also reads saved wear and other item metadata.
        # Redirect every state module before any of these helpers opens a DB.
        root = Path(__file__).resolve().parents[1]
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.patches.enter_context(patch.object(module, "DB", db))
        self.uid = accounts.create("cast-parts")
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.other = accounts.create("cast-parts-other")
        self.h = Handlers(Templates())
        self.sess = PlayerSession("", self.uid, "", 1)
        state.set_progress(self.uid, 100, 2)
        with state.conn() as c:
            for skill, points in ((702, 7), (701, 5)):
                c.execute("INSERT INTO skill_points VALUES(?,?,?,?)",
                          (self.uid, 2, skill, points))
        self.template_rod = fixture_id("ROD", 10)
        self.template_reel = fixture_id("REEL", 20)
        # Use real 4/4 + 4/5 samples, and fail clearly if captures change.
        self.assertEqual(self.h._system_id_of(self.sess, self.template_rod), "spin_10001_S60L")
        self.assertEqual(self.h._system_id_of(self.sess, self.template_reel), "spin_5820")

    def tearDown(self):
        dbutil.close_cached()
        self.patches.close()
        self.temp.cleanup()

    def purchase(self, item_id, *, owner=None):
        return inventory.add_purchase(owner or self.uid, item_id, 0)[0]

    def assemble(self, rod, reel=None, rig_type=5):
        rigs.save(self.uid, rod, {"type": rig_type, "name": "rig_Lure",
                                 "comps": [], "reel": reel})

    def bonus(self, rod):
        result = self.h._skill_bonus(self.uid, rod)
        self.assertIsNotNone(result)
        return result

    def assert_spin_full(self, rod):
        result = self.bonus(rod)
        self.assertEqual(result["categories"], [2])
        self.assertAlmostEqual(result["cast_mult"], 1.6)
        self.assertAlmostEqual(result["strength_mult"], .79)

    def test_template_rod_and_template_reel_receive_both_bonuses(self):
        self.assertIsNone(inventory.find_by_guid(self.uid, self.template_rod))
        self.assertIsNone(inventory.find_by_guid(self.uid, self.template_reel))
        self.assemble(self.template_rod, self.template_reel)
        self.assert_spin_full(self.template_rod)
        # Looking up the captured equipment must not turn it into a purchase.
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_purchased_rod_and_template_reel_receive_both_bonuses(self):
        rod = self.purchase("spin_10001_S60L")
        self.assemble(rod, self.template_reel)
        self.assert_spin_full(rod)

    def test_template_rod_and_purchased_reel_receive_both_bonuses(self):
        reel = self.purchase("spin_5274")
        self.assemble(self.template_rod, reel)
        self.assert_spin_full(self.template_rod)

    def test_purchased_parts_keep_additive_and_capped_bonuses(self):
        rod, reel = self.purchase("spin_10001_S60L"), self.purchase("spin_5274")
        self.assemble(rod, reel)
        with state.conn() as c:
            c.execute("UPDATE skill_points SET points=100 WHERE userid=? AND category=2",
                      (self.uid,))
        self.assert_spin_full(rod)

    def test_template_rod_uses_rod_style_even_with_another_rig_category(self):
        # Before template IDs were resolved, rig 19 caused both float and spin
        # fallback categories to contribute and hid the actual rod's 702 skill.
        state.set_progress(self.uid, 100, 1)
        with state.conn() as c:
            for skill, points in ((507, 7), (514, 5)):
                c.execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid, 1, skill, points))
        self.assemble(self.template_rod, self.template_reel, rig_type=19)
        self.assert_spin_full(self.template_rod)
        self.assemble(self.template_rod, self.template_reel, rig_type=12)
        self.assert_spin_full(self.template_rod)

    def test_float_rod_with_template_reel_does_not_receive_spin_skills(self):
        state.set_progress(self.uid, 100, 1)
        with state.conn() as c:
            c.execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid, 1, 507, 7))
        float_rod = self.purchase("match_10025_M130H")
        self.assemble(float_rod, self.template_reel, rig_type=5)
        result = self.bonus(float_rod)
        self.assertEqual(result["categories"], [1])
        self.assertAlmostEqual(result["cast_mult"], 1.35)

    def test_absent_or_foreign_reel_does_not_grant_reel_skill(self):
        rod = self.purchase("spin_10001_S60L")
        foreign = self.purchase("spin_5274", owner=self.other)
        for reel in (None, uuid.uuid4().bytes, foreign):
            with self.subTest(reel=reel):
                self.assemble(rod, reel)
                result = self.bonus(rod)
                self.assertEqual(result["categories"], [2])
                self.assertAlmostEqual(result["cast_mult"], 1.35)

    def test_missing_parts_cannot_create_rod_or_reel_points(self):
        rod, reel = uuid.uuid4().bytes, uuid.uuid4().bytes
        self.assemble(rod, reel)
        result = self.bonus(rod)
        # Existing unknown-rod rig-category fallback is retained, with no
        # invented equipment skills for either of the unavailable parts.
        self.assertEqual(result["categories"], [2])
        self.assertEqual(result["cast_mult"], 1.0)
        self.assertEqual(result["strength_mult"], 1.0)
        self.assertIsNone(self.h._skill_bonus(None, rod))
        self.assertIsNone(self.h._skill_bonus(self.uid, b"short"))

    def test_resolver_failure_preserves_the_other_parts_bonus(self):
        rod = self.purchase("spin_10001_S60L")
        self.assemble(rod, self.template_reel)
        resolver = self.h._system_id_of

        def fail_reel(sess, guid):
            if guid == self.template_reel:
                raise ValueError("broken template element")
            return resolver(sess, guid)

        with patch.object(self.h, "_system_id_of", side_effect=fail_reel), \
                self.assertLogs(level="ERROR"):
            result = self.bonus(rod)
        self.assertAlmostEqual(result["cast_mult"], 1.35)


if __name__ == "__main__":
    unittest.main()
