"""Native activity report fixtures and malformed-packet boundaries."""

import math
import struct
import unittest

from rf4proto import phoenix as px
from rf4server import vitals_protocol as protocol


def activity_packet(*, x=-25.5, y=6.25, z=700.0, elapsed=12.5,
                    active=12.0, client_time=4321.5, effort=666.666687,
                    flags=0xAA, input_flags=0x100, tick=4322, tail=0,
                    tick_type=0x10):
    # Written independently in the order used by onbjjlidapg at RVA 0xd71d90.
    # The live client marks the trailing call counter as uint32 (0x10); the
    # first server build wrongly required int32 (0x0d) and dropped every
    # report, so parse_activity accepts both markers.
    body = b"".join(struct.pack("<f", value) for value in
                    (x, y, z, elapsed, active, client_time, effort))
    body += struct.pack("<ii", flags, input_flags)
    return (b"\x02\x00\x01\x35\x01\x00\x00" + body
            + bytes((tick_type,)) + struct.pack("<iB", tick, tail))


class VitalsProtocolTests(unittest.TestCase):
    def test_native_order_units_and_independent_clock(self):
        packet = activity_packet()
        for prefix in (b"", px.REQUEST_PREFIX):
            with self.subTest(prefix=prefix):
                decoded = protocol.parse_activity(prefix + packet)
                self.assertEqual(decoded["position"], (-25.5, 6.25, 700.0))
                self.assertEqual(decoded["elapsed"], 12.5)
                self.assertEqual(decoded["active_seconds"], 12.0)
                self.assertEqual(decoded["client_time"], 4321.5)
                self.assertEqual(decoded["client_tick"], 4322)
                self.assertAlmostEqual(decoded["energy_cost"], 666.666687, places=4)
                self.assertEqual(decoded["flags"], 0xAA)
                self.assertEqual(decoded["input_flags"], 0x100)

    def test_legacy_int32_counter_marker_is_still_accepted(self):
        # Older fixtures and captures used 0x0d; both decode identically.
        packet = activity_packet(tick_type=px.T_INT32)
        self.assertEqual(protocol.parse_activity(packet)["client_tick"], 4322)

    def test_all_truncation_points_wrong_types_and_extra_arguments_rejected(self):
        packet = activity_packet()
        invalid = [packet[:index] for index in range(len(packet))]
        invalid += [packet + b"\x00", b"\x03" + packet[1:],
                    packet[:1] + b"\x01" + packet[2:],
                    packet[:2] + b"\x00" + packet[3:],
                    packet[:3] + struct.pack("<I", 308) + packet[7:],
                    packet[:43] + b"\x0e" + packet[44:],
                    packet[:43] + b"\x0f" + packet[44:],
                    packet[:-1] + b"\x02"]
        for raw in invalid:
            with self.subTest(size=len(raw), raw=raw):
                with self.assertRaises(ValueError):
                    protocol.parse_activity(raw)

    def test_nan_infinity_and_negative_effort_or_time_are_not_actionable(self):
        for name in ("x", "y", "z", "elapsed", "active", "client_time", "effort"):
            for value in (math.nan, math.inf, -math.inf):
                with self.subTest(field=name, value=value):
                    with self.assertRaises(ValueError):
                        protocol.parse_activity(activity_packet(**{name: value}))
        for name in ("elapsed", "active", "client_time", "effort"):
            with self.subTest(field=name):
                with self.assertRaises(ValueError):
                    protocol.parse_activity(activity_packet(**{name: -1.0}))

    def test_clock_is_integer_not_a_boolean_reply(self):
        raw = b"\x01\x00\x0d" + struct.pack("<i", 1234) + b"\x00"
        self.assertEqual(protocol.parse_clock_report(px.REQUEST_PREFIX + raw), 1234)
        for invalid in (raw[:-1], raw + b"\x00", b"\x01\x00\x0e\x00"):
            with self.assertRaises(ValueError):
                protocol.parse_clock_report(invalid)

    def test_boolean_flag_uses_native_marker_without_payload_byte(self):
        self.assertTrue(protocol.parse_boolean_flag(b"\x01\x00\x0e\x00"))
        self.assertFalse(protocol.parse_boolean_flag(px.REQUEST_PREFIX + b"\x01\x00\x0f\x01"))
        for invalid in (b"\x01\x00\x00\x00", b"\x01\x00\x0e\x01\x00"):
            with self.assertRaises(ValueError):
                protocol.parse_boolean_flag(invalid)


if __name__ == "__main__":
    unittest.main()
