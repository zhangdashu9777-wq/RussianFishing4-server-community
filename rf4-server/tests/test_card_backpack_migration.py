"""Legacy album/backpack grants become pending without reviving lost cards."""
import unittest
from unittest.mock import patch
import uuid

from rf4state import accounts, carddrops as state, cardstorage, dbutil, inventory
import test_card_collection_state as migration


class CardBackpackMigrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = migration.CardCollectionMigrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.uid = self.fixture.uid

    def album_only(self):
        fish, card = self.fixture.old_reward()
        c = state.conn()
        with c:
            c.execute("DELETE FROM player_card_states WHERE userid=? AND guid=?", (self.uid, card))
            c.execute("UPDATE catch_card_rolls SET storage='collection' WHERE userid=? AND fish_guid=?",
                      (self.uid, fish))
        return fish, card

    def reopen(self):
        dbutil.close_cached()
        return state.conn()

    def status(self, card, connection=None):
        c = state.conn() if connection is None else connection
        return dict(c.execute("SELECT * FROM player_card_states WHERE userid=? AND guid=?",
                              (self.uid, card)).fetchone())

    def assert_inactive(self, card, status, *, connection=None):
        c = state.conn() if connection is None else connection
        self.assertEqual(self.status(card, c)["state"], status)
        self.assertIsNone(cardstorage.get_instance(self.uid, card, connection=c))
        self.assertNotIn(card, {row["guid"] for row in cardstorage.list_pending(self.uid, c)})
        self.assertNotIn(card, {row["guid"] for row in cardstorage.list_album(self.uid, c)})

    def legacy_inventory(self, *, owned):
        fish, card = self.album_only()
        with state.conn() as c:
            c.execute("UPDATE catch_card_rolls SET storage='inventory' WHERE userid=? AND fish_guid=?",
                      (self.uid, fish))
            if owned:
                c.execute("""INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
                             SELECT userid,guid,item_id,0,1,acquired_at FROM player_fish_cards
                             WHERE userid=? AND guid=?""", (self.uid, card))
        return fish, card

    def test_album_only_upgrade_retains_guid_and_source_without_minting_on_reopen(self):
        fish, card = self.album_only()
        before = state.list_cards(self.uid)
        for _ in range(3):
            c = self.reopen()
            self.assertEqual(state.list_cards(self.uid), before)
            self.assertEqual(inventory.list_items(self.uid), [])
            rows = cardstorage.list_pending(self.uid)
            self.assertEqual([(r["guid"], r["item_id"]) for r in rows], [(card, "card_c_carp")])
            self.assertEqual(rows[0]["fish_guid"], fish)
            self.assertIsNone(rows[0]["deck_guid"])
            self.assertEqual(cardstorage.list_album(self.uid), [])
            self.assertEqual(cardstorage.list_decks(self.uid), [])
            self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                             "pending")

    def test_removed_backpack_card_does_not_respawn_from_permanent_history(self):
        fish, card = self.legacy_inventory(owned=False)
        before = state.list_cards(self.uid)
        for _ in range(2):
            c = self.reopen()
            self.assert_inactive(card, "unavailable", connection=c)
            self.assertEqual(self.status(card, c)["reason"], "legacy_inventory_missing")
            self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                             "inventory")
            self.assertIsNone(inventory.find_by_guid(self.uid, card))
            self.assertEqual(state.list_cards(self.uid), before)

    def test_missing_new_pending_state_is_not_reminted_from_history(self):
        fish, card = self.album_only()
        c = self.reopen()
        with c:
            c.execute("DELETE FROM player_card_states WHERE userid=? AND guid=?", (self.uid, card))
        c = self.reopen()
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(state.list_cards(self.uid)[0]["fish_guid"], fish)
        self.assert_inactive(card, "unavailable", connection=c)
        self.assertEqual(self.status(card, c)["reason"], "pending_state_missing")

    def test_preexisting_discard_tombstone_prevents_upgrade_resurrection(self):
        fish, card = self.album_only()
        inventory.discard_template(self.uid, card)
        c = self.reopen()
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                         "collection")
        self.assert_inactive(card, "unavailable", connection=c)
        self.assertEqual(self.status(card, c)["reason"], "legacy_discarded")
        c = self.reopen()
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assert_inactive(card, "unavailable", connection=c)
        self.assertEqual(state.list_cards(self.uid)[0]["fish_guid"], fish)

    def test_paid_guid_collision_is_not_overwritten_or_duplicated(self):
        fish, card = self.album_only()
        c = state.conn()
        with c:
            c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                      (self.uid, card, "card_beluga", 100, 1, 1700000010))
        c = self.reopen()
        self.assertEqual(inventory.find_by_guid(self.uid, card)["item_id"], "card_beluga")
        self.assertEqual(c.execute("SELECT count(*) FROM inventory WHERE userid=? AND guid=?", (self.uid, card)).fetchone()[0], 1)
        self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0], "collection")
        self.assert_inactive(card, "conflict", connection=c)
        self.assertEqual(self.status(card, c)["reason"], "inventory_ownership_conflict")
        self.reopen()
        self.assertEqual(inventory.find_by_guid(self.uid, card)["price"], 100)

    def test_same_item_paid_collision_is_not_misidentified_as_a_free_reward(self):
        fish, card = self.album_only()
        with state.conn() as c:
            c.execute("""INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
                         SELECT userid,guid,item_id,100,1,acquired_at FROM player_fish_cards
                         WHERE userid=? AND guid=?""", (self.uid, card))
        c = self.reopen()
        self.assert_inactive(card, "conflict", connection=c)
        owned = inventory.find_by_guid(self.uid, card)
        self.assertEqual((owned["item_id"], owned["price"], owned["count"]), ("card_c_carp", 100, 1))
        self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                         "collection")

    def test_proven_inventory_moves_only_exact_reward_and_preserves_source_and_wallet(self):
        fish, card = self.legacy_inventory(owned=True)
        unrelated = uuid.uuid4().bytes
        c = state.conn()
        with c:
            c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                      (self.uid, unrelated, "card_c_carp", 100, 1, 1700000000))
        provenance = state.list_cards(self.uid)
        money = accounts.get_money(self.uid)
        for _ in range(2):
            c = self.reopen()
            pending = cardstorage.list_pending(self.uid, c)
            self.assertEqual([(row["guid"], row["fish_guid"]) for row in pending], [(card, fish)])
            self.assertEqual(self.status(card, c)["reason"], "legacy_inventory")
            self.assertIsNone(inventory.find_by_guid(self.uid, card))
            self.assertEqual([row["guid"] for row in inventory.list_items(self.uid)], [unrelated])
            self.assertEqual(state.list_cards(self.uid), provenance)
            self.assertEqual(accounts.get_money(self.uid), money)
            self.assertEqual(cardstorage.list_decks(self.uid, c), [])

    def test_ambiguous_duplicate_inventory_guid_is_quarantined_without_deleting_either_row(self):
        fish, card = self.legacy_inventory(owned=True)
        with state.conn() as c:
            c.execute("""INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
                         SELECT userid,guid,item_id,price,count,bought_at FROM inventory
                         WHERE userid=? AND guid=?""", (self.uid, card))
        c = self.reopen()
        self.assert_inactive(card, "conflict", connection=c)
        self.assertEqual(c.execute("SELECT count(*) FROM inventory WHERE userid=? AND guid=?",
                                   (self.uid, card)).fetchone()[0], 2)
        self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                         "inventory")

    def test_receipt_mismatch_does_not_create_an_unproven_inventory_card(self):
        fish, card = self.album_only()
        with state.conn() as c:
            c.execute("UPDATE catch_card_rolls SET item_guid=? WHERE fish_guid=?", (b"x" * 16, fish))
        self.reopen()
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(state.list_cards(self.uid)[0]["guid"], card)
        self.assert_inactive(card, "conflict")
        self.assertEqual(self.status(card)["reason"], "unproven_reward")

    def test_sold_card_receipt_prevents_revival_even_if_ownership_marker_is_missing(self):
        fish, card = self.album_only()
        self.reopen()
        before = accounts.get_money(self.uid)
        sale = cardstorage.sell_cards(self.uid, [card], lambda row: 500, quoted_cents=500, now=1700000100)
        self.assertEqual(sale["paid_cents"], 500)
        provenance = state.list_cards(self.uid)
        c = self.reopen()
        self.assert_inactive(card, "sold", connection=c)
        # A surviving sale receipt wins even if an old/corrupt storage marker
        # again resembles an album-only grant. It cannot mint another card.
        with c:
            c.execute("DELETE FROM player_card_states WHERE userid=? AND guid=?", (self.uid, card))
            c.execute("UPDATE catch_card_rolls SET storage='collection' WHERE userid=? AND fish_guid=?",
                      (self.uid, fish))
        for _ in range(2):
            c = self.reopen()
            self.assert_inactive(card, "sold", connection=c)
            self.assertEqual(self.status(card, c)["reason"], "existing_sale_receipt")
            self.assertEqual(inventory.list_items(self.uid), [])
            self.assertEqual(state.list_cards(self.uid), provenance)
            self.assertEqual(accounts.get_money(self.uid), before + 500)
        replay = cardstorage.sell_cards(self.uid, [card], lambda row: self.fail("replay repriced"), quoted_cents=500)
        self.assertEqual(replay["paid_cents"], 0)

    def test_duplicate_species_legacy_cards_all_become_pending_without_automatic_decks(self):
        fish1, card1 = self.fixture.old_reward()
        fish2, card2 = self.fixture.old_reward()
        with state.conn() as c:
            c.execute("DELETE FROM player_card_states WHERE userid=?", (self.uid,))
            c.execute("UPDATE catch_card_rolls SET storage='collection' WHERE userid=?", (self.uid,))
        c = self.reopen()
        pending = cardstorage.list_pending(self.uid, c)
        self.assertEqual({(row["fish_guid"], row["guid"]) for row in pending}, {(fish1, card1), (fish2, card2)})
        self.assertEqual({row["item_id"] for row in pending}, {"card_c_carp"})
        self.assertEqual(cardstorage.list_decks(self.uid, c), [])
        self.assertEqual(cardstorage.list_album(self.uid, c), [])
        self.assertEqual(inventory.list_items(self.uid), [])

    def test_failed_backfill_rolls_back_inventory_and_migration_receipt(self):
        fish, card = self.album_only()
        insert = cardstorage._set_initial_state
        def fail(*args):
            insert(*args)
            raise RuntimeError("backfill failed")
        dbutil.close_cached()
        with patch.object(cardstorage, "_set_initial_state", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "backfill failed"):
                state.conn()
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        c = inventory.conn()
        self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0], "collection")
        self.assertIsNone(c.execute("SELECT 1 FROM player_card_states WHERE userid=? AND guid=?",
                                    (self.uid, card)).fetchone())
        self.reopen()
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(cardstorage.get_instance(self.uid, card)["item_id"], "card_c_carp")

    def test_failed_migration_restores_inventory_deleted_before_commit(self):
        fish, card = self.legacy_inventory(owned=True)
        migrate = cardstorage._migrate_pending

        def fail(c, mapper):
            self.assertEqual(migrate(c, mapper), 1)
            self.assertIsNone(c.execute("SELECT 1 FROM inventory WHERE userid=? AND guid=?",
                                       (self.uid, card)).fetchone())
            raise RuntimeError("migration post-write failure")

        dbutil.close_cached()
        with patch.object(cardstorage, "_migrate_pending", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "post-write failure"):
                state.conn()
        c = inventory.conn()
        self.assertIsNotNone(inventory.find_by_guid(self.uid, card))
        self.assertIsNone(c.execute("SELECT 1 FROM player_card_states WHERE userid=? AND guid=?",
                                    (self.uid, card)).fetchone())
        self.assertEqual(c.execute("SELECT storage FROM catch_card_rolls WHERE fish_guid=?", (fish,)).fetchone()[0],
                         "inventory")
        self.reopen()
        self.assertIsNone(inventory.find_by_guid(self.uid, card))
        self.assertEqual(cardstorage.get_instance(self.uid, card)["state"], "pending")


if __name__ == "__main__":
    unittest.main()
