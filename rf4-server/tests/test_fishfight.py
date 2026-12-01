"""Pure fish-fight planning regressions; no database or running client needed."""
import copy
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4server import fishfight


def rules():
    return {
        "schema_version": 1, "enabled": True,
        "modes": {
            "bottom": {"equipment_limit_kgf": 80, "weight_knee_kg": 100,
                       "reference_upper_multiplier": 3, "large_exponent": 0.10},
            "lure": {"equipment_limit_kgf": 130, "weight_knee_kg": 50,
                     "reference_upper_multiplier": 3, "large_exponent": 0.20},
            "sea": {"equipment_limit_kgf": 205, "weight_knee_kg": 450,
                    "reference_upper_multiplier": 3.2, "large_exponent": 0.12},
        },
        "globals": {"small_exponent": 0.5, "knee_load_ratio": 0.85,
                    "stamina_base": 100, "stamina_weight_exponent": 0.25,
                    "overload_stamina_factor": 1.2},
        "profiles": {
            "温和": {"steady_ratio": 0.75, "stamina_multiplier": 1,
                     "burst_seconds": 2, "recovery_seconds": 10,
                     "native": {"hdbmdboaecp": 4, "oeflihacoij": 0.4}},
            "鲑鳟": {"steady_ratio": 0.65, "stamina_multiplier": 1,
                     "burst_seconds": 2, "recovery_seconds": 10,
                     "native": {"hdbmdboaecp": 10, "mgcgpgcjmil": 0.8}},
            "高速": {"steady_ratio": 0.62, "stamina_multiplier": 1,
                     "burst_seconds": 2, "recovery_seconds": 10, "native": {}},
            "重型": {"steady_ratio": 0.76, "stamina_multiplier": 1,
                     "burst_seconds": 3, "recovery_seconds": 12,
                     "native": {"gjebjkpbigo": 1.1, "mgcgpgcjmil": 0}},
        },
        "species": {
            "carp": {"name": "普通鲤鱼", "mode": "bottom", "profile": "温和",
                     "upper_multiplier": 2, "valuable_kg": 20 / 13,
                     "trophy_kg": 20, "super_kg": 30, "max_kg": 79.996},
            "rainbow": {"name": "虹鳟", "mode": "lure", "profile": "鲑鳟",
                        "upper_multiplier": 2.4, "valuable_kg": 10 / 13,
                        "trophy_kg": 10, "super_kg": 13, "max_kg": 31.964},
            "tuna": {"name": "蓝鳍金枪鱼", "mode": "sea", "profile": "高速",
                     "upper_multiplier": 3.3, "valuable_kg": 250 / 13,
                     "trophy_kg": 250, "super_kg": 400, "max_kg": 1104.28},
            "basking": {"name": "姥鲨", "mode": "sea", "profile": "重型",
                        "upper_multiplier": 3.2, "valuable_kg": 100,
                        "trophy_kg": 1300, "super_kg": 2500, "max_kg": 6270.408},
            "beluga": {"name": "欧洲鳇", "mode": "bottom", "profile": "重型",
                       "upper_multiplier": 3, "valuable_kg": 500 / 13,
                       "trophy_kg": 500, "super_kg": 1000, "max_kg": 2444.326},
        },
    }


class FishFightTests(unittest.TestCase):
    def setUp(self):
        self.config = rules()

    def planned(self, species, grams, **kwargs):
        return fishfight.plan(species, grams, config=self.config, **kwargs)

    def test_three_modes_match_approved_balance_values(self):
        cases = (("carp", 20000, "bottom", 24.830089),
                 ("rainbow", 10000, "lure", 44.2),
                 ("tuna", 250000, "sea", 131.892019),
                 ("basking", 6270408, "sea", 239.035666),
                 ("beluga", 2444326, "bottom", 93.610556))
        for species, grams, mode, expected in cases:
            with self.subTest(species=species):
                result = self.planned(species, grams)
                self.assertEqual(result["mode"], mode)
                self.assertAlmostEqual(result["peak_kgf"], expected, places=4)
                self.assertLessEqual(result["steady_kgf"], result["peak_kgf"] * 0.78)
                self.assertAlmostEqual(result["recovery_kgf"], result["steady_kgf"] * 0.45)

    def test_each_knee_is_continuous_and_monotone(self):
        for species in ("carp", "rainbow", "basking"):
            row = self.config["species"][species]
            mode = self.config["modes"][row["mode"]]
            knee_g = int(mode["weight_knee_kg"] * 1000)
            below, at, above = [self.planned(species, knee_g + d)["peak_kgf"]
                                for d in (-1, 0, 1)]
            with self.subTest(species=species):
                self.assertLess(below, at)
                self.assertLess(at, above)
                self.assertLess(above - below, 0.01)
                self.assertAlmostEqual(
                    at, mode["equipment_limit_kgf"] * 0.85
                    * math.sqrt(row["upper_multiplier"] / mode["reference_upper_multiplier"]))

    def test_overload_stamina_uses_unmodified_peak_and_fixed_mode_limit(self):
        normal = self.planned("basking", 6270408)
        skilled = self.planned("basking", 6270408, strength_mult=0.5)
        expected_overload = normal["peak_kgf"] / 205 - 1
        expected_factor = 1 / (1 + 1.2 * expected_overload)
        expected_stamina = 100 * (6270.408 / 1300) ** 0.25 * expected_factor
        self.assertGreater(expected_overload, 0)
        self.assertAlmostEqual(normal["overload_ratio"], expected_overload)
        self.assertAlmostEqual(normal["stamina_factor"], expected_factor)
        self.assertAlmostEqual(normal["stamina_points"], expected_stamina)
        for key in ("overload_ratio", "stamina_factor", "stamina_points"):
            self.assertEqual(normal[key], skilled[key])
        self.assertAlmostEqual(skilled["peak_kgf"], normal["peak_kgf"] * 0.5)
        self.assertAlmostEqual(skilled["native_behaviour"]["odbiihjlfop"],
                               normal["peak_kgf"] * 0.5 * 1000 * expected_stamina / 100)
        self.assertAlmostEqual(skilled["client_strength_budget"],
                               normal["client_strength_budget"] * 0.5)
        self.assertEqual(normal["native_calibration"], "design_target_not_measured_tension")

    def test_non_overloaded_fish_gets_no_stamina_discount(self):
        result = self.planned("carp", 20000)
        self.assertEqual(result["overload_ratio"], 0)
        self.assertEqual(result["stamina_factor"], 1)
        self.assertEqual(result["stamina_points"], 100)
        self.assertEqual(result["native_behaviour"]["lcejaaenejf"], 1.5)

    def test_stamina_is_monotone_through_overload_and_beyond_table_maximum(self):
        for species in ("beluga", "basking", "rainbow"):
            weights = (1000, 10000, 50000, 100000, 500000,
                       1000000, 2500000, 6270408, 10000000)
            stamina = [self.planned(species, weight)["stamina_points"] for weight in weights]
            self.assertEqual(stamina, sorted(stamina))

    def test_weight_above_reference_maximum_is_not_capped(self):
        at = self.planned("carp", 79996)
        above = self.planned("carp", 159992)
        self.assertGreater(above["peak_kgf"], at["peak_kgf"])
        self.assertGreater(above["stamina_points"], at["stamina_points"])

    def test_native_fields_and_duration_are_preserved_without_mutating_input(self):
        before = copy.deepcopy(self.config)
        result = self.planned("beluga", 500000)
        self.assertEqual(result["burst_seconds"], 3)
        self.assertEqual(result["recovery_seconds"], 12)
        self.assertEqual(result["native_behaviour"]["gjebjkpbigo"], 1.1)
        self.assertEqual(result["native_behaviour"]["mgcgpgcjmil"], 0)
        result["native_behaviour"]["gjebjkpbigo"] = 99
        self.assertEqual(self.config, before)
        self.assertEqual(self.planned("beluga", 500000)["native_behaviour"]["gjebjkpbigo"], 1.1)

    def test_mode_native_override_forces_bottom_sprint_trigger(self):
        """底杆的 native_override 把冲刺触发锁成 1.0，其它钓法保持性格值。"""
        self.config["modes"]["bottom"]["native_override"] = {"mgcgpgcjmil": 1.0}
        bottom = self.planned("carp", 20000)
        beluga = self.planned("beluga", 500000)   # 同钓法、另一性格
        lure = self.planned("rainbow", 10000)
        sea = self.planned("basking", 6270408)
        self.assertEqual(bottom["native_behaviour"]["mgcgpgcjmil"], 1.0)
        self.assertEqual(beluga["native_behaviour"]["mgcgpgcjmil"], 1.0)
        # 路亚/海图不吃底杆的覆盖：虹鳟性格写 0.8，姥鲨性格写 0。
        self.assertEqual(lure["native_behaviour"]["mgcgpgcjmil"], 0.8)
        self.assertEqual(sea["native_behaviour"]["mgcgpgcjmil"], 0)
        # 覆盖只动触发率，力量/体力预算与性格默认一致。
        plain = copy.deepcopy(self.config)
        plain["modes"]["bottom"].pop("native_override")
        baseline = fishfight.plan("carp", 20000, config=plain)
        self.assertAlmostEqual(bottom["client_strength_budget"],
                               baseline["client_strength_budget"])
        self.assertEqual(bottom["native_behaviour"]["odbiihjlfop"],
                         baseline["native_behaviour"]["odbiihjlfop"])

    def test_mode_native_override_rejects_managed_or_unknown_fields(self):
        """覆盖不能改写身份/质量/体力字段，写错键整份配置 fail closed。"""
        for bad in ({"odbiihjlfop": 5}, {"no_such_field": 1}, {"mgcgpgcjmil": 2}):
            with self.subTest(bad=bad):
                self.config["modes"]["bottom"]["native_override"] = bad
                self.assertIsNone(self.planned("carp", 20000))

    def test_stamina_enters_confirmed_budget_once_and_uncertain_coefficient_stays_fixed(self):
        profile = self.config["profiles"]["温和"]
        profile["stamina_multiplier"] = 0.01
        low = self.planned("carp", 20000)
        self.assertEqual(low["native_behaviour"]["lcejaaenejf"], 1.5)
        self.assertAlmostEqual(low["native_behaviour"]["odbiihjlfop"],
                               low["peak_kgf"] * 1000 * low["stamina_points"] / 100)
        profile["stamina_multiplier"] = 100
        high = self.planned("carp", 20000)
        self.assertEqual(high["native_behaviour"]["lcejaaenejf"], 1.5)
        self.assertAlmostEqual(high["client_strength_budget"] / low["client_strength_budget"], 10000)

    def test_profiles_cannot_overwrite_identity_mass_or_managed_native_fields(self):
        for field in ("daknlhmlpbj", "hkgndoipdlc", "hpjeeckiokf", "fanpgngohlp",
                      "hcehpnihaia", "lmjpapepndf", "odbiihjlfop", "lcejaaenejf",
                      "unknown_field"):
            config = rules()
            config["profiles"]["温和"]["native"][field] = 1
            with self.subTest(field=field), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 20000, config=config))
            self.assertIsNotNone(fishfight.plan("rainbow", 10000, config=config))

    def test_finite_float64_values_outside_native_float32_range_are_rejected(self):
        for field in ("hlmajchojod", "hdbmdboaecp", "gjebjkpbigo", "obephhmklbi"):
            config = rules()
            config["profiles"]["温和"]["native"][field] = 1e100
            with self.subTest(field=field), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 20000, config=config))
        for stamina_base in (1e50, 1e-50):
            config = rules()
            config["globals"]["stamina_base"] = stamina_base
            with self.subTest(stamina_base=stamina_base), self.assertLogs(
                    fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 20000, config=config))

    def test_unknown_species_and_disabled_config_keep_legacy_fallback(self):
        self.assertIsNone(self.planned("unknown", 1000))
        self.config["enabled"] = False
        self.assertIsNone(self.planned("carp", 1000))
        with patch.object(fishfight, "load_config", return_value=None):
            self.assertIsNone(fishfight.plan("carp", 1000))

    def test_invalid_weights_and_skill_multipliers_fail_closed(self):
        bad = (0, -1, True, "1000", None, float("nan"), float("inf"), 10 ** 1000)
        for value in bad:
            with self.subTest(weight=value), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(self.planned("carp", value))
            with self.subTest(strength=value), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(self.planned("carp", 1000, strength_mult=value))
        self.assertIsNone(self.planned("", 1000))

    def test_invalid_shared_rules_fail_closed(self):
        changes = (("globals", "small_exponent", float("nan")),
                   ("globals", "stamina_base", -1),
                   ("globals", "knee_load_ratio", 1.1),
                   ("globals", "overload_stamina_factor", float("inf")))
        for section, key, value in changes:
            config = rules()
            config[section][key] = value
            with self.subTest(key=key), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 1000, config=config))
        for field, value in (("weight_knee_kg", 0), ("large_exponent", 0.6),
                             ("equipment_limit_kgf", True)):
            config = rules()
            config["modes"]["bottom"][field] = value
            with self.subTest(field=field), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 1000, config=config))

    def test_invalid_species_row_does_not_block_other_fish(self):
        for key, value in (("upper_multiplier", -1), ("mode", "missing"),
                           ("profile", "missing"), ("trophy_kg", float("inf")),
                           ("super_kg", 9999.999)):
            config = rules()
            config["species"]["carp"][key] = value
            with self.subTest(key=key), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 1000, config=config))
            self.assertIsNotNone(fishfight.plan("rainbow", 1000, config=config))

    def test_invalid_profile_only_blocks_dependent_fish(self):
        for key, value in (("steady_ratio", 0.79), ("burst_seconds", 0),
                           ("stamina_multiplier", float("nan")), ("native", [])):
            config = rules()
            config["profiles"]["温和"][key] = value
            with self.subTest(key=key), self.assertLogs(fishfight.log, level="WARNING"):
                self.assertIsNone(fishfight.plan("carp", 1000, config=config))
            self.assertIsNotNone(fishfight.plan("rainbow", 1000, config=config))

    def test_null_super_threshold_is_allowed_without_inventing_a_weight(self):
        self.config["species"]["carp"]["super_kg"] = None
        self.assertIsNotNone(self.planned("carp", 20000))
        self.assertIsNone(self.config["species"]["carp"]["super_kg"])

    def test_numeric_overflow_does_not_emit_nonfinite_native_values(self):
        self.config["profiles"]["温和"]["stamina_multiplier"] = 1e308
        with self.assertLogs(fishfight.log, level="WARNING"):
            self.assertIsNone(self.planned("carp", 20000))
        self.config = rules()
        with self.assertLogs(fishfight.log, level="WARNING"):
            self.assertIsNone(self.planned("carp", 20000, strength_mult=1e308))


class FishFightConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-fishfight-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "fish_fight.json"
        with fishfight._cache_lock:
            fishfight._cache.clear()
        self.write(rules())

    def write(self, config):
        previous = self.path.stat().st_mtime_ns if self.path.exists() else 0
        self.path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        stamp = max(self.path.stat().st_mtime_ns, previous + 1_000_000)
        os.utime(self.path, ns=(stamp, stamp))

    def test_unchanged_file_is_cached_and_nanosecond_mtime_reloads(self):
        first = fishfight.load_config(self.path)
        with patch.object(Path, "open", side_effect=AssertionError("unexpected reload")):
            self.assertIs(fishfight.load_config(self.path), first)
        original_stamp = self.path.stat().st_mtime_ns
        changed = rules()
        changed["globals"]["stamina_base"] = 200
        self.write(changed)
        # Deliberately change within one second: second-resolution caching is insufficient.
        second_stamp = original_stamp + 1_000_000
        os.utime(self.path, ns=(second_stamp, second_stamp))
        result = fishfight.load_config(self.path)
        self.assertEqual(result["globals"]["stamina_base"], 200)
        self.assertIsNot(result, first)

    def test_invalid_reload_clears_previous_rules_and_recovers_after_repair(self):
        self.assertIsNotNone(fishfight.load_config(self.path))
        self.path.write_text("{invalid", encoding="utf-8")
        with self.assertLogs(fishfight.log, level="WARNING"):
            self.assertIsNone(fishfight.load_config(self.path))
        self.assertIsNone(fishfight.load_config(self.path))
        self.write(rules())
        self.assertIsNotNone(fishfight.load_config(self.path))

    def test_disabled_then_missing_file_never_uses_stale_rules(self):
        self.assertIsNotNone(fishfight.load_config(self.path))
        self.write({"enabled": False})
        self.assertIsNone(fishfight.load_config(self.path))
        self.write(rules())
        self.assertIsNotNone(fishfight.load_config(self.path))
        self.path.unlink()
        with self.assertLogs(fishfight.log, level="WARNING"):
            self.assertIsNone(fishfight.load_config(self.path))

    def test_bad_profile_and_species_rows_are_quarantined(self):
        config = rules()
        config["profiles"]["温和"]["native"]["hdbmdboaecp"] = float("nan")
        config["species"]["tuna"]["upper_multiplier"] = -1
        self.write(config)
        with self.assertLogs(fishfight.log, level="WARNING"):
            loaded = fishfight.load_config(self.path)
        self.assertNotIn("carp", loaded["species"])
        self.assertNotIn("tuna", loaded["species"])
        self.assertIsNotNone(fishfight.plan("rainbow", 10000, config=loaded))
        self.assertIsNone(fishfight.plan("carp", 10000, config=loaded))

    def test_unsafe_native_config_is_quarantined_on_disk_reload(self):
        for field, value in (("daknlhmlpbj", 1), ("odbiihjlfop", 1),
                             ("lcejaaenejf", 1), ("hdbmdboaecp", 1e100)):
            config = rules()
            config["profiles"]["温和"]["native"][field] = value
            self.write(config)
            with self.subTest(field=field), self.assertLogs(fishfight.log, level="WARNING"):
                loaded = fishfight.load_config(self.path)
            self.assertNotIn("carp", loaded["species"])
            self.assertIsNone(fishfight.plan("carp", 20000, config=loaded))
            self.assertIsNotNone(fishfight.plan("rainbow", 10000, config=loaded))

    def test_broken_shared_structure_fails_closed(self):
        configs = ([], {"enabled": True}, dict(rules(), schema_version=True),
                   dict(rules(), species=[]), dict(rules(), profiles=[]))
        for config in configs:
            with self.subTest(config=config):
                self.write(config)
                with self.assertLogs(fishfight.log, level="WARNING"):
                    self.assertIsNone(fishfight.load_config(self.path))

    def test_default_path_and_explicit_path_do_not_share_stale_entries(self):
        other = Path(self.temp.name) / "other.json"
        other.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        self.assertIsNotNone(fishfight.load_config(self.path))
        self.assertIsNone(fishfight.load_config(other))
        with patch.object(fishfight, "CONFIG_PATH", self.path):
            self.assertIsNotNone(fishfight.plan("carp", 20000))


if __name__ == "__main__":
    unittest.main()
