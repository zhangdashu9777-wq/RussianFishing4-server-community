"""Actual cast/bite/fight/settlement/card-profile flow on disposable saves.

The shared first-catch fixture redirects every state database before any conn;
only gear wear and background timing are suppressed, not catch/card accounting.
"""
import copy
import struct
import unittest
from rf4state import cardstorage
from unittest.mock import patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import cardcollection, carddrops, catchprogress, dtomodel, handlers, items
from rf4state import carddrops as card_state, corf, dbutil, inventory, progression, rigs
import test_first_catch_identity as firstcatch


class CardDropDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.flow = firstcatch.FirstCatchIdentityTests()
        self.flow.setUp()
        self.addCleanup(self.flow.tearDown)
        self.h, self.sess, self.uid = self.flow.h, self.flow.sess, self.flow.uid
        for method in ("_system_id_of", "_rig_hook", "_rig_bait", "_assert_rig_usable"):
            delattr(self.h, method)
        self.rod, _ = inventory.add_purchase(self.uid, "spin_10001_S60L")
        hook, _ = inventory.add_purchase(self.uid, "orig_20008_14")
        line, _ = inventory.add_purchase(self.uid, "mono_15065")
        rigs.save(self.uid, self.rod, {"type": 1, "name": "offline card delivery",
                  "comps": [[12, hook, 1]], "line": line, "reel": None})
        self.flow.rod, self.flow.hook = self.rod, hook
        self.flow.st = self.h._rig_state(self.uid, self.rod)
        self.rules = copy.deepcopy(carddrops.load_rules())
        self.rules["probabilities"] = {tier: 1.0 for tier in carddrops.TIERS}
        for change in (patch.object(carddrops, "load_rules", return_value=self.rules),
                       patch.object(carddrops._RANDOM, "random", return_value=.999999999)):
            change.start()
            self.addCleanup(change.stop)

    def call(self, command, *values):
        return self.h.handle(command, px.REQUEST_PREFIX + px.encode_args(list(values), tail=0), self.sess)

    def start_catch(self, species="c.carp", grams=1000):
        cfg = dict(self.flow.cfg, species=species, weight_g=grams, physical_weight_g=grams)
        self.h._bite_cfg = None
        queued = []
        class QueuedThread:
            def __init__(self, target, **kwargs):
                self.target = target
            def start(self):
                queued.append(self.target)
        previous = len(self.flow.bites)
        with patch.object(handlers.biterandom, "pick", side_effect=lambda *a, **kw: dict(cfg)), \
             patch.object(self.flow.bitefish, "load_config", side_effect=lambda *a, **kw: dict(cfg)), \
             patch.object(handlers.threading, "Thread", QueuedThread), \
             patch.object(handlers, "BITE_ACK_WINDOW", 0), \
             patch.object(handlers, "BITE_POLE_DELAY", 0), \
             patch.object(handlers, "BITE_CAST_DELAY", 0):
            body = dtomodel.encode_body(items.layouts(), 19, {
                "fipljlpnfmc": 25.0, "cdhmoecfblh": 0.0,
                "bopigefkkom": 800.0, "ceicchfhpld": -500.0,
                "kjfbhckmolp": 123.0, "gedbgppklao": "test_water"})
            response = self.call("14/2", b"\x0c" + self.rod,
                                 px.enc_object(19, body), b"\x0d" + px.i32(123))
            _, obj, end = dtomodel.decode_value(items.layouts(), response)
            self.assertEqual((obj["type"], end), (800, len(response)))
            self.call("14/3", b"\x0c" + self.rod)
            while queued:
                queued.pop(0)()
        self.assertEqual(len(self.flow.bites), previous + 1)
        bite = self.flow.bites[-1]
        # The fake transport only accepts the real emitted 14/14 through 14/12.
        self.assertEqual(bite["nhjofmmmngl"].replace(".", "_"), species.replace(".", "_"))
        self.assertEqual(bite["daknlhmlpbj"], grams)
        self.call("14/8", b"\x0c" + self.rod,
                  px.enc_object(21, struct.pack("<3f", 1, 1, grams / 1000)))
        return bite["cahhdnicmbn"]

    def land(self):
        response = self.call("14/4", b"\x0c" + self.rod)
        catchprogress.validate(response)
        return response

    def profile_cards(self):
        response = self.call("24/18", b"\x0d" + px.i32(self.uid))
        self.assertEqual(response[:1], b"\x08")
        self.assertEqual(struct.unpack_from("<I", response, 1)[0], len(response) - 5)
        _, profile, end = dtomodel.decode_value(items.layouts(), response, 5)
        self.assertEqual((profile["type"], end), (2003, len(response)))
        decks = profile["fields"]["kiflcpfmehe"]
        self.assertEqual(decks["name"], "364")
        return [card for deck in decks["items"]
                for card in deck["fields"]["mjbciidhldo"]["items"]]

    def notified_cards(self, response):
        self.assertEqual(response[:5], px.enc_object(801, b""))
        start, stop = catchprogress._fields(response, 801, 5)["iingicaldbk"]
        if response[start:stop] == b"\x00":
            return []
        kind, value, end = dtomodel.decode_value(items.layouts(), response, start)
        self.assertEqual((kind, value["name"], end), ("arr", "61", stop))
        return [obj for obj in value["items"] if obj["type"] == 11301]

    def assert_reward_delivery(self, response, reward):
        cards = self.notified_cards(response)
        self.assertEqual(len(cards), 1)
        fields = cards[0]["fields"]
        self.assertEqual(fields[dtomodel.FIELD_GUID], reward["guid"])
        self.assertEqual(fields[dtomodel.FIELD_DEF], items.item_definition(reward["item_id"])[0])
        self.assertEqual(fields[dtomodel.FIELD_CONTAINER], 18)
        self.assertIsNone(fields["odflendafcg"])
        fish = fields["peipahjmida"]
        self.assertEqual(fish["type"], 25)
        source = fish["fields"]
        self.assertEqual(source[dtomodel.FIELD_GUID], reward["fish_guid"])
        self.assertEqual(source["gmafbfjkjpb"].replace(".", "_"), reward["species"].replace(".", "_"))
        self.assertEqual(source["daknlhmlpbj"], reward["weight_g"])
        self.assertEqual(source["odflendafcg"], reward["guid"])

    def test_all_one_probabilities_award_after_real_bite_for_every_grade(self):
        self.assertEqual(self.profile_cards(), [])
        for grams, grade in ((1000, 2), (1800, 3), (3000, 4)):
            with self.subTest(grams=grams):
                fish = self.start_catch(grams=grams)
                response = self.land()
                caught = self.flow.fish_fields(response)
                self.assertEqual((caught["cahhdnicmbn"], caught["daknlhmlpbj"]), (fish, grams))
                receipt = card_state.conn().execute(
                    "SELECT * FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
                    (self.uid, fish)).fetchone()
                self.assertEqual((receipt["probability"], receipt["grade"], receipt["item_id"]),
                                 (1.0, grade, "card_c_carp"))
                saved = next(row for row in card_state.list_cards(self.uid) if row["fish_guid"] == fish)
                self.assertEqual(saved["guid"], receipt["item_guid"])
                self.assertEqual((saved["weight_g"], saved["length_m"], saved["species"]),
                                 (grams, .41, "c.carp"))
                self.assertEqual(cardstorage.get_instance(self.uid, saved["guid"])["item_id"], saved["item_id"])
                self.assert_reward_delivery(response, saved)
                self.assertEqual(self.profile_cards(), [])
                self.assertIn(saved["guid"], cardcollection.storage_guids(self.uid))
        self.assertEqual(len(card_state.list_cards(self.uid)), 3)

    def test_result_and_personal_storage_deliver_same_independent_card(self):
        fish = self.start_catch(grams=3000)
        response = self.land()
        reward = card_state.list_cards(self.uid)[0]
        self.assertEqual(reward["fish_guid"], fish)
        self.assert_reward_delivery(response, reward)
        self.assertIsNone(inventory.find_by_guid(self.uid, reward["guid"]))
        page = self.h._backpack_page(self.sess)
        self.assertNotIn(reward["guid"], [page[p:p+16] for p in range(3, len(page), 16)])
        self.assertIn(reward["guid"], cardcollection.storage_guids(self.uid))
        raw = cardcollection.details(self.uid, [reward["guid"]])
        _, array, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        card = array["items"][0]
        self.assertEqual(card["fields"][dtomodel.FIELD_CONTAINER], 18)
        self.assertIsNone(card["fields"]["odflendafcg"])
        self.assertEqual(card["fields"]["peipahjmida"]["fields"][dtomodel.FIELD_GUID], fish)
        self.assertEqual(self.profile_cards(), [])

    def test_same_species_reward_does_not_change_players_selected_card(self):
        first = self.start_catch(grams=1000)
        self.land()
        best = card_state.list_cards(self.uid)[0]
        self.assertEqual(self.profile_cards(), [])
        cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), best["guid"])
        visible = {card["fields"]["cahhdnicmbn"] for card in self.profile_cards()}
        second = self.start_catch(grams=500)
        response = self.land()
        self.assertNotEqual(first, second)
        self.assertEqual(len(card_state.list_cards(self.uid)), 2)
        new_card = next(row for row in card_state.list_cards(self.uid) if row["fish_guid"] == second)
        self.assert_reward_delivery(response, new_card)
        self.assertNotEqual(new_card["guid"], best["guid"])
        self.assertEqual({card["fields"]["cahhdnicmbn"] for card in self.profile_cards()}, visible)
        self.assertEqual(visible, {best["guid"]})

    def test_repeated_settlement_and_keep_never_award_a_second_card(self):
        fish = self.start_catch(grams=3000)
        response = self.land()
        cards = card_state.list_cards(self.uid)
        self.assert_reward_delivery(response, cards[0])
        replay = self.call("14/4", b"\x0c" + self.rod)
        self.assertEqual(self.notified_cards(replay), [])
        for _ in range(2):
            kept = self.call("14/5", b"\x0c" + self.rod, b"\x0c" + fish)
            self.assertNotIn(cards[0]["guid"], kept)
        self.assertEqual(card_state.list_cards(self.uid), cards)
        self.assertEqual(card_state.conn().execute(
            "SELECT count(*) FROM catch_card_rolls WHERE userid=?", (self.uid,)).fetchone()[0], 1)
        self.assertEqual(corf.count(self.uid), 1)
        dbutil.close_cached()
        self.assertEqual(card_state.list_cards(self.uid), cards)
        self.assertEqual(self.profile_cards(), [])
        self.assertEqual(len(cardstorage.list_pending(self.uid)), 1)

    def test_missed_roll_has_no_card_animation_or_collection_entry(self):
        self.rules["probabilities"] = {tier: 0.0 for tier in carddrops.TIERS}
        fish = self.start_catch(grams=3000)
        response = self.land()
        self.assertEqual(self.notified_cards(response), [])
        self.assertEqual(card_state.list_cards(self.uid), [])
        self.assertEqual(self.profile_cards(), [])
        self.assertTrue(progression.catch_awarded(self.uid, fish))
        receipt = card_state.conn().execute(
            "SELECT item_guid,probability FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
            (self.uid, fish)).fetchone()
        self.assertEqual((receipt["item_guid"], receipt["probability"]), (None, 0.0))

    def test_result_failure_rolls_back_card_and_retry_retains_same_caught_fish(self):
        for module, method in ((catchprogress, "inject"), (cardcollection, "reward_object")):
            with self.subTest(failure=method):
                before = card_state.list_cards(self.uid)
                fish = self.start_catch(grams=3000)
                with patch.object(module, method, side_effect=ValueError("delivery encoding failed")), \
                     self.assertLogs("realtime", level="ERROR"):
                    with self.assertRaises(RpcError):
                        self.land()
                self.assertFalse(progression.catch_awarded(self.uid, fish))
                self.assertEqual(card_state.list_cards(self.uid), before)
                self.assertIsNone(card_state.conn().execute(
                    "SELECT item_guid FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
                    (self.uid, fish)).fetchone())
                self.assertIsNone(corf.pending(self.uid, fish))
                self.assertTrue(self.h._rig_state(self.uid, self.rod)["landing_pending"])
                response = self.land()
                self.assertEqual(self.flow.fish_fields(response)["cahhdnicmbn"], fish)
                cards = card_state.list_cards(self.uid)
                self.assertEqual(len(cards), len(before) + 1)
                reward = next(row for row in cards if row["fish_guid"] == fish)
                self.assert_reward_delivery(response, reward)


if __name__ == "__main__":
    unittest.main()
