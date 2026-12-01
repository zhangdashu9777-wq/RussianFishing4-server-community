"""Fish-market pricing regressions; all fixtures are explicitly synthetic tariffs."""
import copy
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from rf4server import market


class FishEconomyTests(unittest.TestCase):
    def setUp(self):
        self.rules = copy.deepcopy(market._load_rules())
        self.rules["places"] = {}
        self.base = {
            "valuable_kg": 0.1, "trophy_kg": 2, "super_kg": 3,
            "rarity": "罕见", "price_per_kg": 5,
        }
        self.prices = {"lake_a": {"test_fish": self.base},
                       "lake_b": {"test_fish": dict(self.base, price_per_kg=7)}}
        self.rules_patch = patch.object(market, "_load_rules", return_value=self.rules)
        self.prices_patch = patch.object(market, "_load_prices", return_value=self.prices)
        self.rules_patch.start()
        self.prices_patch.start()
        self.addCleanup(self.rules_patch.stop)
        self.addCleanup(self.prices_patch.stop)

    def tariff(self, place="lake_a", rates=None):
        self.rules["places"][place] = {"test_fish": {
            "thresholds": {"valuable_kg": 0.1, "large_kg": 1,
                           "trophy_kg": 2, "super_kg": 3},
            "silver_per_kg": rates or {"under": "0.05", "valuable": "1.23",
                                       "large": "2.34", "trophy": "3.45", "super": "4.56"},
            "provenance": {"kind": "observation", "source": "synthetic unit-test fixture"},
        }}
        return self.rules["places"][place]["test_fish"]

    def test_all_five_price_brackets_have_inclusive_lower_boundaries(self):
        self.tariff()
        for weight, tier, cents in ((99, "under", 0), (100, "valuable", 12),
                                    (999, "valuable", 123), (1000, "large", 234),
                                    (1999, "large", 468), (2000, "trophy", 690),
                                    (2999, "trophy", 1035), (3000, "super", 1368)):
            with self.subTest(weight=weight):
                quote = market.quote_fish("lake_a", "test_fish", weight)
                self.assertEqual((quote["tier"], quote["price_cents"]), (tier, cents))
                self.assertFalse(quote["estimated"])

    def test_snapshot_uses_own_market_and_preserves_legacy_fallback(self):
        self.tariff("lake_a")
        self.rules["market_snapshot"] = {
            "source": "test snapshot",
            "thresholds": {"test_fish": {"valuable_kg": 0.2, "large_kg": 0.4,
                                         "trophy_kg": 2, "super_kg": 3}},
            "rates": {
                "lake_a": {"test_fish": {"valuable": "1.01", "large": "18.02"}},
                "lake_b": {"test_fish": {"valuable": "2.02"}},
            },
        }
        cases = [
            ("lake_a", 199, "under", 1), ("lake_a", 200, "valuable", 20),
            ("lake_a", 400, "large", 721), ("lake_a", 2000, "trophy", 690),
            ("lake_b", 400, "valuable", 81),
        ]
        for place, grams, tier, cents in cases:
            with self.subTest(place=place, grams=grams):
                quote = market.quote_fish(place, "test_fish", grams)
                self.assertEqual((quote["tier"], quote["price_cents"]), (tier, cents))
        self.assertEqual(market.quote_fish("lake_a", "test_fish", 400,
                                           use_market_snapshot=False)["price_cents"], 49)

    def test_shipped_snapshot_mackerel_boundaries_match_estimates(self):
        for grams, cents in ((250, 225), (400, 721), (2000, 7212), (2800, 15148)):
            with self.subTest(grams=grams):
                self.assertEqual(market.price_cents("level_012_north_sea", "makrel", grams)[0], cents)

    def test_black_sea_trout_uses_user_supplied_thresholds_and_rates(self):
        for grams, tier, cents in ((600, "valuable", 600), (1999, "valuable", 1999),
                                   (2000, "large", 4000), (14000, "trophy", 56000),
                                   (20000, "super", 320000)):
            with self.subTest(grams=grams):
                quote = market.quote_fish("level_013_sev_don", "bs_salmon", grams)
                self.assertEqual((quote["tier"], quote["price_cents"]), (tier, cents))
                self.assertIn("用户提供", quote["provenance"]["source"])

    def test_missing_large_threshold_does_not_invent_a_chat_threshold(self):
        quote = market.quote_fish("lake_a", "test_fish", 1500)
        self.assertEqual(quote["tier"], "valuable")
        self.assertTrue(quote["estimated"])
        self.assertTrue(quote["thresholds_estimated"])

    def test_calibrated_thresholds_keep_protocol_grades_in_original_range(self):
        self.tariff()
        self.assertEqual(market.grade_code("lake_a", "test_fish", 99), market.GRADE_UNDER)
        self.assertEqual(market.grade_code("lake_a", "test_fish", 100), market.GRADE_VALUABLE)
        self.assertEqual(market.grade_code("lake_a", "test_fish", 1500), market.GRADE_VALUABLE)
        self.assertEqual(market.grade_code("lake_a", "test_fish", 2000), market.GRADE_TROPHY)
        self.assertEqual(market.grade_code("lake_a", "test_fish", 3000), market.GRADE_SUPER)
        self.rules["places"]["lake_a"]["test_fish"]["thresholds"]["trophy_kg"] = 2.5
        self.assertEqual(market.grade_code("lake_a", "test_fish", 2000), market.GRADE_VALUABLE)

    def test_complete_tariffs_do_not_double_apply_rarity_or_trophy(self):
        self.tariff()
        self.assertEqual(market.price_cents("lake_a", "test_fish", 2000)[0], 690)
        self.base["rarity"] = None
        self.assertEqual(market.price_cents("lake_a", "test_fish", 2000)[0], 690)

    def test_prices_depend_on_market_location_and_do_not_reuse_other_location_tariff(self):
        self.tariff("lake_a")
        self.tariff("lake_b", {"valuable": "9.99"})
        self.assertEqual(market.price_cents("lake_a", "test_fish", 500)[0], 62)
        self.assertEqual(market.price_cents("lake_b", "test_fish", 500)[0], 500)
        # An unknown market may use the local fallback, never lake_a's observed tariff.
        quote = market.quote_fish("unconfigured", "test_fish", 500)
        self.assertEqual(quote["price_cents"], 1500)
        self.assertEqual(quote["source_place"], "lake_a")
        self.assertTrue(quote["estimated"])
        self.rules["fallback"]["allow_other_location"] = False
        self.assertEqual(market.price_cents("unconfigured", "test_fish", 500), (0, None))

    def test_fractional_prices_round_once_to_cent_half_up(self):
        self.tariff(rates={"valuable": "1.01"})
        self.assertEqual(market.price_cents("lake_a", "test_fish", 500)[0], 51)
        self.tariff(rates={"valuable": "1.00"})
        self.assertEqual(market.price_cents("lake_a", "test_fish", 505)[0], 51)

    def test_spoilage_requires_more_than_24_real_hours(self):
        caught = 1_700_000_000
        self.tariff(rates={"valuable": "1.01"})
        self.assertFalse(market.is_spoiled(caught, now=caught + 86400))
        self.assertTrue(market.is_spoiled(caught, now=caught + 86400.001))
        self.assertEqual(market.price_cents("lake_a", "test_fish", 500,
                                          caught_at=caught, now=caught + 86400)[0], 51)
        spoiled = market.quote_fish("lake_a", "test_fish", 500,
                                    caught_at=caught, now=caught + 86401)
        self.assertEqual(spoiled["price_cents"], 25)  # 0.505 * 0.5 rounds only once
        self.assertTrue(spoiled["estimated"])
        self.assertEqual(spoiled["freshness_multiplier"], "0.5")

    def test_spoilage_coefficient_is_configurable_and_zero_does_not_mint_minimum(self):
        self.rules["freshness"]["spoiled_multiplier"] = 0
        quote = market.quote_fish("lake_a", "test_fish", 1000,
                                  caught_at=1000, now=100000)
        self.assertEqual(quote["price_cents"], 0)

    def test_legacy_invalid_or_missing_timestamps_are_not_expired_at_epoch(self):
        for caught in (None, 0, -1, "bad", float("nan")):
            with self.subTest(caught=caught):
                self.assertFalse(market.is_spoiled(caught, now=100000))
                quote = market.quote_fish("lake_a", "test_fish", 1000,
                                          caught_at=caught, now=100000)
                self.assertFalse(quote["freshness_known"])
        self.assertFalse(market.is_spoiled(100001, now=100000))

    def test_invalid_weights_and_unknown_fish_never_produce_money(self):
        for weight in (0, -1, "bad", True, float("nan"), float("inf"), "1e100", "1e999999999"):
            with self.subTest(weight=weight):
                self.assertEqual(market.price_cents("lake_a", "test_fish", weight)[0], 0)
        self.assertEqual(market.price_cents("lake_a", "not_a_fish", 1000), (0, None))

    def test_zero_tariff_is_zero_and_inherited_thresholds_are_labelled_estimated(self):
        tariff = self.tariff(rates={"valuable": 0})
        tariff["thresholds"] = {}
        quote = market.quote_fish("lake_a", "test_fish", 1000)
        self.assertEqual(quote["price_cents"], 0)
        self.assertTrue(quote["estimated"])

    def test_explicit_tariff_minimum_preserves_small_positive_prices_only(self):
        tariff = self.tariff(rates={"under": "0.05"})
        tariff["minimum_cents"] = 1
        self.assertEqual(market.price_cents("lake_a", "test_fish", 1)[0], 1)
        tariff["silver_per_kg"]["under"] = 0
        self.assertEqual(market.price_cents("lake_a", "test_fish", 1)[0], 0)
        for invalid in (-1, True, 0.5, 1 << 63):
            with self.subTest(minimum=invalid), self.assertRaises(ValueError):
                tariff["minimum_cents"] = invalid
                market.validate_economy_rules(self.rules)

    def test_tariff_can_define_a_species_without_a_legacy_price_row(self):
        self.tariff()
        self.prices.clear()
        self.assertEqual(market.price_cents("lake_a", "test_fish", 2000)[0], 690)

    def test_protocol_cent_mode_preserves_fraction_and_legacy_mode(self):
        guid = bytes(range(16))
        for reply, last in ((market.price_reply, False), (market.sold_reply, 0)):
            packet = reply([(guid, 51, last)], cents=True)
            self.assertEqual(struct.unpack_from("<q", packet, 28)[0], 51)
            packet = reply([(guid, 51, last)])
            self.assertEqual(struct.unpack_from("<q", packet, 28)[0], 5100)

    def test_validation_rejects_nonfinite_negative_unknown_or_unordered_rules(self):
        for field, value in (("spoiled_multiplier", 2), ("spoiled_multiplier", -1),
                             ("after_hours", 0), ("after_hours", float("nan")),
                             ("after_hours", "1e999999999")):
            candidate = copy.deepcopy(self.rules)
            candidate["freshness"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                market.validate_economy_rules(candidate)
        tariff = self.tariff()
        tariff["thresholds"]["large_kg"] = 4
        with self.assertRaises(ValueError):
            market.validate_economy_rules(self.rules)
        tariff["thresholds"]["large_kg"] = 1
        tariff["silver_per_kg"]["trophy"] = "NaN"
        with self.assertRaises(ValueError):
            market.validate_economy_rules(self.rules)
        tariff["silver_per_kg"]["trophy"] = 1
        tariff["silver_per_kg"]["trohpy"] = 1
        with self.assertRaises(ValueError):
            market.validate_economy_rules(self.rules)

    def test_invalid_hot_reload_does_not_replace_last_valid_cache(self):
        self.rules_patch.stop()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "rules.json"
            path.write_text(json.dumps(self.rules), encoding="utf-8")
            with patch.object(market, "RULES_PATH", str(path)), \
                    patch.object(market, "_rules_cache", {"stamp": None, "rules": None}):
                self.assertEqual(market._load_rules()["schema_version"], 1)
                path.write_text('{"schema_version": 42}', encoding="utf-8")
                with self.assertRaises(ValueError):
                    market._load_rules()
                self.assertEqual(market._rules_cache["rules"]["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()
