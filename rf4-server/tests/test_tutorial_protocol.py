"""Tutorial opt-out flags and safe legacy tutorial RPCs, entirely offline."""

import copy
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from rf4proto import phoenix as px
from rf4server import carddrops, dtomodel, handlers, travel, tutorial
from rf4server.templates import Templates, build_profile
from rf4state import accounts, corf, dbutil, inventory, places


def object_spans(payload, tid, layouts):
    """Walk real fields instead of searching for an object-header byte string."""
    if payload[:5] != px.enc_object(tid, b""):
        raise AssertionError("unexpected object type")
    pos, spans = 5, {}
    for field in layouts.get(tid)["fields"]:
        end = travel._skip_field(layouts, tid, field, payload, pos)
        spans[field["name"]] = (pos, end)
        pos = end
    if pos != len(payload):
        raise AssertionError("unconsumed object bytes")
    return spans


def profile_flags(payload, layouts):
    start, end = object_spans(payload, 307, layouts)["hgaijieklek"]
    return struct.unpack("<H", payload[start:end])[0]


def entry_profile(payload, layouts):
    start, end = object_spans(payload, 98765, layouts)["bjipldipkph"]
    return payload[start:end]


class TutorialProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tpl = Templates()
        cls.layouts = dtomodel.Layouts()

    def test_only_native_skip_bits_change_for_both_captured_profiles(self):
        self.assertEqual(tutorial.SKIP_FLAGS, 0x000A)
        self.assertEqual(tutorial.PROFILE_FIELD, "hgaijieklek")
        for source in (self.tpl.get("3/1"), self.tpl.get_full("3/1")):
            start, end = object_spans(source, 307, self.layouts)["hgaijieklek"]
            self.assertEqual(end - start, 2)
            for flags in (0, 1, 2, 4, 8, 0x0191, 0xF5F5, 0xFFFF):
                with self.subTest(source_length=len(source), flags=flags):
                    before = source[:start] + struct.pack("<H", flags) + source[end:]
                    after = tutorial.skip_profile(before)
                    self.assertEqual(profile_flags(after, self.layouts), flags | 0xA)
                    self.assertEqual(after[:start], before[:start])
                    self.assertEqual(after[end:], before[end:])
                    self.assertEqual(len(after), len(before))
                    self.assertEqual(tutorial.skip_profile(after), after)

    def long_profile(self, source):
        profile = build_profile(source, 987654, "钓鱼教程" * 15, 12,
                                balance=123456789, gold=54321,
                                exp_total=2**40, exp_in_level=123, exp_to_next=456)
        avatar = ("https://example.invalid/" + "头像" * 140).encode("utf-8")
        for field in ("pglnncllkih", "jpjpjellifi"):
            start, end = object_spans(profile, 307, self.layouts)[field]
            profile = profile[:start] + struct.pack("<H", len(avatar)) + avatar + profile[end:]
        start, end = object_spans(profile, 307, self.layouts)["hgaijieklek"]
        return profile[:start] + struct.pack("<H", 0x8191) + profile[end:]

    def test_long_nickname_and_native_str16_avatars_are_preserved(self):
        for source in (self.tpl.get("3/1"), self.tpl.get_full("3/1")):
            before = self.long_profile(source)
            after = tutorial.skip_profile(before)
            spans = object_spans(before, 307, self.layouts)
            self.assertEqual(profile_flags(after, self.layouts), 0x819B)
            for name, (start, end) in spans.items():
                if name != "hgaijieklek":
                    with self.subTest(field=name, source_length=len(source)):
                        self.assertEqual(after[start:end], before[start:end])

    def test_map_entry_updates_only_its_embedded_profile_and_is_idempotent(self):
        for cmd in ("1/14", "1/17"):
            for getter in (self.tpl.get, self.tpl.get_full):
                original = getter(cmd)
                self.assertIsNotNone(original)
                start, end = object_spans(original, 98765, self.layouts)["bjipldipkph"]
                for long_fields in (False, True):
                    with self.subTest(cmd=cmd, original_length=len(original), long_fields=long_fields):
                        profile = original[start:end]
                        if long_fields:
                            profile = self.long_profile(profile)
                        before = original[:start] + profile + original[end:]
                        after = tutorial.skip_entry_profile(before)
                        self.assertEqual(after[:start], original[:start])
                        self.assertEqual(after[start + len(profile):], original[end:])
                        self.assertEqual(entry_profile(after, self.layouts), tutorial.skip_profile(profile))
                        self.assertEqual(tutorial.skip_entry_profile(after), after)

    def test_build_profile_centrally_sets_skip_without_changing_account_fields(self):
        for source in (self.tpl.get("3/1"), self.tpl.get_full("3/1")):
            profile = build_profile(source, 7654321, "unchanged_account", 25,
                                    balance=87654321, gold=5432,
                                    exp_total=2**36, exp_in_level=1234, exp_to_next=5678)
            fields = object_spans(profile, 307, self.layouts)
            expected = {"cahhdnicmbn": ("<i", 7654321), "kbobbfmmibp": ("<i", 25),
                        "chcoimbpmbc": ("<q", 2**36), "pkdlooielib": ("<q", 87654321),
                        "hljfpolpjeg": ("<q", 5432)}
            for name, (fmt, value) in expected.items():
                start, end = fields[name]
                self.assertEqual(struct.unpack(fmt, profile[start:end])[0], value)
            self.assertEqual(profile_flags(profile, self.layouts), profile_flags(source, self.layouts) | 0xA)


class TutorialHandlerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tpl = Templates()
        cls.layouts = dtomodel.Layouts()
        # Native fish DTO600 serializes three Int32s. This independent width
        # lets the catch-result walker reach its embedded profile correctly.
        cls.layouts.by_type[600] = {"fields": [{"kind": "val", "size": 4} for _ in range(3)]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-tutorial-rpc-")
        self.patches = []
        db = str(Path(self.tmp.name) / "accounts.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", db)
                redirect.start()
                self.patches.append(redirect)
        self.clock = patch("time.time", return_value=1700000000.0)
        self.clock.start()
        self.uid = accounts.create("tutorial-rpc", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        accounts.set_money(self.uid, 100000)
        accounts.set_gold(self.uid, 70)
        self.sess = handlers.PlayerSession("tutorial-rpc", self.uid, "tutorial-player", 1)
        self.h = handlers.Handlers(self.tpl)
        self.h._conn = Mock()
        for name in ("_schedule_bite", "_schedule_item_push", "_schedule_inventory_sync",
                     "_schedule_rig_push", "_schedule_ticket_sync", "_push_element_refresh"):
            setattr(self.h, name, Mock())
        places.save(self.uid, "level_001_lake")

    def tearDown(self):
        self.clock.stop()
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.tmp.cleanup()

    def call(self, cmd, args=()):
        return self.h.handle(cmd, px.REQUEST_PREFIX + px.encode_args(list(args), tail=0), self.sess)

    def assert_skipped(self, profile):
        self.assertEqual(profile_flags(profile, self.layouts) & 0xA, 0xA)

    def test_login_and_both_entry_commands_keep_flags_without_changing_normal_travel(self):
        self.assert_skipped(self.call("3/1"))
        destination = "level_003_viiveri_lake"
        fee = travel.entry_fee(destination)
        entered = self.call("1/14", [px.enc_string(destination), bytes((px.T_UINT32,)) + px.u32(0)])
        self.assertEqual(handlers.template_map_name(entered), destination)
        self.assert_skipped(entry_profile(entered, self.layouts))
        self.assertEqual(places.load(self.uid), destination)
        self.assertEqual(accounts.get_money(self.uid), 100000 - fee)
        continued = self.call("1/17", [px.enc_string("level_001_lake")])
        self.assertEqual(handlers.template_map_name(continued), destination)
        self.assert_skipped(entry_profile(continued, self.layouts))
        self.assertEqual(accounts.get_money(self.uid), 100000 - fee)
        self.assertEqual(accounts.get_gold(self.uid), 70)
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], 1)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
        self.assert_skipped(self.call("3/1"))

    def test_debug_map_modes_also_return_skipped_profiles(self):
        for mode in ("base", "map", "full"):
            for cmd in ("1/14", "1/17"):
                with self.subTest(mode=mode, cmd=cmd), patch.object(handlers, "PLACE_MODE", mode):
                    reply = self.call(cmd, [px.enc_string("level_001_lake")])
                    self.assert_skipped(entry_profile(reply, self.layouts))

    def test_late_tutorial_rpcs_are_empty_success_even_without_templates(self):
        rod = b"R" * 16
        state = self.h._rig_state(self.uid, rod)
        state.update(in_water=True, fish={"species": "c.carp"}, fish_guid=b"F" * 16,
                     accepted_fish={"species": "c.carp"}, fight_state=(2.0, 2.0, .06))
        before = copy.deepcopy(state)
        account = dict(accounts.get_by_userid(self.uid))
        self.h._rig_collection = Mock(side_effect=AssertionError("tutorial must not rebuild equipment"))
        self.h._held_rod_guid = Mock(side_effect=AssertionError("tutorial must not inspect equipment"))
        self.h._load_rig = Mock(side_effect=AssertionError("tutorial must not load a rig"))
        with patch.object(self.tpl, "get", return_value=None):
            for cmd in ("3/30", "3/31", "3/30", "3/31"):
                self.assertEqual(self.call(cmd), handlers.USE_ITEM_OK)
        self.assertEqual(state, before)
        self.assertEqual(dict(accounts.get_by_userid(self.uid)), account)
        self.assertEqual(inventory.list_items(self.uid), [])
        for name in ("_rig_collection", "_held_rod_guid", "_load_rig", "_schedule_bite",
                     "_schedule_item_push", "_schedule_inventory_sync", "_schedule_rig_push"):
            getattr(self.h, name).assert_not_called()
        self.h._conn.push.assert_not_called()

    def test_ordinary_fish_result_keeps_skip_flags_and_awards_only_real_catch(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 60,
               "length_m": .3, "catch_fish_size": 2, "catch_rarity": 0, "sync_progress": False}
        state = self.h._rig_state(self.uid, rod)
        state.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                     fight_state=(1.0, 1.0, .06))
        with patch.object(self.h, "_skill_bonus", return_value=None), \
                patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
                patch.object(self.h, "_consume_pva"), \
                patch.object(self.h, "_rig_bait", return_value="worm_01"), \
                patch.object(self.h, "_system_id_of", return_value="tele_10112_4"), \
                patch.object(carddrops._RANDOM, "random", return_value=.99):
            reply = self.call("14/4", [b"\x0c" + px.enc_guid(rod)])
        start, end = object_spans(reply, 801, self.layouts)["bjipldipkph"]
        self.assert_skipped(reply[start:end])
        account = accounts.get_by_userid(self.uid)
        self.assertEqual((account["exp"], account["level"]), (300, 2))
        self.assertIsNotNone(corf.pending(self.uid, fish))
        self.assertEqual(accounts.get_money(self.uid), 100000)
        self.assertEqual(accounts.get_gold(self.uid), 70)
        self.h._schedule_bite.assert_not_called()


if __name__ == "__main__":
    unittest.main()
