"""Instance-scoped tour usage exemptions, using only temporary accounts."""

from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, dbutil, equipment, inventory, rigs, wear
from rf4state import fishing_tours as tours


class TourEquipmentAccessStateTests(unittest.TestCase):
    COPPER = "level_018_moskitnoe"
    SEA = "level_012_north_sea"
    PRESET = [{"slot": "rod", "item_id": "tour_test_rod", "count": 1},
              {"slot": "bait", "item_id": "tour_test_bait", "count": 30}]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-tour-access-state-")
        self.patches = ExitStack()
        db = str(Path(self.temp.name) / "accounts.db")
        for module in (accounts, equipment, inventory, rigs, wear):
            self.patches.enter_context(patch.object(module, "DB", db))
        self.userid = accounts.create("tour-access-user", level=1)
        self.other = accounts.create("tour-access-other", level=1)

    def tearDown(self):
        dbutil.close_cached()
        self.patches.close()
        self.temp.cleanup()

    def start(self, place=None, userid=None):
        place = self.COPPER if place is None else place
        userid = self.userid if userid is None else userid
        purchased = tours.purchase(userid, place, 0, "money", 7200, 100,
                                   asset_specs=self.PRESET)
        self.assertTrue(purchased["allowed"])
        result = tours.enter(userid, place, 1000)
        self.assertTrue(result["allowed"])
        return result

    @staticmethod
    def added_guids(result):
        return {bytes(row["guid"]) for row in result["added"]}

    def test_only_two_target_places_and_current_account_rental_instances(self):
        copper = self.start()
        sea = self.start(self.SEA)
        other_place = self.start("level_001_lake")
        other_account = self.start(userid=self.other)
        owned, _ = inventory.add_purchase(self.userid, self.PRESET[0]["item_id"])
        expected = self.added_guids(copper) | self.added_guids(sea)
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1000), expected)
        self.assertNotIn(owned, expected)
        self.assertTrue(expected.isdisjoint(self.added_guids(other_place)))
        self.assertTrue(expected.isdisjoint(self.added_guids(other_account)))
        self.assertEqual(tours.usage_exempt_guids(self.other, 1000),
                         self.added_guids(other_account))

    def test_pending_or_future_start_cannot_exempt_existing_assets(self):
        started = self.start()
        self.assertEqual(tours.usage_exempt_guids(self.userid, 999), set())
        with tours.conn() as c:
            c.execute("UPDATE fishing_tours SET started_at=NULL WHERE userid=?",
                      (self.userid,))
        self.assertTrue(all(inventory.find_by_guid(self.userid, guid) is not None
                            for guid in self.added_guids(started)))
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1000), set())

    def test_deadline_is_enforced_before_cleanup_and_owned_same_model_survives(self):
        started = self.start()
        guids = self.added_guids(started)
        owned, _ = inventory.add_purchase(self.userid, self.PRESET[0]["item_id"])
        self.assertEqual(tours.usage_exempt_guids(self.userid, 18999.999), guids)
        tours.tick(self.userid, 19000)
        self.assertEqual(tours.usage_exempt_guids(self.userid, 19000), set())
        self.assertTrue(all(inventory.find_by_guid(self.userid, guid) is not None
                            for guid in guids))
        removed = tours.expire(self.userid, 19000)
        self.assertEqual(set(removed["removed_guids"]), guids)
        self.assertEqual(tours.usage_exempt_guids(self.userid, 19000), set())
        self.assertIsNotNone(inventory.find_by_guid(self.userid, owned))

    def test_revoked_history_keeps_provenance_but_never_usage_exemption(self):
        started = self.start()
        guid = bytes(started["added"][0]["guid"])
        with tours.conn() as c:
            c.execute("UPDATE fishing_tour_assets SET revoked_at=? WHERE userid=? AND asset_guid=?",
                      (1050, self.userid, guid))
        self.assertTrue(tours.is_rental(self.userid, guid))
        self.assertIsNotNone(inventory.find_by_guid(self.userid, guid))
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100),
                         self.added_guids(started) - {guid})

    def test_old_grant_cannot_exempt_items_after_entitlement_changes(self):
        started = self.start()
        with tours.conn() as c:
            c.execute("UPDATE fishing_tours SET grant_id=? WHERE userid=? AND place=?",
                      ("new-grant-without-old-assets", self.userid, self.COPPER))
        self.assertTrue(all(tours.is_rental(self.userid, guid)
                            for guid in self.added_guids(started)))
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100), set())

    def test_split_children_inherit_and_merged_identity_loses_exemption(self):
        started = self.start()
        root = next(row["guid"] for row in started["added"] if row["slot"] == "bait")
        owned, _ = inventory.add_purchase(self.userid, self.PRESET[1]["item_id"],
                                          stackable=True, qty=20)
        child = inventory.split_one(self.userid, root)
        self.assertIsNotNone(child)
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100),
                         self.added_guids(started) | {child})
        self.assertNotIn(owned, tours.usage_exempt_guids(self.userid, 1100))
        self.assertEqual(inventory.merge_one(self.userid, child), root)
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100),
                         self.added_guids(started))
        self.assertTrue(tours.is_rental(self.userid, child))

    def test_refill_exempts_new_identity_without_reviving_old_or_extending_deadline(self):
        started = self.start()
        old = bytes(started["added"][0]["guid"])
        inventory.consume(self.userid, old)
        replaced = tours.replace_missing(self.userid, self.COPPER, 1100)
        self.assertEqual(len(replaced["added"]), 1)
        new = bytes(replaced["added"][0]["guid"])
        self.assertNotEqual(new, old)
        self.assertTrue(tours.is_rental(self.userid, old))
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100),
                         (self.added_guids(started) - {old}) | {new})
        self.assertEqual(tours.get_entitlement(self.userid, self.COPPER, 1100)["expires_at"],
                         started["expires_at"])
        tours.tick(self.userid, 19000)
        self.assertEqual(tours.usage_exempt_guids(self.userid, 19000), set())

    def test_inventory_missing_zero_count_and_model_mismatch_are_denied(self):
        self.start()
        sea = self.start(self.SEA)
        rows = tours.asset_rows(self.userid, self.COPPER)
        missing, empty = (bytes(row["asset_guid"]) for row in rows)
        mismatch = bytes(sea["added"][0]["guid"])
        with tours.conn() as c:
            c.execute("DELETE FROM inventory WHERE userid=? AND guid=?", (self.userid, missing))
            c.execute("UPDATE inventory SET count=0 WHERE userid=? AND guid=?", (self.userid, empty))
            c.execute("UPDATE inventory SET item_id='different_model' WHERE userid=? AND guid=?",
                      (self.userid, mismatch))
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100),
                         self.added_guids(sea) - {mismatch})

    def test_reconnect_preserves_identity_and_deadline(self):
        started = self.start(self.SEA)
        dbutil.close_cached()
        with patch("rf4state.fishing_tours.time.time", return_value=1100):
            self.assertEqual(tours.usage_exempt_guids(self.userid), self.added_guids(started))
        tours.tick(self.userid, 19000)
        with patch("rf4state.fishing_tours.time.time", return_value=19000):
            self.assertEqual(tours.usage_exempt_guids(self.userid), set())

    def test_query_keeps_callers_transaction_open(self):
        started = self.start()
        c = tours.conn()
        with self.assertRaisesRegex(RuntimeError, "rollback fixture"):
            with dbutil.write_transaction(c):
                c.execute("UPDATE fishing_tour_assets SET revoked_at=1050 WHERE userid=?",
                          (self.userid,))
                self.assertEqual(tours.usage_exempt_guids(self.userid, 1100), set())
                self.assertTrue(c.in_transaction)
                raise RuntimeError("rollback fixture")
        self.assertEqual(tours.usage_exempt_guids(self.userid, 1100),
                         self.added_guids(started))


if __name__ == "__main__":
    unittest.main()
