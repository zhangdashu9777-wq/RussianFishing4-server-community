"""Tour equipment usage flags through native RPCs and isolated player saves."""

import importlib
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, fishing_tours, handlers, items
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, places, rigs, skills, wear
from rf4state import fishing_tours as state


def enc_int(value):
    return bytes((px.T_INT32,)) + px.i32(value)


class TourEquipmentAccessIntegrationTests(unittest.TestCase):
    COPPER = "level_018_moskitnoe"
    SEA = "level_012_north_sea"

    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()
        cls.layouts = items.layouts()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-tour-access-rpc-")
        self.addCleanup(self.tmp.cleanup)
        environment = patch.dict(os.environ, {
            "RF4_LOG_DIR": str(Path(self.tmp.name) / "logs"),
            "RF4_STREAM_STATE_FILE": str(Path(self.tmp.name) / "streams.pkl"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        root = Path(__file__).resolve().parents[1]
        # Redirect all state modules before initializing any account or handler.
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                change.start()
                self.addCleanup(change.stop)
        self.addCleanup(dbutil.close_cached)
        self.now = 1793760000.0
        self.jobs, self.pushes = [], []
        for change in (patch.object(handlers.threading, "Thread", side_effect=self.capture_thread),
                       patch.object(handlers.time, "sleep", return_value=None),
                       patch("time.time", side_effect=lambda: self.now)):
            change.start()
            self.addCleanup(change.stop)
        self.uid = accounts.create("tour-access-rpc", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        accounts.set_money(self.uid, 1000000)
        accounts.set_gold(self.uid, 1000)
        self.sess = handlers.PlayerSession("tour-access-rpc", self.uid, "traveler", 1)
        places.save(self.uid, places.DEFAULT_PLACE)
        self.h = self.new_handler()

    def capture_thread(self, *, target, **kwargs):
        thread = Mock()
        thread.start.side_effect = lambda: self.jobs.append(target)
        return thread

    def new_handler(self):
        handler = handlers.Handlers(self.templates)
        handler._conn = Mock(session=self.sess)
        handler._conn.push.side_effect = lambda main, sub, body: self.pushes.append((main, sub, body))
        handler._schedule_bite = Mock()  # No fishing worker or game process.
        return handler

    def call(self, command, *args):
        return self.h.handle(command, px.REQUEST_PREFIX + px.encode_args(list(args), tail=0), self.sess)

    def decode(self, payload):
        self.assertIsInstance(payload, bytes)
        _kind, obj, end = dtomodel.decode_value(self.layouts, payload)
        self.assertEqual(end, len(payload))
        return obj

    def start(self, place):
        offer = fishing_tours.offer(place)
        purchased = self.call("3/38", px.enc_string(place), b"\x0f", px.enc_long(offer["silver_cents"]))
        self.assertEqual(purchased[:5], b"\x01\x33\x01\x00\x00")
        entered = self.call("1/14", px.enc_string(place), bytes((px.T_UINT32,)) + px.u32(0))
        self.assertEqual(handlers.template_map_name(entered), place)
        return {row["slot"]: row for row in state.asset_rows(self.uid, place)}

    def details(self, guids):
        array = b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
        result = self.decode(self.call("4/5", enc_int(0), array))
        return {obj["fields"][dtomodel.FIELD_GUID]: obj for obj in result["items"]}

    def is_exempt(self, obj):
        return bool(int(obj["fields"].get(items.FIELD_FAVORITE) or 0) & items.USAGE_EXEMPT_BIT)

    def cast(self, rod):
        body = dtomodel.encode_body(self.layouts, 19, {
            "fipljlpnfmc": 25.0, "cdhmoecfblh": 0.0,
            "bopigefkkom": 800.0, "ceicchfhpld": -500.0,
            "kjfbhckmolp": 123.0, "gedbgppklao": "test_water"})
        response = self.decode(self.call("14/2", b"\x0c" + rod,
                                        px.enc_object(19, body), b"\x0d" + px.i32(123)))
        self.assertEqual(response["type"], 800)
        return {obj["fields"][dtomodel.FIELD_GUID]: obj
                for obj in response["fields"]["pbhkmflbgfb"]["items"]}

    def equip(self, rod, component, slot=0):
        payload = self.call("17/2", enc_int(0), b"\x0c" + rod,
                            enc_int(0), b"\x0c" + component, enc_int(slot))
        self.assertEqual(payload[:5], b"\x01\x20\x03\x00\x00")
        # DTO800 ends in a bare GUID array which the general DTO decoder does
        # not support; decode its two item arrays, then check the exact tail.
        result, pos = {}, 5
        for _ in range(2):
            _kind, array, pos = dtomodel.decode_value(self.layouts, payload, pos)
            if array is not None:
                result.update({obj["fields"][dtomodel.FIELD_GUID]: obj for obj in array["items"]})
        if payload[pos] == 0:
            self.assertEqual(pos + 1, len(payload))
        else:
            self.assertEqual(payload[pos], 6)
            count = struct.unpack_from("<H", payload, pos + 1)[0]
            self.assertEqual(pos + 3 + count * 16, len(payload))
        return result

    def assert_progress_unchanged(self, before):
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], 1)
        self.assertEqual(self.sess.level, 1)
        self.assertEqual({cat: skills.get_progress(self.uid, cat) for cat in skills.ALL_CATEGORIES}, before)

    def test_level_one_zero_skill_accounts_receive_and_cast_both_presets_only(self):
        before = {cat: skills.get_progress(self.uid, cat) for cat in skills.ALL_CATEGORIES}
        self.assertTrue(all(value == 0.0 for value in before.values()))
        for place in (self.COPPER, self.SEA):
            with self.subTest(place=place):
                assets = self.start(place)
                guids = {bytes(row["asset_guid"]) for row in assets.values()}
                owned = {inventory.add_purchase(self.uid, item_id)[0]
                         for item_id in {row["item_id"] for row in assets.values()}}
                page = self.call("4/4", enc_int(0))
                listed = {page[pos:pos + 16] for pos in range(3, len(page), 16)}
                self.assertTrue((guids | owned) <= listed)
                details = self.details(sorted(guids | owned))
                for slot, row in assets.items():
                    self.assertEqual(self.is_exempt(details[bytes(row["asset_guid"])]),
                                     not slot.startswith("boat_ticket"), slot)
                self.assertFalse(any(self.is_exempt(details[guid]) for guid in owned))
                rod = bytes(assets["rod"]["asset_guid"])
                expected = items.rig_guids(rigs.load(self.uid, rod)) | {rod}
                cast = self.cast(rod)
                self.assertEqual(set(cast), expected)
                self.assertTrue(all(self.is_exempt(obj) for obj in cast.values()))
                self.assert_progress_unchanged(before)

    def test_owned_reel_disables_rod_wide_exemption_and_rental_reel_restores_it(self):
        assets = self.start(self.COPPER)
        rod, rental_reel = (bytes(assets[slot]["asset_guid"]) for slot in ("rod", "reel"))
        owned_reel, _ = inventory.add_purchase(self.uid, assets["reel"]["item_id"])
        updated = self.equip(rod, owned_reel)
        self.assertFalse(self.is_exempt(updated[rod]))
        self.assertFalse(self.is_exempt(updated[owned_reel]))
        details = self.details([rod, owned_reel, rental_reel])
        self.assertFalse(self.is_exempt(details[rod]))
        self.assertFalse(self.is_exempt(details[owned_reel]))
        self.assertTrue(self.is_exempt(details[rental_reel]))
        self.assertEqual(rigs.load(self.uid, rod)["reel"], owned_reel)
        updated = self.equip(rod, rental_reel)
        self.assertTrue(self.is_exempt(updated[rod]))
        self.assertTrue(self.is_exempt(self.details([rod])[rod]))
        self.assertEqual(rigs.load(self.uid, rod)["reel"], rental_reel)

    def test_failed_rig_encoding_cannot_exempt_fallback_sample_rod(self):
        assets = self.start(self.COPPER)
        rod = bytes(assets["rod"]["asset_guid"])
        with patch.object(items, "apply_rig", return_value=None):
            self.assertFalse(self.is_exempt(self.details([rod])[rod]))
        self.assertTrue(self.is_exempt(self.details([rod])[rod]))

    def test_owned_rod_does_not_inherit_rental_accessory_exemption(self):
        assets = self.start(self.SEA)
        owned_rod, _ = inventory.add_purchase(self.uid, assets["rod"]["item_id"])
        rental_reel = bytes(assets["reel"]["asset_guid"])
        self.equip(owned_rod, rental_reel)
        details = self.details([owned_rod, rental_reel])
        self.assertFalse(self.is_exempt(details[owned_rod]))
        self.assertTrue(self.is_exempt(details[rental_reel]))

    def test_legacy_owned_lure_hook_revokes_lure_and_rod_exemption_until_removed(self):
        assets = self.start(self.SEA)
        rod, lure = (bytes(assets[slot]["asset_guid"]) for slot in ("rod", "lure"))
        self.assertTrue(all(self.is_exempt(obj) for obj in self.details([rod, lure]).values()))
        owned_hook, _ = inventory.add_purchase(self.uid, "old_triplehook")
        # Current RPCs reject changing rental lure hooks, but legacy saves can
        # still carry an owned hook override. Exercise that real persisted form.
        inventory.set_lure_hook(self.uid, lure, 0, owned_hook, "old_triplehook")
        details = self.details([rod, lure, owned_hook])
        self.assertEqual(set(details), {rod, lure, owned_hook})
        self.assertFalse(any(self.is_exempt(obj) for obj in details.values()))
        with inventory.conn() as c:
            c.execute("DELETE FROM lure_hooks WHERE userid=? AND lure_guid=?",
                      (self.uid, lure))
        restored = self.details([rod, lure, owned_hook])
        self.assertTrue(self.is_exempt(restored[rod]))
        self.assertTrue(self.is_exempt(restored[lure]))
        self.assertFalse(self.is_exempt(restored[owned_hook]))

    def test_empty_legacy_lure_hook_slot_does_not_count_as_owned_accessory(self):
        assets = self.start(self.SEA)
        rod, lure = (bytes(assets[slot]["asset_guid"]) for slot in ("rod", "lure"))
        inventory.clear_lure_hook(self.uid, lure, 0)
        details = self.details([rod, lure])
        self.assertEqual(set(details), {rod, lure})
        self.assertTrue(all(self.is_exempt(obj) for obj in details.values()))

    def test_split_bait_keeps_rental_exemption_and_owned_bait_stays_restricted(self):
        assets = self.start(self.COPPER)
        rod, stock = (bytes(assets[slot]["asset_guid"]) for slot in ("rod", "spare_bait"))
        owned, _ = inventory.add_purchase(self.uid, assets["spare_bait"]["item_id"],
                                          stackable=True, qty=20)
        self.equip(rod, stock, slot=350)
        mounted = next(comp[1] for comp in rigs.load(self.uid, rod)["comps"] if comp[2] == 350)
        self.assertNotEqual(mounted, stock)
        self.assertEqual(inventory.find_by_guid(self.uid, mounted)["count"], 1)
        details = self.details([rod, stock, mounted, owned])
        self.assertTrue(all(self.is_exempt(details[guid]) for guid in (rod, stock, mounted)))
        self.assertFalse(self.is_exempt(details[owned]))

    def test_reconnect_rebuilds_exemption_without_changing_skill_progress(self):
        before = {cat: skills.get_progress(self.uid, cat) for cat in skills.ALL_CATEGORIES}
        assets = self.start(self.SEA)
        guids = sorted(bytes(row["asset_guid"]) for row in assets.values())
        deadline = state.active(self.uid, self.SEA)["expires_at"]
        self.now += 60
        dbutil.close_cached()
        self.sess = handlers.PlayerSession("tour-access-reconnect", self.uid, "traveler", 1)
        self.h = self.new_handler()
        details = self.details(guids)
        for slot, row in assets.items():
            self.assertEqual(self.is_exempt(details[bytes(row["asset_guid"])]),
                             not slot.startswith("boat_ticket"), slot)
        self.assertEqual(state.active(self.uid, self.SEA)["expires_at"], deadline)
        self.assert_progress_unchanged(before)

    def test_norway_boat_keeps_native_ticket_flags_and_tour_deadline(self):
        assets = self.start(self.SEA)
        boat = bytes(assets["boat_ticket"]["asset_guid"])
        self.assertFalse(self.is_exempt(self.details([boat])[boat]))
        self.now += 15000
        self.call("3/1")
        reply = self.decode(self.call("3/7", enc_int(1), b"\x0c" + boat))
        self.assertEqual(reply["type"], 162)
        self.assertEqual(reply["fields"][dtomodel.FIELD_GUID], boat)
        self.assertFalse(self.is_exempt(reply))
        self.assertTrue(reply["fields"][items.TICKET_ACTIVE_FIELD])
        start = reply["fields"][items.TICKET_EXPIRES_FIELD]
        anchor = self.sess.tour_clock_anchor
        clock = anchor[0] + (self.now - anchor[1]) * 24 / 60
        self.assertEqual(7200 + min(start, clock - 1) - (clock - 1), 1200)
        self.assertEqual(self.h._tour_boat_state(self.sess, boat), (True, start))

    def test_expiry_still_reclaims_all_rentals_and_preserves_owned_same_models(self):
        assets = self.start(self.COPPER)
        guids = {bytes(row["asset_guid"]) for row in assets.values()}
        owned = {inventory.add_purchase(self.uid, item_id)[0]
                 for item_id in {row["item_id"] for row in assets.values()}}
        self.now = state.active(self.uid, self.COPPER)["expires_at"]
        self.call("3/1")
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) is None for guid in guids))
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) is not None for guid in owned))
        details = self.details(sorted(guids | owned))
        self.assertEqual(set(details), owned)
        self.assertFalse(any(self.is_exempt(obj) for obj in details.values()))
        self.assertTrue(any((main, sub) == (4, 21) for main, sub, _ in self.pushes))

    def test_usage_exemption_does_not_allow_casting_broken_equipment(self):
        assets = self.start(self.COPPER)
        rod = bytes(assets["rod"]["asset_guid"])
        element = self.h._element_for_guid(self.sess, rod)
        parts = wear.parts_in_element(element)
        self.assertIn("rod.blank", parts)
        wear.break_gear(self.uid, rod, "rod.blank")
        self.assertTrue(self.is_exempt(self.decode(self.h._element_for_guid(self.sess, rod))))
        # Test before the existing periodic replacement routine runs; using
        # broken equipment must fail even though its rental flag is present.
        self.h._tour_check_at[self.uid] = self.now + 5
        with self.assertRaisesRegex(RpcError, "装备已损坏"):
            self.cast(rod)
        self.h._schedule_bite.assert_not_called()

    def delayed_refresh(self, transition):
        assets = self.start(self.COPPER)
        guid = bytes(assets["rod"]["asset_guid"])
        deadline = state.active(self.uid, self.COPPER)["expires_at"]
        self.jobs.clear()
        self.pushes.clear()
        self.h._push_element_refresh(self.sess, [guid])
        self.assertEqual(len(self.jobs), 1)

        def advance(delay):
            if delay == 1.5:
                transition(guid, deadline)

        with patch.object(handlers.time, "sleep", side_effect=advance):
            self.jobs.pop()()
        objects = []
        for main, sub, payload in self.pushes:
            if (main, sub) != (4, 22):
                continue
            kind, array, end = dtomodel.decode_value(self.layouts, payload)
            self.assertEqual(kind, "arr")
            self.assertEqual(payload[end:], b"\x01")
            objects.extend(array["items"])
        return guid, objects

    def test_delayed_push_rechecks_deadline_before_periodic_cleanup(self):
        def transition(guid, deadline):
            self.now = deadline
            state.tick(self.uid, deadline)

        guid, objects = self.delayed_refresh(transition)
        self.assertEqual(len(objects), 2)
        self.assertTrue(self.is_exempt(objects[0]))
        self.assertFalse(self.is_exempt(objects[1]))
        self.assertIsNotNone(inventory.find_by_guid(self.uid, guid))

    def test_delayed_push_rechecks_revocation_instead_of_reusing_encoded_flag(self):
        def transition(guid, deadline):
            with state.conn() as c:
                c.execute("UPDATE fishing_tour_assets SET revoked_at=? WHERE userid=? AND asset_guid=?",
                          (self.now, self.uid, guid))

        _guid, objects = self.delayed_refresh(transition)
        self.assertEqual(len(objects), 2)
        self.assertTrue(self.is_exempt(objects[0]))
        self.assertFalse(self.is_exempt(objects[1]))

    def test_delayed_push_does_not_restore_inventory_removed_on_expiry(self):
        def transition(guid, deadline):
            self.now = deadline
            state.tick(self.uid, deadline)
            state.expire(self.uid)

        guid, objects = self.delayed_refresh(transition)
        self.assertEqual(len(objects), 1)
        self.assertTrue(self.is_exempt(objects[0]))
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))


if __name__ == "__main__":
    unittest.main()
