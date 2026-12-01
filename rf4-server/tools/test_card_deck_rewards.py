"""Native collection RPCs, explicit rewards and persistent skill budgets, isolated."""
import gc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import test_card_storage as fixture
from rf4server import cardcollection, carddrops, dtomodel, handlers, items, profileawards
from rf4server import skills as skill_protocol
from rf4server.templates import Templates
from rf4state import accounts, carddrops as state, cardstorage, dbutil, skills, skillpoints


class DeckRewardTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CardStorageTests()
        self.f.setUp()
        self.uid = self.f.uid
        skillpoints.conn()

    def tearDown(self):
        self.f.doCleanups()
        gc.collect()

    def fill(self, name="tcdeck_float", *, omit=0):
        definition = cardcollection.definitions()["decks"][name]
        cards = definition["cards"]
        for sid in cards[:len(cards)-omit]:
            with dbutil.write_transaction(state.conn()) as c, patch.object(carddrops._RANDOM, "random", return_value=0):
                reward = carddrops.award_catch(self.uid, uuid.uuid4().bytes,
                    cardcollection.definitions()["cards"][sid]["species"], 2000,
                    place="level_001_lake", connection=c, length_m=.3,
                    caught_at=1700000000, now=1700000000)
            self.f.call("27/2", self.f.collect_args(reward["guid"], name=name))
        return next(d["guid"] for d in cardstorage.list_decks(self.uid) if d["system_id"] == name)

    def seal(self, deck, request=None):
        return self.f.call("27/4", fixture.args(fixture.guid(deck)), request)

    def test_all_24_decks_accept_encoded_collect_requests_and_explicit_rewards(self):
        before = skillpoints.available(self.uid)
        for name, definition in cardcollection.definitions()["decks"].items():
            with self.subTest(deck=name):
                deck = self.fill(name)
                response = self.seal(deck)
                self.assertEqual(response[:5], b"\x01" + struct.pack("<I", 809))
                _, gifts, pos = dtomodel.decode_value(items.layouts(), response, 5)
                self.assertEqual(gifts["name"], "173")
                self.assertEqual(gifts["items"][0]["fields"]["fjfejmomhed"], 4)
                self.assertEqual(gifts["items"][0]["fields"]["kbobbfmmibp"], 1)
                _, updated, _ = dtomodel.decode_value(items.layouts(), response, pos)
                self.assertEqual(updated["items"][0]["fields"]["cahhdnicmbn"], deck)
                self.assertGreater(updated["items"][0]["fields"]["mkkhpfgnjei"], 0)
                awards = state.conn().execute("SELECT item_id FROM profile_awards WHERE userid=? AND source='card_deck'",
                                              (self.uid,)).fetchall()
                self.assertTrue(set(definition["reward_items"]).issubset({r[0] for r in awards}))
        self.assertEqual(skillpoints.available(self.uid), before + 24)
        self.assertEqual(len(cardstorage.list_decks(self.uid)), 24)
        prizes = profileawards.awards(self.uid, viewer_userid=self.uid)
        self.assertEqual(len([r for r in prizes if r["fields"]["iofbjlaadfg"] in {
            items.item_definition(d["reward_items"][0])[0]
            for d in cardcollection.definitions()["decks"].values()}]), 24)
        encoded = dtomodel.encode_value(items.layouts(), {"name": "185", "items": prizes})
        _, decoded, end = dtomodel.decode_value(items.layouts(), encoded)
        self.assertEqual(end, len(encoded))
        self.assertTrue(all(r["type"] == 2015 for r in decoded["items"]))
        world = skill_protocol.build_world_state(Templates().get("5/1"), items.layouts(), self.uid)
        fields, _ = dtomodel.decode_body(items.layouts(), 311, world, 5)
        self.assertEqual(fields["ifieemgdomp"], before + 24)

    def test_repeat_request_new_request_and_reconnect_do_not_repeat_rewards(self):
        deck = self.fill()
        self.seal(deck, "seal-once")
        points = skillpoints.available(self.uid)
        for key in ("seal-once", "seal-new", None):
            raw = self.seal(deck, key)
            self.assertEqual(raw[:5], b"\x01" + struct.pack("<I", 809))
            _, gifts, _ = dtomodel.decode_value(items.layouts(), raw, 5)
            self.assertEqual(gifts["items"][0]["fields"]["kbobbfmmibp"], 0)
            self.assertIsNone(gifts["items"][0]["fields"]["nbkhfhenbag"])
        dbutil.close_cached()
        self.seal(deck, "after-reconnect")
        self.assertEqual(skillpoints.available(self.uid), points)
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM profile_awards WHERE source='card_deck'").fetchone()[0], 1)

    def test_incomplete_foreign_or_empty_deck_cannot_claim(self):
        deck = self.fill(omit=1)
        for target in (deck, bytes(16), uuid.uuid4().bytes):
            with self.assertRaises(handlers.RpcError):
                self.seal(target)
        owner = self.f.sess.userid
        self.f.sess.userid = self.f.other
        try:
            with self.assertRaises(handlers.RpcError):
                self.seal(deck)
        finally:
            self.f.sess.userid = owner
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM player_card_deck_claims").fetchone()[0], 0)

    def test_encoding_failure_rolls_back_claim_prize_and_point(self):
        deck = self.fill()
        before = skillpoints.available(self.uid)
        with patch.object(cardcollection, "update", side_effect=RuntimeError("encode failed")):
            with self.assertRaises(handlers.RpcError):
                self.seal(deck, "retry-me")
        self.assertEqual(skillpoints.available(self.uid), before)
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM player_card_deck_claims").fetchone()[0], 0)
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM profile_awards WHERE source='card_deck'").fetchone()[0], 0)
        self.seal(deck, "retry-me")
        self.assertEqual(skillpoints.available(self.uid), before + 1)

    def test_earned_point_spends_and_survives_reset_without_duplicating(self):
        deck = self.fill()
        self.seal(deck)
        self.assertEqual(skillpoints.spend(self.uid, 4, 101), 1)
        self.assertEqual(skillpoints.available(self.uid), 0)
        skills.reset_points(self.uid)
        self.assertEqual(skillpoints.available(self.uid), 1)
        self.seal(deck)
        self.assertEqual(skillpoints.available(self.uid), 1)

    def test_sealed_members_cannot_be_removed_or_sold(self):
        deck = self.fill()
        self.seal(deck)
        card = cardstorage.list_album(self.uid)[0]["guid"]
        with self.assertRaises(handlers.RpcError):
            self.f.call("27/3", fixture.args(fixture.guid(card)))
        with self.assertRaises(handlers.RpcError):
            self.f.call("27/1", self.f.sale_args([card], 0))

    def test_concurrent_claims_award_exactly_once(self):
        deck = self.fill()
        def claim(_):
            try:
                return cardstorage.seal(self.uid, deck)["awarded"]
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(claim, range(8)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(skillpoints.available(self.uid), 1)

    def test_explicit_sealed_replacement_retires_old_card_without_repeating_reward(self):
        deck = self.fill("tcdeck_carp")
        self.seal(deck)
        old = next(r for r in cardstorage.list_album(self.uid) if r["item_id"] == "card_c_carp")
        new = self.f.award()["guid"]
        response = self.f.decode(self.f.call("27/2", self.f.collect_args(new, deck, "tcdeck_carp")))
        self.assertEqual(response["fields"]["iaimladeglm"], [old["guid"]])
        self.assertIsNone(cardstorage.get_instance(self.uid, old["guid"]))
        self.assertEqual(cardstorage.get_instance(self.uid, new)["deck_guid"], deck)
        self.seal(deck)
        self.assertEqual(skillpoints.available(self.uid), 1)


if __name__ == "__main__":
    unittest.main()
