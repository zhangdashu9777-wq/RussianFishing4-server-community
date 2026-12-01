"""Phoenix Int64 regression fixtures independent of the production encoder."""
import struct
import unittest

from rf4proto import phoenix as px


class PhoenixInt64Tests(unittest.TestCase):
    def test_captured_time_reply_is_one_fixed_width_int64(self):
        # Captured full.json 1/2 response, including its real FILETIME value.
        payload = bytes.fromhex("1124f141a06d64dd01")
        expected = 0x01DD646DA041F124
        self.assertEqual(px.decode_typed(payload), (px.T_LONG, expected, 9))
        self.assertEqual(px.enc_long(expected), payload)

    def test_captured_store_purchase_preserves_price_and_tail(self):
        # Captured 22/2: boatstation_viiveri, ticket_boat_vii_120, 1000.
        packet = (
            b"\x03\x03\x35\x32\x34\x03\x00"
            b"\x14\x13boatstation_viiveri\x14\x13ticket_boat_vii_120"
            b"\x11\xe8\x03\x00\x00\x00\x00\x00\x00\x00")
        values, tail = px.decode_args(packet[len(px.REQUEST_PREFIX):])
        self.assertEqual(values, [(px.T_STRING, "boatstation_viiveri"),
                                 (px.T_STRING, "ticket_boat_vii_120"),
                                 (px.T_LONG, 1000)])
        self.assertEqual(tail, 0)

    def test_raw_house_and_permanent_arguments_keep_following_fields(self):
        # Literal layouts follow the statically confirmed 3/33 and 3/37 calls.
        # No enc_long/encode_args calls are used to produce these fixtures.
        house = (b"\x03\x00\x14\x1clevel_003_viiveri_lake_house"
                 b"\x11\x0c\x17\x00\x00\x00\x00\x00\x00\x0e\x00")
        permanent = (b"\x03\x00\x14\x16level_003_viiveri_lake"
                     b"\x0d\x01\x00\x00\x00"
                     b"\x11\xb2\x02\x00\x00\x00\x00\x00\x00\x00")
        self.assertEqual(px.decode_args(house), ([(px.T_STRING, "level_003_viiveri_lake_house"),
                                                (px.T_LONG, 5900), (px.T_TRUE, True)], 0))
        self.assertEqual(px.decode_args(permanent), ([(px.T_STRING, "level_003_viiveri_lake"),
                                                    (px.T_INT32, 1), (px.T_LONG, 690)], 0))

    def test_signed_limits_and_truncated_values(self):
        cases = ((-(1 << 63), "110000000000000080"), (-1, "11ffffffffffffffff"),
                 (0, "110000000000000000"), ((1 << 63) - 1, "11ffffffffffffff7f"))
        for value, encoded in cases:
            with self.subTest(value=value):
                packet = bytes.fromhex(encoded)
                self.assertEqual(px.enc_long(value), packet)
                self.assertEqual(px.decode_typed(packet), (px.T_LONG, value, 9))
                for size in range(9):
                    with self.assertRaises(ValueError):
                        px.decode_typed(packet[:size])
        for value in (-(1 << 63) - 1, 1 << 63):
            with self.assertRaises(struct.error):
                px.enc_long(value)


if __name__ == "__main__":
    unittest.main()
