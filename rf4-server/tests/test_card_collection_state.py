"""Same-fish album grants and conservative legacy migration in temporary DBs."""
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from rf4server import carddrops
from rf4state import accounts, carddrops as state, cardstorage, dbutil, inventory, playerrecords, progression


class CardCollectionMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-card-migration-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.patches.append(patch.object(module, "DB", self.db))
        for item in self.patches:
            item.start()
        self.uid = accounts.create("album-owner", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.other = accounts.create("other-album-owner", level=1)
        inventory.conn()
        self.c = progression.conn()
        with self.c:
            self.c.execute("""CREATE TABLE catch_card_rolls(
                userid INTEGER NOT NULL,fish_guid BLOB NOT NULL,grade INTEGER NOT NULL,
                tier TEXT NOT NULL,probability REAL NOT NULL,roll REAL NOT NULL,
                item_id TEXT,item_guid BLOB,awarded_at INTEGER NOT NULL,
                PRIMARY KEY(userid,fish_guid))""")

    def tearDown(self):
        dbutil.close_cached()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def old_reward(self, *, uid=None, species="c.carp", proof=True, price=0,
                   count=1, item_id="card_beluga", stamp=1700000000, bought_at=None):
        uid = self.uid if uid is None else uid
        fish, card = uuid.uuid4().bytes, uuid.uuid4().bytes
        with self.c:
            if proof:
                self.c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (uid, fish, species, 3000, 10, 10, 1, "{}", "level_001_lake", stamp))
            self.c.execute("INSERT INTO catch_card_rolls VALUES(?,?,?,?,?,?,?,?,?)",
                           (uid, fish, 4, "super", 1.0, .99, item_id, card, stamp))
            self.c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                           (uid, card, item_id, price, count, stamp if bought_at is None else bought_at))
        return fish, card

    def test_legacy_random_reward_becomes_actual_catch_card_exactly_once(self):
        fish, card = self.old_reward()
        purchased = uuid.uuid4().bytes
        with self.c:
            self.c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                           (self.uid, purchased, "card_beluga", 100, 1, 1700000000))
        before = accounts.get_by_userid(self.uid)["exp"]
        row = state.list_cards(self.uid)[0]
        self.assertEqual((row["fish_guid"], row["guid"], row["item_id"]), (fish, card, "card_c_carp"))
        self.assertEqual((row["species"], row["weight_g"], row["source"]),
                         ("c.carp", 3000, "legacy_catch_drop"))
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(cardstorage.get_instance(self.uid, card)["item_id"], "card_c_carp")
        self.assertIsNotNone(inventory.find_by_guid(self.uid, purchased))
        receipt = dict(state.conn().execute("SELECT * FROM catch_card_rolls").fetchone())
        self.assertEqual((receipt["item_id"], receipt["legacy_item_id"], receipt["storage"]),
                         ("card_c_carp", "card_beluga", "pending"))
        self.assertEqual((receipt["probability"], receipt["roll"]), (1.0, .99))
        dbutil.close_cached()
        self.assertEqual(state.list_cards(self.uid), [row])
        with dbutil.write_transaction(state.conn()) as c:
            never_draw = Mock(side_effect=AssertionError("legacy catch must not reroll"))
            replay = state.roll_once(self.uid, fish, never_draw, connection=c)
        never_draw.assert_not_called()
        self.assertFalse(replay["awarded"])
        self.assertEqual((replay["guid"], replay["item_id"]), (card, "card_c_carp"))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], before)

    def test_unproven_purchased_changed_or_unknown_rewards_are_not_removed(self):
        unchanged = [self.old_reward(proof=False), self.old_reward(price=100),
                     self.old_reward(count=2), self.old_reward(bought_at=1700000001),
                     self.old_reward(species="unknown-fish")]
        self.assertEqual(state.list_cards(self.uid), [])
        for fish, card in unchanged:
            self.assertIsNotNone(inventory.find_by_guid(self.uid, card))
            row = state.conn().execute("SELECT * FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()
            self.assertEqual(row["storage"], "inventory")

    def test_only_owned_ledger_guid_moves_and_collections_remain_account_scoped(self):
        fish1, card1 = self.old_reward()
        fish2, card2 = self.old_reward(uid=self.other, species="tench")
        cards1, cards2 = state.list_cards(self.uid), state.list_cards(self.other)
        self.assertEqual([(r["fish_guid"], r["guid"], r["item_id"]) for r in cards1],
                         [(fish1, card1, "card_c_carp")])
        self.assertEqual([(r["fish_guid"], r["guid"], r["item_id"]) for r in cards2],
                         [(fish2, card2, "card_tench")])

    def test_history_snapshot_preserves_fish_details_and_conflicts_are_not_guessed(self):
        fish, card = self.old_reward()
        conflict, unmoved = self.old_reward()
        with self.c:
            playerrecords._schema(self.c)
            for guid, species in ((fish, "c_carp"), (conflict, "tench")):
                self.c.execute("INSERT INTO catch_history("
                               "userid,guid,species,weight_g,length_m,grade,rarity,bait,"
                               "place,caught_at,xp,fishing_method,source) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (self.uid, guid, species, 3000, .61, 4, 2, "worm_01",
                                "level_001_lake", 1699999999.5, 10, "float", "test"))
        cards = state.list_cards(self.uid)
        self.assertEqual(len(cards), 1)
        row = cards[0]
        self.assertEqual((row["guid"], row["length_m"], row["rarity"], row["bait"], row["caught_at"]),
                         (card, .61, 2, "worm_01", 1699999999.5))
        self.assertIsNotNone(inventory.find_by_guid(self.uid, unmoved))

    def test_migration_failure_rolls_back_card_schema_receipt_and_inventory_together(self):
        fish, card = self.old_reward()
        original = state._insert_card
        def fail_after_insert(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("failed album migration")
        with patch.object(state, "_insert_card", side_effect=fail_after_insert):
            with self.assertRaisesRegex(RuntimeError, "failed album migration"):
                state.conn()
        self.assertIsNotNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(self.c.execute("SELECT item_id FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                         "card_beluga")
        self.assertEqual(len(state.list_cards(self.uid)), 1)
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(cardstorage.get_instance(self.uid, card)["item_id"], "card_c_carp")

    def test_new_reward_uses_snapshot_and_rolls_back_with_the_outer_catch(self):
        state.conn()
        fish = uuid.uuid4().bytes
        def on_award(c):
            reward = carddrops.award_catch(self.uid, fish, "c.carp", 3000,
                place="level_001_lake", connection=c, rng=Mock(random=Mock(return_value=.99)),
                length_m=.62, rarity=2, bait="worm_02", caught_at=1700000000.25)
            self.assertEqual(reward["storage"], "pending")
            self.assertEqual(len(state.list_cards(self.uid, c)), 1)
            raise RuntimeError("catch response could not encode")
        with self.assertRaisesRegex(RuntimeError, "catch response"):
            progression.award_catch(self.uid, fish, "c.carp", 3000,
                                    place="level_001_lake", on_award=on_award)
        self.assertEqual(state.list_cards(self.uid), [])
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(state.conn().execute("SELECT count(*) FROM catch_card_rolls").fetchone()[0], 0)
        self.assertEqual(self.c.execute("SELECT count(*) FROM catch_xp_awards").fetchone()[0], 0)

    def test_state_rejects_mismatched_species_card_without_any_write(self):
        state.conn()
        draw = lambda: {"item_id": "card_beluga", "species": "c.carp", "weight_g": 3000,
                        "grade": 4, "tier": "super", "probability": 1, "roll": 0}
        with self.assertRaisesRegex(ValueError, "must match"):
            with dbutil.write_transaction(state.conn()) as c:
                state.roll_once(self.uid, uuid.uuid4().bytes, draw, connection=c)
        self.assertEqual(state.list_cards(self.uid), [])
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_first_backpack_page_migrates_card_to_personal_storage(self):
        from rf4server import handlers, items
        fish, card = self.old_reward()
        session = handlers.PlayerSession("first-login", self.uid, "album-owner", 1)
        h = handlers.Handlers({"4/4": b"\x06\x00\x00", "4/5": items.PUSH_HEAD + b"\x00\x00"})
        self.assertIsNotNone(inventory.find_by_guid(self.uid, card))
        # No profile view, new catch, or state.conn() has run before the page.
        self.assertEqual(h._backpack_page(session), b"\x06\x00\x00")
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(cardstorage.get_instance(self.uid, card)["item_id"], "card_c_carp")
        self.assertEqual([(row["fish_guid"], row["item_id"]) for row in state.list_cards(self.uid)],
                         [(fish, "card_c_carp")])

    def test_details_before_page_deliver_corrected_legacy_reward(self):
        from rf4server import dtomodel, handlers, items
        fish, card = self.old_reward()
        session = handlers.PlayerSession("details-first", self.uid, "album-owner", 1)
        h = handlers.Handlers({"4/4": b"\x06\x00\x00", "4/5": items.PUSH_HEAD + b"\x00\x00"})
        request = b"\x02\x00\x0d" + struct.pack("<i", 18)
        request += b"\x06\x01\x00" + card + b"\x00"
        raw = h.handle("4/5", request, session)
        _, array, end = dtomodel.decode_value(items.layouts(), raw)
        self.assertEqual(end, len(raw))
        self.assertEqual(len(array["items"]), 1)
        fields = array["items"][0]["fields"]
        self.assertEqual(fields[dtomodel.FIELD_CONTAINER], 18)
        self.assertEqual(fields[dtomodel.FIELD_GUID], card)
        self.assertEqual(fields["peipahjmida"]["fields"][dtomodel.FIELD_GUID], fish)
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(state.list_cards(self.uid)[0]["fish_guid"], fish)


if __name__ == "__main__":
    unittest.main()
