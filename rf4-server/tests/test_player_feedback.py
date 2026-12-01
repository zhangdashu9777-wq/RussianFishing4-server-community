"""New-player policy, reviewed XP thresholds and consumed-drink transactions."""
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4server import drinkxp, experience, items, stores, vitals as food
from rf4state import accounts, dbutil, inventory, progression, skills, vitals

ROOT = Path(__file__).resolve().parents[1]


class PlayerFeedbackTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="rf4-feedback-")
        self.addCleanup(scratch.cleanup)
        database = str(Path(scratch.name) / "accounts.db")
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.enterContext(patch.object(module, "DB", database))
        self.addCleanup(dbutil.close_cached)
        self.uid = accounts.register("feedback", "a" * 40)

    def test_new_account_starts_at_level_one_with_zero_skill_progress_and_all_19_paper_maps_once(self):
        # 2026-11-17 用户口径：新账号 1 级、11 类技能进度 0%（撤销 11-08 的 100% 预置）。
        self.assertEqual([skills.get_progress(self.uid, c) for c in range(1, 12)], [0] * 11)
        self.assertEqual(accounts.get_by_login("feedback")["level"], 1)
        self.assertEqual(accounts.get_by_login("feedback")["exp"], 0)
        self.assertEqual([skills.get_points(self.uid, c) for c in range(1, 12)], [{}] * 11)
        definitions = json.loads((ROOT / "data/item_defs.json").read_text("utf-8"))
        maps = {k for k, row in definitions.items() if row[1] == 40}
        self.assertEqual(len(maps), 19)
        from rf4state import newplayer
        gifts = set(newplayer.NEW_YEAR_GIFTS)
        self.assertEqual(len(gifts), 4)
        self.assertEqual({row["item_id"] for row in inventory.list_items(self.uid)},
                         (maps - {"papermap_losinoe", "papermap_komar_01"}) | gifts)
        skills.set_progress(self.uid, 23, 2)
        accounts.register("feedback", "b" * 40)
        self.assertEqual(skills.get_progress(self.uid, 2), 23)
        self.assertEqual(len(inventory.list_items(self.uid)), 21)

    def test_new_year_gift_is_backfilled_once_for_existing_account(self):
        from rf4state import newplayer
        with accounts.conn() as c:
            c.execute("INSERT INTO accounts(userid,name,created_at) VALUES(9999931,'oldgift',1)")
        granted = accounts.claim_new_year_gift(9999931)
        self.assertEqual(set(granted), set(newplayer.NEW_YEAR_GIFTS))
        self.assertEqual({row["item_id"] for row in inventory.list_items(9999931)},
                         set(newplayer.NEW_YEAR_GIFTS))
        # 第二次登录不再补（即使玩家已经卖掉）
        self.assertEqual(accounts.claim_new_year_gift(9999931), [])
        self.assertEqual(len(inventory.list_items(9999931)), 4)
        inventory.clear(9999931)
        dbutil.close_cached()
        self.assertEqual(accounts.claim_new_year_gift(9999931), [])
        self.assertEqual(inventory.list_items(9999931), [])
        # 注册时已发过礼包的账号登录也不会重复发
        self.assertEqual(accounts.claim_new_year_gift(self.uid), [])


    def test_registration_gifts_cannot_be_reclaimed_after_removal_before_login(self):
        inventory.clear(self.uid)
        dbutil.close_cached()
        self.assertEqual(accounts.claim_new_year_gift(self.uid), [])
        self.assertEqual(inventory.list_items(self.uid), [])


    def test_backfill_failure_rolls_back_items_and_claim_flag(self):
        from rf4state import newplayer
        with accounts.conn() as c:
            c.execute("INSERT INTO accounts(userid,name,created_at) VALUES(9999932,'rollbackgift',1)")
        with patch.object(newplayer, "NEW_YEAR_GIFTS", ("sweater_ny_2026", None)):
            import sqlite3
            with self.assertRaises(sqlite3.IntegrityError):
                accounts.claim_new_year_gift(9999932)
        self.assertEqual(inventory.list_items(9999932), [])
        self.assertEqual(accounts.get_by_userid(9999932)["new_year_gift"], 0)
        self.assertEqual(set(accounts.claim_new_year_gift(9999932)), set(newplayer.NEW_YEAR_GIFTS))

    def test_legacy_uninitialized_account_keeps_zero_and_receives_no_implicit_maps(self):
        with accounts.conn() as c:
            c.execute("INSERT INTO accounts(userid,name,created_at) VALUES(9999921,'legacy',1)")
        self.assertEqual(skills.get_progress(9999921, 1), 0)
        self.assertEqual(inventory.list_items(9999921), [])

    def test_registration_benefit_failure_rolls_back_the_account_and_items(self):
        from rf4state import newplayer
        original = newplayer.initialize
        def fail_after_grant(c, uid):
            original(c, uid)
            raise ValueError("fixture delivery failure")
        with patch.object(newplayer, "initialize", side_effect=fail_after_grant):
            with self.assertRaises(ValueError):
                accounts.register("rollback-player", "b" * 40)
        self.assertIsNone(accounts.get_by_login("rollback-player"))
        self.assertEqual(len(inventory.list_items(self.uid)), 21)

    def test_real_backpack_rebuild_contains_every_paper_map_once(self):
        from rf4server.handlers import Handlers, PlayerSession
        from rf4server.templates import Templates
        handler = Handlers(Templates())
        session = PlayerSession("new-map-owner", self.uid, "Test", 2)
        maps = []
        for guid in handler._backpack_guids(session):
            sid = handler._system_id_of(session, guid)
            if sid and items.item_definition(sid)[1] == 40:
                maps.append(sid)
                self.assertIsNotNone(handler._element_for_guid(session, guid))
        self.assertEqual(len(maps), 19)
        self.assertEqual(len(set(maps)), 19)

    def test_reviewed_level_table_is_used_at_real_progression_boundaries(self):
        rules = experience.load_rules()
        self.assertEqual(experience.level_progress(1199, rules=rules)["level"], 3)
        self.assertEqual(experience.level_progress(1200, rules=rules)["level"], 4)
        # 26 级起每级增量 ×10（level_threshold_scaling），满级阈值随配置缩放。
        self.assertEqual(experience.level_progress(
            rules["level_thresholds"][-1]["total_xp"], rules=rules)["level"], 60)
        accounts.set_level(self.uid, 1)
        result = progression.award_catch(self.uid, uuid.uuid4().bytes, "c.carp", 240,
                                        place="level_001_lake", now=100)
        self.assertEqual((result["total"], result["level"]), (1200, 4))

    def test_bonus_rod_is_definition_backed_and_used_only_once(self):
        base = experience.calculate("c.carp", 1000, place="level_001_lake")
        for rod, factor in (("cast_10055_CSM68UL", 2), ("spin_10001_S60L", 1.5),
                            ("cast_10017_68ML", 1.25)):
            got = experience.calculate("c.carp", 1000, place="level_001_lake",
                                       equipment_ids=[rod, rod], premium=True, drink_multiplier=1.12)
            self.assertEqual(got["equipment_multiplier"], factor)
            self.assertEqual(got["xp"], round(base["xp"] * factor * 2 * 1.12))

    def test_successful_drink_consumption_awards_once_with_50_serving_cap(self):
        guid, _ = inventory.add_purchase(self.uid, "tungus_vodka", 0, stackable=True, qty=55)
        effect = food.food_policy("tungus_vodka")
        for call in range(55):
            result = vitals.consume(self.uid, guid, effect["effect"], food_kind=2,
                                    request_id=f"drink:{call}", now=100)
            self.assertTrue(result["ok"])
        replay = vitals.consume(self.uid, guid, effect["effect"], food_kind=2,
                                request_id="drink:0", now=100)
        self.assertTrue(replay["replayed"])
        row = progression.conn().execute("SELECT * FROM player_drink_xp WHERE userid=?", (self.uid,)).fetchone()
        self.assertEqual(row["portions"], 50)
        award = progression.award_catch(self.uid, uuid.uuid4().bytes, "c.carp", 1000,
                                       place="level_001_lake", now=100)
        self.assertEqual(award["breakdown"]["drink_multiplier"], 6.5)
        self.assertEqual(award["gain"], 32500)

    def test_drink_duration_counts_online_time_and_pauses_across_relogin(self):
        c = progression.conn()
        with c:
            drinkxp.grant(c, self.uid, "tungus_vodka")
        progression.session_open(self.uid, "first", now=100)
        progression.session_close(self.uid, "first", now=200)
        remaining = c.execute("SELECT remaining_seconds FROM player_drink_xp WHERE userid=?", (self.uid,)).fetchone()[0]
        progression.session_open(self.uid, "second", now=10000)
        self.assertEqual(c.execute("SELECT remaining_seconds FROM player_drink_xp WHERE userid=?", (self.uid,)).fetchone()[0], remaining)
        progression.session_close(self.uid, "second", now=12000)
        self.assertEqual(drinkxp.multiplier(c, self.uid), 1)

    def test_drink_catalog_can_be_purchased_at_food_store_without_changing_stock_rules(self):
        configs = json.loads((ROOT / "data/store_configs_all.json").read_text("utf-8"))["stores"]
        by_store = {row["store_id"]: row for row in configs}
        shop_ids = [r["store_id"] for r in configs if r["store_id"].startswith(("food_store", "foodstore", "cafestore")) or r["store_id"] == "level_004_foodshop"]
        self.assertGreaterEqual(len(shop_ids), 20)
        for store_id in shop_ids:
            # Captured shelves share their base catalog; brand configuration
            # still limits which items each shop may actually quote.
            if store_id == "cafestore_18":
                self.assertEqual(stores.resolve_key(store_id), "cafestore_18")
                self.assertEqual({r[0] for r in stores.resolve_store(store_id)},
                                 {"hd_box", "small_coffee", "big_coffee"})
                continue
            self.assertEqual(stores.resolve_store(store_id),
                             stores.resolve_store("foodstore_volhov"))
            for sid in drinkxp.rules()["items"]:
                # Dedicated brand shelves now hold drinks absent from the
                # captured common food shelf; do not require every brand here.
                if sid not in {r[0] for r in stores.resolve_store("foodstore_volhov")}:
                    continue
                with self.subTest(store_id=store_id, sid=sid):
                    row = stores.purchase_row(store_id, sid)
                    config = by_store[store_id]
                    brand = stores._item_brand(sid)
                    allow = set(config.get("strings2") or [])
                    deny = set(config.get("strings1") or []) - stores.DENY_BRAND_EXCEPTIONS
                    if ((allow and brand not in allow)
                            or (brand in deny and sid not in stores.ITEM_DENY_EXCEPTIONS)):
                        self.assertIsNone(row, "shop brand restrictions must apply to purchases")
                        continue
                    self.assertIsNotNone(row)
                    # 冰酒/香槟等只有金币报价（银币价为 0），金币按钮可用即可
                    self.assertTrue(row[1] > 0 or row[2] > 0, row)
                    self.assertGreater(row[3], 0)
        for sid in drinkxp.rules()["items"]:
            with self.subTest(drink=sid):
                offers = [stores.purchase_row(shop, sid) for shop in stores._STORES]
                self.assertTrue(any(row and (row[1] > 0 or row[2] > 0) and row[3] > 0
                                    for row in offers))

    def test_blue_cafe_order_is_last_and_pays_exactly_five_gold_once(self):
        from rf4state import cafe, corf
        offers = cafe.ensure_offers(self.uid, "level_001_lake")
        blue = offers[-1]
        self.assertEqual(blue["grade"], cafe.GRADE_SUPER)
        self.assertEqual(blue["reward_cents"], 500)
        fish = uuid.uuid4().bytes
        corf.add(self.uid, fish, blue["species"], blue["weight_g"] + 1, .5,
                 place="level_001_lake")
        before = dict(accounts.get_by_userid(self.uid))
        result = cafe.deliver(self.uid, "level_001_lake", blue["guid"], [fish])
        self.assertEqual((result["status"], result["currency"], result["cents"]), ("ok", "gold", 500))
        after = dict(accounts.get_by_userid(self.uid))
        self.assertEqual(after["gold"], before["gold"] + 500)
        self.assertEqual(after["money"], before["money"])
        self.assertEqual(cafe.deliver(self.uid, "level_001_lake", blue["guid"], [fish])["status"], "no_offer")
        self.assertEqual(accounts.get_by_userid(self.uid)["gold"], after["gold"])

    def test_failed_drink_rolls_back_serving_and_bonus_together(self):
        guid, _ = inventory.add_purchase(self.uid, "tungus_vodka", 0, stackable=True, qty=2)
        effect = food.food_policy("tungus_vodka")
        with patch.object(drinkxp, "grant", side_effect=ValueError("invalid policy")):
            with self.assertRaises(ValueError):
                vitals.consume(self.uid, guid, effect["effect"], food_kind=2, now=100)
        self.assertEqual(inventory.find_by_guid(self.uid, guid)["count"], 2)
        self.assertEqual(drinkxp.multiplier(progression.conn(), self.uid), 1)
