"""Check complete RPC lengths through landing, wear and bait consumption.

All saves come from FirstCatchIdentityTests' temporary database redirection.
Only timers are synchronous; production item builders and wear writes run.
"""
import struct
import unittest
from unittest.mock import Mock, patch

import test_first_catch_identity as first_catch

from rf4proto.wire import CALL_REQUEST, CALL_RESPONSE, Envelope
from rf4server import catchprogress, items, travel
from rf4state import inventory, rigs


def native_value_end(payload, pos=0, depth=0):
    """Native cursor rules, including typed GUIDs absent from profile walkers.

    DTO307's URL strings retain their native UInt16 lengths through travel;
    DTO600 and enum-array 245 use the independently verified catch layouts.
    """
    if depth > 16:
        raise ValueError("excessive nesting")
    travel._check(payload, pos, 1)
    mark = payload[pos]
    if mark in (0, 14, 15):
        return pos + 1
    if mark == 12:  # Typed Guid; DTO fields have their own nullable encoding.
        return travel._check(payload, pos + 1, 16)
    if mark == 13:
        return travel._check(payload, pos + 1, 4)
    if mark == 3:
        travel._check(payload, pos + 1, 1)
        pos = travel._check(payload, pos + 2, payload[pos + 1])
        travel._check(payload, pos, 2)
        count = struct.unpack_from("<H", payload, pos)[0]
        pos += 2
        for _ in range(count):
            pos = native_value_end(payload, pos, depth + 1)
        return pos
    if mark == 1:
        travel._check(payload, pos + 1, 4)
        tid = struct.unpack_from("<I", payload, pos + 1)[0]
        layout = catchprogress._layouts().get(tid)
        if layout is None:
            raise ValueError(f"unknown DTO {tid}")
        pos += 5
        for field in layout["fields"]:
            if field["kind"] in ("obj", "arr"):
                pos = native_value_end(payload, pos, depth + 1)
            else:
                pos = travel._skip_field(catchprogress._layouts(), tid,
                                         field, payload, pos, depth + 1)
        return pos
    return catchprogress._skip_value(payload, pos, depth)


class CatchSideEffectWireTests(unittest.TestCase):
    def setUp(self):
        self.fixture = first_catch.FirstCatchIdentityTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.h = self.fixture.h
        self.pushed = []
        self.wire_errors = []
        # Production push workers log and catch exceptions. Keep an independent
        # assertion so a swallowed assertion cannot make malformed pushes pass.
        self.addCleanup(self.assertEqual, self.wire_errors, [])
        # Restore the production side effects deliberately stubbed by the
        # identity-only fixture. Database redirection remains fully active.
        for name in ("_wear_fish", "_consume_bait", "_consume_pva",
                     "_schedule_rig_push", "_schedule_item_push",
                     "_schedule_inventory_sync", "_push_element_refresh"):
            delattr(self.h, name)
        self.h._conn.push.side_effect = self.capture_push
        original_handle = self.h.handle

        def checked_handle(cmd, args, session):
            result = original_handle(cmd, args, session)
            if result is not None:
                wire = Envelope(CALL_RESPONSE, 123, payload=result).encode()
                self.assertEqual(native_value_end(wire, 9), len(wire), cmd)
            return result

        self.h.handle = checked_handle
        self.timer = patch.object(self.fixture.handlers.threading, "Thread",
                                  first_catch.InlineThread)
        self.sleep = patch.object(self.fixture.handlers.time, "sleep",
                                  return_value=None)
        self.timer.start()
        self.sleep.start()
        self.addCleanup(self.timer.stop)
        self.addCleanup(self.sleep.stop)

    def capture_push(self, main, sub, payload):
        try:
            wire = Envelope(CALL_REQUEST, 123, main, sub, payload).encode()
            end = native_value_end(wire, 11)
            # hleobgpcadg has an RPC-level Boolean AFTER its typed args array.
            self.assertEqual(end + 1, len(wire), (main, sub))
            self.assertIn(wire[end], (0, 1))
        except Exception as exc:
            self.wire_errors.append((main, sub, str(exc)))
            raise
        self.pushed.append((main, sub, payload))
        self.fixture.accept_wire_bite(main, sub, payload)

    def run_three_rods(self, ready):
        self.fixture.complete_three_rod_sequence(ready_before_bite=ready)
        self.assertEqual(sum((a, b) == (14, 14) for a, b, _ in self.pushed), 3)
        self.assertEqual(sum((a, b) == (4, 22) for a, b, _ in self.pushed), 6)

    def test_three_landings_with_real_wear_pushes_and_ready_first(self):
        self.run_three_rods(True)

    def test_three_landings_with_real_wear_pushes_and_late_ready(self):
        self.run_three_rods(False)

    def test_empty_rod_reel_response_has_no_unconsumed_tail(self):
        result = self.h.handle("14/4", b"\x01\x00\x0c" + self.fixture.rod + b"\x00",
                               self.fixture.sess)
        self.assertIsNotNone(result)
        self.assertEqual(native_value_end(result), len(result))

    def test_bottom_rods_wear_and_bloodworm_stack_refresh(self):
        self.bottom_bait_packets(2)

    def test_bottom_rods_last_bloodworm_removal_and_rod_refresh(self):
        self.bottom_bait_packets(1)

    def bottom_bait_packets(self, quantity):
        for name in ("_system_id_of", "_rig_hook", "_rig_bait", "_assert_rig_usable"):
            delattr(self.h, name)
        # Explicitly model exhausted reserves for the last-bait branch; fresh
        # account template bloodworms otherwise provide automatic replacement.
        if quantity == 1:
            self.h._spare_bait_stack = Mock(return_value=None)
        for system_id, rig_type, weight_id in (
                ("feeder_10048_FD390", 13, "feeder_30027"),
                ("picker_10052_P300-MH", 12, "arsinker_30076"),
                ("carp_10046_360H", 24, "arsinker_30076")):
            with self.subTest(rod=system_id, quantity=quantity):
                uid, session = self.fixture.uid, self.fixture.sess
                rod, _ = inventory.add_purchase(uid, system_id)
                reel, _ = inventory.add_purchase(uid, "bclp_5004")
                line, _ = inventory.add_purchase(uid, "braid_15001")
                specs = (("hook_20862", 250), ("leader_40002", 150),
                         (weight_id, 200), ("bloodworm", 350))
                comps, bait = [], None
                for sid, slot in specs:
                    count = quantity if sid == "bloodworm" else 1
                    guid, _ = inventory.add_purchase(uid, sid, qty=count)
                    comps.append([items.item_definition(sid)[1], guid, slot])
                    if sid == "bloodworm":
                        bait = guid
                rigs.save(uid, rod, {"type": rig_type, "name": items.rig_name(rig_type),
                                    "line": line, "reel": reel, "comps": comps})
                start = len(self.pushed)
                self.h._wear_fish(session, rod)
                self.h._consume_bait(session, rod)
                commands = [(a, b) for a, b, _ in self.pushed[start:]]
                self.assertIn((4, 22), commands)
                row = inventory.find_by_guid(uid, bait)
                if quantity == 1:
                    self.assertIn((4, 21), commands)
                    self.assertIsNone(row)
                else:
                    self.assertNotIn((4, 21), commands)
                    self.assertEqual(row["count"], 1)


if __name__ == "__main__":
    unittest.main()
