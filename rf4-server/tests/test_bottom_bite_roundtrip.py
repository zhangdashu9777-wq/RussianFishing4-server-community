"""Native single-fish behaviour stages survive bottom-rig packet rewriting.

Official force calibration and fixture packets are read. No account database, transport, or game runs.
"""
import json
from pathlib import Path
import unittest

from rf4server import bitefish, dtomodel, items


DATA = Path(__file__).resolve().parents[1] / "data"
FORCE_BOUNDS = frozenset(("cpglhiegahi", "fanpgngohlp"))


class BottomBiteRoundtripTests(unittest.TestCase):
    def setUp(self):
        self.lay = items.layouts()
        self.template = bytes.fromhex(json.loads(
            (DATA / "templates" / "push.json").read_text(encoding="utf-8"))
            ["14/14"]["payload"])
        self.original, self.end = dtomodel.decode_body(self.lay, 27, self.template, 29)
        self.cfg = json.loads((DATA / "bite_fish.json").read_text(encoding="utf-8"))
        self.cfg.update(raw_sample=False, species="c.carp", weight_g=12000,
                        physical_weight_g=12000, length_m=.7, fish_size=2,
                        behaviour_scale=1, behaviour={}, cast_mult=1.5,
                        bait_offset_m=0)

    def rewrite(self, rig_type=13, distance=80, template=None):
        rod, fish, hook = (bytes((value,)) * 16 for value in (rig_type, 70, 72))
        payload = bitefish.rewrite_bite(template or self.template, rod, self.cfg,
                                       fish, hook, distance=distance,
                                       rig_factor=bitefish.rig_factor_for(rig_type))
        fields, end = dtomodel.decode_body(self.lay, 27, payload, 29)
        self.assertEqual(payload[8:24], rod)
        self.assertEqual(fields["cahhdnicmbn"], fish)
        self.assertEqual(fields["cakmkehfkfk"], hook)
        self.assertEqual(payload[end:], self.template[self.end:])
        self.assertEqual(dtomodel.encode_body(self.lay, 27, fields), payload[29:end])
        return payload, fields

    def test_feeder_picker_carp_keep_official_force_independent_of_cast(self):
        for rig_type in (13, 12, 24):
            first = None
            for distance in (2.5, 80, 150):
                with self.subTest(rig_type=rig_type, distance=distance):
                    raw, result = self.rewrite(rig_type, distance)
                    self.assertEqual(result["nhjofmmmngl"], "c.carp")
                    self.assertEqual(result["daknlhmlpbj"], 12000)
                    self.assertAlmostEqual(result["fanpgngohlp"], 174.8366079291096, delta=0.01)
                    self.assertAlmostEqual(result["lmjpapepndf"], .97)
                    self.assertEqual(len(result["hcehpnihaia"]["items"]), 27)
                    if first is not None:
                        self.assertEqual(raw, first)
                    first = raw

    def test_official_stage_force_reference_is_not_a_cast_distance(self):
        _, result = self.rewrite(distance=80)
        stages = [row["fields"] for row in result["hcehpnihaia"]["items"]]
        initial = next(row for row in stages if row["fopbhlmkcpe"] == 100)
        expected = 171.2429484788995
        self.assertAlmostEqual(initial["fanpgngohlp"], expected, delta=0.01)
        self.assertAlmostEqual(initial["cpglhiegahi"], expected, delta=0.01)
        self.assertNotAlmostEqual(initial["fanpgngohlp"], 80, places=4)

    def test_retrying_identical_fish_does_not_randomize_its_behaviour(self):
        first, _ = self.rewrite()
        for _ in range(3):
            repeated, _ = self.rewrite()
            self.assertEqual(first, repeated)

    def test_stage_distance_baseline_is_independent_of_modified_top_level(self):
        body = dict(self.original)
        body["fanpgngohlp"] = 999
        altered = self.template[:29] + dtomodel.encode_body(self.lay, 27, body) + self.template[self.end:]
        expected, _ = self.rewrite()
        actual, _ = self.rewrite(template=altered)
        self.assertEqual(actual, expected)

    def test_raw_sample_preserves_fish_and_rpc_envelope(self):
        self.cfg["raw_sample"] = True
        _, result = self.rewrite()
        self.assertEqual(result["nhjofmmmngl"], self.original["nhjofmmmngl"])
        self.assertEqual(result["daknlhmlpbj"], self.original["daknlhmlpbj"])
        self.assertEqual(result["lmjpapepndf"], self.original["lmjpapepndf"])


if __name__ == "__main__":
    unittest.main()
