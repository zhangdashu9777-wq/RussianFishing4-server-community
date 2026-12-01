"""Exercise the real bait selection path with skill weights and fixed random draws."""
import copy
from contextlib import ExitStack
import random
import unittest
from unittest.mock import patch

from rf4server import baitplan, biterandom, namedfish


class BaitSkillWeightTests(unittest.TestCase):
    def setUp(self):
        self.place = "level_001_lake"
        self.foods = {sid: {"id": sid + "_bait", "slot": 350,
                            "hook_guid": bytes([index]) * 16}
                      for index, sid in enumerate(("common", "rare"), 1)}
        self.context = {"rig_type": 1, "mount": 0,
                        "foods": list(self.foods.values())}
        self.distribution = {
            "weights": {"common": 1.0, "rare": 1.0},
            "fish": {"common": {}, "rare": {}},
            "hits": {sid: [food] for sid, food in self.foods.items()},
            "fallbacks": {}, "star_baits": {}, "mode": "手竿",
        }
        config = copy.deepcopy(biterandom.load_config(self.place))
        config["fight_balance"] = False
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(biterandom, "load_config", return_value=config))
        self.pity = self.stack.enter_context(patch.object(biterandom, "pity_plan", return_value=None))
        self.stack.enter_context(patch.object(biterandom, "_threshold_row", side_effect=self.threshold))
        self.stack.enter_context(patch.object(biterandom.market, "rarity_code", return_value=0))
        self.stack.enter_context(patch.object(namedfish, "debug_tier", return_value=None))
        self.stack.enter_context(patch.object(baitplan, "distribution",
                                             side_effect=lambda *a, **kw: copy.deepcopy(self.distribution)))

    @staticmethod
    def threshold(place, species):
        return {"valuable_g": 100, "trophy_g": 1000, "super_g": 2000,
                "record_g": 5000, "rarity": "稀有" if species == "rare" else "常见"}

    def pick(self, seed, multiplier=1.0):
        return biterandom.pick(self.place, random.Random(seed),
                              bonus={"rare_weight_mult": multiplier}, context=self.context)

    def test_actual_max_skill_uses_boosted_weights_on_the_first_draw(self):
        outcomes = []
        for seed in range(400):
            cfg = self.pick(seed, 1.8)
            # One uniform species draw, then final-species bait selection.
            want = "common" if random.Random(seed).random() * 2.8 <= 1 else "rare"
            self.assertEqual(cfg["species"], want)
            self.assertEqual(cfg["bait_policy"]["caught_bait"], want + "_bait")
            self.assertEqual(cfg["bait_policy"]["hook_guid"], self.foods[want]["hook_guid"])
            outcomes.append(cfg["species"])
        self.assertEqual(outcomes.count("rare"), 254)

    def test_neutral_skill_preserves_original_species_and_food_sequence(self):
        for seed in range(50):
            expected = baitplan.pick(self.place, self.context, rng=random.Random(seed))
            cfg = self.pick(seed)
            self.assertEqual(cfg["species"], expected["species"])
            self.assertEqual(cfg["bait_policy"]["caught_bait"], expected["caught_food"]["id"])

    def test_supplement_weight_and_provenance_are_preserved(self):
        self.distribution["weights"] = {"common": 30.0, "rare": 1.0}
        self.distribution["supplemented"] = {"rare": {"kind": "bait", "value": "review"}}
        # Find an existing random draw whose boosted result enters the supplement.
        seed = next(i for i in range(1000) if random.Random(i).random() * 31.8 > 30)
        cfg = self.pick(seed, 1.8)
        self.assertEqual(cfg["species"], "rare")
        self.assertEqual(cfg["bait_policy"]["supplement"], {"kind": "bait", "value": "review"})
        self.assertFalse(cfg["bait_policy"]["fallback"])
        self.assertEqual(cfg["bait_policy"]["weight_penalty"], 1.0)

    def test_pity_filter_still_uses_final_species_food_and_star_bonus(self):
        self.pity.return_value = {"rare_only": True, "tier": biterandom.TIER_SUPER}
        self.distribution["star_baits"] = {"rare": "rare_bait"}
        cfg = self.pick(1, 1.8)
        self.assertEqual(cfg["species"], "rare")
        self.assertEqual(cfg["tier"], biterandom.TIER_SUPER)
        self.assertTrue(cfg["bait_policy"]["star_bait"])
        self.assertEqual(cfg["bait_policy"]["caught_bait"], "rare_bait")
        delay = cfg["bait_policy"]["bite_delay_s"]
        self.assertGreaterEqual(delay, baitplan.STAR_BAIT_DELAY_MIN_S)
        self.assertLessEqual(delay, baitplan.STAR_BAIT_DELAY_MAX_S)

    def test_skill_never_adds_fish_to_a_blocked_bait_pool(self):
        self.distribution["weights"] = {}
        self.distribution["wait_depth"] = True
        cfg = self.pick(0, 1.8)
        self.assertTrue(cfg["bait_blocked"])
        self.assertTrue(cfg["wait_depth"])


if __name__ == "__main__":
    unittest.main()
