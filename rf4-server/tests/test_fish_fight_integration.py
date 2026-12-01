"""Offline pick -> DTO27 regressions for the shipped fish-fight balance.

All picks explicitly use userid=None. Database entry points are guarded, and
temporary JSON files exercise the real per-map configuration loader.
"""
import copy
from contextlib import ExitStack
import json
import math
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from rf4server import (bitefish, biterandom, catchidentity, dtomodel, fishfight,
                       fishstamina, items)


DATA = Path(__file__).resolve().parents[1] / "data"
PLACE = "level_001_lake"
ROD, FISH, HOOK = b"R" * 16, b"F" * 16, b"H" * 16
_ABSENT = object()


class FishFightIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-fight-integration-")
        self.addCleanup(self.temp.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(biterandom, "_CACHE", {}))
        self.stack.enter_context(patch.object(fishfight, "_cache", {}))
        self.connect = self.stack.enter_context(patch(
            "sqlite3.connect", side_effect=AssertionError("pure fight test attempted database access")))
        self.pity_load = self.stack.enter_context(patch.object(
            biterandom.pity_state, "load",
            side_effect=AssertionError("userid=None must not load account pity state")))
        # Assert the calls too: a broad legacy exception handler must not hide
        # an attempted database access and let this test silently pass.
        self.addCleanup(self.connect.assert_not_called)
        self.addCleanup(self.pity_load.assert_not_called)
        self.random_rules = json.loads((DATA / "bite_random.json").read_text("utf-8"))
        self.balance = fishfight.load_config(DATA / "fish_fight.json")
        self.assertIsNotNone(self.balance)
        self.prices = json.loads((DATA / "fish_prices.json").read_text("utf-8"))["places"]
        self.template = bytes.fromhex(json.loads(
            (DATA / "templates" / "push.json").read_text("utf-8"))["14/14"]["payload"])
        self.layout = items.layouts()
        self.write_count = 0

    def pick(self, species="carp", *, seed=14, tier=3, bonus=None,
             balance=True, map_balance=_ABSENT, map_enabled=True):
        raw = copy.deepcopy(self.random_rules)
        if balance is _ABSENT:
            raw.pop("fight_balance", None)
        else:
            raw["fight_balance"] = balance
        raw["strength_ratio"] = 3.0
        raw["places"] = {PLACE: {
            "enabled": map_enabled,
            "species_weights": {species: 1},
            "rarity": {"force_tier": tier},
        }}
        if map_balance is not _ABSENT:
            raw["places"][PLACE]["fight_balance"] = map_balance
        self.write_count += 1
        path = Path(self.temp.name) / f"bite_random_{self.write_count}.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with patch.object(biterandom, "CONFIG_PATH", str(path)):
            return biterandom.pick(PLACE, rng=random.Random(seed), userid=None, bonus=bonus)

    def encode_and_check(self, cfg):
        payload = bitefish.rewrite_bite(
            self.template, ROD, cfg, fish_guid=FISH, hook_guid=HOOK, distance=25)
        self.assertIsInstance(payload, bytes)
        fields, end = dtomodel.decode_body(self.layout, 27, payload, 29)
        self.assertEqual(payload[end:], b"\x01")
        self.assertEqual(payload[8:24], ROD)
        self.assertEqual(fields["cahhdnicmbn"], FISH)
        self.assertEqual(fields["cakmkehfkfk"], HOOK)
        accepted = catchidentity.checked_bite(payload, cfg, ROD, FISH, HOOK)
        return payload, fields, accepted

    def assert_wire_budget(self, fields, cfg):
        # 2026-11-14 起 27.f5 按官服口径（fishstamina）下发，不再等于
        # fish_fight 的设计目标预算；DTO 里的值必须等于 behaviour 的 f5。
        self.assertTrue(math.isclose(
            fields["odbiihjlfop"], cfg["behaviour"]["odbiihjlfop"], rel_tol=1e-6))
        self.assertGreater(fields["odbiihjlfop"], 0)
        self.assertEqual(fields["lcejaaenejf"], 1.5)

    def test_shipped_config_enables_real_random_pick_without_account_state(self):
        self.assertIs(self.random_rules["fight_balance"], True)
        cfg = biterandom.pick(PLACE, rng=random.Random(73), userid=None)
        self.assertIsNotNone(cfg)
        self.assertIsNotNone(cfg["fight_plan"])
        _, fields, accepted = self.encode_and_check(cfg)
        self.assertEqual(fields["nhjofmmmngl"], cfg["species"])
        self.assertEqual(fields["daknlhmlpbj"], cfg["weight_g"])
        self.assertIs(accepted, cfg)
        self.assert_wire_budget(fields, cfg)

    def test_actual_pick_to_dto_and_checked_identity_for_all_three_modes(self):
        for species, mode in (("carp", "bottom"), ("perch", "lure"), ("thynnus_t", "sea")):
            with self.subTest(species=species):
                cfg = self.pick(species)
                self.assertIsNotNone(cfg)
                plan = cfg["fight_plan"]
                self.assertEqual(plan["mode"], mode)
                self.assertEqual(cfg["weight_g"], cfg["physical_weight_g"])
                self.assertFalse(cfg["strength_scale"])
                payload, fields, accepted = self.encode_and_check(cfg)
                self.assertEqual(fields["nhjofmmmngl"], species)
                self.assertEqual(fields["daknlhmlpbj"], cfg["weight_g"])
                self.assertAlmostEqual(fields["hkgndoipdlc"], cfg["length_m"], places=5)
                self.assert_wire_budget(fields, cfg)
                self.assertIs(accepted["fight_plan"], plan)
                self.assertNotIn("fight_plan", fields)
                self.assertNotIn("peak_kgf", fields)
                self.assertNotIn("client_strength_budget", fields)
                self.assertNotIn(b"fight_plan", payload)
                self.assertNotIn(b"design_target_not_measured_tension", payload)
                original, _ = dtomodel.decode_body(self.layout, 27, self.template, 29)
                self.assertEqual(set(fields), set(original))

    def test_strength_skill_scales_budget_once_without_changing_mass_or_stamina(self):
        base = self.pick("cetorhinus_m", seed=18, tier=4)
        skilled = self.pick("cetorhinus_m", seed=18, tier=4, bonus={"strength_mult": 0.6})
        self.assertEqual(skilled["weight_g"], base["weight_g"])
        self.assertEqual(skilled["physical_weight_g"], base["physical_weight_g"])
        for key in ("stamina_points", "stamina_factor", "overload_ratio"):
            self.assertEqual(skilled["fight_plan"][key], base["fight_plan"][key])
        self.assertAlmostEqual(skilled["fight_plan"]["peak_kgf"],
                               base["fight_plan"]["peak_kgf"] * 0.6)
        self.assertAlmostEqual(skilled["behaviour"]["odbiihjlfop"],
                               base["behaviour"]["odbiihjlfop"] * 0.6)
        _, fields, _ = self.encode_and_check(skilled)
        self.assert_wire_budget(fields, skilled)

    def test_size_skills_can_exceed_table_maximum_without_compressing_real_mass(self):
        base = self.pick("carp", seed=24, tier=4)
        skilled = self.pick("carp", seed=24, tier=4,
                            bonus={"size_mult": 3, "catch_mult": 2, "strength_mult": 0.8})
        expected_weight = base["weight_g"] * 6
        self.assertGreater(expected_weight, self.balance["species"]["carp"]["max_kg"] * 1000)
        self.assertEqual(skilled["weight_g"], expected_weight)
        self.assertEqual(skilled["physical_weight_g"], expected_weight)
        expected_plan = fishfight.plan("carp", expected_weight, config=self.balance, strength_mult=0.8)
        self.assertEqual(skilled["fight_plan"], expected_plan)
        _, fields, accepted = self.encode_and_check(skilled)
        self.assertEqual(fields["daknlhmlpbj"], expected_weight)
        self.assertEqual(accepted["weight_g"], expected_weight)
        self.assertEqual(accepted["record_g"], base["record_g"])
        self.assert_wire_budget(fields, skilled)

    def test_all_252_species_match_price_table_and_1007_valid_weight_tiers(self):
        priced_species = {species for rows in self.prices.values() for species in rows}
        self.assertEqual(set(self.balance["species"]), priced_species)
        self.assertEqual(len(priced_species), 252)
        absent = []
        valid_count = overload_count = 0
        for species, row in self.balance["species"].items():
            previous = 0
            limit = self.balance["modes"][row["mode"]]["equipment_limit_kgf"]
            for tier in ("valuable_kg", "trophy_kg", "super_kg", "max_kg"):
                with self.subTest(species=species, tier=tier):
                    if row[tier] is None:
                        absent.append((species, tier))
                        continue
                    valid_count += 1
                    planned = fishfight.plan(species, int(round(row[tier] * 1000)), config=self.balance)
                    self.assertIsNotNone(planned)
                    for key in ("peak_kgf", "steady_kgf", "recovery_kgf", "stamina_points",
                                "stamina_factor", "client_strength_budget", "burst_seconds",
                                "recovery_seconds"):
                        self.assertTrue(math.isfinite(planned[key]), key)
                        self.assertGreater(planned[key], 0, key)
                    self.assertGreater(planned["peak_kgf"], previous)
                    previous = planned["peak_kgf"]
                    self.assertLess(planned["recovery_kgf"], planned["steady_kgf"])
                    self.assertLessEqual(planned["steady_kgf"], planned["peak_kgf"] * 0.78)
                    if planned["peak_kgf"] > limit:
                        overload_count += 1
                        self.assertGreater(planned["overload_ratio"], 0)
                        self.assertLess(planned["stamina_factor"], 1)
                    else:
                        self.assertEqual(planned["overload_ratio"], 0)
                        self.assertEqual(planned["stamina_factor"], 1)
                    self.assertAlmostEqual(planned["stamina_factor"],
                                           1 / (1 + 1.2 * planned["overload_ratio"]))
        self.assertEqual(valid_count, 1007)
        self.assertEqual(overload_count, 14)
        self.assertEqual(absent, [("l_sturgeon", "super_kg")])

    def test_old_config_without_opt_in_and_explicit_false_preserve_legacy_budget(self):
        for enabled in (_ABSENT, False):
            with self.subTest(enabled=enabled), patch.object(fishfight, "plan", wraps=fishfight.plan) as planned:
                cfg = self.pick(balance=enabled, bonus={"strength_mult": 0.6})
                self.assertIsNone(cfg["fight_plan"])
                planned.assert_not_called()
                self.assertAlmostEqual(
                    cfg["behaviour"]["odbiihjlfop"],
                    fishstamina.stamina_pool(cfg["species"], cfg["weight_g"],
                                             fishstamina.max_weight_kg(cfg["species"]))
                    * 0.6)
                _, fields, accepted = self.encode_and_check(cfg)
                self.assertTrue(math.isclose(fields["odbiihjlfop"],
                                             cfg["behaviour"]["odbiihjlfop"], rel_tol=1e-6))
                self.assertEqual(fields["daknlhmlpbj"], cfg["weight_g"])
                self.assertIsNone(accepted["fight_plan"])

    def test_map_can_disable_balance_while_global_flag_stays_enabled(self):
        with patch.object(fishfight, "plan", wraps=fishfight.plan) as planned:
            cfg = self.pick(balance=True, map_balance=False)
        planned.assert_not_called()
        self.assertIsNotNone(cfg)
        self.assertIsNone(cfg["fight_plan"])
        self.assertAlmostEqual(
            cfg["behaviour"]["odbiihjlfop"],
            fishstamina.stamina_pool(cfg["species"], cfg["weight_g"],
                                     fishstamina.max_weight_kg(cfg["species"])))

    def test_disabled_map_does_not_pick_or_plan_any_fish(self):
        with patch.object(fishfight, "plan", wraps=fishfight.plan) as planned:
            self.assertIsNone(self.pick(map_enabled=False))
        planned.assert_not_called()

    def test_unmanaged_species_and_disabled_balance_file_use_legacy_path(self):
        # An existing priced fish missing from the new table represents a
        # custom/unknown balance species; it must still be eligible to bite.
        missing = copy.deepcopy(self.balance)
        missing["species"].pop("carp")
        disabled = dict(self.balance, enabled=False)
        for rules in (missing, disabled, None):
            with self.subTest(rules="missing" if rules is missing else "disabled"), \
                    patch.object(fishfight, "load_config", return_value=rules):
                cfg = self.pick("carp", bonus={"strength_mult": 0.7})
                self.assertEqual(cfg["species"], "carp")
                self.assertIsNone(cfg["fight_plan"])
                self.assertAlmostEqual(
                    cfg["behaviour"]["odbiihjlfop"],
                    fishstamina.stamina_pool(cfg["species"], cfg["weight_g"],
                                             fishstamina.max_weight_kg(cfg["species"]))
                    * 0.7)
                _, fields, accepted = self.encode_and_check(cfg)
                self.assertEqual(accepted["weight_g"], cfg["weight_g"])
                self.assertEqual(fields["daknlhmlpbj"], cfg["weight_g"])

    def test_raw_sample_preserves_all_original_fields_except_cast_guids(self):
        cfg = self.pick("cetorhinus_m", tier=4)
        self.assertIsNotNone(cfg["fight_plan"])
        cfg["raw_sample"] = True
        original, _ = dtomodel.decode_body(self.layout, 27, self.template, 29)
        _, fields, accepted = self.encode_and_check(cfg)
        for key, value in original.items():
            if key not in ("cahhdnicmbn", "cakmkehfkfk"):
                with self.subTest(field=key):
                    self.assertEqual(fields[key], value)
        self.assertEqual(accepted["species"], original["nhjofmmmngl"])
        self.assertEqual(accepted["weight_g"], original["daknlhmlpbj"])
        self.assertEqual(accepted["physical_weight_g"], original["daknlhmlpbj"])
        self.assertFalse(accepted["sync_progress"])
        self.assertNotEqual(fields["odbiihjlfop"], cfg["fight_plan"]["client_strength_budget"])

    def test_checked_bite_still_rejects_identity_mismatch_with_a_valid_fight_plan(self):
        cfg = self.pick("carp")
        payload, _, _ = self.encode_and_check(cfg)
        changed = dict(cfg, physical_weight_g=cfg["weight_g"] + 1)
        with self.assertRaises(ValueError):
            catchidentity.checked_bite(payload, changed, ROD, FISH, HOOK)
        with self.assertRaises(ValueError):
            catchidentity.checked_bite(payload, cfg, ROD, b"X" * 16, HOOK)


if __name__ == "__main__":
    unittest.main()
