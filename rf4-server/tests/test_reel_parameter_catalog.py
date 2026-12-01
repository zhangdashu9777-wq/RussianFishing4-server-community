"""Validate the shipped reel catalogue against its source and real wire DTOs.

These checks use the production JSON/CSV, not a mock of the parameter getter.
No accounts or running game/server are needed; attempted DB calls fail the test.
"""
from collections import defaultdict
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items, reelparams


DATA = Path(__file__).resolve().parents[1] / "data"
CATALOG_PATH = DATA / "reel_parameters.json"
SOURCE_PATH = DATA / "sources" / "reel_parameters_2026-11-04.csv"


def brake_objects(value):
    """Inspect the decoded tree, including any nested friction-brake objects."""
    if isinstance(value, dict):
        if value.get("type") == 147:
            yield value
        for key, child in value.items():
            if key != "_off":
                yield from brake_objects(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from brake_objects(child)


class ReelParameterCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8-sig"))
        cls.reels = cls.catalog["reels"]
        cls.source_bytes = SOURCE_PATH.read_bytes()
        reader = csv.DictReader(io.StringIO(cls.source_bytes.decode("utf-8-sig"), newline=""))
        cls.source = dict(enumerate(reader, start=2))
        definitions = json.loads((DATA / "item_defs_full.json").read_text(encoding="utf-8-sig"))
        cls.definitions = {row["s50"]: row for row in definitions["items"]
                           if row and row.get("s50")}
        cls.boms = json.loads((DATA / "item_bom.json").read_text(encoding="utf-8-sig"))["items"]
        cls.by_source_line = defaultdict(list)
        for sid, row in cls.reels.items():
            for line in row["source_rows"]:
                cls.by_source_line[line].append(sid)

    def setUp(self):
        self.db_guard = self.enterContext(patch(
            "sqlite3.connect", side_effect=AssertionError("catalogue validation must not open a database")))
        self.favorite_guard = self.enterContext(patch.object(
            items, "instance_favorite", side_effect=AssertionError("unexpected account favourite lookup")))
        self.addCleanup(self.db_guard.assert_not_called)
        self.addCleanup(self.favorite_guard.assert_not_called)
        self.enterContext(patch.object(reelparams, "CONFIG_PATH", CATALOG_PATH))
        reelparams.reload_config()
        self.addCleanup(reelparams.reload_config)

    def assert_positive_finite(self, value):
        self.assertIsInstance(value, (int, float))
        self.assertNotIsInstance(value, bool)
        self.assertTrue(math.isfinite(value))
        self.assertGreater(value, 0)

    def test_source_hash_and_all_456_original_rows_are_accounted_for(self):
        metadata = self.catalog["source_csv"]
        self.assertEqual(metadata["path"], "sources/reel_parameters_2026-11-04.csv")
        self.assertEqual(metadata["sha256"], hashlib.sha256(self.source_bytes).hexdigest())
        self.assertEqual(metadata["rows"], 456)
        self.assertEqual(len(self.source), 456)
        self.assertEqual(set(self.by_source_line), set(range(2, 458)))
        self.assertEqual(sum(len(row["source_rows"]) for row in self.reels.values()), 460)
        for sid, row in self.reels.items():
            with self.subTest(sid=sid):
                lines = row["source_rows"]
                self.assertTrue(lines)
                self.assertEqual(len(lines), len(set(lines)))
                self.assertTrue(all(type(line) is int and line in self.source for line in lines))

    def test_all_458_identities_and_explicit_aliases_match_real_definitions(self):
        self.assertEqual(len(self.reels), 458)
        for sid, row in self.reels.items():
            with self.subTest(sid=sid):
                definition = self.definitions[sid]
                self.assertEqual(definition["iclass"], 6)
                self.assertEqual(row["definition_id"], definition["i"])
                self.assertTrue(isinstance(row["name"], str) and row["name"].strip())
        self.assertEqual(self.reels["bclp_5340"]["source_rows"], [410, 411])
        self.assertEqual(self.reels["spin_6048"]["source_rows"], [197, 198])
        colors = {f"bclp_{number}" for number in range(5670, 5675)}
        self.assertEqual(set(self.by_source_line[444]), colors)
        self.assertEqual({line for line, sids in self.by_source_line.items() if len(sids) > 1}, {444})
        signatures = {tuple(sorted((part["off"], part["sys"]) for part in self.boms[sid]))
                      for sid in colors}
        self.assertEqual(len(signatures), 1)

    def test_force_values_follow_original_columns_with_last_duplicate_winning(self):
        for sid, row in self.reels.items():
            with self.subTest(sid=sid):
                # The user explicitly selected the original columns, with the
                # later CSV row winning for duplicate model identities.
                self.assertEqual(row["source_rows"], sorted(row["source_rows"]))
                source = self.source[row["source_rows"][-1]]
                self.assertAlmostEqual(row["brake_kg"], float(source["摩擦制动力_kg"]))
                self.assertAlmostEqual(row["locked_strength_kg"], float(source["锁轮拉力_kg"]))
        for sid in ("spin_5719", "spin_5724", "bclp_5340"):
            self.assertEqual(self.reels[sid]["locked_strength_kg"], 6)
        self.assertEqual(self.reels["spin_6048"]["minimum_lure_weight_g_reference"], 4)
        winner = self.reels["bclp_5340"]
        self.assertEqual(winner["retrieve_m_per_turn"], 0.75)
        self.assertEqual(winner["retrieve_source"]["reference_rows"], [410])
        self.assertEqual(winner["retrieve_source"]["method"], "same_model_duplicate")

    def test_every_retrieve_value_is_finite_and_279_original_single_values_survive(self):
        for sid, row in self.reels.items():
            with self.subTest(sid=sid):
                for field in ("brake_kg", "locked_strength_kg", "retrieve_m_per_turn"):
                    self.assert_positive_finite(row[field])
                source = row["retrieve_source"]
                self.assertTrue(source["method"])
                self.assertIs(type(source["estimated"]), bool)
                self.assertTrue(all(line in self.source for line in source["reference_rows"]))
        checked = 0
        for line, source in self.source.items():
            raw = source["回线速度"].strip()
            # California 40's 71.6 is an explicitly documented unit estimate,
            # not one of the 279 already-usable metre/turn values.
            if line == 457 or not re.fullmatch(r"\d+(?:\.\d+)?", raw):
                continue
            checked += 1
            for sid in self.by_source_line[line]:
                with self.subTest(line=line, sid=sid):
                    self.assertAlmostEqual(self.reels[sid]["retrieve_m_per_turn"], float(raw))
        self.assertEqual(checked, 279)

    def test_all_gears_have_ordered_retrieve_references(self):
        multiple_gears = 0
        for sid, row in self.reels.items():
            with self.subTest(sid=sid):
                ratios, speeds = row["gear_ratios"], row["retrieve_by_gear_m_per_turn"]
                self.assertIsInstance(ratios, list)
                self.assertIsInstance(speeds, list)
                self.assertTrue(ratios)
                self.assertEqual(len(ratios), len(speeds))
                for value in ratios + speeds:
                    self.assert_positive_finite(value)
                self.assertAlmostEqual(row["gear_ratio"], ratios[0])
                self.assertAlmostEqual(row["retrieve_m_per_turn"], speeds[0])
                if len(ratios) > 1:
                    multiple_gears += 1
                    raw_ratio = self.source[row["source_rows"][0]]["传动比"]
                    # The source writes e.g. "6.4|3.8:1" or "4.0/1.6:1":
                    # the trailing denominator applies to both ordered gears.
                    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[/|]\s*(\d+(?:\.\d+)?)\s*:\s*1\s*", raw_ratio)
                    self.assertIsNotNone(match)
                    source_ratios = [float(value) for value in match.groups()]
                    self.assertEqual(ratios, source_ratios)
        self.assertGreater(multiple_gears, 0)

    def test_every_real_reel_roundtrips_root_and_brake_parameters_without_database(self):
        layout = items.layouts()
        built = 0
        for index, (sid, row) in enumerate(self.reels.items(), start=1):
            with self.subTest(sid=sid):
                guid = index.to_bytes(16, "little")
                raw = items.build_element(sid, guid, favorite=False, keep_nested=True)
                self.assertIsNotNone(raw)
                raw = items.apply_strength(raw)
                self.assertIsNotNone(raw)
                _kind, decoded, end = dtomodel.decode_value(layout, raw)
                self.assertEqual(end, len(raw))
                self.assertEqual(decoded["type"], 149)
                fields = decoded["fields"]
                self.assertEqual(fields[dtomodel.FIELD_GUID], guid)
                self.assertEqual(fields[dtomodel.FIELD_DEF], row["definition_id"])
                self.assertTrue(math.isclose(fields["dakogfmkclb"], row["brake_kg"], rel_tol=1e-6))
                self.assertTrue(math.isclose(fields["nlmnpekipjc"], row["locked_strength_kg"], rel_tol=1e-6))
                brakes = list(brake_objects(decoded))
                expected_count = sum(part["class"] == 9 for part in self.boms.get(sid, []))
                self.assertGreater(expected_count, 0)
                self.assertEqual(len(brakes), expected_count)
                for brake in brakes:
                    self.assertTrue(math.isclose(brake["fields"]["ppibbfgiffa"], row["brake_kg"], rel_tol=1e-6))
                built += 1
        self.assertEqual(built, 458)
        self.db_guard.assert_not_called()
        self.favorite_guard.assert_not_called()


if __name__ == "__main__":
    unittest.main()
