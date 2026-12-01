"""Standalone Phoenix Boolean tags from captured client requests."""
import unittest

from rf4proto import phoenix as px


class PhoenixBooleanTests(unittest.TestCase):
    def test_false_request_retains_real_tail(self):
        # Captured client 3/10: one False argument, followed by tail=1.
        packet = bytes.fromhex("030335323401000f01")
        values, tail = px.decode_args(packet[len(px.REQUEST_PREFIX):])
        self.assertEqual(values, [(px.T_FALSE, False)])
        self.assertIs(values[0][1], False)
        self.assertEqual(tail, 1)
        self.assertEqual(px.REQUEST_PREFIX + px.encode_args([px.enc_bool(False)], tail=1), packet)

    def test_true_request_retains_real_tail(self):
        # Captured client 3/39: Guid then True. Guid has its own tag 0x0c.
        packet = bytes.fromhex("030335323402000cb0b369021c7a4994b268f8f3086f859a0e01")
        offset = len(px.REQUEST_PREFIX) + 2 + 17
        kind, value, end = px.decode_typed(packet, offset)
        self.assertEqual(kind, px.T_TRUE)
        self.assertIs(value, True)
        self.assertEqual(packet[end:], b"\x01")

    def test_boolean_tags_have_no_payload_and_do_not_consume_next_argument(self):
        self.assertEqual(px.enc_bool(True), b"\x0e")
        self.assertEqual(px.enc_bool(False), b"\x0f")
        self.assertEqual(px.decode_typed(b"\x0e"), (px.T_TRUE, True, 1))
        self.assertEqual(px.decode_typed(b"\x0f"), (px.T_FALSE, False, 1))
        request = px.encode_args([px.enc_bool(False), px.enc_long(500), px.enc_bool(True)])
        values, tail = px.decode_args(request)
        self.assertEqual(values, [(px.T_FALSE, False), (px.T_LONG, 500), (px.T_TRUE, True)])
        self.assertEqual(tail, 0)


if __name__ == "__main__":
    unittest.main()
