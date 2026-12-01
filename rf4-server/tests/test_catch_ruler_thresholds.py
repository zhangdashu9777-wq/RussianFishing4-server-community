"""Fish-table thresholds must not masquerade as server record weights."""

import struct
import unittest
from unittest.mock import patch

from rf4server import bitefish, market
from rf4server.templates import Templates


class CatchRulerThresholdTests(unittest.TestCase):
    def test_maintained_table_overrides_debug_configuration(self):
        cfg = {"species": "c.carp", "valuable_g": 999, "trophy_g": 999,
               "super_g": 999, "record_g": 999999, "sync_progress": False}
        self.assertEqual(bitefish.ruler_thresholds(cfg, "level_001_lake"),
                         {"valuable_g": 138, "trophy_g": 1800, "super_g": 2900})

    def test_missing_table_uses_explicit_thresholds_only(self):
        cfg = {"species": "unknown_test_fish", "valuable_g": 100,
               "trophy_g": 500, "super_g": 1000, "record_g": 900000}
        with patch.object(market, "lookup", return_value=None):
            self.assertEqual(bitefish.ruler_thresholds(cfg),
                             {"valuable_g": 100, "trophy_g": 500, "super_g": 1000})
            self.assertEqual(bitefish.ruler_thresholds({"species": "unknown"}),
                             {"valuable_g": 0, "trophy_g": 0, "super_g": 0})

    def test_alias_can_find_the_same_table_species(self):
        self.assertEqual(bitefish.ruler_thresholds({"species": "c_carp"}),
                         bitefish.ruler_thresholds({"species": "c.carp"}))

    def test_table_selection_respects_waterbody(self):
        def lookup(place, species):
            return {"valuable_kg": .1, "trophy_kg": 2 if place == "A" else 3,
                    "super_kg": 4, "max_kg": 100}
        with patch.object(market, "lookup", side_effect=lookup):
            self.assertEqual(bitefish.ruler_thresholds({"species": "test"}, "A")["trophy_g"], 2000)
            self.assertEqual(bitefish.ruler_thresholds({"species": "test"}, "B")["trophy_g"], 3000)

    def test_capture_records_are_removed_even_with_old_debug_toggle_off(self):
        captured = Templates().get("14/4")
        result = bitefish._rewrite_progress(captured, {"species": "c.carp", "sync_progress": False})
        # Native 801 -> array174 of one -> 813 begins at 12, body at 17.
        self.assertEqual(struct.unpack_from("<7i", result, 17),
                         (138, 1800, 2900, 0, 0, 0, 0))
        self.assertEqual(result[:17], captured[:17])
        self.assertEqual(result[45:], captured[45:])

    def test_invalid_config_cannot_put_a_negative_or_overflowing_mark_on_ruler(self):
        with patch.object(market, "lookup", return_value=None):
            for weight in (-1, 2**31):
                with self.subTest(weight=weight), self.assertRaises(ValueError):
                    bitefish.ruler_thresholds({"species": "test", "valuable_g": weight})


if __name__ == "__main__":
    unittest.main()
