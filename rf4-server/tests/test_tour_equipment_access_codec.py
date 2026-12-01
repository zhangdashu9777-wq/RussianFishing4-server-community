"""Native per-item access flag; static samples only, no database or client."""
import struct
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items


class TourEquipmentAccessCodecTests(unittest.TestCase):
    def test_only_root_requirement_bit_changes_and_roundtrips(self):
        for tid in (157, 149, 140, 137, 131, 141, 162):
            with self.subTest(type=tid):
                original = items._samples()["top_by_type"].get(tid)
                if original is None:
                    original = items._samples()["by_type"][tid]
                fields, end = dtomodel.decode_body(items.layouts(), tid, original, 5)
                self.assertEqual(end, len(original))
                start, stop = fields["_off"][items.FIELD_FAVORITE]
                # Preserve favorite and other state bits, including unknown ones.
                flags = 0x8049
                original = original[:start] + struct.pack("<H", flags) + original[stop:]
                exempt = items.set_usage_exempt(original, True)
                self.assertEqual(len(exempt), len(original))
                self.assertEqual(exempt[:start], original[:start])
                self.assertEqual(exempt[stop:], original[stop:])
                self.assertEqual(struct.unpack_from("<H", exempt, start)[0], flags | 0x10)
                self.assertEqual(items.set_usage_exempt(exempt, True), exempt)
                self.assertEqual(items.set_usage_exempt(exempt, False), original)
                self.assertEqual(items.set_usage_exempt(original, False), original)

    def test_non_items_and_truncated_objects_are_unchanged(self):
        sample = items._samples()["top_by_type"][157]
        for payload in (None, b"", b"\x00", b"\x03\x02\x36\x31\x00\x00",
                        b"\x01\xff\xff\xff\xff", sample[:20]):
            with self.subTest(payload=payload):
                self.assertEqual(items.set_usage_exempt(payload, True), payload)
                self.assertEqual(items.set_usage_exempt(payload, False), payload)

    def test_new_owned_items_do_not_inherit_captured_exemptions(self):
        samples = items._samples()
        for sid, tid in (("carp_10047_360XH", 157), ("spin_5274", 149)):
            with self.subTest(item=sid):
                sample = items.set_usage_exempt(samples["top_by_type"][tid], True)
                definitions = dict(samples["top_by_def"])
                definitions[items.item_definition(sid)[0]] = sample
                custom = dict(samples, top_by_def=definitions)
                with patch.object(items, "_SAMPLES", custom):
                    element = items.build_element(sid, b"T" * 16, favorite=True,
                                                  keep_nested=True)
                fields, end = dtomodel.decode_body(items.layouts(), tid, element, 5)
                self.assertEqual(end, len(element))
                self.assertEqual(fields[items.FIELD_FAVORITE] & 0x10, 0)
                self.assertEqual(fields[items.FIELD_FAVORITE] & 1, 1)


if __name__ == "__main__":
    unittest.main()
