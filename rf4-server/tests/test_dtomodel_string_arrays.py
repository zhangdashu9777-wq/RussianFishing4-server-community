import struct
import unittest

from rf4server import dtomodel


class StringArrayTests(unittest.TestCase):
    def setUp(self):
        self.layouts = dtomodel.Layouts()

    def test_string_array_roundtrip_preserves_suffix(self):
        strings = ["level_001_lake", "房屋", "", None]
        payload = dtomodel.encode_value(self.layouts, {"strings": strings})
        self.assertEqual(payload[:3], b"\x04\x04\x00")
        kind, value, end = dtomodel.decode_value(self.layouts, payload + b"suffix")
        self.assertEqual((kind, value, end), ("strings", {"strings": strings}, len(payload)))
        self.assertEqual(dtomodel.encode_value(self.layouts, value), payload)

    def test_empty_array_is_not_null(self):
        self.assertEqual(dtomodel.encode_value(self.layouts, {"strings": []}), b"\x04\x00\x00")
        self.assertEqual(dtomodel.decode_value(self.layouts, b"\x04\x00\x00"), ("strings", {"strings": []}, 3))

    def test_nested_string_arrays_roundtrip(self):
        value = {"name": "System.Object", "items": [{"strings": ["level_003_viiveri_lake"]}, None, {"strings": []}]}
        encoded = dtomodel.encode_value(self.layouts, value)
        kind, decoded, end = dtomodel.decode_value(self.layouts, encoded)
        self.assertEqual((kind, decoded, end), ("arr", value, len(encoded)))

    def test_truncated_arrays_are_rejected(self):
        for payload in (b"\x04", b"\x04\x01", b"\x04\x01\x00", b"\x04\x01\x00" + struct.pack("<I", 5) + b"x"):
            with self.subTest(payload=payload), self.assertRaises(dtomodel.DecodeError):
                dtomodel.decode_value(self.layouts, payload)

    def test_non_string_element_is_rejected(self):
        with self.assertRaises(ValueError):
            dtomodel.encode_value(self.layouts, {"strings": [123]})


if __name__ == "__main__":
    unittest.main()
