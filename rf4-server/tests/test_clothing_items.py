"""Native clothing DTOs and owner markers, using disposable state only."""
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items
from rf4state import dbutil


class ClothingItemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-clothing-items-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def decode(self, raw):
        self.assertIsNotNone(raw)
        _, value, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        return value

    def test_all_clothing_has_independent_identity_and_preserves_backpack_ownership(self):
        definitions = [(sid, rec) for sid, rec in items._load_defs().items()
                       if rec[1] in items.CLOTHING_CLASSES]
        self.assertEqual(len(definitions), 42)
        for i, (sid, rec) in enumerate(definitions, 1):
            with self.subTest(item=sid):
                guid = i.to_bytes(16, "little")
                raw = items.build_element(sid, guid, keep_nested=True)
                obj = self.decode(raw)
                fields = obj["fields"]
                self.assertEqual(obj["type"], items.class_type(rec[1]))
                self.assertEqual(fields[dtomodel.FIELD_GUID], guid)
                self.assertEqual(fields[dtomodel.FIELD_DEF], rec[0])
                self.assertIsNone(fields["odflendafcg"])
                self.assertEqual(fields[dtomodel.FIELD_CONTAINER], 0)
                self.assertEqual(fields[dtomodel.FIELD_CONDITION], 1)
                worn = self.decode(items.set_clothing_equipped(raw, True))["fields"]
                self.assertEqual(worn["odflendafcg"], items.CLOTHING_BODY_GUID)
                self.assertEqual(worn[dtomodel.FIELD_CONTAINER], 0)
                self.assertEqual(worn[dtomodel.FIELD_GUID], guid)
                restored = items.set_clothing_equipped(
                    items.set_clothing_equipped(raw, True), False)
                self.assertEqual(restored, raw)

    def test_rainwear_and_boots_use_their_own_fresh_parameters(self):
        # Explicit matching-build definition values catch both old sample
        # inheritance and the different definition/DTO field orders.
        expected = {
            "rain_suit_jaket": (.65, .30),
            "rain_suit_pants": (.65, .34),
            "waders": (.70, .20),
            "r_boot_35006": (.50, .10),
            "ny_fboots": (.01, .30),
            "shirt_35002": (0, .30),
            "jeans_35004": (0, .25),
            "b_cap_35003": (0, .25),
        }
        for sid, (protection, warmth) in expected.items():
            with self.subTest(item=sid):
                fields = self.decode(items.build_element(sid, b"C" * 16))["fields"]
                self.assertAlmostEqual(fields["eafhompmmjp"], protection)
                self.assertAlmostEqual(fields["pfmkddjjegc"], warmth)
                self.assertEqual(fields["dbpdpmampch"], 0)
                self.assertEqual(fields["ifgmepmieep"], 0)

    def test_gloves_use_native_113_and_preserve_the_two_extra_parameters(self):
        self.assertEqual(items.class_type(21), 113)
        for sid, expected in (("ny_mitts", (.01, .30, .10, .05)),
                              ("spin_gloves", (0, 0, 0, 0))):
            with self.subTest(item=sid):
                raw = items.build_element(sid, b"G" * 16)
                obj = self.decode(raw)
                self.assertEqual(obj["type"], 113)
                for name, value in zip(("eafhompmmjp", "pfmkddjjegc",
                                        "palldhcidpl", "oeipnfdajio"), expected):
                    self.assertAlmostEqual(obj["fields"][name], value)
                worn = self.decode(items.set_clothing_equipped(raw, True))["fields"]
                self.assertEqual(worn["odflendafcg"], items.CLOTHING_BODY_GUID)
                self.assertEqual(worn["palldhcidpl"], obj["fields"]["palldhcidpl"])
                self.assertEqual(worn["oeipnfdajio"], obj["fields"]["oeipnfdajio"])

    def test_native_class24_mapping_accepts_only_its_own_dto(self):
        self.assertEqual(items.class_type(24), 117)
        # This build has no class-24 merchandise, so exercise its verified
        # factory/slot contract with an isolated definition, not a fake grant.
        with patch.dict(items._load_defs(), {"test_class24": [999999, 24, 16794112]}), \
                patch.object(items, "_DEF_INDEX", None):
            raw = items.build_element("test_class24", b"T" * 16)
            self.assertEqual(self.decode(raw)["type"], 117)
            self.assertIsNotNone(items.set_clothing_equipped(raw, True))
            wrong_type = b"\x01" + struct.pack("<I", 114) + raw[5:]
            self.assertIsNone(items.set_clothing_equipped(wrong_type, True))

    def test_equipping_preserves_existing_condition_and_parameters_and_advances_timestamp(self):
        raw = items.build_element("rain_suit_jaket", b"C" * 16)
        obj = self.decode(raw)
        fields = obj["fields"]
        fields[dtomodel.FIELD_CONDITION] = .4
        fields["pfmkddjjegc"] = .12
        fields["eafhompmmjp"] = .26
        fields[dtomodel.FIELD_TICKS] = 1000
        raw = b"\x01" + struct.pack("<I", obj["type"]) + dtomodel.encode_body(
            items.layouts(), obj["type"], fields)
        with patch.object(items, "_now_ticks", return_value=1000):
            updated = self.decode(items.set_clothing_equipped(raw, True, touch=True))["fields"]
        self.assertGreater(updated[dtomodel.FIELD_TICKS], 1000)
        self.assertAlmostEqual(updated[dtomodel.FIELD_CONDITION], .4)
        self.assertAlmostEqual(updated["pfmkddjjegc"], .12)
        self.assertAlmostEqual(updated["eafhompmmjp"], .26)

    def test_equipment_marker_rejects_non_clothing_and_invalid_elements(self):
        food = items.build_element("loaf_01", b"F" * 16)
        raw = items.build_element("rain_suit_jaket", b"C" * 16)
        for bad in (b"", b"\x00", raw[:-1], raw + b"\x00", food):
            self.assertIsNone(items.set_clothing_equipped(bad, True))
        fields = self.decode(raw)["fields"]
        fields[dtomodel.FIELD_DEF] = items.item_definition("bloodworm")[0]
        wrong_definition = b"\x01" + struct.pack("<I", 115) + dtomodel.encode_body(
            items.layouts(), 115, fields)
        self.assertIsNone(items.set_clothing_equipped(wrong_definition, True))
        self.assertIsNone(items.clothing_spec("bloodworm"))


if __name__ == "__main__":
    unittest.main()
