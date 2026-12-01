"""Workshop request boundaries from the actual DTO17509/17510 layouts."""
import struct
import unittest

from rf4server.fixtureids import fixture_id
from rf4server import dtomodel, repair_protocol


GUID = fixture_id("REEL", 20)


def native_order(rows, *, flag=False, amount=0, tail=b"\x00"):
    """Build with the extracted native field layouts, independently of parser."""
    row_array = None if rows is None else {
        "name": "503",
        "items": [{"type": 17509, "fields": {
            "nahhmhnnibl": part_class, "plimblkibon": system_id,
        }} for part_class, system_id in rows],
    }
    order = {"type": 17510, "fields": {
        "mphhpeldcil": GUID, "kifjgajijkb": row_array,
        "hljfpolpjeg": flag, "obcephkkfhi": amount,
    }}
    store = b"workshop_19"
    return (b"\x02\x00\x14" + bytes((len(store),)) + store
            + dtomodel.encode_value(dtomodel.Layouts(), order) + tail)


class RepairProtocolTests(unittest.TestCase):
    def test_native_rows_keep_part_class_and_name(self):
        result = repair_protocol.parse_order(native_order(
            [(10, "reef_reel_oil"), (47, "reelgearmain_10055")],
            flag=True, amount=999))
        self.assertEqual(result.item_guid, GUID)
        self.assertEqual(result.store_id, "workshop_19")
        self.assertEqual(result.rows, (
            repair_protocol.RepairRow(10, "reef_reel_oil"),
            repair_protocol.RepairRow(47, "reelgearmain_10055")))
        self.assertTrue(result.flag)
        self.assertTrue(result.use_gold)
        self.assertEqual(result.amount, 999)

    def test_false_flag_is_parsed_without_assuming_preview(self):
        result = repair_protocol.parse_order(native_order([(10, "reef_reel_oil")]))
        self.assertFalse(result.flag)
        self.assertFalse(result.use_gold)
        self.assertEqual(len(result.rows), 1)

    def test_empty_and_null_rows_keep_trailing_fields_aligned(self):
        for rows in ([], None):
            with self.subTest(rows=rows):
                result = repair_protocol.parse_order(native_order(rows, flag=True, amount=417))
                self.assertEqual(result.rows, ())
                self.assertTrue(result.flag)
                self.assertEqual(result.amount, 417)

    def test_nullable_empty_and_long_names_do_not_become_fake_guids(self):
        rows = [(10, None), (11, ""), (12, "a" * 100), (13, "轮子")]
        result = repair_protocol.parse_order(native_order(rows, flag=True, amount=67))
        self.assertEqual([(r.part_class, r.system_id) for r in result.rows], rows)
        self.assertTrue(result.flag)
        self.assertEqual(result.amount, 67)

    def test_same_name_in_different_classes_is_not_deduplicated(self):
        result = repair_protocol.parse_order(native_order([(10, "same"), (11, "same")]))
        self.assertEqual([r.part_class for r in result.rows], [10, 11])

    def test_outer_request_tail_does_not_change_order_flag(self):
        for tail in (b"", b"\x00", b"\x01"):
            with self.subTest(tail=tail):
                result = repair_protocol.parse_order(native_order([], flag=False, tail=tail))
                self.assertFalse(result.flag)

    def test_all_truncations_inside_dto_are_rejected(self):
        packet = native_order([(10, "reef_reel_oil")], flag=True, amount=999, tail=b"")
        for length in range(len(packet)):
            with self.subTest(length=length), self.assertRaises(ValueError):
                repair_protocol.parse_order(packet[:length])

    def test_wrong_argument_count_object_types_and_array_name_are_rejected(self):
        packet = native_order([(10, "reef_reel_oil")])
        alterations = [b"\x01" + packet[1:],
                       packet.replace(struct.pack("<I", 17510), struct.pack("<I", 17511), 1),
                       packet.replace(struct.pack("<I", 17509), struct.pack("<I", 17508), 1),
                       packet.replace(b"\x03\x03503", b"\x03\x03504", 1)]
        for altered in alterations:
            with self.subTest(altered=altered.hex()), self.assertRaises(ValueError):
                repair_protocol.parse_order(altered)

    def test_old_synthetic_guid_row_is_not_native(self):
        packet = native_order([(10, "reef_reel_oil")])
        start = packet.index(b"\x01" + struct.pack("<I", 17509)) + 5
        end = start + 2 + len("reef_reel_oil")
        with self.assertRaises(ValueError):
            repair_protocol.parse_order(packet[:start] + GUID + packet[end:])

    def test_invalid_boolean_and_extra_data_are_rejected(self):
        packet = native_order([])
        for altered in (packet[:-10] + b"\x02" + packet[-9:],
                        packet[:-1] + b"\x02", packet + b"\x00"):
            with self.subTest(altered=altered.hex()), self.assertRaises(ValueError):
                repair_protocol.parse_order(altered)

    def test_int64_amount_is_preserved_for_business_validation(self):
        for amount in (-1, 0, 999, 2**63 - 1, -(2**63)):
            with self.subTest(amount=amount):
                result = repair_protocol.parse_order(native_order([], amount=amount))
                self.assertEqual(result.amount, amount)


if __name__ == "__main__":
    unittest.main()
