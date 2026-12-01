"""Real handler tests for partial line loss, persistent equipment and stale fish."""
import copy
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4server import dtomodel, handlers, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, corf, dbutil, inventory, progression, rigs, wear


class LineBreakHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-linebreak-handlers-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("Line break angler")
        self.other_uid = accounts.create("Other line break angler")
        self.sess = PlayerSession("linebreak", self.uid, "Line break angler", 2)
        self.other = PlayerSession("other-linebreak", self.other_uid, "Other angler", 2)
        self.h = self.handler()
        by_class = {}
        for guid in self.h._backpack_template_map():
            definition = items.item_definition(self.h._system_id_of(self.sess, guid) or "")
            if definition:
                by_class.setdefault(definition[1], guid)
        self.rod = by_class[3]
        self.template_line = by_class[11]
        self.template_bait = by_class[27]
        self.reel = by_class[6]

    def tearDown(self):
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def handler(self):
        handler = Handlers(Templates())
        handler._maintain_tours = Mock()
        handler._schedule_rig_push = Mock()
        handler._push_element_refresh = Mock()
        handler._push_removed_guids = Mock()
        return handler

    def purchase(self, sid, count=1):
        return inventory.add_purchase(self.uid, sid, amount=count)[0]

    def save(self, line, *, components=(), rod=None, sess=None, distance=25):
        rod, sess = rod or self.rod, sess or self.sess
        state = {"type": 1, "name": "linebreak-test", "line": line,
                 "reel": self.reel, "comps": list(components), "tip": None}
        rigs.save(sess.userid, rod, state)
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 1000,
               "length_m": .3, "catch_fish_size": 2, "catch_rarity": 0,
               "sync_progress": False}
        self.h._rig_state(sess.userid, rod).update(
            in_water=True, cast_dist=distance, accepted_fish=cfg, fish=cfg,
            fish_guid=b"F" * 16, push_fish_guid=b"F" * 16,
            fight_state=(1.0, 1.0, 1.0), fight_had_fish=True, gen=7)
        return state

    def break_line(self, line, state, *, rod=None, sess=None):
        with patch.object(wear, "pick_weakest", return_value=(1.0, line, "line", "line")), \
                patch.object(handlers.random, "uniform", return_value=1.0), \
                patch.object(wear, "break_gear", wraps=wear.break_gear) as hard_break:
            result = self.h._break_weakest_piece(sess or self.sess, rod or self.rod,
                                                 state, 100, force=True)
        hard_break.assert_not_called()
        self.assertTrue(result["broken"])
        return result

    def fields(self, guid, *, handler=None, sess=None):
        element = (handler or self.h)._element_for_guid(sess or self.sess, guid)
        self.assertIsNotNone(element)
        fields, end = dtomodel.decode_body(items.layouts(), int.from_bytes(element[1:5], "little"),
                                          element, 5)
        self.assertEqual(end, len(element))
        return fields

    def removed(self):
        return {guid for call in self.h._push_removed_guids.call_args_list for guid in call.args[0]}

    def refreshed(self):
        return {guid for call in self.h._push_element_refresh.call_args_list for guid in call.args[1]}

    def test_partial_line_break_keeps_guid_length_and_proportional_wear_after_relogin(self):
        line = self.purchase("braid_15001", 100)
        wear.tick(self.uid, line, "line", wear.LIMITS["line"] * .2)
        state = self.save(line, distance=25)
        self.break_line(line, state)
        self.assertEqual(inventory.find_by_guid(self.uid, line)["count"], 75)
        self.assertEqual(rigs.load(self.uid, self.rod)["line"], line)
        self.assertAlmostEqual(wear.cond(self.uid, line, "line"), .6)
        self.assertFalse(wear.is_broken(self.uid, line, "line"))
        self.assertNotIn(line, self.removed())
        dbutil.close_cached()
        reconnected = self.handler()
        fields = self.fields(line, handler=reconnected)
        self.assertEqual(fields[dtomodel.FIELD_GUID], line)
        self.assertEqual(fields[dtomodel.FIELD_COUNT], 75)
        self.assertAlmostEqual(fields[wear.FIELD_COND], .6, places=6)
        self.assertAlmostEqual(fields[wear.FIELD_WEAR], .6, places=6)
        self.assertFalse(fields[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        reconnected._assert_item_usable(self.sess, line)

    def test_exhausted_line_removes_only_lost_items_and_preserves_remaining_bait_stack(self):
        line = self.purchase("braid_15001", 5)
        leader = self.purchase("br_leader_40123")
        braided_leader = self.purchase("br_leader_40077", 10)
        hook = self.purchase("c_hook_20712")
        lure = self.purchase("spinnerbaits_1002")
        bait = self.purchase("bloodworm", 6)
        components = [[13, leader, 150], [15, braided_leader, 151],
                      [12, hook, 0], [17, lure, 300], [27, bait, 0]]
        state = self.save(line, components=components, distance=20)
        self.break_line(line, state)
        saved = rigs.load(self.uid, self.rod)
        self.assertIsNone(saved["line"])
        self.assertEqual(saved["reel"], self.reel)
        self.assertEqual(saved["comps"], [])
        for guid in (line, leader, braided_leader, hook, lure):
            self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        self.assertEqual(inventory.find_by_guid(self.uid, bait)["count"], 5)
        self.assertEqual(self.removed(), {line, leader, braided_leader, hook, lure})
        self.assertNotIn(bait, self.removed())
        self.assertIn(bait, self.refreshed())
        self.assertFalse(self.fields(bait)[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)

    def test_unknown_distance_loses_one_meter_and_remaining_one_meter_is_not_a_full_spool(self):
        line = self.purchase("braid_15001", 2)
        state = self.save(line, distance=None)
        self.break_line(line, state)
        self.assertEqual(inventory.find_by_guid(self.uid, line)["count"], 1)
        self.assertEqual(self.fields(line)[dtomodel.FIELD_COUNT], 1)
        dbutil.close_cached()
        self.assertEqual(self.fields(line, handler=self.handler())[dtomodel.FIELD_COUNT], 1)

    def test_template_line_last_meter_persists_then_disappears_at_zero(self):
        inventory.set_template_count(self.uid, self.template_line, 2)
        state = self.save(self.template_line, distance=1)
        self.break_line(self.template_line, state)
        self.assertEqual(inventory.template_count(self.uid, self.template_line), 1)
        dbutil.close_cached()
        self.assertEqual(self.fields(self.template_line, handler=self.handler())[dtomodel.FIELD_COUNT], 1)
        self.assertNotIn(self.template_line, inventory.discarded_guids(self.uid))
        state = self.save(self.template_line, distance=5)
        self.break_line(self.template_line, state)
        self.assertEqual(inventory.template_count(self.uid, self.template_line), 0)
        self.assertIn(self.template_line, inventory.discarded_guids(self.uid))
        self.assertIsNone(rigs.load(self.uid, self.rod)["line"])
        self.assertIn(self.template_line, self.removed())

    def test_template_bait_consumes_one_and_never_discards_the_whole_stack(self):
        inventory.set_template_count(self.uid, self.template_line, 100)
        inventory.set_template_count(self.uid, self.template_bait, 6)
        state = self.save(self.template_line, components=[[27, self.template_bait, 0]], distance=10)
        self.break_line(self.template_line, state)
        self.assertEqual(inventory.template_count(self.uid, self.template_bait), 5)
        self.assertNotIn(self.template_bait, inventory.discarded_guids(self.uid))
        self.assertNotIn(self.template_bait, self.removed())
        self.assertIn(self.template_bait, self.refreshed())
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"], [])

    def test_hook_break_removes_the_last_attached_bait_but_keeps_line_and_lure(self):
        line = self.purchase("braid_15001", 100)
        hook = self.purchase("c_hook_20712")
        lure = self.purchase("spinnerbaits_1002")
        bait = self.purchase("bloodworm")
        state = self.save(line, components=[[12, hook, 0], [17, lure, 300], [27, bait, 0]])
        with patch.object(wear, "pick_weakest", return_value=(1.0, hook, "hook", "hook")):
            result = self.h._break_weakest_piece(self.sess, self.rod, state, 100, force=True)
        self.assertTrue(result["broken"])
        self.assertTrue(wear.is_broken(self.uid, hook, "hook"))
        self.assertIsNone(inventory.find_by_guid(self.uid, hook))
        self.assertIsNone(inventory.find_by_guid(self.uid, bait))
        self.assertIsNotNone(inventory.find_by_guid(self.uid, lure))
        self.assertEqual(inventory.find_by_guid(self.uid, line)["count"], 100)
        self.assertEqual(wear.cond(self.uid, line, "line"), 1.0)
        self.assertEqual(rigs.load(self.uid, self.rod)["line"], line)
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"], [[17, lure, 300]])
        self.assertEqual(self.removed(), {hook, bait})

    def test_break_invalidates_only_its_cast_and_stale_landing_cannot_award_fish(self):
        line = self.purchase("braid_15001", 100)
        other_line = self.purchase("braid_15001", 100)
        other_rod = b"O" * 16
        other_state = self.save(other_line, rod=other_rod, distance=10)
        other_runtime = copy.deepcopy(self.h._rig_state(self.uid, other_rod))
        foreign_state = self.save(self.template_line, sess=self.other, distance=10)
        foreign_runtime = copy.deepcopy(self.h._rig_state(self.other_uid, self.rod))
        state = self.save(line, distance=25)
        runtime = self.h._rig_state(self.uid, self.rod)
        self.break_line(line, state)
        self.assertFalse(runtime["in_water"])
        self.assertGreater(runtime["gen"], 7)
        for key in ("accepted_fish", "fish", "fish_guid", "fight_state", "push_fish_guid"):
            self.assertIsNone(runtime[key], key)
        self.assertEqual(self.h._rig_state(self.uid, other_rod), other_runtime)
        self.assertEqual(rigs.load(self.uid, other_rod), other_state)
        self.assertEqual(self.h._rig_state(self.other_uid, self.rod), foreign_runtime)
        self.assertEqual(rigs.load(self.other_uid, self.rod), foreign_state)
        self.assertEqual(inventory.find_by_guid(self.uid, other_line)["count"], 100)
        self.assertIsNone(inventory.template_count(self.other_uid, self.template_line))
        self.assertFalse(wear.is_broken(self.other_uid, self.template_line, "line"))
        # A delayed client fight/landing packet cannot revive the server's lost fish.
        runtime["fight_state"] = (1.0, 1.0, 1.0)
        before = accounts.get_by_userid(self.uid)["exp"]
        with patch.object(progression, "award_catch", side_effect=AssertionError("lost fish must not be awarded")):
            reply = self.h.handle("14/4", b"\x01\x00\x0c" + self.rod + b"\x00", self.sess)
        self.assertIsInstance(reply, bytes)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], before)
        self.assertIsNone(corf.pending(self.uid, b"F" * 16))


if __name__ == "__main__":
    unittest.main()
