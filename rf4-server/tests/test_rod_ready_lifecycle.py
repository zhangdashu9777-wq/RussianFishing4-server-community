"""Late tutorial/rod-ready events cannot start another cast or fish push.

Production handlers run with fake scheduling and transport. No game process,
network endpoint, account database, or background worker is used.
"""

import struct
import unittest
from unittest.mock import Mock, patch

from rf4server import handlers


ROD = b"R" * 16
OTHER_ROD = b"S" * 16
UID = 990073


class RodReadyLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.h = handlers.Handlers.__new__(handlers.Handlers)
        self.h.stats = {}
        self.h.extra = {}
        self.h._rig_states = {}
        self.h._last_rig = None
        self.h._maintain_tours = Mock()
        self.h._assert_rig_usable = Mock()  # Equipment is covered by real-DB handler tests.
        self.h._schedule_bite = Mock()
        self.h._rig_hook = Mock(return_value=(b"H" * 16, 100))
        self.h._held_rod_guid = Mock(return_value=None)
        self.h._consume_pva = Mock()
        self.h._throw_response = Mock(return_value=b"\x00")
        self.h._record_cast = Mock()  # This fixture isolates rod-ready state transitions.
        self.h._reel_state = b"\x00"
        self.h._sanitize_rig_arrays = Mock(side_effect=lambda payload, session: payload)
        self.session = handlers.PlayerSession("", UID, "rod-ready-offline", 1)
        self.st = self.h._rig_state(UID, ROD)
        activation = patch.object(handlers.progression, "activate_happy_hour")
        activation.start()
        self.addCleanup(activation.stop)

    def cast(self, rod=ROD):
        args = (b"\x03\x00\x0c" + rod + b"\x01\x13\x00\x00\x00"
                + struct.pack("<ff", 11.8, 8.3) + b"\x00")
        self.h.handle("14/2", args, self.session)

    def ready(self, rod=ROD):
        return self.h.handle("14/3", b"\x02\x00\x0c" + rod, self.session)

    def collect(self, rod=ROD):
        return self.h.handle("14/4", b"\x01\x00\x0c" + rod, self.session)

    def test_ready_without_a_cast_does_not_schedule_or_enter_water(self):
        before = dict(self.st)
        self.assertIsNone(self.ready())
        self.h._schedule_bite.assert_not_called()
        self.h._rig_hook.assert_not_called()
        self.assertEqual(self.st, before)
        self.assertIsNone(self.h._last_rig)

    def test_real_cast_then_ready_still_schedules_the_active_rod(self):
        self.cast()
        self.assertTrue(self.st["in_water"])
        self.h._schedule_bite.reset_mock()
        self.ready()
        self.h._schedule_bite.assert_called_once()
        call = self.h._schedule_bite.call_args
        self.assertEqual(call.args, (ROD, UID))
        self.assertTrue(call.kwargs["in_water"])
        self.assertEqual(call.kwargs["delay"], handlers.BITE_CAST_DELAY)
        self.assertTrue(self.st["in_water"])

    def test_delayed_ready_after_collection_cannot_start_a_second_fish(self):
        self.cast()
        self.collect()
        self.assertFalse(self.st["in_water"])
        before = dict(self.st)
        self.h._schedule_bite.reset_mock()
        self.ready()
        self.ready()
        self.h._schedule_bite.assert_not_called()
        self.assertEqual(self.st, before)

    def test_delayed_ready_after_scene_reset_cannot_revive_old_cast(self):
        self.cast()
        self.h._reset_bite_state(self.session, "offline scene reset")
        self.h._schedule_bite.reset_mock()
        self.ready()
        self.h._schedule_bite.assert_not_called()
        current = self.h._rig_state(UID, ROD)
        self.assertFalse(current["in_water"])
        self.assertIsNone(current["fish"])
        self.assertIsNone(current["fish_guid"])

    def test_stale_ready_for_other_rod_preserves_live_rod_and_fallback(self):
        self.cast(OTHER_ROD)
        active = self.h._rig_state(UID, OTHER_ROD)
        before = dict(active)
        self.h._schedule_bite.reset_mock()
        self.ready(ROD)
        self.h._schedule_bite.assert_not_called()
        self.assertEqual(active, before)
        self.assertEqual(self.h._last_rig, OTHER_ROD)
        self.assertFalse(self.st["in_water"])

    def test_next_real_cast_after_collection_is_not_blocked(self):
        self.cast()
        self.collect()
        self.cast()
        self.h._schedule_bite.reset_mock()
        self.ready()
        self.h._schedule_bite.assert_called_once()
        self.assertTrue(self.st["in_water"])

    def test_ready_during_accepted_bite_keeps_original_fish(self):
        self.cast()
        fish = {"species": "c.carp", "weight_g": 60}
        self.st.update(fish=fish, accepted_fish=fish, fish_guid=b"F" * 16,
                       push_cfg=fish, push_at=10.0, ack8_at=10.5)
        before = dict(self.st)
        self.h._schedule_bite.reset_mock()
        self.ready()
        self.h._schedule_bite.assert_not_called()
        self.assertEqual(self.st, before)


if __name__ == "__main__":
    unittest.main()
