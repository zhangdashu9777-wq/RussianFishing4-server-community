"""House catalog DTOs must enable the same offer accepted by RPC 3/33."""

import copy
import os
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, stores, travel
from rf4server.templates import Templates
from rf4state import accounts, dbutil, travel as state


class HouseStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(accounts, "DB", os.path.join(self.temp.name, "account.db"))
        self.db_patch.start()
        self.userid = accounts.create("house-store")
        accounts.set_gold(self.userid, 50000)
        self.lay = dtomodel.Layouts()

    def tearDown(self):
        dbutil.close_cached()
        self.db_patch.stop()
        self.temp.cleanup()

    def decode_array(self, payload, name):
        kind, value, end = dtomodel.decode_value(self.lay, payload)
        self.assertEqual((kind, value["name"], end), ("arr", name, len(payload)))
        self.assertEqual(dtomodel.encode_value(self.lay, value), payload)
        return value["items"]

    def test_house_catalog_sends_real_definition_ids_and_gold_availability(self):
        # 2026-11-07 用户要求：库里家 28500 银币 / 59 金币。
        expected = (("housestore_003", "level_003_viiveri_lake_house", 5900, 2850000),
                    ("housestore_012", "level_012_north_sea_house", 18900, 4499800))
        for store_id, house_id, gold, silver in expected:
            with self.subTest(store_id=store_id):
                self.assertEqual(stores.resolve_key(store_id), store_id)
                rows = self.decode_array(stores.store_payload(store_id), "140")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["type"], 501)
                row = rows[0]["fields"]
                self.assertEqual((row["nhjofmmmngl"], row["hklkfdfoloi"],
                                  row["obcephkkfhi"], row["aihahcigili"]),
                                 (house_id, gold, silver, 1))
                self.assertEqual(stores.resolve_store(store_id), [(house_id, silver, gold, 1)])

    def test_catalog_and_sale_to_purchase_matches_client_ordinary_branch(self):
        sale_payload = stores.sale_payload()
        self.assertEqual(sale_payload, Templates().get_full("22/5"))
        sales = {obj["fields"]["nhjofmmmngl"]: obj["fields"]
                 for obj in self.decode_array(sale_payload, "149")}
        for store_id, (house_id, place, _index) in stores.HOUSE_STORES.items():
            catalog = self.decode_array(stores.store_payload(store_id), "140")[0]["fields"]
            sale = sales[house_id]
            self.assertGreater(catalog["hklkfdfoloi"], 0)
            self.assertGreater(catalog["aihahcigili"], 0)
            # Verified 0xda9b70 ordinary-profile path uses type560 +0x28.
            quote = sale["addjbfkdeoa"] if sale["dbmnmmnkinm"] > 0 else catalog["hklkfdfoloi"]
            result = travel.process_purchase(self.userid, "3/33", [house_id, quote, True])
            self.assertTrue(result["allowed"])
            self.assertEqual(result["charged"], quote)
            self.assertTrue(state.ownership(self.userid, place)["house"])
            # An account right does not consume a global stock unit.
            self.assertEqual(self.decode_array(stores.store_payload(store_id), "140")[0]
                             ["fields"]["aihahcigili"], 1)
        self.assertEqual(accounts.get_gold(self.userid), 50000 - 5900 - 9450)

    def test_house_cannot_use_inventory_purchase_path(self):
        for store_id, (house_id, _place, _index) in stores.HOUSE_STORES.items():
            self.assertIsNone(stores.purchase_row(store_id, house_id))
            with stores.purchase_stock(store_id, house_id, 1, gold=True) as reservation:
                self.assertIsNone(reservation)
        self.assertEqual(state.owned_places(self.userid), {})
        self.assertEqual(accounts.get_gold(self.userid), 50000)

    def test_unknown_house_store_never_falls_back_to_fishing_catalog(self):
        self.assertIsNone(stores.resolve_key("housestore_999"))
        with self.assertLogs("realtime", level="WARNING"):
            self.assertEqual(self.decode_array(stores.store_payload("housestore_999"), "140"), [])

    def test_unverified_definition_or_missing_price_does_not_create_offer(self):
        baseline = travel.load_rules()
        missing_price = {"gold": None, "silver_cents": None}
        for key, value in (("definition_index", 1), ("prices", missing_price)):
            rules = copy.deepcopy(baseline)
            if key == "prices":
                rules["houses"]["level_003_viiveri_lake_house"].update(value)
            else:
                rules["houses"]["level_003_viiveri_lake_house"][key] = value
            with self.subTest(field=key), patch.object(travel, "load_rules", return_value=rules):
                self.assertEqual(self.decode_array(stores.store_payload("housestore_003"), "140"), [])
                sales = self.decode_array(stores.sale_payload(), "149")
                self.assertNotIn("level_003_viiveri_lake_house",
                                 [row["fields"]["nhjofmmmngl"] for row in sales])


if __name__ == "__main__":
    unittest.main()
