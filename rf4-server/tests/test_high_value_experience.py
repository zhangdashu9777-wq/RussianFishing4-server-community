"""Maximum fresh sale price selects a species XP rate, using synthetic tables."""
from copy import deepcopy
from decimal import Decimal
import unittest
from unittest.mock import patch

from rf4server import experience, market


class HighValueExperienceTests(unittest.TestCase):
    def setUp(self):
        self.rules = experience.load_rules()
        self.rules["price_xp"]["high_value"] = {
            "threshold_silver": 5000, "xp_per_silver": 20,
        }
        self.prices = {}
        self.market_rules = {
            "schema_version": 1,
            "freshness": {"after_hours": 24, "spoiled_multiplier": 0.5},
            "fallback": {
                "allow_other_location": True, "minimum_cents": 1,
                "multipliers": {"under": 0.4, "valuable": 1.5, "large": 1.5,
                                "trophy": 3.75, "super": 6.75},
                "rarity_multipliers": {"稀有": 3, "罕见": 4},
            },
            "places": {},
        }
        self.add_fish("lake_a")
        for name, value in (("_load_prices", self.prices), ("_load_rules", self.market_rules)):
            mocked = patch.object(market, name, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def add_fish(self, place, *, species="test_fish", price="5", rarity=None,
                 maximum="100", trophy="2", super_weight="3"):
        row = {"price_per_kg": price, "rarity": rarity, "valuable_kg": "0.1",
               "trophy_kg": trophy, "super_kg": super_weight, "max_kg": maximum}
        self.prices.setdefault(place, {})[species] = row
        rarity_multiplier = Decimal(str({"稀有": 3, "罕见": 4}.get(rarity, 1)))
        rates = {tier: str(Decimal(price) * Decimal(str(factor)) * rarity_multiplier)
                 for tier, factor in self.market_rules["fallback"]["multipliers"].items()}
        tariff = {
            "thresholds": {"valuable_kg": "0.1", "large_kg": None,
                           "trophy_kg": trophy, "super_kg": super_weight},
            "silver_per_kg": rates,
            "provenance": {"kind": "user_spreadsheet", "source": "synthetic fixture"},
        }
        self.market_rules["places"].setdefault(place, {})[species] = tariff
        return row, tariff

    def calculate(self, weight=500, *, place="lake_a", species="test_fish", **kwargs):
        return experience.calculate(species, weight, place=place, rules=self.rules, **kwargs)

    def set_all_rates(self, tariff, amount):
        tariff["silver_per_kg"] = {key: str(amount) for key in tariff["silver_per_kg"]}

    def assert_maximum(self, result, expected):
        value = result["theoretical_max_price_silver"]
        if expected is None:
            self.assertIsNone(value)
        else:
            self.assertIsInstance(value, str)
            self.assertEqual(Decimal(value), Decimal(str(expected)))

    def test_high_value_ordinary_and_both_rare_species_use_20(self):
        for rarity, expected_maximum in ((None, 10125), ("稀有", 30375), ("罕见", 40500)):
            with self.subTest(rarity=rarity):
                self.add_fish("lake_a", maximum="300", rarity=rarity)
                result = self.calculate()
                self.assertTrue(result["high_value_species"])
                self.assertEqual(Decimal(result["xp_per_silver"]), 20)
                self.assertEqual(result["xp"], 50)
                self.assert_maximum(result, expected_maximum)

    def test_other_species_keep_1000_or_4000(self):
        for rarity, rate, xp in ((None, 1000, 2500), ("稀有", 4000, 10000), ("罕见", 4000, 10000)):
            with self.subTest(rarity=rarity):
                self.add_fish("lake_a", maximum="10", rarity=rarity)
                result = self.calculate()
                self.assertFalse(result["high_value_species"])
                self.assertEqual(Decimal(result["xp_per_silver"]), rate)
                self.assertEqual(result["xp"], xp)

    def test_exactly_5000_is_not_high_value_but_5000_01_is(self):
        _, tariff = self.add_fish("lake_a", maximum="20")
        for tariff_rate, maximum, high, rate, xp in (
                ("250", "5000", False, 1000, 2500),
                ("250.0005", "5000.01", True, 20, 50)):
            with self.subTest(maximum=maximum):
                self.set_all_rates(tariff, tariff_rate)
                result = self.calculate()
                self.assertIs(result["high_value_species"], high)
                self.assertEqual(Decimal(result["xp_per_silver"]), rate)
                self.assertEqual(result["xp"], xp)
                self.assert_maximum(result, maximum)

    def test_maximum_weight_uses_its_actual_grade_not_always_blue(self):
        _, tariff = self.add_fish("lake_a", maximum="1.5")
        tariff["silver_per_kg"].update(valuable="4000", super="1")
        result = self.calculate()
        self.assertTrue(result["high_value_species"])
        self.assert_maximum(result, 6000)
        # A fish whose maximum reaches star but not blue uses the star tariff.
        _, tariff = self.add_fish("lake_a", maximum="2.5")
        tariff["silver_per_kg"].update(trophy="2000", super="3000")
        result = self.calculate()
        self.assertFalse(result["high_value_species"])
        self.assert_maximum(result, 5000)

    def test_small_current_catch_uses_species_classification_and_keeps_star_blue_bonuses(self):
        self.add_fish("lake_a", maximum="300")
        for weight, multiplier, xp in ((500, 1, 50), (2000, 4, 800), (3000, 8, 2400)):
            with self.subTest(weight=weight):
                result = self.calculate(weight)
                self.assertTrue(result["high_value_species"])
                self.assertEqual(result["grade_multiplier"], multiplier)
                self.assertEqual(result["xp"], xp)

    def test_high_value_xp_basis_remains_raw_table_price_not_market_tariff(self):
        _, tariff = self.add_fish("lake_a", price="0.29", maximum="300")
        self.set_all_rates(tariff, "100")
        result = self.calculate(500)
        self.assertTrue(result["high_value_species"])
        self.assertEqual(Decimal(result["price_basis_silver"]), Decimal("0.145"))
        self.assertEqual(result["xp"], 3)  # 0.145 * 20 = 2.9, rounded once
        self.assert_maximum(result, 30000)

    def test_equipment_premium_and_happy_hour_still_stack_after_rate_selection(self):
        self.add_fish("lake_a", maximum="300", rarity="罕见")
        self.rules["equipment_multipliers"] = {"configured-rod": 1.5}
        result = self.calculate(3000, premium=True, happy_hour=True,
                                equipment_ids=["configured-rod", "configured-rod"])
        self.assertEqual(result["xp"], 14400)
        self.assertEqual((result["grade_multiplier"], result["equipment_multiplier"],
                          result["premium_multiplier"], result["happy_hour_multiplier"]),
                         (8, 1.5, 2, 2))

    def test_any_high_value_map_selects_20_for_the_species_on_every_map(self):
        _, first = self.add_fish("lake_a", maximum="20")
        _, second = self.add_fish("lake_b", maximum="20", price="50")
        self.set_all_rates(first, "25")
        self.set_all_rates(second, "300")
        low = self.calculate(place="lake_a")
        high = self.calculate(place="lake_b")
        self.assertTrue(low["high_value_species"])
        self.assertTrue(high["high_value_species"])
        self.assertEqual((low["xp"], high["xp"]), (50, 500))
        self.assert_maximum(low, 6000)
        self.assert_maximum(high, 6000)
        self.assertEqual(low["theoretical_price_place"], "lake_b")
        self.assertEqual(high["theoretical_price_place"], "lake_b")
        self.assertEqual((low["source_place"], high["source_place"]), ("lake_a", "lake_b"))

    def test_global_classification_keeps_actual_grade_from_catch_location(self):
        _, first = self.add_fish("lake_a", maximum="20")
        _, second = self.add_fish("lake_b", maximum="20", trophy="4", super_weight="6")
        self.set_all_rates(first, "25")
        self.set_all_rates(second, "300")
        blue = self.calculate(3000, place="lake_a")
        normal = self.calculate(3000, place="lake_b")
        self.assertTrue(blue["high_value_species"])
        self.assertTrue(normal["high_value_species"])
        self.assertEqual((blue["grade"], normal["grade"]), (4, 2))
        self.assertEqual((blue["xp"], normal["xp"]), (2400, 300))
        self.assertEqual(blue["theoretical_price_place"], "lake_b")

    def test_unknown_location_keeps_base_fallback_but_classifies_from_global_maximum(self):
        _, tariff = self.add_fish("lake_a", maximum="20")
        self.set_all_rates(tariff, "250.0005")
        _, other_tariff = self.add_fish("lake_b", maximum="20", price="50")
        self.set_all_rates(other_tariff, "300")
        self.prices["known_without_fish"] = {}
        for requested in (None, "unknown-map", "known_without_fish"):
            with self.subTest(requested=requested):
                result = self.calculate(place=requested)
                self.assertEqual(result["source_place"], "lake_a")
                self.assertTrue(result["location_fallback"])
                self.assertTrue(result["high_value_species"])
                self.assertEqual(result["xp"], 50)
                self.assertEqual(result["theoretical_price_place"], "lake_b")
                self.assert_maximum(result, 6000)

    def test_theoretical_quote_is_fresh_even_when_spoiled_price_would_be_zero(self):
        self.add_fish("lake_a", maximum="300")
        self.market_rules["freshness"]["spoiled_multiplier"] = 0
        result = self.calculate()
        self.assertTrue(result["high_value_species"])
        self.assert_maximum(result, 10125)

    def test_missing_maximum_keeps_original_rate(self):
        row, _ = self.add_fish("lake_a", maximum=None, rarity="稀有")
        result = self.calculate()
        self.assertFalse(result["high_value_species"])
        self.assertEqual(result["xp"], 10000)
        self.assert_maximum(result, None)
        row.pop("max_kg")
        self.assertEqual(self.calculate()["xp"], 10000)

    def test_missing_local_maximum_can_use_another_maps_known_maximum(self):
        self.add_fish("lake_a", maximum=None, rarity="稀有")
        _, tariff = self.add_fish("lake_b", maximum="20")
        self.set_all_rates(tariff, "300")
        result = self.calculate()
        self.assertTrue(result["high_value_species"])
        self.assertEqual(result["xp"], 50)
        self.assertEqual(result["source_place"], "lake_a")
        self.assertEqual(result["theoretical_price_place"], "lake_b")
        self.assert_maximum(result, 6000)

    def test_price_changes_reclassify_species_without_stale_species_cache(self):
        _, tariff = self.add_fish("lake_a", maximum="20")
        self.set_all_rates(tariff, "250")
        before = self.calculate()
        self.assertFalse(before["high_value_species"])
        self.assertEqual(before["xp"], 2500)
        self.set_all_rates(tariff, "250.0005")
        after = self.calculate()
        self.assertTrue(after["high_value_species"])
        self.assertEqual(after["xp"], 50)
        self.assert_maximum(after, "5000.01")
        self.set_all_rates(tariff, "250")
        self.assertFalse(self.calculate()["high_value_species"])

    def test_reachable_lower_grade_peak_counts_when_blue_tariff_is_lower(self):
        _, tariff = self.add_fish("lake_a", maximum="3")
        tariff["silver_per_kg"].update(trophy="3000", super="1")
        result = self.calculate()
        self.assertTrue(result["high_value_species"])
        # Just below the blue threshold, a 2999g star fish is worth 8997.
        self.assert_maximum(result, 8997)
        self.assertEqual(result["xp"], 50)

    def test_missing_or_zero_price_does_not_create_experience(self):
        row, _ = self.add_fish("lake_a", maximum="300")
        row.pop("price_per_kg")
        result = self.calculate()
        self.assertEqual((result["xp"], result["reason"]), (0, "missing_price"))
        self.add_fish("lake_a", maximum="300", price="0")
        result = self.calculate()
        self.assertEqual((result["xp"], result["reason"]), (0, "zero_price"))
        self.assertFalse(result["high_value_species"])

    def test_omitted_optional_high_value_rule_keeps_old_price_weight_behavior(self):
        self.add_fish("lake_a", maximum="300")
        self.rules["price_xp"].pop("high_value")
        self.assertEqual(self.calculate()["xp"], 2500)

    def test_invalid_high_value_config_is_rejected(self):
        for key, bad in (("threshold_silver", -1), ("threshold_silver", "NaN"),
                         ("xp_per_silver", 0), ("xp_per_silver", float("inf"))):
            rules = deepcopy(self.rules)
            rules["price_xp"]["high_value"][key] = bad
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                experience.validate_rules(rules)


if __name__ == "__main__":
    unittest.main()
