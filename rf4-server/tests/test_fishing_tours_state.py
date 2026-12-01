"""Tour accounting and rented equipment use isolated temporary databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, dbutil, equipment, inventory, places, rigs, travel, wear
from rf4state import fishing_tours as tours


class FishingTourStateTests(unittest.TestCase):
    PLACE = "level_012_north_sea"
    TICKET = "tour_norw_sea_120"
    PRESET = [{"slot": "rod", "item_id": "rental_rod"},
              {"slot": "bait", "item_id": "same_bait", "count": 30}]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patches = ExitStack()
        path = os.path.join(self.temp.name, "accounts.db")
        for module in (accounts, equipment, inventory, places, rigs, wear):
            self.patches.enter_context(patch.object(module, "DB", path))
        self.userid = accounts.create("tour-user", level=2)
        from tests.legacyfixture import legacy_start
        legacy_start(self.userid)
        self.other = accounts.create("other-user", level=2)
        accounts.set_money(self.userid, 1_000_000)
        accounts.set_gold(self.userid, 1000)

    def tearDown(self):
        dbutil.close_cached()
        self.patches.close()
        self.temp.cleanup()

    def buy(self, *, now=100, request_id=None, price=139500, currency="money"):
        return tours.purchase(self.userid, self.PLACE, price, currency, 7200, now,
                              asset_specs=self.PRESET, request_id=request_id)

    def start(self, now=1000):
        self.buy()
        return tours.enter(self.userid, self.PLACE, now)

    def test_pending_does_not_expire_or_deliver_equipment(self):
        bought = self.buy()
        self.assertEqual(bought["charged"], 139500)
        self.assertEqual(bought["purchase_count"], 1)
        self.assertEqual(bought["source"], "purchase")
        pending = tours.active(self.userid, self.PLACE, 100_000_000)
        self.assertEqual((pending["status"], pending["remaining_game_minutes"]), ("pending", 7200))
        self.assertIsNone(pending["started_at"])
        self.assertEqual(inventory.list_items(self.userid), [])
        self.assertEqual(tours.list_entitlements(self.other, 1000), [])

    def test_activation_and_exact_five_hour_boundary_survive_reconnect(self):
        started = self.start()
        self.assertEqual((started["started_at"], started["expires_at"]), (1000, 19000))
        self.assertEqual(len(started["added"]), 2)
        dbutil.close_cached()
        tours.tick(self.userid, 1060)
        again = tours.enter(self.userid, self.PLACE, 1060)
        self.assertEqual(again["remaining_game_minutes"], 7176)
        # 重连进图同样重置装备：数量不变，但实例是新的。
        self.assertEqual(len(again["added"]), 2)
        self.assertEqual(again["expires_at"], 19000)
        tours.tick(self.userid, 18999.9)
        self.assertTrue(tours.active(self.userid, self.PLACE, 18999.9))
        tours.tick(self.userid, 19000)
        self.assertIsNone(tours.active(self.userid, self.PLACE, 19000))
        self.assertEqual(tours.list_entitlements(self.userid, 19000), [])
        self.assertEqual(tours.list_entitlements(self.userid, 19000, True)[0]["status"], "expired")

    def test_extensions_charge_three_times_and_transport_retries_do_not(self):
        first = self.buy(request_id="session:1")
        retry = self.buy(request_id="session:1")
        self.assertEqual((retry["reason"], retry["charged"], retry["purchase_count"]),
                         ("already_purchased", 0, 1))
        mismatch = self.buy(request_id="session:1", price=1)
        self.assertEqual(mismatch["reason"], "request_mismatch")
        second = self.buy(request_id="session:2")
        self.assertEqual(second["duration_game_minutes"], 14400)
        started = tours.enter(self.userid, self.PLACE, 1000)
        third = self.buy(now=2000, request_id="session:3", price=95, currency="gold")
        self.assertEqual(third["expires_at"], started["expires_at"] + 18000)
        self.assertEqual(third["purchase_count"], 3)
        self.assertEqual(len(tours.asset_rows(self.userid, self.PLACE)), 2)
        limit = self.buy(now=3000, request_id="session:4")
        self.assertEqual((limit["allowed"], limit["reason"]), (False, "limit_exceeded"))
        self.assertEqual(accounts.get_money(self.userid), 1_000_000 - first["charged"] * 2)
        self.assertEqual(accounts.get_gold(self.userid), 905)
        self.assertEqual(self.buy(now=100000, request_id="session:4")["reason"], "limit_exceeded")

    def test_concurrent_unique_purchases_respect_count_and_shared_retries(self):
        def purchase(request):
            try:
                return tours.purchase(self.userid, self.PLACE, 1, "money", 7200, 100,
                                      request_id=request)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(purchase, ["same"] * 4))
        self.assertEqual(sum(v["charged"] for v in values), 1)
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(purchase, ["new1", "new2", "new3", "new4"]))
        self.assertEqual(sum(v["charged"] for v in values), 2)
        self.assertEqual(tours.get_entitlement(self.userid, self.PLACE, 100)["purchase_count"], 3)

    def test_failed_purchase_and_bad_inputs_do_not_change_wallet_or_rights(self):
        before = accounts.get_money(self.userid)
        result = self.buy(price=before+1)
        self.assertEqual(result["reason"], "insufficient_funds")
        self.assertIsNone(tours.active(self.userid, self.PLACE, 100))
        self.assertEqual(accounts.get_money(self.userid), before)
        for price in (True, -1, 1.5):
            with self.assertRaises(ValueError):
                self.buy(price=price)
        with self.assertRaises(ValueError):
            self.buy(currency="forged")
        with self.assertRaises(ValueError):
            tours.purchase(self.userid, self.PLACE, 1, "money", 0, 100)
        missing = tours.purchase(999999, self.PLACE, 0, "money", 7200, 100)
        self.assertEqual(missing["reason"], "account_missing")

    def test_coupon_checks_owner_and_definition_and_replay_cannot_regrant(self):
        guid, _ = inventory.add_purchase(self.userid, self.TICKET, stackable=False)
        wrong = tours.redeem(self.other, guid, self.PLACE, 7200, self.TICKET, 100)
        self.assertEqual(wrong["reason"], "ticket_missing")
        wrong = tours.redeem(self.userid, guid, self.PLACE, 7200, "tour_mednoe_120", 100)
        self.assertEqual(wrong["reason"], "ticket_mismatch")
        before = accounts.get_money(self.userid)
        result = tours.redeem(self.userid, guid, self.PLACE, 7200, self.TICKET, 100,
                              asset_specs=self.PRESET)
        self.assertEqual((result["source"], result["purchase_count"]), ("coupon", 0))
        self.assertTrue(result["ticket_consumed"])
        self.assertIsNone(inventory.find_by_guid(self.userid, guid))
        tours.enter(self.userid, self.PLACE, 1000)
        tours.tick(self.userid, 19000)
        replay = tours.redeem(self.userid, guid, self.PLACE, 7200, self.TICKET, 100000)
        self.assertEqual(replay["reason"], "already_redeemed")
        self.assertIsNone(tours.active(self.userid, self.PLACE, 100000))
        self.assertEqual(accounts.get_money(self.userid), before)

    def test_coupon_extends_current_time_once_without_paid_purchase_count(self):
        self.buy()
        tours.enter(self.userid, self.PLACE, 1000)
        guid, _ = inventory.add_purchase(self.userid, self.TICKET, stackable=False)
        result = tours.redeem(self.userid, guid, self.PLACE, 7200, self.TICKET, 1100)
        self.assertEqual(result["reason"], "redeemed")
        self.assertIsNone(inventory.find_by_guid(self.userid, guid))
        self.assertTrue(result["ticket_consumed"])
        self.assertEqual((result["purchase_count"], result["expires_at"]), (1, 37000))
        replay = tours.redeem(self.userid, guid, self.PLACE, 7200, self.TICKET, 1200)
        self.assertEqual(replay["expires_at"], 37000)

    def test_expiration_removes_only_leases_and_unlinks_owned_gear(self):
        result = self.start()
        assets = {a["slot"]: a["guid"] for a in result["added"]}
        owned, _ = inventory.add_purchase(self.userid, "same_bait", qty=5, stackable=True)
        owned_rod, _ = inventory.add_purchase(self.userid, "owned_rod")
        other, _ = inventory.add_purchase(self.other, "same_bait", qty=7, stackable=True)
        rigs.save(self.userid, owned_rod, {"comps": [[12, assets["bait"], 1], [12, owned, 2]],
                                           "line": assets["bait"]})
        rigs.save(self.userid, assets["rod"], {"comps": [[12, owned, 1]]})
        equipment.set_slot(self.userid, 4, assets["rod"])
        equipment.remember_rod(self.userid, assets["rod"])
        inventory.set_strength(self.userid, assets["rod"], 42)
        wear.set_broken(self.userid, assets["rod"], "rod.blank", True)
        tours.tick(self.userid, 19000)
        removed = tours.expire(self.userid, 19000)
        self.assertEqual(set(removed["removed_guids"]), set(assets.values()))
        self.assertEqual(removed["changed_rods"], [owned_rod])
        self.assertEqual(inventory.find_by_guid(self.userid, owned)["count"], 5)
        self.assertEqual(inventory.find_by_guid(self.other, other)["count"], 7)
        self.assertEqual(rigs.load(self.userid, owned_rod)["comps"], [[12, owned, 2]])
        self.assertIsNone(rigs.load(self.userid, owned_rod)["line"])
        self.assertIsNone(rigs.load(self.userid, assets["rod"]))
        self.assertIsNone(equipment.load_all(self.userid)[4])
        self.assertIsNone(equipment.last_rod(self.userid))
        self.assertTrue(tours.is_rental(self.userid, assets["rod"]))
        self.assertEqual(tours.expire(self.userid, 19001)["removed_guids"], [])
        with self.assertRaises(ValueError):
            inventory.restore_item(self.userid, assets["rod"], "rental_rod")

    def test_replacement_is_scoped_to_missing_or_broken_and_never_extends_time(self):
        assets = {a["slot"]: a["guid"] for a in self.start()["added"]}
        wear.set_broken(self.userid, assets["rod"], "rod.blank", True)
        inventory.try_consume(self.userid, assets["bait"], 30)
        replacement = tours.replace_missing(self.userid, self.PLACE, 1100)
        self.assertEqual(len(replacement["added"]), 2)
        self.assertEqual(set(replacement["removed_guids"]), set(assets.values()))
        self.assertEqual(tours.get_entitlement(self.userid, self.PLACE, 1100)["expires_at"], 19000)
        self.assertEqual(tours.replace_missing(self.userid, self.PLACE, 1101)["added"], [])
        self.assertFalse(tours.replace_missing(self.other, self.PLACE, 1100)["allowed"])
        tours.tick(self.userid, 19000)
        self.assertFalse(tours.replace_missing(self.userid, self.PLACE, 19000)["allowed"])

    def test_unreadable_legacy_rig_cannot_keep_expired_rentals_alive(self):
        assets = self.start()["added"]
        owned_rod, _ = inventory.add_purchase(self.userid, "owned_rod")
        with dbutil.write_transaction(tours.conn()) as c:
            c.execute("""INSERT INTO rod_rigs(userid,rod_guid,comps,extra,at)
                         VALUES(?,?,?,'{}',0)""", (self.userid, owned_rod, "bad old JSON"))
        tours.tick(self.userid, 19000)
        result = tours.expire(self.userid, 19000)
        self.assertEqual(set(result["removed_guids"]), {a["guid"] for a in assets})
        self.assertIsNotNone(inventory.find_by_guid(self.userid, owned_rod))

    def test_owned_stacks_never_mix_and_split_lease_returns_to_its_root(self):
        assets = {a["slot"]: a["guid"] for a in self.start()["added"]}
        root = assets["bait"]
        owned, _ = inventory.add_purchase(self.userid, "same_bait", qty=10, stackable=True)
        self.assertNotEqual(owned, root)
        inventory.add_stacked(self.userid, "same_bait", 5, 60)
        self.assertEqual(inventory.find_by_guid(self.userid, root)["count"], 30)
        self.assertEqual(inventory.find_by_guid(self.userid, owned)["count"], 15)
        split = inventory.split_one(self.userid, root)
        self.assertTrue(tours.is_rental(self.userid, split))
        self.assertEqual(inventory.merge_one(self.userid, split), root)
        self.assertEqual(inventory.find_by_guid(self.userid, root)["count"], 30)
        self.assertEqual(inventory.find_by_guid(self.userid, owned)["count"], 15)
        tours.tick(self.userid, 19000)
        tours.expire(self.userid, 19000)
        self.assertIsNotNone(inventory.find_by_guid(self.userid, owned))
        self.assertIsNone(inventory.find_by_guid(self.userid, split))

    def test_refill_preserves_healthy_split_parts_on_other_rods(self):
        root = {a["slot"]: a["guid"] for a in self.start()["added"]}["bait"]
        left = inventory.split_one(self.userid, root)
        right = inventory.split_one(self.userid, root)
        left_rod, _ = inventory.add_purchase(self.userid, "owned_rod_left")
        right_rod, _ = inventory.add_purchase(self.userid, "owned_rod_right")
        rigs.save(self.userid, left_rod, {"comps": [[20, left, 1]]})
        rigs.save(self.userid, right_rod, {"comps": [[20, right, 1]]})
        inventory.try_consume(self.userid, root, 28)
        result = tours.replace_missing(self.userid, self.PLACE, 1100)
        self.assertEqual(len(result["added"]), 1)
        self.assertEqual(result["added"][0]["count"], 28)
        self.assertEqual(result["removed_guids"], [root])
        self.assertEqual(result["changed_rods"], [])
        self.assertEqual(rigs.load(self.userid, left_rod)["comps"], [[20, left, 1]])
        self.assertEqual(rigs.load(self.userid, right_rod)["comps"], [[20, right, 1]])
        self.assertIsNotNone(inventory.find_by_guid(self.userid, left))
        self.assertIsNotNone(inventory.find_by_guid(self.userid, right))
        self.assertEqual(sum(r["count"] for r in inventory.list_items(self.userid)
                             if r["item_id"] == "same_bait"), 30)
        # Refilling again uses the original quota, not the previous refill's 28.
        inventory.try_consume(self.userid, result["added"][0]["guid"], 28)
        again = tours.replace_missing(self.userid, self.PLACE, 1102)
        self.assertEqual(again["added"][0]["count"], 28)

    def test_refill_cleans_only_broken_or_missing_split_children(self):
        root = {a["slot"]: a["guid"] for a in self.start()["added"]}["bait"]
        healthy, broken, missing = [inventory.split_one(self.userid, root) for _ in range(3)]
        rod, _ = inventory.add_purchase(self.userid, "owned_rod")
        rigs.save(self.userid, rod, {"comps": [[20, healthy, 1], [20, broken, 2], [20, missing, 3]]})
        wear.set_broken(self.userid, broken, "hook", True)
        inventory.try_consume(self.userid, missing, 1)
        inventory.try_consume(self.userid, root, 27)
        result = tours.replace_missing(self.userid, self.PLACE, 1100)
        self.assertEqual(result["added"][0]["count"], 29)
        self.assertEqual(set(result["removed_guids"]), {root, broken, missing})
        self.assertEqual(rigs.load(self.userid, rod)["comps"], [[20, healthy, 1]])
        self.assertIsNotNone(inventory.find_by_guid(self.userid, healthy))
        self.assertIsNone(inventory.find_by_guid(self.userid, broken))

    def test_all_quantity_in_descendants_keeps_empty_refill_slot_until_consumption(self):
        root = {a["slot"]: a["guid"] for a in self.start()["added"]}["bait"]
        child = inventory.split_one(self.userid, root)
        # Represent a legacy transfer of the entire stack into its tracked child.
        inventory.set_count(self.userid, child, 30)
        inventory.try_consume(self.userid, root, 29)
        rod, _ = inventory.add_purchase(self.userid, "owned_rod")
        rigs.save(self.userid, rod, {"comps": [[20, child, 1]]})
        result = tours.replace_missing(self.userid, self.PLACE, 1100)
        self.assertEqual(result["added"], [])
        self.assertEqual(result["removed_guids"], [])
        self.assertIn(root, tours.rental_guids(self.userid, include_revoked=False))
        self.assertEqual(rigs.load(self.userid, rod)["comps"], [[20, child, 1]])
        inventory.try_consume(self.userid, child, 3)
        later = tours.replace_missing(self.userid, self.PLACE, 1101)
        self.assertEqual(later["added"][0]["count"], 3)
        self.assertEqual(rigs.load(self.userid, rod)["comps"], [[20, child, 1]])
        self.assertEqual(sum(r["count"] for r in inventory.list_items(self.userid)
                             if r["item_id"] == "same_bait"), 30)

    def test_travel_activation_fee_and_assets_are_one_transaction(self):
        self.buy()
        c = travel.conn()
        c.execute("""CREATE TRIGGER reject_tour_entry BEFORE INSERT ON last_place
            BEGIN SELECT RAISE(ABORT,'offline failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            travel.enter(self.userid, self.PLACE, 100000, 1000)
        self.assertEqual(tours.get_entitlement(self.userid, self.PLACE, 1000)["status"], "pending")
        self.assertEqual(inventory.list_items(self.userid), [])
        self.assertIsNone(places.load(self.userid))
        c.execute("DROP TRIGGER reject_tour_entry")
        before = accounts.get_money(self.userid)
        result = travel.enter(self.userid, self.PLACE, 100000, 1000)
        self.assertEqual((result["reason"], result["charged"]), ("tour", 0))
        self.assertEqual(len(result["tour"]["added"]), 2)
        self.assertEqual(places.load(self.userid), self.PLACE)
        self.assertEqual(accounts.get_money(self.userid), before)
        travel.enter(self.userid, "ordinary", 123, 1100)
        tours.tick(self.userid, 1200)
        self.assertEqual(tours.get_entitlement(self.userid, self.PLACE, 1200)["remaining_game_minutes"], 7120)
        self.assertEqual(accounts.get_money(self.userid), before-123)

    def test_pending_tour_also_activates_when_already_on_that_map(self):
        travel.enter(self.userid, self.PLACE, 0, 10)
        self.buy()
        result = travel.enter(self.userid, self.PLACE, 100000, 1000)
        self.assertEqual(result["reason"], "same_place")
        self.assertEqual(result["tour"]["status"], "active")
        self.assertEqual(len(result["tour"]["added"]), 2)

    def test_caller_transaction_rollback_removes_both_lease_and_inventory(self):
        self.buy()
        c = tours.conn()
        with self.assertRaises(RuntimeError):
            with dbutil.write_transaction(c):
                tours.enter_in_transaction(c, self.userid, self.PLACE, 1000)
                raise RuntimeError("forced rollback")
        self.assertEqual(tours.asset_rows(self.userid, self.PLACE), [])
        self.assertEqual(inventory.list_items(self.userid), [])
        self.assertEqual(tours.get_entitlement(self.userid, self.PLACE, 1000)["status"], "pending")

    def test_reentry_same_place_resets_instances_and_wear(self):
        """每次进图都把租赁装备重置成初始状态（新实例、满耐久、满数量）。"""
        self.start()
        first = {row["slot"]: bytes(row["asset_guid"])
                 for row in tours.asset_rows(self.userid, self.PLACE)}
        wear.tick(self.userid, first["rod"], "rod.rings", 300.0)
        inventory.try_consume(self.userid, first["bait"], 5)
        again = tours.enter(self.userid, self.PLACE, 1060)
        self.assertEqual(again["reason"], "already_active")
        second = {row["slot"]: bytes(row["asset_guid"])
                  for row in tours.asset_rows(self.userid, self.PLACE)}
        self.assertEqual(set(second), set(first))
        self.assertTrue(all(second[slot] != first[slot] for slot in first))
        self.assertEqual({row["slot"] for row in again["added"]},
                         {spec["slot"] for spec in self.PRESET})
        self.assertEqual(inventory.find_by_guid(self.userid, second["bait"])["count"], 30)
        self.assertEqual(wear.snapshot(self.userid, second["rod"]), {})
        self.assertEqual(wear.snapshot(self.userid, first["rod"]), {})

    def test_leaving_map_reclaims_and_return_resets_instances(self):
        """离图收回；回图配发全新实例，耐久/数量/钓组回到初始状态。"""
        self.buy()
        travel.enter(self.userid, self.PLACE, 0, 1000)
        rows = tours.asset_rows(self.userid, self.PLACE)
        first = {bytes(row["asset_guid"]) for row in rows}
        rod = next(bytes(row["asset_guid"]) for row in rows if row["slot"] == "rod")
        bait = next(bytes(row["asset_guid"]) for row in rows if row["slot"] == "bait")
        wear.tick(self.userid, rod, "rod.rings", 300.0)
        rigs.save(self.userid, rod, {"comps": [[12, bait, 1]]})
        equipment.set_slot(self.userid, 4, rod)
        equipment.remember_rod(self.userid, rod)
        inventory.try_consume(self.userid, bait, 5)
        moved = travel.enter(self.userid, "level_001_lake", 0, 1100)
        self.assertTrue(moved["allowed"])
        self.assertEqual(set(moved["tour_reclaim"]["removed_guids"]), first)
        self.assertTrue(all(inventory.find_by_guid(self.userid, guid) is None for guid in first))
        self.assertIsNone(equipment.load_all(self.userid)[4])
        self.assertIsNone(equipment.last_rod(self.userid))
        self.assertEqual(wear.snapshot(self.userid, rod), {})
        self.assertIsNone(rigs.load(self.userid, rod))
        back = travel.enter(self.userid, self.PLACE, 0, 1200)
        self.assertTrue(back["allowed"])
        fresh_rows = tours.asset_rows(self.userid, self.PLACE)
        fresh = {bytes(row["asset_guid"]) for row in fresh_rows}
        self.assertEqual(len(fresh), len(first))
        self.assertTrue(fresh.isdisjoint(first))
        self.assertTrue(all(inventory.find_by_guid(self.userid, guid) is not None
                            for guid in fresh))
        fresh_bait = next(bytes(row["asset_guid"]) for row in fresh_rows if row["slot"] == "bait")
        fresh_rod = next(bytes(row["asset_guid"]) for row in fresh_rows if row["slot"] == "rod")
        self.assertEqual(inventory.find_by_guid(self.userid, fresh_bait)["count"], 30)
        self.assertEqual(wear.snapshot(self.userid, fresh_rod), {})

    def test_offline_time_does_not_consume_the_tour(self):
        """下线期间暂停计时：只有会话内的 ``tick`` 会消耗剩余时间。"""
        self.start()
        # 模拟离线一天：墙钟前进但没有任何 tick，剩余仍是完整时长。
        self.assertEqual(tours.get_entitlement(
            self.userid, self.PLACE, 1000 + 86400)["remaining_game_minutes"], 7200)
        # 重新上线只把锚点推到现在，离线时间不计入。
        tours.begin_session(self.userid, 1000 + 86400)
        tours.tick(self.userid, 1000 + 86400 + 60)
        self.assertEqual(tours.get_entitlement(
            self.userid, self.PLACE, 1000 + 86400 + 60)["remaining_game_minutes"], 7176)
        # 再离线一天：剩余保持 7176。
        self.assertEqual(tours.get_entitlement(
            self.userid, self.PLACE, 1000 + 86400 * 2)["remaining_game_minutes"], 7176)

    def test_rental_line_is_delivered_at_factory_length(self):
        """类别 11 的数量字段是长度：租赁编织线必须按出厂米数配发。"""
        preset = [{"slot": "line", "item_id": "braid_40901", "count": 1}]
        tours.purchase(self.userid, self.PLACE, 139500, "money", 7200, 100,
                       asset_specs=preset)
        added = tours.enter(self.userid, self.PLACE, 1000)["added"]
        self.assertEqual([row["count"] for row in added], [1200])
        self.assertEqual(inventory.find_by_guid(self.userid, added[0]["guid"])["count"], 1200)
        self.assertEqual(tours.asset_rows(self.userid, self.PLACE)[0]["count"], 1200)


if __name__ == "__main__":
    unittest.main()
