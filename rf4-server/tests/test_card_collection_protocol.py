"""Profile card wire graph, native aliases and catch identity, with isolated saves."""
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import uuid
from rf4state import cardstorage

from rf4server import cardcollection, carddrops, dtomodel, items, playerrecords
from rf4state import accounts, carddrops as state, catchtime, dbutil, inventory


class CardCollectionProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-album-wire-")
        self.patches = []
        db = str(Path(self.temp.name) / "accounts.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.patches.append(patch.object(module, "DB", db))
                self.patches[-1].start()
        self.uid = accounts.create("album-view", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.lay = dtomodel.Layouts()

    def tearDown(self):
        dbutil.close_cached()
        for mocked in reversed(self.patches):
            mocked.stop()
        self.temp.cleanup()

    def profile(self, userid=None):
        request = b"\x01\x00\x0d" + struct.pack("<i", userid or self.uid) + b"\x00"
        raw = playerrecords.profile_reply(request)
        self.assertEqual(raw[0], 8)
        self.assertEqual(struct.unpack_from("<I", raw, 1)[0], len(raw) - 5)
        _, obj, end = dtomodel.decode_value(self.lay, raw, 5)
        self.assertEqual(end, len(raw))
        self.assertEqual(dtomodel.encode_value(self.lay, obj), raw[5:])
        decks = obj["fields"]["kiflcpfmehe"]
        self.assertEqual(decks["name"], "364")
        return decks["items"]

    def award(self, *, userid=None, grams=3000, caught=1700000000.125):
        with dbutil.write_transaction(state.conn()) as c, patch.object(carddrops._RANDOM, "random", return_value=0):
            return carddrops.award_catch(userid or self.uid, uuid.uuid4().bytes, "c.carp", grams,
                place="level_001_lake", connection=c, length_m=.65, rarity=1,
                bait="worm_01", caught_at=caught, now=int(caught))

    def test_profile_fetch_updates_without_relogin_and_preserves_actual_catch(self):
        self.assertEqual(self.profile(), [])
        result = self.award()
        row = state.list_cards(self.uid)[0]
        self.assertEqual(self.profile(), [])
        cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), result["guid"])
        first = self.profile()
        self.assertTrue(first)
        for deck in first:
            self.assertEqual(deck["type"], 11304)
            cards = deck["fields"]["mjbciidhldo"]
            # Native ordinal alias, independently recovered from metadata.
            self.assertEqual(cards["name"], "362")
            self.assertEqual(len(cards["items"]), 1)
            card = cards["items"][0]["fields"]
            self.assertEqual(card["cahhdnicmbn"], result["guid"])
            self.assertEqual(card["mfllbndghhe"], 18)
            self.assertEqual(card["iofbjlaadfg"], items.item_definition("card_c_carp")[0])
            fish = card["peipahjmida"]["fields"]
            self.assertEqual(fish["mfllbndghhe"], 4)
            self.assertEqual(fish["odflendafcg"], result["guid"])
            self.assertEqual(fish["cahhdnicmbn"], row["fish_guid"])
            self.assertEqual(fish["gmafbfjkjpb"], "c.carp")
            self.assertEqual(fish["daknlhmlpbj"], 3000)
            self.assertAlmostEqual(fish["hkgndoipdlc"], .65)
            self.assertEqual(fish["jnbeeajgopa"], "worm_01")
            self.assertEqual(fish["dlfglmffeah"], "level_001_lake")
            self.assertEqual(fish["dgnoilmagpc"], catchtime.filetime(1700000000.125))
        dbutil.close_cached()
        second = self.profile()
        self.assertEqual([d["fields"]["cahhdnicmbn"] for d in first],
                         [d["fields"]["cahhdnicmbn"] for d in second])
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_duplicates_keep_history_and_display_only_players_choice(self):
        chosen = self.award(grams=1800)
        best = self.award(grams=3500)
        self.award(grams=3000)
        self.assertEqual(len(state.list_cards(self.uid)), 3)
        self.assertEqual(self.profile(), [])
        cardstorage.collect(self.uid, "tcdeck_carp", bytes(16), chosen["guid"])
        self.assertEqual(len(cardstorage.list_pending(self.uid)), 2)
        for deck in self.profile():
            cards = deck["fields"]["mjbciidhldo"]["items"]
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["fields"]["cahhdnicmbn"], chosen["guid"])

    def test_other_account_profile_has_only_its_own_cards(self):
        other = accounts.create("other-album", level=1)
        mine = self.award()
        self.assertEqual(self.profile(other), [])
        theirs = self.award(userid=other)
        self.assertNotEqual(mine["guid"], theirs["guid"])
        cardstorage.collect(other, "tcdeck_carp", bytes(16), theirs["guid"])
        self.assertTrue(self.profile(other))
        for deck in self.profile(other):
            for card in deck["fields"]["mjbciidhldo"]["items"]:
                self.assertEqual(card["fields"]["cahhdnicmbn"], theirs["guid"])

    def test_all_native_decks_accept_only_explicit_independent_card_instances(self):
        definitions = cardcollection.definitions()
        self.assertEqual(len(definitions["decks"]), 24)
        guids = set()
        with patch.object(carddrops._RANDOM, "random", return_value=0):
            for system_id, definition in definitions["decks"].items():
                for item_id in definition["cards"]:
                    with dbutil.write_transaction(state.conn()) as c:
                        reward = carddrops.award_catch(self.uid, uuid.uuid4().bytes,
                            definitions["cards"][item_id]["species"], 1234,
                            place="level_001_lake", connection=c, now=1700000000)
                    self.assertNotIn(reward["guid"], guids)
                    guids.add(reward["guid"])
                    cardstorage.collect(self.uid, system_id, bytes(16), reward["guid"])
        decks = self.profile()
        self.assertEqual(len(decks), 24)
        visible = set()
        for deck in decks:
            fields = deck["fields"]
            definition = next(d for d in definitions["decks"].values()
                              if d["definition_id"] == fields["iofbjlaadfg"])
            cards = fields["mjbciidhldo"]["items"]
            self.assertEqual({items.def_index_map()[c["fields"]["iofbjlaadfg"]] for c in cards},
                             set(definition["cards"]))
            for card in cards:
                self.assertEqual(card["fields"]["odflendafcg"], fields["cahhdnicmbn"])
                self.assertNotIn(card["fields"]["cahhdnicmbn"], visible)
                visible.add(card["fields"]["cahhdnicmbn"])
        self.assertEqual(visible, guids)
        self.assertEqual(cardstorage.list_pending(self.uid), [])

    def test_native_source_fish_roundtrips_and_excessive_nesting_is_rejected(self):
        # DTO600 inside fish is three Int32s; its old empty layout lost 12 bytes.
        raw = b"\x01\x58\x02\x00\x00" + struct.pack("<iii", 10, 20, 30)
        _, value, end = dtomodel.decode_value(self.lay, raw)
        self.assertEqual(end, len(raw))
        self.assertEqual(dtomodel.encode_value(self.lay, value), raw)
        nested = b"\x00"
        for _ in range(18):
            nested = b"\x03\x0231\x01\x00" + nested
        with self.assertRaises(dtomodel.DecodeError):
            dtomodel.decode_value(self.lay, nested)


if __name__ == "__main__":
    unittest.main()
