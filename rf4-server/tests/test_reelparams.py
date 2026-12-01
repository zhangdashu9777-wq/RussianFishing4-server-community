"""Reel parameter loading and real DTO roundtrips without account database access."""
import copy
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items, reelparams
from rf4state import wear


REEL_A = "bclp_5004"
REEL_B = "bclp_5088"  # Same original brake definition as REEL_A.


def configuration(**reels):
    return {"schema_version": 1, "enabled": True, "reels": reels}


def specification(brake=7.2, locked=18.5):
    return {"brake_kg": brake, "locked_strength_kg": locked,
            "retrieve_m_per_turn": 0.86, "gear_ratio": 6.3,
            "name": "Reference reel", "source_rows": [42]}


class ReelParameterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-reel-parameters-")
        self.path = Path(self.temp.name) / "reels.json"
        self.config_patch = patch.object(reelparams, "CONFIG_PATH", self.path)
        self.config_patch.start()
        # Reels only need this state lookup during construction. Explicit
        # favorite=False must keep these offline roundtrips state independent.
        self.state_guard = patch.object(items, "instance_favorite",
                                       side_effect=AssertionError("unexpected account lookup"))
        self.state_guard.start()
        reelparams.reload_config()

    def tearDown(self):
        self.state_guard.stop()
        self.config_patch.stop()
        reelparams.reload_config()
        self.temp.cleanup()

    def write(self, config):
        previous = self.path.stat().st_mtime_ns if self.path.exists() else 0
        self.path.write_text(json.dumps(config), encoding="utf-8")
        # Explicit ns increments make same-size rapid rewrites deterministic
        # on filesystems with coarser clock resolution too.
        stamp = max(previous + 1_000_000, self.path.stat().st_mtime_ns)
        os.utime(self.path, ns=(stamp, stamp))

    def build(self, sid=REEL_A, *, nested=True):
        raw = items.build_element(sid, b"R" * 16, keep_nested=nested, favorite=False)
        self.assertIsNotNone(raw)
        return raw

    def decode(self, raw):
        _, obj, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        return obj["fields"]

    def encode(self, fields):
        return b"\x01" + struct.pack("<I", 149) + dtomodel.encode_body(
            items.layouts(), 149, fields)

    def test_only_validated_fields_leave_the_loader_and_results_are_independent(self):
        row = specification()
        row.update(gear_ratios=[6.3, 3.1], native={"iofbjlaadfg": 999},
                   nlmnpekipjc=999, provenance={"method": "user"})
        self.write(configuration(**{REEL_A: row}))
        got = reelparams.lookup(REEL_A)
        self.assertEqual(set(got), {"brake_kg", "locked_strength_kg",
                                   "retrieve_m_per_turn", "gear_ratio", "gear_ratios"})
        self.assertEqual(got["gear_ratios"], (6.3, 3.1))
        got["brake_kg"] = 999
        self.assertEqual(reelparams.lookup(REEL_A)["brake_kg"], 7.2)
        self.assertIsNone(reelparams.lookup("unknown"))

    def test_hot_reload_handles_same_size_changes_missing_and_disabled_config(self):
        self.assertIsNone(reelparams.lookup(REEL_A))
        data = configuration(**{REEL_A: specification(7, 18)})
        self.write(data)
        self.assertEqual(reelparams.lookup(REEL_A)["brake_kg"], 7)
        data["reels"][REEL_A]["brake_kg"] = 8
        self.write(data)
        self.assertEqual(reelparams.lookup(REEL_A)["brake_kg"], 8)
        data["enabled"] = False
        self.write(data)
        self.assertIsNone(reelparams.lookup(REEL_A))
        self.path.unlink()
        self.assertIsNone(reelparams.lookup(REEL_A))

    def test_malformed_top_level_configuration_falls_back(self):
        for bad in ([], {}, {"schema_version": True, "enabled": True, "reels": {}},
                    {"schema_version": 1, "enabled": "true", "reels": {}},
                    {"schema_version": 1, "enabled": True, "reels": []}):
            with self.subTest(config=bad):
                self.write(bad)
                self.assertIsNone(reelparams.lookup(REEL_A))
        self.path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(reelparams.lookup(REEL_A))

    def test_invalid_physics_rows_do_not_poison_other_models(self):
        for key in ("brake_kg", "locked_strength_kg"):
            for bad in (None, True, "7", 0, -1, float("nan"), float("inf"),
                        1e39, 1e-50, 10 ** 400):
                with self.subTest(key=key, value=bad):
                    row = specification()
                    row[key] = bad
                    self.write(configuration(**{REEL_A: row, REEL_B: specification()}))
                    self.assertIsNone(reelparams.lookup(REEL_A))
                    self.assertIsNotNone(reelparams.lookup(REEL_B))

    def test_locked_strength_below_brake_remains_an_explicit_supported_setting(self):
        self.write(configuration(**{REEL_A: specification(27.2, 18)}))
        self.assertEqual(reelparams.lookup(REEL_A)["locked_strength_kg"], 18)
        fields = self.decode(items.apply_strength(self.build()))
        self.assertAlmostEqual(fields[items.REEL_DRAG_FIELD], 27.2, places=5)
        self.assertEqual(fields[items.FIELD_STRENGTH], 18)

    def test_bad_optional_retrieve_or_ratio_does_not_disable_physics(self):
        row = specification()
        row.update(retrieve_m_per_turn="待定", gear_ratio="4.5:1/2.2:1",
                   gear_ratios=[4.5, float("nan")])
        self.write(configuration(**{REEL_A: row}))
        self.assertEqual(reelparams.lookup(REEL_A),
                         {"brake_kg": 7.2, "locked_strength_kg": 18.5})

    def test_new_reel_and_shared_brake_models_get_independent_wire_values(self):
        self.write(configuration(**{REEL_A: specification(7, 18),
                                    REEL_B: specification(15, 42)}))
        brakes = []
        for sid, brake, locked in ((REEL_A, 7, 18), (REEL_B, 15, 42)):
            fields = self.decode(self.build(sid))
            self.assertEqual(fields[items.REEL_DRAG_FIELD], brake)
            self.assertEqual(fields[items.FIELD_STRENGTH], locked)
            part = fields["mlfjkaoicdn"]["fields"]
            self.assertEqual(part[items.FRICBRAKE_FIELD], brake)
            brakes.append(part[dtomodel.FIELD_DEF])
            self.assertEqual(items.reel_strength_kg(items.item_definition(sid)[0]), locked)
        self.assertEqual(brakes[0], brakes[1])

    def test_existing_template_preserves_every_non_parameter_field(self):
        fields = self.decode(self.build())
        fields[items.FIELD_FAVORITE] = items.FAVORITE_BIT | items.USAGE_EXEMPT_BIT | 32
        fields[dtomodel.FIELD_KIND] |= items.KIND_BROKEN_FLAG
        fields[dtomodel.FIELD_CONDITION] = 0.25
        fields[items.FIELD_STRENGTH] = 18.5  # Same strength, stale brake still must update.
        for name in ("mlfjkaoicdn", "oiaplokhcii"):
            sub = fields[name]["fields"]
            sub[dtomodel.FIELD_CONDITION] = 0.125
            sub[dtomodel.FIELD_KIND] |= items.KIND_BROKEN_FLAG
        old = self.encode(fields)
        before = self.decode(old)
        expected = copy.deepcopy(before)
        expected[items.REEL_DRAG_FIELD] = 7.25
        expected[items.FIELD_STRENGTH] = 18.5
        expected["mlfjkaoicdn"]["fields"][items.FRICBRAKE_FIELD] = 7.25
        self.write(configuration(**{REEL_A: specification(7.25, 18.5)}))
        updated = items.apply_strength(old)
        self.assertEqual(self.decode(updated), expected)
        self.assertEqual(items.apply_strength(updated), updated)

    def test_no_nested_brake_is_created_for_card_only_elements(self):
        self.write(configuration(**{REEL_A: specification(7, 18)}))
        fields = self.decode(items.apply_strength(self.build(nested=False)))
        self.assertIsNone(fields["mlfjkaoicdn"])
        self.assertEqual(fields[items.REEL_DRAG_FIELD], 7)
        self.assertEqual(fields[items.FIELD_STRENGTH], 18)

    def test_wear_still_applies_after_parameter_override(self):
        self.write(configuration(**{REEL_A: specification(7, 18)}))
        raw = items.apply_strength(self.build())
        with patch.object(wear, "cond", side_effect=lambda uid, guid, part:
                          0.0 if part == "reel.gear" else 0.5):
            fields = self.decode(wear.inject(123, b"R" * 16, raw))
        self.assertEqual(fields[dtomodel.FIELD_CONDITION], 0)
        self.assertTrue(fields[dtomodel.FIELD_KIND] & items.KIND_BROKEN_FLAG)
        self.assertEqual(fields["oiaplokhcii"]["fields"][dtomodel.FIELD_CONDITION], 0)
        self.assertEqual(fields[items.FIELD_STRENGTH], 18)
        self.assertEqual(fields["mlfjkaoicdn"]["fields"][items.FRICBRAKE_FIELD], 7)

    def test_unknown_and_invalid_rows_retain_original_build_and_strength(self):
        original = self.decode(self.build())
        def_index = items.item_definition(REEL_A)[0]
        # 未收录/无效配置走轮型兜底：水滴轮 = 摩擦片额定 × 8。
        expected_strength = items.friction_brake_max_kg(REEL_A) * 8
        self.write(configuration(**{REEL_B: specification(), REEL_A: specification(20, -1)}))
        after = self.decode(items.apply_strength(self.build()))
        self.assertEqual(after[items.REEL_DRAG_FIELD], original[items.REEL_DRAG_FIELD])
        self.assertEqual(after["mlfjkaoicdn"]["fields"][items.FRICBRAKE_FIELD],
                         original["mlfjkaoicdn"]["fields"][items.FRICBRAKE_FIELD])
        self.assertAlmostEqual(after[items.FIELD_STRENGTH], expected_strength, places=5)

    def test_fallback_uses_friction_plate_times_reel_kind_ratio(self):
        for sid, ratio in (("spin_5140_sbtn", 5.0), ("conv_5994", 10.0),
                           ("bcr_5775", 8.0), ("bclp_5089_be", 8.0),
                           ("fly_5426", 10.0)):
            with self.subTest(sid=sid):
                def_index = items.item_definition(sid)[0]
                brake = items.friction_brake_max_kg(sid)
                self.assertIsNotNone(brake)
                self.assertEqual(items.reel_lock_ratio(sid), ratio)
                self.assertIsNone(reelparams.lookup(sid))
                self.assertAlmostEqual(items.reel_strength_kg(def_index),
                                       brake * ratio, places=4)

    def test_supplement_value_wins_over_kind_fallback(self):
        # bclp_5005 已补精确规格 31.5；按水滴兜底会是 6.3×8=50.4。
        # 本类 setUp 把 CONFIG_PATH 指向临时文件，这里临时切回真实规格表。
        real = (Path(reelparams.__file__).resolve().parents[1]
                / "data" / "reel_parameters.json")
        with patch.object(reelparams, "CONFIG_PATH", real):
            reelparams.reload_config()
            self.addCleanup(reelparams.reload_config)
            def_index = items.item_definition("bclp_5005")[0]
            self.assertAlmostEqual(items.friction_brake_max_kg("bclp_5005") * 8,
                                   50.4, places=4)
            self.assertAlmostEqual(items.reel_strength_kg(def_index), 31.5, places=4)

    def test_fallback_without_brake_plate_keeps_template_value(self):
        with patch.object(items, "_boms", return_value={}):
            def_index = items.item_definition("spin_5140_sbtn")[0]
            self.assertIsNone(items.friction_brake_max_kg("spin_5140_sbtn"))
            self.assertIsNone(items.reel_strength_kg(def_index))

    def test_supplement_section_fills_missing_models_without_overriding_main(self):
        # 补充段（官方精确锁轮表）只补主表没有的型号；同名型号主表优先。
        self.write({
            "schema_version": 1, "enabled": True,
            "reels": {REEL_A: specification(7, 18)},
            "reels_supplement": {
                REEL_A: specification(9, 99),
                REEL_B: specification(6.3, 31.5),
            },
        })
        self.assertEqual(reelparams.lookup(REEL_A)["brake_kg"], 7.0)
        self.assertEqual(reelparams.lookup(REEL_A)["locked_strength_kg"], 18.0)
        self.assertEqual(reelparams.lookup(REEL_B)["brake_kg"], 6.3)
        self.assertEqual(reelparams.lookup(REEL_B)["locked_strength_kg"], 31.5)

    def test_supplement_entries_are_validated_like_main(self):
        self.write({
            "schema_version": 1, "enabled": True,
            "reels": {},
            "reels_supplement": {
                REEL_A: specification(0, 18),
                REEL_B: specification(6.3, -1),
            },
        })
        self.assertIsNone(reelparams.lookup(REEL_A))
        self.assertIsNone(reelparams.lookup(REEL_B))

    def test_supplement_does_not_bypass_disabled_switch(self):
        self.write({
            "schema_version": 1, "enabled": False,
            "reels": {REEL_A: specification()},
            "reels_supplement": {REEL_B: specification(6.3, 31.5)},
        })
        self.assertIsNone(reelparams.lookup(REEL_A))
        self.assertIsNone(reelparams.lookup(REEL_B))


if __name__ == "__main__":
    unittest.main()
