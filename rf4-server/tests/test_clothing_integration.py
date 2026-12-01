"""Clothing RPCs and delayed deliveries on disposable, fully isolated saves."""
import importlib
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from rf4server.fixtureids import fixture_id
from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import dtomodel, items, travel
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, equipment, inventory, places


BODY_GUID = fixture_id("CLOTHING_BODY")
SLOT_CLASSES = {5: 22, 6: 23, 7: 37, 8: 25, 9: 21, 10: 24}
CLOTHES = {5: "b_cap_35003", 6: "rain_suit_jaket", 7: "rain_suit_pants",
           8: "waders", 9: "spin_gloves"}
REAL_THREAD = threading.Thread


def enc_int(value):
    return bytes((px.T_INT32,)) + px.i32(value)


class ClothingIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tpl = Templates()
        cls.layouts = items.layouts()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-clothing-rpc-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                change.start()
                self.patches.append(change)
        self.jobs = []
        self.pushes = []
        for change in (patch("rf4server.handlers.threading.Thread", side_effect=self.capture_thread),
                       patch("rf4server.handlers.time.sleep", return_value=None)):
            change.start()
            self.patches.append(change)
        self.uid = accounts.create("clothing-rpc")
        self.other_uid = accounts.create("clothing-other")
        self.sess = PlayerSession("clothing-rpc", self.uid, "clothing-rpc", 2)
        places.save(self.uid, "level_001_lake")
        self.h = self.new_handler()
        # Materialize the starter bait before comparing complete inventory.
        self.h._backpack_page(self.sess)
        self.jobs.clear()
        self.pushes.clear()

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.tmp.cleanup()

    def capture_thread(self, *, target, **kwargs):
        self.jobs.append(target)
        return Mock()

    def new_handler(self):
        handler = Handlers(self.tpl)
        handler._conn = Mock(session=self.sess)
        handler._conn.push.side_effect = lambda main, sub, body: self.pushes.append((main, sub, body))
        return handler

    def call(self, command, *args):
        return self.h.handle(command, px.REQUEST_PREFIX + px.encode_args(list(args), tail=0), self.sess)

    def equip(self, slot, guid):
        response = self.call("11/2", bytes((px.T_UINT32,)) + struct.pack("<I", slot), b"\x0c" + guid)
        self.assertEqual(response, b"\x01" + struct.pack("<IH", 136, slot) + guid)
        return response

    def unequip(self, slot):
        response = self.call("11/3", bytes((px.T_UINT32,)) + struct.pack("<I", slot))
        self.assertEqual(response, b"\x01" + struct.pack("<IH", 136, slot) + bytes(16))
        return response

    def buy(self, item_id, userid=None):
        self.assertIsNotNone(items.item_definition(item_id))
        guid, count = inventory.add_purchase(self.uid if userid is None else userid,
                                             item_id, stackable=False)
        self.assertEqual(count, 1)
        return guid

    def snapshot(self):
        return [tuple(row) for row in inventory.conn().execute(
            "SELECT * FROM inventory WHERE userid=? ORDER BY id", (self.uid,))]

    def fields(self, guid):
        element = self.h._element_for_guid(self.sess, guid)
        self.assertIsNotNone(element)
        kind, obj, end = dtomodel.decode_value(self.layouts, element, 0)
        self.assertEqual((kind, end), ("obj", len(element)))
        return obj["fields"]

    def array(self, payload, *, push=False):
        kind, value, end = dtomodel.decode_value(self.layouts, payload, 0)
        self.assertEqual(kind, "arr")
        self.assertEqual(payload[end:], b"\x01" if push else b"")
        return value["items"]

    def slots(self, payload=None):
        payload = self.call("11/1") if payload is None else payload
        self.assertEqual(payload[:4], b"\x03\x02\x36\x35")
        count = struct.unpack_from("<H", payload, 4)[0]
        self.assertEqual(len(payload), 6 + 23 * count)
        result = {}
        for pos in range(6, len(payload), 23):
            self.assertEqual(payload[pos:pos + 5], b"\x01\x88\x00\x00\x00")
            result[struct.unpack_from("<H", payload, pos + 5)[0]] = payload[pos + 7:pos + 23]
        return result

    def page(self):
        payload = self.call("4/4", enc_int(0))
        self.assertEqual(payload[0], 6)
        count = struct.unpack_from("<H", payload, 1)[0]
        self.assertEqual(len(payload), 3 + count * 16)
        return [payload[pos:pos + 16] for pos in range(3, len(payload), 16)]

    def details(self, *guids):
        guid_array = b"\x06" + struct.pack("<H", len(guids)) + b"".join(guids)
        return self.array(self.call("4/5", enc_int(0), guid_array))

    def inventory_pushes(self, guid):
        result = []
        for main, sub, payload in self.pushes:
            if (main, sub) == (4, 22):
                for obj in self.array(payload, push=True):
                    if obj["fields"].get(dtomodel.FIELD_GUID) == guid:
                        result.append(obj["fields"])
        return result

    def run_jobs(self):
        jobs, self.jobs = self.jobs, []
        for job in jobs:
            job()

    def entry_slots(self, command="1/14"):
        payload = self.call(command, px.enc_string("level_001_lake"),
                            bytes((px.T_UINT32,)) + px.u32(0))
        self.assertEqual(payload[:5], px.enc_object(98765, b""))
        pos, result = 5, None
        for field in self.layouts.get(98765)["fields"]:
            end = travel._skip_field(self.layouts, 98765, field, payload, pos)
            if field["name"] == "mffkgngcfgb":
                result = self.slots(payload[pos:end])
            pos = end
        self.assertEqual(pos, len(payload))
        self.assertIsNotNone(result)
        return result

    def test_default_clothing_is_marked_equipped_without_removing_backpack_items(self):
        slots = self.slots()
        page = self.page()
        for slot in (6, 7, 8):
            guid = slots[slot]
            self.assertIn(guid, page)
            fields = self.fields(guid)
            self.assertEqual(fields["odflendafcg"], BODY_GUID)
            self.assertEqual(fields[dtomodel.FIELD_CONTAINER], 0)
            sid = items.def_index_map()[fields[dtomodel.FIELD_DEF]]
            self.assertEqual(items.item_definition(sid)[1], SLOT_CLASSES[slot])

    def test_each_available_clothing_kind_equips_and_unequips_without_consumption(self):
        self.assertEqual(items.CLOTHING_SLOT_CLASSES, SLOT_CLASSES)
        for slot, sid in CLOTHES.items():
            with self.subTest(slot=slot, item=sid):
                guid = self.buy(sid)
                before, page = self.snapshot(), self.page()
                used = self.call("4/1", enc_int(0))
                self.equip(slot, guid)
                self.equip(slot, guid)  # Retransmission must not consume a second item.
                self.assertEqual(self.fields(guid)["odflendafcg"], BODY_GUID)
                self.assertEqual(self.fields(guid)[dtomodel.FIELD_CONTAINER], 0)
                self.assertEqual(self.slots()[slot], guid)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.page(), page)
                self.assertEqual(self.call("4/1", enc_int(0)), used)
                self.unequip(slot)
                self.unequip(slot)
                self.assertIsNone(self.fields(guid)["odflendafcg"])
                self.assertNotIn(slot, self.slots())
                self.assertEqual(self.snapshot(), before)

    def test_replacement_refreshes_both_old_and_new_and_details_keep_current_parent(self):
        first, second = self.buy("rain_suit_jaket"), self.buy("longsleeve_1")
        self.equip(6, first)
        self.run_jobs()
        self.pushes.clear()
        before = self.snapshot()
        self.equip(6, second)
        self.assertTrue(self.inventory_pushes(first))
        self.assertTrue(self.inventory_pushes(second))
        self.run_jobs()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.slots()[6], second)
        self.assertTrue(self.inventory_pushes(first))
        self.assertTrue(self.inventory_pushes(second))
        self.assertTrue(all(f["odflendafcg"] is None for f in self.inventory_pushes(first)))
        self.assertTrue(all(f["odflendafcg"] == BODY_GUID for f in self.inventory_pushes(second)))
        detail = {obj["fields"][dtomodel.FIELD_GUID]: obj["fields"] for obj in self.details(first, second)}
        self.assertIsNone(detail[first]["odflendafcg"])
        self.assertEqual(detail[second]["odflendafcg"], BODY_GUID)

    def test_relogin_and_map_entry_preserve_replacements_and_explicit_empty_slots(self):
        guid = self.buy("rain_suit_jaket")
        self.equip(6, guid)
        self.unequip(7)
        self.jobs.clear()
        dbutil.close_cached()
        self.h = self.new_handler()
        self.assertEqual(self.slots()[6], guid)
        self.assertNotIn(7, self.slots())
        self.assertEqual(self.fields(guid)["odflendafcg"], BODY_GUID)
        for command in ("1/14", "1/17"):
            entered = self.entry_slots(command)
            self.assertEqual(entered[6], guid)
            self.assertNotIn(7, entered)

    def test_bad_or_foreign_equipment_requests_leave_inventory_and_slots_unchanged(self):
        own_hat = self.buy("b_cap_35003")
        foreign = self.buy("rain_suit_jaket", self.other_uid)
        before, slots = self.snapshot(), self.slots()
        for slot, guid in ((6, bytes.fromhex("fedcba98765432100123456789abcdef")),
                           (6, foreign), (6, own_hat), (10, own_hat)):
            with self.subTest(slot=slot, guid=guid.hex()):
                with self.assertRaises(RpcError):
                    self.call("11/2", bytes((px.T_UINT32,)) + struct.pack("<I", slot), b"\x0c" + guid)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.slots(), slots)
        self.assertIsNotNone(inventory.find_by_guid(self.other_uid, foreign))

    def test_unknown_storage_does_not_leak_backpack_clothing(self):
        guid = self.buy("rain_suit_jaket")
        self.equip(6, guid)
        self.assertEqual(self.call("4/4", enc_int(99)), b"\x06\x00\x00")
        self.assertEqual(self.array(self.call("4/5", enc_int(99),
                                             b"\x06\x01\x00" + guid)), [])
        self.assertIn(guid, self.page())

    def test_pending_single_delivery_and_retry_read_latest_equipment_state(self):
        guid = self.buy("rain_suit_jaket")
        self.h._schedule_item_push(guid, "rain_suit_jaket")
        jobs, self.jobs = self.jobs, []
        self.assertTrue(jobs)
        with patch.object(self.h, "_refresh_clothing"):
            self.equip(6, guid)
            sleeps = 0
            def sleep(_delay):
                nonlocal sleeps
                sleeps += 1
                if sleeps == 2:
                    self.unequip(6)
            with patch("rf4server.handlers.time.sleep", side_effect=sleep):
                for job in jobs:
                    job()
        states = self.inventory_pushes(guid)
        self.assertEqual(len(states), 2)
        self.assertEqual(states[0]["odflendafcg"], BODY_GUID)
        self.assertIsNone(states[-1]["odflendafcg"])

    def test_pending_purchase_batch_and_retry_do_not_replay_pre_equip_payload(self):
        guid = self.buy("rain_suit_jaket")
        self.h._push_many([("rain_suit_jaket", guid, 1)])
        jobs, self.jobs = self.jobs, []
        self.assertTrue(jobs)
        with patch.object(self.h, "_refresh_clothing"):
            self.equip(6, guid)
            sleeps = 0
            def sleep(_delay):
                nonlocal sleeps
                sleeps += 1
                if sleeps == 2:
                    self.unequip(6)
            with patch("rf4server.handlers.time.sleep", side_effect=sleep):
                for job in jobs:
                    job()
        states = self.inventory_pushes(guid)
        self.assertEqual(len(states), 2)
        self.assertEqual(states[0]["odflendafcg"], BODY_GUID)
        self.assertIsNone(states[-1]["odflendafcg"])

    def test_pending_login_sync_uses_current_equipment_not_scheduling_snapshot(self):
        guid = self.buy("rain_suit_jaket")
        with patch.object(self.h, "_pushable_items", return_value=[(guid, "rain_suit_jaket", 1)]):
            self.h._schedule_inventory_sync(self.sess)
        jobs, self.jobs = self.jobs, []
        self.assertTrue(jobs)
        with patch.object(self.h, "_refresh_clothing"):
            self.equip(6, guid)
        for job in jobs:
            job()
        self.assertTrue(self.inventory_pushes(guid))
        self.assertTrue(all(f["odflendafcg"] == BODY_GUID for f in self.inventory_pushes(guid)))

    def test_discard_equipped_purchase_clears_slot_and_pending_delivery_cannot_revive_it(self):
        guid = self.buy("rain_suit_jaket")
        self.equip(6, guid)
        self.h._push_many([("rain_suit_jaket", guid, 1)])
        self.call("4/7", enc_int(0), b"\x06\x01\x00" + guid)
        self.pushes.clear()
        self.run_jobs()
        self.assertEqual(self.inventory_pushes(guid), [])
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        self.assertNotIn(6, self.slots())
        self.assertNotIn(guid, self.page())
        self.h = self.new_handler()
        self.assertNotIn(6, self.slots())
        self.assertNotIn(6, self.entry_slots())

    def test_discard_default_clothing_rejects_stale_details_and_survives_relogin(self):
        guid = self.slots()[6]
        self.call("4/7", enc_int(0), b"\x06\x01\x00" + guid)
        self.assertNotIn(guid, self.page())
        self.assertEqual(self.details(guid), [])
        self.assertNotIn(6, self.slots())
        dbutil.close_cached()
        self.h = self.new_handler()
        self.assertEqual(self.details(guid), [])
        self.assertNotIn(6, self.entry_slots())

    def check_concurrent_delivery(self, delivery):
        first, second = self.buy("rain_suit_jaket"), self.buy("longsleeve_1")
        self.equip(6, first)
        before = self.snapshot()
        self.jobs.clear()
        self.pushes.clear()
        other_handler = self.new_handler()
        if delivery == "refresh":
            self.h._push_element_refresh(self.sess, [first])
        else:
            with patch.object(self.h, "_pushable_items", return_value=[(first, "rain_suit_jaket", 1)]):
                self.h._schedule_inventory_sync(self.sess)
        self.assertEqual(len(self.jobs), 1)
        callback, self.jobs = self.jobs[0], []
        old_state_read = threading.Event()
        release_delivery = threading.Event()
        switch_started = threading.Event()
        switch_finished = threading.Event()
        errors = []
        paused = False
        real_set_clothing = items.set_clothing_equipped

        def pause_after_read(element, equipped, **kwargs):
            nonlocal paused
            if threading.current_thread() is delivery_thread and not paused:
                paused = True
                self.assertTrue(equipped)  # _element_for_guid has already read the old slot.
                old_state_read.set()
                if not release_delivery.wait(5):
                    raise AssertionError("test did not release the background delivery")
            return real_set_clothing(element, equipped, **kwargs)

        def deliver():
            try:
                callback()
            except BaseException as error:
                errors.append(error)
            finally:
                dbutil.close_cached()

        def switch_clothes():
            try:
                switch_started.set()
                args = px.encode_args([bytes((px.T_UINT32,)) + px.u32(6), b"\x0c" + second], tail=0)
                response = other_handler._equip_slot(self.sess, "11/2", args)
                self.assertEqual(response, b"\x01" + struct.pack("<IH", 136, 6) + second)
            except BaseException as error:
                errors.append(error)
            finally:
                switch_finished.set()
                dbutil.close_cached()

        delivery_thread = REAL_THREAD(target=deliver, name="clothing-old-delivery")
        switch_thread = REAL_THREAD(target=switch_clothes, name="clothing-new-selection")
        with patch.object(items, "set_clothing_equipped", side_effect=pause_after_read):
            delivery_thread.start()
            try:
                self.assertTrue(old_state_read.wait(3), "background worker did not read clothing")
                switch_thread.start()
                self.assertTrue(switch_started.wait(3))
                self.assertFalse(switch_finished.wait(0.15),
                                 "another handler changed clothing during read/touch/send")
                self.assertEqual(equipment.load_all(self.uid)[6], first)
            finally:
                release_delivery.set()
                delivery_thread.join(5)
                if switch_thread.ident is not None:
                    switch_thread.join(5)
        self.assertFalse(delivery_thread.is_alive())
        self.assertFalse(switch_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.slots()[6], second)
        first_updates = self.inventory_pushes(first)
        second_updates = self.inventory_pushes(second)
        self.assertTrue(first_updates)
        self.assertTrue(second_updates)
        # The client accepts the highest modification timestamp. An old parent
        # touched after the switch must never supersede the actual selection.
        newest_first = max(first_updates, key=lambda fields: fields[dtomodel.FIELD_TICKS])
        newest_second = max(second_updates, key=lambda fields: fields[dtomodel.FIELD_TICKS])
        self.assertIsNone(newest_first["odflendafcg"])
        self.assertEqual(newest_second["odflendafcg"], BODY_GUID)

    def test_refresh_read_touch_and_send_are_serialized_with_another_handler_swap(self):
        self.check_concurrent_delivery("refresh")

    def test_login_delivery_read_touch_and_send_are_serialized_with_another_handler_swap(self):
        self.check_concurrent_delivery("login")


if __name__ == "__main__":
    unittest.main()
