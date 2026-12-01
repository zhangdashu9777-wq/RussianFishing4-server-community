"""Real captured house offers and their server-side accounting contract."""

import os
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, travel
from rf4server.templates import Templates
from rf4state import accounts, dbutil, travel as state


class VerifiedTravelPriceTests(unittest.TestCase):
    # viiveri 的官服抓包原价为 14800（148 金币），2026-11-07 用户按本地
    # 配置把原价与折扣价统一为 5900（59 金币）；north_sea 保留抓包双价。
    HOUSES = (
        ("level_003_viiveri_lake_house", 5900, 5900, 1450),
        ("level_012_north_sea_house", 18900, 9450, 4700),
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(accounts, "DB", os.path.join(self.temp.name, "account.db"))
        self.db_patch.start()
        self.userid = accounts.create("verified-travel")
        accounts.set_gold(self.userid, 50000)
        self.rules = travel.load_rules()

    def tearDown(self):
        dbutil.close_cached()
        self.db_patch.stop()
        self.temp.cleanup()

    def test_ordinary_offers_debit_the_two_actual_prices_once(self):
        for house_id, base, ordinary, premium in self.HOUSES:
            with self.subTest(house_id=house_id):
                rec = self.rules["houses"][house_id]
                self.assertEqual((rec["gold"], rec["gold_sale"], rec["gold_premium_sale"]),
                                 (base, ordinary, premium))
                result = travel.process_purchase(self.userid, "3/33", [house_id, ordinary, True])
                self.assertTrue(result["allowed"])
                self.assertEqual(result["charged"], ordinary)
                self.assertTrue(state.ownership(self.userid, rec["place"])["house"])
                replay = travel.process_purchase(self.userid, "3/33", [house_id, ordinary, True])
                self.assertEqual(replay["charged"], 0)
        self.assertEqual(accounts.get_gold(self.userid), 50000 - 5900 - 9450)

    def test_forged_base_and_premium_quotes_do_not_buy_for_ordinary_profile(self):
        for house_id, base, ordinary, premium in self.HOUSES:
            # 原价与折扣价统一后（viiveri 5900）base == ordinary，不能再当
            # 伪造报价；去重并排除实际售价，其余报价都必须被拒绝。
            forged = sorted({0, 1, ordinary - 1, ordinary + 1, base, premium} - {ordinary})
            for quote in forged:
                with self.subTest(house_id=house_id, quote=quote):
                    result = travel.process_purchase(self.userid, "3/33", [house_id, quote, True])
                    self.assertEqual(result["reason"], "price_mismatch")
                    self.assertEqual(result["charged"], 0)
        self.assertEqual(accounts.get_gold(self.userid), 50000)
        self.assertEqual(state.owned_places(self.userid), {})

    def test_missing_silver_price_is_not_free(self):
        # viiveri / north_sea 已补银币价，改用仍只有金币或完全无价的房屋
        # 验证「银币价缺失不能白拿」。
        for house_id in ("level_001_lake_house",):
            for quote in (0, 5900):
                result = travel.process_purchase(self.userid, "3/33", [house_id, quote, False])
                self.assertEqual(result["reason"], "price_unavailable")
        self.assertEqual(accounts.get_money(self.userid), 5000)
        self.assertEqual(state.owned_places(self.userid), {})

    def test_offer_fields_match_captured_sale_and_current_profile_branch(self):
        templates = Templates()
        lay = dtomodel.Layouts()
        _kind, value, _end = dtomodel.decode_value(lay, templates.get_full("22/5"))
        sales = {obj["fields"]["nhjofmmmngl"]: obj["fields"] for obj in value["items"]}
        for house_id, _base, ordinary, premium in self.HOUSES:
            self.assertEqual(sales[house_id]["addjbfkdeoa"], ordinary)
            self.assertEqual(sales[house_id]["kepdkhgajcd"], premium)
        # The generic DTO parser does not understand two profile str16 fields;
        # use the verified profile scanner rather than its shifted offsets.
        for profile in (templates.get("3/1"), templates.get_full("3/1")):
            pos = 5
            for field in lay.get(travel.PROFILE_TYPE)["fields"]:
                end = travel._skip_field(lay, travel.PROFILE_TYPE, field, profile, pos)
                if field["name"] in ("fpfbjmehfoe", "lgjnnipnlej"):
                    self.assertEqual(int.from_bytes(profile[pos:end], "little"), 0)
                pos = end
            self.assertEqual(pos, len(profile))


if __name__ == "__main__":
    unittest.main()
