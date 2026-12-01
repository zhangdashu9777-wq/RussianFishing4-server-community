"""Each cast owns its distance; invalid reports cannot reuse another cast.

No live database, client process, socket, or background worker is used.
"""

import struct
import unittest
from unittest.mock import Mock, patch

from rf4server import dtomodel, handlers, items


ROD = b"R" * 16
OTHER_ROD = b"S" * 16
UID = 990076
CAST_OBJECT = b"\x01\x13\x00\x00\x00"


def report(distance, rig_value):
    """Complete DTO19 and trailing client tick using the recovered layout."""
    body = dtomodel.encode_body(items.layouts(), 19, {
        "fipljlpnfmc": distance, "cdhmoecfblh": rig_value,
        "bopigefkkom": 800.0, "ceicchfhpld": -500.0,
        "kjfbhckmolp": 123.0, "gedbgppklao": "test_water",
    })
    return CAST_OBJECT + body + b"\x0d" + struct.pack("<i", 123)


class CastDistanceLifecycleTests(unittest.TestCase):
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
        self.h._throw_response = Mock(return_value=b"\x00")
        self.h._record_cast = Mock()  # Real account statistics have separate RPC tests.
        self.session = handlers.PlayerSession("", UID, "cast-distance-offline", 1)
        activation = patch.object(handlers.progression, "activate_happy_hour")
        activation.start()
        self.addCleanup(activation.stop)

    def cast(self, rod, report):
        args = b"\x03\x00\x0c" + rod + report + b"\x00"
        self.assertEqual(self.h.handle("14/2", args, self.session), b"\x00")
        return self.h._rig_state(UID, rod)

    @staticmethod
    def report(distance, rig_value):
        return report(distance, rig_value)

    def test_valid_new_distance_replaces_previous_cast_and_reaches_bite(self):
        self.cast(ROD, self.report(80.0, 0.0))
        state = self.cast(ROD, self.report(3.0, 4.0))
        self.assertEqual(state["cast_dist"], 3.0)
        call = self.h._schedule_bite.call_args
        self.assertEqual(call.args, (ROD, UID))
        self.assertEqual(call.kwargs["distance"], 3.0)

    def test_idle_bite_chances_use_one_draw_per_cast(self):
        with patch.object(handlers.rigs, "load", return_value={"type": 50}), \
             patch.object(handlers.random, "random") as draw:
            for value in (0.0, 0.14999, 0.15, 0.19999, 0.20, 0.99):
                with self.subTest(value=value):
                    draw.reset_mock()
                    draw.return_value = value
                    self.cast(ROD, self.report(35.0, 0.0))
                    for _ in range(2):
                        ctx = self.h._bait_context(UID, ROD)
                        self.assertEqual(ctx["sea_interface_ok"], value < 0.15)
                        self.assertEqual(ctx["no_action_ok"], value < 0.20)
                    draw.assert_called_once_with()

    def test_invalid_recast_clears_old_distance_and_preserves_other_rod(self):
        invalid = {
            "missing": b"",
            "truncated": CAST_OBJECT + struct.pack("<f", 3.0),
            "below_min": self.report(handlers.CAST_DIST_MIN / 2, 0.0),
            "above_max": self.report(handlers.CAST_DIST_MAX + 1, 0.0),
            "nan": self.report(float("nan"), 0.0),
            "infinity": self.report(float("inf"), 0.0),
        }
        for name, report in invalid.items():
            with self.subTest(name=name):
                self.cast(ROD, self.report(80.0, 0.0))
                other = self.cast(OTHER_ROD, self.report(35.0, 0.0))
                before = dict(other)
                state = self.cast(ROD, report)
                self.assertIsNone(state["cast_dist"])
                self.assertTrue(state["in_water"])
                call = self.h._schedule_bite.call_args
                self.assertEqual(call.args, (ROD, UID))
                self.assertIsNone(call.kwargs["distance"])
                self.assertEqual(other, before)

    def test_first_invalid_cast_uses_configured_distance_fallback(self):
        state = self.cast(ROD, b"")
        self.assertIsNone(state["cast_dist"])
        self.assertIsNone(self.h._schedule_bite.call_args.kwargs["distance"])


class CastDistanceParserTests(unittest.TestCase):
    @staticmethod
    def args(distance, rig_value=0.0, rod=ROD):
        return b"\x03\x00\x0c" + rod + report(distance, rig_value) + b"\x00"

    def test_first_float_is_already_distance_and_second_does_not_scale_it(self):
        for second in (0.0, 4.0, 60.0, 1000.0, float("nan")):
            with self.subTest(second=second):
                self.assertEqual(handlers.cast_distance(self.args(3.0, second)), 3.0)
        self.assertEqual(handlers.cast_distance(self.args(80.0, 60.0)), 80.0)

    def test_optional_phoenix_wrapper_keeps_the_same_argument_structure(self):
        self.assertEqual(handlers.cast_distance(
            handlers.px.REQUEST_PREFIX + self.args(29.0)), 29.0)

    def test_full_fixture_contains_world_coordinates_and_consumes_complete_dto(self):
        args = self.args(29.0, 9.0)
        body, end = dtomodel.decode_body(items.layouts(), 19, args, 24)
        self.assertEqual(body["fipljlpnfmc"], 29.0)
        self.assertEqual(body["bopigefkkom"], 800.0)
        self.assertEqual(body["ceicchfhpld"], -500.0)
        self.assertEqual(args[end:], b"\x0d" + struct.pack("<i", 123) + b"\x00")
        self.assertEqual(handlers.cast_distance(args), 29.0)

    def test_legacy_short_fixed_prefix_remains_compatible(self):
        args = b"\x03\x00\x0c" + ROD + CAST_OBJECT + struct.pack("<ff", 29.0, 9.0)
        self.assertEqual(len(args), 32)
        self.assertEqual(handlers.cast_distance(args), 29.0)

    def test_guid_bytes_cannot_masquerade_as_a_cast_object(self):
        rod = CAST_OBJECT + struct.pack("<ff", 90.0, 0.0) + b"XYZ"
        self.assertEqual(len(rod), 16)
        self.assertEqual(handlers.cast_distance(self.args(17.0, rod=rod)), 17.0)

    def test_rejects_missing_or_misplaced_dto_and_short_fixed_prefix(self):
        good = self.args(20.0)
        invalid = (
            b"", good[:31], b"\x02" + good[1:], b"\x03\x01" + good[2:],
            good[:2] + b"\x06" + good[3:],
            good[:19] + b"\x01\x14\x00\x00\x00" + good[24:],
            good[:19] + b"X" + good[19:],
            CAST_OBJECT + struct.pack("<ff", 20.0, 0.0),
        )
        for args in invalid:
            with self.subTest(args=args.hex()):
                self.assertIsNone(handlers.cast_distance(args))

    def test_preserves_configured_bounds_and_rejects_non_finite_or_negative(self):
        for value in (0.0, -1.0, float("nan"), float("inf"), -float("inf"),
                      handlers.CAST_DIST_MIN / 2, handlers.CAST_DIST_MAX + 1):
            with self.subTest(value=value):
                self.assertIsNone(handlers.cast_distance(self.args(value)))
        for value in (handlers.CAST_DIST_MIN, handlers.CAST_DIST_MAX):
            self.assertAlmostEqual(handlers.cast_distance(self.args(value)), value)


if __name__ == "__main__":
    unittest.main()
