"""Same-fish card chance and atomic album rewards using disposable saves."""
from concurrent.futures import ThreadPoolExecutor
import copy
import importlib
import json
from pathlib import Path
import struct
import tempfile
import time
import unittest
from rf4state import cardstorage
from unittest.mock import Mock, patch
import uuid

from rf4server import carddrops, dtomodel, items, market
from rf4state import accounts, carddrops as card_state, corf, dbutil, inventory, progression


class SequenceRandom:
    def __init__(self, *values):
        self.values = iter(values)
        self.calls = 0

    def random(self):
        self.calls += 1
        return next(self.values)


class CardDropRuleTests(unittest.TestCase):
    def setUp(self):
        self.rules = carddrops.load_rules()

    def test_native_mapping_contains_all_257_real_cards_exactly_once(self):
        definitions = json.loads((carddrops.RULES_PATH.parent / "item_defs.json").read_text(encoding="utf-8"))
        expected = {sid for sid, info in definitions.items() if info[1] == 78}
        actual = card_state._species_cards()
        self.assertEqual(set(actual.values()), expected)
        self.assertEqual(len(actual), 257)
        self.assertEqual(self.rules["probabilities"], {"ordinary": 0.005, "trophy": 0.75, "super": 1.0})

    def test_each_grade_uses_replacement_probability_and_strict_roll_boundary(self):
        for grade, roll, expected, chance in (
                (market.GRADE_UNDER, 0.004999, True, 0.005),
                (market.GRADE_VALUABLE, 0.005, False, 0.005),
                (market.GRADE_TROPHY, 0.749999, True, 0.75),
                (market.GRADE_TROPHY, 0.75, False, 0.75),
                (market.GRADE_SUPER, 0.999999999, True, 1.0)):
            with self.subTest(grade=grade, roll=roll):
                rng = SequenceRandom(roll, 0)
                result = carddrops.draw_card(grade, self.rules, species="c.carp", rng=rng)
                self.assertEqual(result["item_id"] is not None, expected)
                self.assertEqual(result["probability"], chance)
                self.assertEqual(rng.calls, 1)

    def test_hit_uses_actual_species_without_a_second_selection_roll(self):
        for species, expected in (("c.carp", "card_c_carp"), ("c_carp", "card_c_carp"),
                                  ("beluga", "card_beluga"), ("regalecus_g", "card_regalecus_g")):
            rng = SequenceRandom(0.999999)
            with self.subTest(species=species):
                result = carddrops.draw_card(market.GRADE_SUPER, self.rules, species=species, rng=rng)
                self.assertEqual(result["item_id"], expected)
                self.assertEqual(rng.calls, 1)
        self.assertIsNone(carddrops.draw_card(market.GRADE_SUPER, self.rules,
                          species="unknown-fish", rng=SequenceRandom(0))["item_id"])

    def test_invalid_probabilities_and_random_pools_are_rejected(self):
        for value in (-1, 1.01, float("nan"), float("inf"), True):
            rules = copy.deepcopy(self.rules)
            rules["probabilities"]["ordinary"] = value
            with self.subTest(probability=value), self.assertRaises(ValueError):
                carddrops.validate_rules(rules)
        for update in ({"mapping": "random"}, {"cards": []}, {"schema_version": 1}):
            rules = {**self.rules, **update}
            with self.subTest(update=update), self.assertRaises(ValueError):
                carddrops.validate_rules(rules)

    def test_disabled_rule_never_awards_even_a_blue_fish(self):
        self.rules["enabled"] = False
        rng = SequenceRandom(0)
        result = carddrops.draw_card(market.GRADE_SUPER, self.rules, species="c.carp", rng=rng)
        self.assertIsNone(result["item_id"])
        self.assertEqual(rng.calls, 1)


class CardDropPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-card-tests-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = [patch.object(module, "DB", self.db)
                        for module in (accounts, inventory, card_state, corf)]
        for item in self.patches:
            item.start()
        self.uid = accounts.create("card-player", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        card_state.conn()
        corf.conn()
        progression.conn()
        self.rules = carddrops.load_rules()
        self.place = "level_001_lake"

    def tearDown(self):
        with progression._online_lock:
            for key in list(progression._online):
                if key[0] == str(Path(self.db).resolve()):
                    progression._online.pop(key)
        dbutil.close_cached()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def roll(self, guid=None, *, species="c.carp", grams=3000, rng=None, uid=None):
        with dbutil.write_transaction(card_state.conn()) as connection:
            return carddrops.award_catch(
                uid or self.uid, guid or uuid.uuid4().bytes, species, grams,
                place=self.place, connection=connection, rules=self.rules,
                rng=rng or SequenceRandom(0, 0))

    def counts(self):
        connection = card_state.conn()
        return tuple(connection.execute("SELECT count(*) FROM " + table).fetchone()[0]
                     for table in ("catch_card_rolls", "player_fish_cards", "catch_xp_awards", "catch_pending"))

    def test_hit_creates_one_owned_same_species_card_without_reroll(self):
        fish = uuid.uuid4().bytes
        first = self.roll(fish)
        self.assertTrue(first["awarded"])
        self.assertTrue(first["rolled"])
        self.assertEqual(len(first["guid"]), 16)
        row = card_state.list_cards(self.uid)[0]
        self.assertEqual((row["item_id"], row["fish_guid"]), ("card_c_carp", fish))
        self.assertEqual((row["species"], row["weight_g"]), ("c.carp", 3000))
        self.assertEqual(row["guid"], first["guid"])
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(len(cardstorage.list_pending(self.uid)), 1)
        self.assertEqual(cardstorage.get_instance(self.uid, first["guid"])["item_id"], "card_c_carp")
        rng = SequenceRandom()
        replay = self.roll(fish, rng=rng)
        self.assertEqual(replay["guid"], first["guid"])
        self.assertFalse(replay["awarded"])
        self.assertFalse(replay["rolled"])
        self.assertEqual(rng.calls, 0)
        self.assertEqual(self.counts()[:2], (1, 1))

    def test_miss_persists_across_restart_and_cannot_reroll_with_new_rules(self):
        fish = uuid.uuid4().bytes
        first = self.roll(fish, grams=1000, rng=SequenceRandom(0.1))
        self.assertFalse(first["won"])
        self.assertEqual(self.counts()[:2], (1, 0))
        dbutil.close_cached()
        self.rules["probabilities"]["ordinary"] = 1
        rng = SequenceRandom()
        replay = self.roll(fish, grams=1000, rng=rng)
        self.assertFalse(replay["won"])
        self.assertEqual(replay["probability"], 0.005)
        self.assertEqual(rng.calls, 0)

    def test_grade_comes_from_actual_weight_and_not_species_rarity(self):
        for species in ("c.carp", "g_tench", "midori_g"):
            with self.subTest(species=species):
                result = self.roll(species=species, grams=1000, rng=SequenceRandom(0.1))
                self.assertEqual(result["probability"], 0.005)
                self.assertFalse(result["won"])
        star = self.roll(grams=1800, rng=SequenceRandom(0.74, 0))
        blue = self.roll(grams=2900, rng=SequenceRandom(0.99, 0))
        self.assertEqual((star["grade"], star["probability"]), (market.GRADE_TROPHY, 0.75))
        self.assertEqual((blue["grade"], blue["probability"]), (market.GRADE_SUPER, 1.0))

    def test_same_guid_for_different_accounts_is_isolated(self):
        second_uid = accounts.create("other-card-player", level=1)
        fish = uuid.uuid4().bytes
        one = self.roll(fish)
        two = self.roll(fish, uid=second_uid)
        self.assertNotEqual(one["guid"], two["guid"])
        self.assertEqual(self.counts()[:2], (2, 2))

    def test_parallel_same_catch_has_one_roll_and_one_reward(self):
        fish = uuid.uuid4().bytes
        def worker(_):
            try:
                return self.roll(fish)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(worker, range(12)))
        self.assertEqual(sum(result["rolled"] for result in results), 1)
        self.assertEqual(sum(result["awarded"] for result in results), 1)
        self.assertEqual(len({result["guid"] for result in results}), 1)
        self.assertEqual(self.counts()[:2], (1, 1))

    def test_xp_pending_fish_and_card_commit_together_and_duplicate_award_skips_callback(self):
        fish = uuid.uuid4().bytes
        rng = SequenceRandom(0, 0)
        callbacks = []
        def callback(connection):
            corf.remember_catch(self.uid, fish, "c.carp", 3000, 0.5, 4, self.place,
                                connection=connection, caught_at=time.time())
            callbacks.append(carddrops.award_catch(self.uid, fish, "c.carp", 3000,
                place=self.place, connection=connection, rules=self.rules, rng=rng))
        one = progression.award_catch(self.uid, fish, "c.carp", 3000,
                                     place=self.place, on_award=callback)
        two = progression.award_catch(self.uid, fish, "c.carp", 3000,
                                     place=self.place, on_award=callback)
        self.assertTrue(one["awarded"])
        self.assertFalse(two["awarded"])
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(rng.calls, 1)
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_callback_failure_rolls_back_card_xp_and_pending_fish(self):
        fish = uuid.uuid4().bytes
        def callback(connection):
            corf.remember_catch(self.uid, fish, "c.carp", 3000, 0.5, 4, self.place,
                                connection=connection, caught_at=time.time())
            carddrops.award_catch(self.uid, fish, "c.carp", 3000, place=self.place,
                                 connection=connection, rules=self.rules, rng=SequenceRandom(0, 0))
            raise RuntimeError("synthetic failure after reward insertion")
        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
            progression.award_catch(self.uid, fish, "c.carp", 3000,
                                    place=self.place, on_award=callback)
        self.assertEqual(self.counts(), (0, 0, 0, 0))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)

    def test_nontransactional_reward_request_is_rejected_without_writes(self):
        with self.assertRaisesRegex(ValueError, "inside the catch transaction"):
            carddrops.award_catch(self.uid, uuid.uuid4().bytes, "c.carp", 3000,
                                 place=self.place, connection=card_state.conn(), rules=self.rules)
        self.assertEqual(self.counts()[:2], (0, 0))


class CardProtocolTests(unittest.TestCase):
    """Decode actual item/login/push packets without RF4 or a real account DB."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-card-protocol-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", self.db)
                p.start()
                self.patches.append(p)
        self.lay = items.layouts()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def assert_card(self, obj, system_id, guid):
        self.assertEqual(obj["type"], 11301)
        fields = obj["fields"]
        self.assertEqual(fields[dtomodel.FIELD_DEF], items.item_definition(system_id)[0])
        self.assertEqual(fields[dtomodel.FIELD_GUID], guid)
        self.assertEqual(fields[dtomodel.FIELD_CONTAINER], dtomodel.CONTAINER_BACKPACK)
        self.assertIsNone(fields["peipahjmida"])
        self.assertIsNone(fields["odflendafcg"])
        self.assertNotIn(dtomodel.FIELD_COUNT, fields)

    def test_all_257_card_elements_and_pushes_roundtrip_including_unpriced_fish(self):
        self.assertEqual(items.class_type(78), 11301)
        cards = list(card_state._species_cards().values())
        self.assertTrue({"card_c_bream", "card_d_labrax", "card_epigon_t",
                         "card_regalecus_g", "card_sea_brama"}.issubset(cards))
        for sid in cards:
            with self.subTest(card=sid):
                guid = uuid.uuid4().bytes
                for nested in (False, True):
                    element = items.build_element(sid, guid, keep_nested=nested)
                    kind, obj, end = dtomodel.decode_value(self.lay, element, 0)
                    self.assertEqual((kind, end), ("obj", len(element)))
                    self.assert_card(obj, sid, guid)
                    self.assertEqual(dtomodel.encode_value(self.lay, obj), element)
                payload = items.build_push_payload(sid, guid)
                kind, array, end = dtomodel.decode_value(self.lay, payload, 0)
                self.assertEqual((kind, array["name"], len(array["items"])), ("arr", "61", 1))
                self.assertEqual(payload[end:], items.PUSH_TAIL)
                self.assertEqual(dtomodel.encode_value(self.lay, array), payload[:end])
                self.assert_card(array["items"][0], sid, guid)

    def test_sample_fish_metadata_is_never_copied_into_random_reward(self):
        sid = "card_regalecus_g"
        fields = items._blank_fields(self.lay, 11301)
        fields["peipahjmida"] = {"type": 25, "fields": items._blank_fields(self.lay, 25)}
        fields["peipahjmida"]["fields"]["gmafbfjkjpb"] = "tench"
        fields[dtomodel.FIELD_GUID] = uuid.uuid4().bytes
        fields[dtomodel.FIELD_CONTAINER] = 18
        sample = dtomodel.encode_value(self.lay, {"type": 11301, "fields": fields})
        definition = items.item_definition(sid)[0]
        samples = {"top_by_def": {definition: sample}, "nested_by_def": {},
                   "top_by_type": {}, "by_type": {}}
        guid = uuid.uuid4().bytes
        with patch.object(items, "_samples", return_value=samples):
            element = items.build_element(sid, guid, keep_nested=True)
        _, obj, end = dtomodel.decode_value(self.lay, element, 0)
        self.assertEqual(end, len(element))
        self.assert_card(obj, sid, guid)

    def test_reward_survives_relogin_in_backpack_and_profile(self):
        from rf4server import handlers, playerrecords
        uid = accounts.create("card-login-test", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(uid)
        caught = uuid.uuid4().bytes
        with dbutil.write_transaction(card_state.conn()) as connection:
            reward = carddrops.award_catch(uid, caught, "c.carp", 3000,
                place="level_001_lake", connection=connection,
                rng=SequenceRandom(0), length_m=.5, bait="worm_01", caught_at=1700000000)
        dbutil.close_cached()
        session = handlers.PlayerSession("card-login", uid, "card-login-test", 1)
        h = handlers.Handlers({"4/4": b"\x06\x00\x00", "4/5": items.PUSH_HEAD + b"\x00\x00"})
        self.assertEqual(h._backpack_page(session), b"\x06\x00\x00")
        self.assertEqual(len(cardstorage.list_pending(uid)), 1)
        cardstorage.collect(uid, "tcdeck_carp", bytes(16), reward["guid"])
        request = b"\x01\x00\x0d" + struct.pack("<i", uid) + b"\x00"
        blob = playerrecords.profile_reply(request)
        self.assertEqual(struct.unpack_from("<I", blob, 1)[0], len(blob)-5)
        _, profile, end = dtomodel.decode_value(self.lay, blob, 5)
        self.assertEqual(end, len(blob))
        decks = profile["fields"]["kiflcpfmehe"]
        self.assertEqual(decks["name"], "364")
        cards = [card for deck in decks["items"]
                 for card in deck["fields"]["mjbciidhldo"]["items"]]
        self.assertTrue(cards)
        for card in cards:
            self.assertEqual(card["type"], 11301)
            fields = card["fields"]
            self.assertEqual(fields[dtomodel.FIELD_GUID], reward["guid"])
            self.assertEqual(fields[dtomodel.FIELD_DEF], items.item_definition("card_c_carp")[0])
            source = fields["peipahjmida"]["fields"]
            self.assertEqual(source["gmafbfjkjpb"], "c.carp")
            self.assertEqual(source["cahhdnicmbn"], caught)
            self.assertEqual(source["daknlhmlpbj"], 3000)
        self.assertEqual(inventory.list_items(uid), [])
        self.assertEqual(corf.list_all(uid), [])


if __name__ == "__main__":
    unittest.main()
