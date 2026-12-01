"""Damaged equipment cannot be mounted, cast or used to mint a new catch."""
import copy
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto.wire import RpcError
from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, corf, dbutil, inventory, progression, rigs, wear


def mount_args(rod, item, slot=0):
    return (b"\x05\x00\x10" + struct.pack("<I", 0) + b"\x0c" + rod
            + b"\x10" + struct.pack("<I", 0) + b"\x0c" + item
            + b"\x10" + struct.pack("<I", slot) + b"\x00")


class DamagedGearHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-damaged-gear-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("damaged-gear")
        self.other_uid = accounts.create("healthy-gear")
        self.sess = PlayerSession("damage", self.uid, "damaged-gear", 2)
        self.other = PlayerSession("healthy", self.other_uid, "healthy-gear", 2)
        self.h = Handlers(Templates())
        self.h._maintain_tours = Mock()
        self.h._schedule_bite = Mock()
        self.h._schedule_rig_push = Mock()
        self.h._push_element_refresh = Mock()
        self.h._throw_response = Mock(return_value=b"\x00")
        by_class = {}
        for guid, element in self.h._backpack_template_map().items():
            sid = self.h._system_id_of(self.sess, guid)
            definition = items.item_definition(sid or "")
            if definition:
                by_class.setdefault(definition[1], guid)
        self.rod = by_class[3]
        self.reel = by_class[6]
        self.lure = by_class[17]
        self.empty = {"type": 1, "name": "test", "comps": [],
                      "line": None, "reel": None, "tip": None}
        self.save_rig()
        self.hh = patch.object(progression, "activate_happy_hour")
        self.hh_call = self.hh.start()

    def tearDown(self):
        self.hh.stop()
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def save_rig(self, *, reel=None, components=None, userid=None):
        state = dict(self.empty, reel=reel, comps=components or [])
        rigs.save(userid or self.uid, self.rod, state)

    def cast(self, sess=None):
        args = (b"\x03\x00\x0c" + self.rod + b"\x01\x13\x00\x00\x00"
                + struct.pack("<ff", 20.0, 0.0) + b"\x00")
        return self.h.handle("14/2", args, sess or self.sess)

    def fields(self, element):
        tid = int.from_bytes(element[1:5], "little")
        fields, end = dtomodel.decode_body(items.layouts(), tid, element, 5)
        self.assertEqual(end, len(element))
        return fields

    def landing(self, fish=b"F" * 16):
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 1000,
               "length_m": .3, "catch_fish_size": 2, "catch_rarity": 0,
               "sync_progress": False}
        state = self.h._rig_state(self.uid, self.rod)
        state.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                     fight_state=(1.0, 1.0, 1.0))
        return b"\x01\x00\x0c" + self.rod + b"\x00"

    def test_mount_rejects_broken_or_normally_exhausted_reel_before_writing_rig(self):
        for part, broken in (("reel.gear", True), ("reel.spool", False)):
            with self.subTest(part=part):
                if broken:
                    wear.break_gear(self.uid, self.reel, part)
                else:
                    wear.tick(self.uid, self.reel, part, wear.LIMITS[part])
                    self.assertFalse(wear.is_broken(self.uid, self.reel, part))
                before = rigs.load(self.uid, self.rod)
                version = rigs.version()
                with self.assertRaises(RpcError):
                    self.h.handle("17/2", mount_args(self.rod, self.reel), self.sess)
                self.assertEqual(rigs.load(self.uid, self.rod), before)
                self.assertEqual(rigs.version(), version)
                self.h._schedule_rig_push.assert_not_called()
                wear.repair_gear(self.uid, self.reel, part)

    def test_repair_allows_mount_and_cast_again(self):
        wear.break_gear(self.uid, self.reel, "reel.gear")
        with self.assertRaises(RpcError):
            self.h._assert_item_usable(self.sess, self.reel)
        wear.repair_gear(self.uid, self.reel, "reel.gear")
        self.h.handle("17/2", mount_args(self.rod, self.reel), self.sess)
        self.assertEqual(rigs.load(self.uid, self.rod)["reel"], self.reel)
        self.assertEqual(self.cast(), b"\x00")
        self.assertTrue(self.h._rig_state(self.uid, self.rod)["in_water"])
        self.h._schedule_bite.assert_called_once()
        self.hh_call.assert_called_once_with(self.uid)

    def test_broken_cast_leaves_runtime_scheduling_and_happy_hour_untouched(self):
        self.save_rig(reel=self.reel)
        wear.break_gear(self.uid, self.reel, "reel.gear")
        state = self.h._rig_state(self.uid, self.rod)
        state["cast_dist"] = 17.0
        before = copy.deepcopy(state)
        previous = b"P" * 16
        self.h._last_rig = previous
        with self.assertRaises(RpcError):
            self.cast()
        self.assertEqual(state, before)
        self.assertEqual(self.h._last_rig, previous)
        self.h._schedule_bite.assert_not_called()
        self.h._throw_response.assert_not_called()
        self.hh_call.assert_not_called()

    def test_damage_is_account_scoped_and_ignores_nonexistent_reel_parts(self):
        self.save_rig(reel=self.reel, userid=self.other_uid)
        wear.break_gear(self.uid, self.reel, "reel.gear")
        self.h._assert_item_usable(self.other, self.reel)
        self.h._assert_rig_usable(self.other, self.rod)
        self.assertEqual(self.cast(self.other), b"\x00")
        wear.break_gear(self.other_uid, self.reel, "reel.engine")
        self.assertNotIn("reel.engine", self.h._wear_parts(self.other, self.reel))
        self.h._assert_item_usable(self.other, self.reel)

    def test_exhausted_lure_body_is_rejected_at_mount(self):
        wear.tick(self.uid, self.lure, "lure.body", wear.LIMITS["lure.body"])
        before = rigs.load(self.uid, self.rod)
        with self.assertRaises(RpcError):
            self.h.handle("17/2", mount_args(self.rod, self.lure, 300), self.sess)
        self.assertEqual(rigs.load(self.uid, self.rod), before)

    def test_broken_active_rig_cannot_award_new_fish_or_consume_equipment(self):
        self.save_rig(reel=self.reel)
        args = self.landing()
        wear.break_gear(self.uid, self.reel, "reel.gear")
        before = accounts.get_by_userid(self.uid)["exp"]
        with patch.object(self.h, "_wear_fish") as damage, \
                patch.object(self.h, "_consume_bait") as bait, \
                patch.object(self.h, "_consume_pva") as pva:
            with self.assertRaises(RpcError):
                self.h.handle("14/4", args, self.sess)
            damage.assert_not_called()
            bait.assert_not_called()
            pva.assert_not_called()
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], before)
        self.assertIsNone(corf.pending(self.uid, b"F" * 16))
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 0)

    def test_committed_catch_replay_remains_idempotent_after_equipment_breaks(self):
        self.save_rig(reel=self.reel)
        args = self.landing()
        with patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
                patch.object(self.h, "_consume_pva"), \
                patch.object(self.h, "_skill_bonus", return_value=None):
            self.h.handle("14/4", args, self.sess)
            before = accounts.get_by_userid(self.uid)["exp"]
            self.assertGreater(before, 0)
            wear.break_gear(self.uid, self.reel, "reel.gear")
            self.landing()  # same server fish GUID after a lost response
            self.h.handle("14/4", args, self.sess)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], before)
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 1)
        self.assertIsNotNone(corf.pending(self.uid, b"F" * 16))

    def test_cleared_template_lure_hook_stays_absent_after_refresh_and_reconnect(self):
        before = self.fields(self.h._element_for_guid(self.sess, self.lure))
        hooks = before["gpoaffnjbdo"]["items"]
        self.assertTrue(hooks and hooks[0])
        inventory.clear_lure_hook(self.uid, self.lure, 0)
        for _ in range(2):
            fields = self.fields(self.h._element_for_guid(self.sess, self.lure, touch=True))
            self.assertIsNone(fields["gpoaffnjbdo"]["items"][0])
            self.assertEqual(len(fields["gpoaffnjbdo"]["items"]), len(hooks))
        other = self.fields(self.h._element_for_guid(self.other, self.lure))
        self.assertIsNotNone(other["gpoaffnjbdo"]["items"][0])
        dbutil.close_cached()
        reconnected = Handlers(Templates())
        fields = self.fields(reconnected._element_for_guid(self.sess, self.lure))
        self.assertIsNone(fields["gpoaffnjbdo"]["items"][0])
        self.assertEqual(fields[dtomodel.FIELD_GUID], self.lure)
        self.assertIsNotNone(self.fields(reconnected._element_for_guid(self.other, self.lure))[
            "gpoaffnjbdo"]["items"][0])


if __name__ == "__main__":
    unittest.main()
