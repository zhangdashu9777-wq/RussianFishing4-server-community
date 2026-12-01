"""Real rule-file reload and 100% fish-album awards on isolated account saves."""
import copy
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from rf4state import cardstorage
from unittest.mock import Mock, patch
import uuid

from rf4server import biterandom, cardcollection, carddrops, dtomodel, items
from rf4state import accounts, carddrops as state, dbutil, inventory


class CardDropConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-card-configuration-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.rules = copy.deepcopy(carddrops.load_rules())
        self.path = Path(self.temp.name) / "card_drop_rules.json"
        change = patch.object(carddrops, "RULES_PATH", self.path)
        change.start()
        self.patches.append(change)
        self.uid = accounts.create("card-configuration")
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        state.conn()

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def write_rules(self, chance, *, enabled=True):
        self.rules["enabled"] = enabled
        self.rules["probabilities"] = {name: chance for name in carddrops.TIERS}
        self.path.write_text(json.dumps(self.rules), encoding="utf-8")

    def award(self, fish=None, species="c.carp", rng=None):
        # Deliberately omit rules= so this exercises the deployed loading path.
        with dbutil.write_transaction(state.conn()) as c:
            return carddrops.award_catch(
                self.uid, fish or uuid.uuid4().bytes, species, 1000,
                place="level_001_lake", connection=c,
                rng=rng or Mock(random=Mock(return_value=.999999999)),
                length_m=.5, bait="bloodworm", caught_at=1700000000,
                now=1700000000)

    def test_live_file_reload_applies_to_new_fish_but_does_not_reroll_old_miss(self):
        self.write_rules(0)
        old = uuid.uuid4().bytes
        miss = self.award(old)
        self.assertFalse(miss["won"])
        self.assertEqual(miss["probability"], 0)
        self.write_rules(1.0)
        won = self.award()
        self.assertTrue(won["awarded"])
        self.assertEqual(won["probability"], 1)
        self.assertEqual(won["item_id"], "card_c_carp")
        never_roll = Mock(random=Mock(side_effect=AssertionError("old catch rerolled")))
        repeat = self.award(old, rng=never_roll)
        self.assertFalse(repeat["rolled"])
        self.assertFalse(repeat["won"])
        self.assertEqual(repeat["probability"], 0)
        never_roll.random.assert_not_called()
        self.assertEqual(len(state.list_cards(self.uid)), 1)
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(len(cardstorage.list_pending(self.uid)), 1)

    def test_every_configured_fish_maps_and_all_257_native_cards_award_at_one(self):
        self.write_rules(1.0)
        # 2026-11-14 起鱼种池由饵盘目录决定（biterandom 的 species_weights
        # 只用于离线模拟），这里按地图的真实鱼种池检查卡牌映射。
        from rf4server import baitplan
        maps = baitplan.catalog().get("maps") or {}
        for place in biterandom.config_places():
            pool = maps[place]["fish"]
            self.assertTrue(pool)
            self.assertEqual([sid for sid in pool if state.card_for_species(sid) is None], [])
        definitions = cardcollection.definitions()["cards"]
        self.assertEqual(len(definitions), 257)
        for item_id, definition in definitions.items():
            reward = self.award(species=definition["species"])
            self.assertTrue(reward["awarded"])
            self.assertEqual((reward["item_id"], reward["storage"]), (item_id, "pending"))
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(cardcollection.decks(self.uid), [])
        pending = cardstorage.list_pending(self.uid)
        self.assertEqual(len(pending), 257)
        visible = set()
        for row in pending:
            raw = dtomodel.encode_value(items.layouts(), cardcollection.pending_object(row))
            _, card, end = dtomodel.decode_value(items.layouts(), raw)
            self.assertEqual(end, len(raw))
            self.assertEqual(card["fields"][dtomodel.FIELD_CONTAINER], 18)
            self.assertIsNone(card["fields"]["odflendafcg"])
            visible.add(items.def_index_map()[card["fields"][dtomodel.FIELD_DEF]])
        self.assertEqual(visible, set(definitions))

    def test_disabled_one_probability_does_not_poison_later_new_catches(self):
        self.write_rules(1.0, enabled=False)
        self.assertFalse(self.award()["won"])
        self.write_rules(1.0, enabled=True)
        self.assertTrue(self.award()["awarded"])
        self.assertEqual(len(state.list_cards(self.uid)), 1)


if __name__ == "__main__":
    unittest.main()
