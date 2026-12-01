"""Validate shipped pacing through actual activity updates on disposable accounts."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, dbutil, inventory, vitals


class VitalsCalibrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-vitals-calibration-")
        self.stack = ExitStack()
        path = str(Path(self.temp.name) / "accounts.db")
        for module in (accounts, inventory):
            self.stack.enter_context(patch.object(module, "DB", path))

    def tearDown(self):
        dbutil.close_cached()
        self.stack.close()
        self.temp.cleanup()

    def test_warm_band_keeps_comfort_full_during_three_online_hours(self):
        for temperature in (20.0, 25.0, 100.0):
            with self.subTest(temperature=temperature):
                uid = accounts.create("warm-" + str(temperature))
                for now in range(0, 10801, 30):
                    state = vitals.update_activity(uid, {}, now=now,
                                                   air_temperature=temperature)["state"]
                self.assertEqual(state["comfort"], 1.0)
                self.assertEqual(state["energy"], 1.0)

    def depletion(self, name, config):
        uid = accounts.create(name)
        interval, intensity = 5, 25 / 48
        activity = {"elapsed": interval, "energy_cost": interval * (
            vitals.IDLE_EFFORT_PER_SECOND + intensity * vitals.RUNNING_EFFORT_ABOVE_IDLE)}
        with patch.object(vitals, "rules", return_value=config):
            vitals.update_activity(uid, {}, now=0, air_temperature=20)
            for now in range(interval, 7201, interval):
                result = vitals.update_activity(uid, activity, now=now, air_temperature=20)
                if result["state"]["energy"] <= 0:
                    return now, result["state"]
        self.fail("reference activity did not exhaust energy in two hours")

    def test_slower_energy_rates_do_not_imply_three_times_the_duration(self):
        current = dict(vitals.rules())
        previous = dict(current, energy_restore_per_second=.004,
                        activity_cost_max_per_second=.008, reel_cost_per_second=.0025)
        old_seconds, old_state = self.depletion("old-pacing", previous)
        new_seconds, new_state = self.depletion("new-pacing", current)
        self.assertTrue(1180 <= old_seconds <= 1220, old_seconds)
        self.assertTrue(2140 <= new_seconds <= 2210, new_seconds)
        self.assertGreater(new_seconds, old_seconds)
        self.assertLess(new_seconds, old_seconds * 2)
        self.assertLess(new_state["hunger"], old_state["hunger"])


if __name__ == "__main__":
    unittest.main()
