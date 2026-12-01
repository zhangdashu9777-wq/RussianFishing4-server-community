"""User-defined price/weight XP rules, without access to account saves."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from rf4server import experience, market


class PriceExperienceTests(unittest.TestCase):
    def setUp(self):
        self.rules = experience.load_rules()
        self.rows = {"lake_a": {"test_fish": {
            "price_per_kg": "5", "valuable_kg": "0.1",
            "trophy_kg": "2", "super_kg": "3", "rarity": None,
        }}, "lake_b": {"test_fish": {
            "price_per_kg": "12.5", "valuable_kg": "0.1",
            "trophy_kg": "4", "super_kg": "6", "rarity": None,
        }}}
        self.price_patch = patch.object(market, "_load_prices", return_value=self.rows)
        self.price_patch.start()
        self.addCleanup(self.price_patch.stop)

    def calculate(self, weight_g=500, *, place="lake_a", species="test_fish", **kwargs):
        return experience.calculate(species, weight_g, place=place,
                                    rules=self.rules, **kwargs)

    def test_default_mode_uses_table_unit_price_times_actual_weight(self):
        self.assertEqual(self.rules["mode"], "price_weight")
        result = self.calculate()
        self.assertEqual(result["xp"], 2500)
        self.assertEqual(result["price_per_kg"], "5")
        self.assertEqual(result["price_basis_silver"], "2.5")
        self.assertEqual(result["xp_per_silver"], "1000")
        self.assertEqual(result["reason"], "ok")
        # Weight is applied once, rather than treating table silver/kg as the
        # completed fish price or multiplying an XP/kg coefficient twice.
        self.assertEqual(self.calculate(1000)["xp"], 5000)

    def test_both_rare_species_labels_use_4000(self):
        for rarity in ("稀有", "罕见"):
            with self.subTest(rarity=rarity):
                self.rows["lake_a"]["test_fish"]["rarity"] = rarity
                result = self.calculate()
                self.assertEqual(result["xp"], 10000)
                self.assertEqual(result["rarity"], rarity)
                self.assertEqual(result["xp_per_silver"], "4000")

    def test_exact_trophy_and_super_boundaries(self):
        for weight, grade, multiplier, xp in (
                (99, 1, 1, 495), (100, 2, 1, 500),
                (1999, 2, 1, 9995), (2000, 3, 4, 40000),
                (2999, 3, 4, 59980), (3000, 4, 8, 120000)):
            with self.subTest(weight=weight):
                result = self.calculate(weight)
                self.assertEqual((result["grade"], result["grade_multiplier"], result["xp"]),
                                 (grade, multiplier, xp))

    def test_rare_species_and_trophy_are_distinct_multipliers(self):
        self.rows["lake_a"]["test_fish"]["rarity"] = "罕见"
        self.assertEqual(self.calculate(2000)["xp"], 160000)
        self.assertEqual(self.calculate(3000)["xp"], 480000)

    def test_catch_location_selects_both_unit_price_and_grade_threshold(self):
        first = self.calculate(2000, place="lake_a")
        second = self.calculate(2000, place="lake_b")
        self.assertEqual((first["xp"], first["grade"]), (40000, 3))
        self.assertEqual((second["xp"], second["grade"]), (25000, 2))
        self.assertEqual(second["place"], "lake_b")
        self.assertEqual(second["source_place"], "lake_b")
        self.assertFalse(second["location_fallback"])

    def test_unknown_or_unlisted_location_reports_actual_fallback_source(self):
        self.rows["known_without_fish"] = {}
        for requested in (None, "unknown-map", "known_without_fish"):
            with self.subTest(requested=requested):
                result = self.calculate(place=requested)
                self.assertEqual(result["xp"], 2500)
                self.assertEqual(result["place"], requested)
                self.assertEqual(result["source_place"], "lake_a")
                self.assertTrue(result["location_fallback"])
                row, source = market.lookup_with_source(requested, "test_fish")
                self.assertEqual(source, "lake_a")
                self.assertIs(row, market.lookup(requested, "test_fish"))

    def test_unknown_species_has_no_false_fallback_source(self):
        result = self.calculate(place="unknown-map", species="missing-fish")
        self.assertEqual(result["xp"], 0)
        self.assertIsNone(result["source_place"])
        self.assertFalse(result["location_fallback"])
        self.assertEqual(market.lookup_with_source("lake_a", None), (None, None))

    def test_no_market_price_freshness_or_market_rarity_multipliers(self):
        # Market tariffs may have completely different tiers or freshness
        # discounts. Catch XP must never consult that price calculation.
        with patch.object(market, "quote_fish", side_effect=AssertionError("sale quote used")), \
             patch.object(market, "price_cents", side_effect=AssertionError("sale cents used")), \
             patch.object(market, "_load_rules", side_effect=AssertionError("market rules used")):
            self.assertEqual(self.calculate(2000)["xp"], 40000)

    def test_legacy_weight_and_method_estimates_do_not_modify_new_formula(self):
        self.rules.update(default_xp_per_kg=999,
                          species_xp_per_kg={"test_fish": 9999},
                          weight_brackets=[{"min_weight_g": 0, "multiplier": 9}],
                          method_multipliers={"float": 10, "spin": 20})
        for method in ("float", "spin", "bottom", "sea", None):
            with self.subTest(method=method):
                result = self.calculate(fishing_method=method)
                self.assertEqual(result["xp"], 2500)
                self.assertEqual((result["weight_multiplier"], result["method_multiplier"]), (1, 1))

    def test_explicit_equipment_premium_and_happy_hour_bonuses_still_stack(self):
        self.rules["equipment_multipliers"] = {"configured-rod": 1.5}
        result = self.calculate(equipment_ids=["configured-rod", "configured-rod", "unknown"],
                                premium=True, happy_hour=True)
        self.assertEqual(result["xp"], 15000)
        self.assertEqual(result["equipment"], {"configured-rod": 1.5})
        self.assertEqual((result["premium_multiplier"], result["happy_hour_multiplier"]), (2, 2))

    def test_round_only_final_xp_half_up_without_rounding_base_silver_to_cents(self):
        row = self.rows["lake_a"]["test_fish"]
        row["price_per_kg"] = "0.29"
        self.assertEqual(self.calculate(5)["xp"], 1)  # 0.00145 silver * 1000
        row["price_per_kg"] = "0.5"
        self.assertEqual(self.calculate(1)["xp"], 1)  # 0.5 XP rounds up
        row["price_per_kg"] = "0.499"
        self.assertEqual(self.calculate(1)["xp"], 0)
        row["price_per_kg"] = "1.005"
        self.assertEqual(self.calculate(100)["xp"], 101)

    def test_unknown_missing_and_zero_prices_award_zero_with_reason(self):
        result = self.calculate(species="missing-fish", premium=True, happy_hour=True)
        self.assertEqual((result["xp"], result["reason"]), (0, "unknown_species"))
        row = self.rows["lake_a"]["test_fish"]
        for value in (None, ""):
            row["price_per_kg"] = value
            result = self.calculate(premium=True, happy_hour=True)
            self.assertEqual((result["xp"], result["reason"]), (0, "missing_price"))
        row.pop("price_per_kg")
        self.assertEqual(self.calculate()["reason"], "missing_price")
        row["price_per_kg"] = 0
        result = self.calculate()
        self.assertEqual((result["xp"], result["reason"]), (0, "zero_price"))

    def test_negative_nonfinite_prices_and_invalid_thresholds_rejected(self):
        row = self.rows["lake_a"]["test_fish"]
        for bad in (-1, True, "NaN", "Infinity", "not-a-price"):
            with self.subTest(price=bad), self.assertRaises(ValueError):
                row["price_per_kg"] = bad
                self.calculate()
        row["price_per_kg"] = "5"
        row["super_kg"] = "1"
        with self.assertRaisesRegex(ValueError, "ordered"):
            self.calculate()

    def test_invalid_weight_and_formula_configuration_rejected(self):
        for bad in (0, -1, True, 0.5, float("nan"), float("inf"), 1 << 31):
            with self.subTest(weight=bad), self.assertRaises(ValueError):
                self.calculate(bad)
        for key in ("ordinary_xp_per_silver", "rare_xp_per_silver", "trophy_multiplier", "super_extra_multiplier"):
            rules = deepcopy(self.rules)
            rules["price_xp"][key] = -1
            with self.subTest(key=key), self.assertRaises(ValueError):
                experience.validate_rules(rules)
        for names in ([], "稀有", ["稀有", "稀有"], [1]):
            rules = deepcopy(self.rules)
            rules["price_xp"]["rare_rarities"] = names
            with self.subTest(names=names), self.assertRaises(ValueError):
                experience.validate_rules(rules)
        rules = deepcopy(self.rules)
        rules["mode"] = "invented-mode"
        with self.assertRaises(ValueError):
            experience.validate_rules(rules)

    def test_large_fish_xp_uses_int64_range_not_arbitrary_int32_cap(self):
        row = self.rows["lake_a"]["test_fish"]
        row["price_per_kg"] = "10000000"
        self.assertEqual(self.calculate(1000)["xp"], 10_000_000_000)
        row["price_per_kg"] = str(experience.MAX_TOTAL)
        with self.assertRaisesRegex(ValueError, "protocol range"):
            self.calculate(1000)

    def test_legacy_configs_without_mode_continue_to_use_original_formula(self):
        self.rules.pop("mode")
        self.rules.update(default_xp_per_kg=80, species_xp_per_kg={},
                          weight_brackets=[{"min_weight_g": 0, "multiplier": 1}],
                          method_multipliers={"float": 1.1})
        result = self.calculate(fishing_method="float")
        self.assertEqual(result["mode"], "legacy_estimate")
        self.assertEqual(result["xp"], 44)


if __name__ == "__main__":
    unittest.main()
