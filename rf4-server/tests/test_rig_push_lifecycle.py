"""Delayed inventory refreshes must not rebuild a rig that has been cast."""
import unittest
from unittest.mock import Mock, patch

from rf4server import handlers


ROD = b"R" * 16
OTHER_ROD = b"S" * 16
UID = 990072


class RigPushLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.h = handlers.Handlers.__new__(handlers.Handlers)
        self.h._rig_states = {}
        self.h._conn = Mock()
        self.h._rig_elements = Mock(return_value=[b"rod", b"accessory"])
        self.session = handlers.PlayerSession("", UID, "rig-push-test", 1)
        self.state = self.h._rig_state(UID, ROD)
        self.tasks = []
        self.thread_patch = patch.object(
            handlers.threading, "Thread", side_effect=self.queue_thread)
        self.sleep_patch = patch.object(handlers.time, "sleep")
        self.thread_patch.start()
        self.sleep = self.sleep_patch.start()
        self.addCleanup(self.thread_patch.stop)
        self.addCleanup(self.sleep_patch.stop)

    def queue_thread(self, *, target, daemon):
        self.assertTrue(daemon)
        return Mock(start=lambda: self.tasks.append(target))

    def run_refresh(self, **kwargs):
        self.h._schedule_rig_push(self.session, ROD, **kwargs)
        self.tasks.pop(0)()

    def test_cast_after_scheduling_skips_refresh_without_resetting_fish(self):
        self.h._schedule_rig_push(self.session, ROD, delay=2.0)
        self.state.update(in_water=True, fish={"species": "c.carp"},
                          fish_guid=b"F" * 16, fight_had_fish=True)
        before = dict(self.state)
        self.tasks.pop(0)()
        self.h._conn.push.assert_not_called()
        self.h._rig_elements.assert_not_called()
        self.assertEqual(self.state, before)

    def test_cast_between_retries_stops_second_refresh(self):
        def cast_after_first_push(*args):
            self.state["in_water"] = True

        self.h._conn.push.side_effect = cast_after_first_push
        self.run_refresh()
        self.assertEqual(self.h._conn.push.call_count, 1)

    def test_reel_in_before_refresh_still_updates_modified_equipment(self):
        self.state["in_water"] = True
        self.h._schedule_rig_push(self.session, ROD, affected={b"A" * 16})
        self.state["in_water"] = False
        self.tasks.pop(0)()
        self.assertEqual(self.h._conn.push.call_count, 2)
        self.assertEqual(self.h._conn.push.call_args.args[:2], (4, 22))
        self.assertEqual(self.h._rig_elements.call_args.args[2],
                         {ROD, b"A" * 16})

    def test_cast_while_building_payload_is_checked_before_sending(self):
        def build(*args, **kwargs):
            self.state["in_water"] = True
            return [b"rod"]

        self.h._rig_elements.side_effect = build
        self.run_refresh()
        self.h._conn.push.assert_not_called()

    def test_unrelated_player_or_rod_does_not_block_refresh(self):
        self.h._rig_state(UID + 1, ROD)["in_water"] = True
        self.h._rig_state(UID, OTHER_ROD)["in_water"] = True
        self.run_refresh()
        self.assertEqual(self.h._conn.push.call_count, 2)

    def test_extra_rod_in_water_is_not_rebuilt_by_combined_refresh(self):
        self.h._rig_state(UID, OTHER_ROD)["in_water"] = True
        self.run_refresh(extra_rods={OTHER_ROD})
        self.h._conn.push.assert_not_called()

    def test_explicit_break_or_snag_release_can_rebuild_in_water(self):
        self.state["in_water"] = True
        self.run_refresh(allow_in_water=True)
        self.assertEqual(self.h._conn.push.call_count, 2)


if __name__ == "__main__":
    unittest.main()
