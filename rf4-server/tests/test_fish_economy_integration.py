"""Exercise quotes, wallets and landed-fish XP through the production handlers."""
import copy
import importlib
import json
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from rf4proto.wire import RpcError
from rf4server import carddrops, experience, keepnet, market
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, cafe, carddrops as card_state, corf, dbutil, inventory, places, playerrecords, progression
from rf4state import profileawards, trophytables


class FishEconomyIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-economy-integration-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", self.db)
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("economy-test", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.session = PlayerSession("test", self.uid, "economy-test", 1)
        self.h = Handlers(self.templates)

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    @staticmethod
    def market_args(guids):
        return (b"\x02\x00\x14\x0afmarket_01\x06" + struct.pack("<H", len(guids))
                + b"".join(guids) + b"\x00")

    def test_quote_sale_and_wallet_use_selling_location_and_cents(self):
        rules = copy.deepcopy(market._load_rules())
        rules["market_snapshot"] = {
            "source": "test-fixture",
            "thresholds": {"c.carp": {"valuable_kg": 0.2, "large_kg": 0.4,
                                      "trophy_kg": 1.9, "super_kg": 3.2}},
            "rates": {
                "level_001_lake": {"c.carp": {"large": 2}},
                "level_002_kirzah_river": {"c.carp": {"large": 1.25}},
            },
        }
        guid = uuid.uuid4().bytes
        corf.add(self.uid, guid, "c.carp", 500, 0.3, place="level_001_lake")
        places.save(self.uid, "level_002_kirzah_river")
        before = accounts.get_money(self.uid)
        args = self.market_args([guid])
        with patch.object(market, "_load_rules", return_value=rules):
            quote = self.h._market(self.session, "20/1", args)
            self.assertEqual(struct.unpack_from("<q", quote, 28)[0], 63)
            sold = self.h._market(self.session, "20/2", args)
            self.assertEqual(struct.unpack_from("<q", sold, 28)[0], 63)
            self.h._market(self.session, "20/2", args)
        self.assertEqual(accounts.get_money(self.uid), before + 63)
        self.assertIsNone(corf.find(self.uid, guid))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)

    def test_spoiled_quote_flag_discount_and_cafe_rejection(self):
        guid = uuid.uuid4().bytes
        corf.add(self.uid, guid, "c.carp", 1000, 0.3, place="level_001_lake")
        old = int(time.time()) - 86401
        with corf.conn() as c:
            c.execute("UPDATE corf SET caught_at=? WHERE userid=?", (old, self.uid))
        fresh = market.price_cents("level_001_lake", "c.carp", 1000)[0]
        quoted = self.h._market(self.session, "20/1", self.market_args([guid]))
        self.assertEqual(struct.unpack_from("<q", quoted, 28)[0], fresh // 2)
        self.assertEqual(quoted[-1], 1)
        self.assertEqual(cafe.match_fish(
            {"place": "level_001_lake", "species": "c.carp", "weight_g": 100},
            corf.find(self.uid, guid)), (False, "spoiled"))

    def test_keep_does_not_refresh_catch_age(self):
        guid = uuid.uuid4().bytes
        old = int(time.time()) - 86401
        with patch("rf4state.corf.time.time", return_value=old):
            corf.remember_catch(self.uid, guid, "c.carp", 1000, 0.3)
        kept = corf.keep_pending(self.uid, guid)
        self.assertEqual(kept["caught_at"], old)
        self.assertTrue(market.is_spoiled(kept["caught_at"]))

    def test_landing_awards_once_and_replayed_snapshot_cannot_mint_fish(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 1000,
               "length_m": 0.3, "catch_fish_size": 2, "catch_rarity": 0,
               "sync_progress": False}
        st = self.h._rig_state(self.uid, rod)
        st.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                  fight_state=(1.0, 1.0, 1.0))
        args = b"\x01\x00\x0c" + rod + b"\x00"
        caught_at = 1_700_000_001.125
        expected_filetime = 116_444_736_000_000_000 + 17_000_000_011_250_000

        def check_times(packet):
            start = packet.index(keepnet.CATCH_TYPE)
            captured = start + 6 + packet[start + 5] + 10
            guid_pos = packet.index(fish, captured + 8)
            container = guid_pos + 17  # normal catch DTOs have no parent
            self.assertEqual(struct.unpack_from("<q", packet, captured)[0], expected_filetime)
            self.assertEqual(struct.unpack_from("<q", packet, container + 21)[0], expected_filetime)
            return struct.unpack_from("<q", packet, container + 13)[0]

        with patch("rf4server.handlers.time.time", return_value=caught_at), \
             patch.object(self.h, "_skill_bonus", return_value=None), \
             patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
             patch.object(self.h, "_consume_pva"), \
             patch.object(self.h, "_rig_bait", return_value="worm_01"), \
             patch.object(self.h, "_system_id_of", return_value="tele_10112_4"):
            reply = self.h.handle("14/4", args, self.session)
            total = accounts.get_by_userid(self.uid)["exp"]
            self.assertEqual(total, 5000)  # table 5 silver/kg * 1 kg * 1000
            self.assertIsNotNone(corf.pending(self.uid, fish))
            self.assertEqual(corf.pending(self.uid, fish)["caught_at"], caught_at)
            # History commits with the fish and is visible immediately, even
            # before the user chooses keep/release or opens the profile.
            history = playerrecords.profile(self.uid)
            self.assertEqual(history["overall"]["total_count"], 1)
            self.assertEqual(history["best_weight"]["caught_at"], caught_at)
            self.assertEqual(history["best_weight"]["fishing_method"], "float")
            self.assertEqual(history["best_weight"]["xp"], total)
            landed_version = check_times(reply)
            self.assertIn(b"\x01\x33\x01\x00\x00", reply)
            # A second, forged/replayed 14/8 landed state must not create a
            # new GUID, a second fish, or another XP award after reeling in.
            st["fight_state"] = (1.0, 1.0, 1.0)
            self.h.handle("14/4", args, self.session)
            self.assertEqual(accounts.get_by_userid(self.uid)["exp"], total)
            self.assertEqual(progression.conn().execute(
                "SELECT count(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 1)
            self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)
            kept_reply = self.h._keep_fish(self.session, b"\x02\x00\x0c" + rod + b"\x0c" + fish)
            self.assertGreater(check_times(kept_reply), landed_version)
            self.assertEqual(accounts.get_by_userid(self.uid)["exp"], total)
        # Reopen the save and load the real 4/5 handler a day later. The client
        # gets the original catch time even though its cache revision advances.
        dbutil.close_cached()
        details_args = b"\x02\x00\x0d\x05\x00\x00\x00\x06\x01\x00" + fish + b"\x00"
        with patch("time.time", return_value=caught_at + 86401), \
                patch.dict("os.environ", {"RF4_CORF_DETAILS": ""}):
            reconnected = Handlers(self.templates)
            listed = reconnected.handle("4/5", details_args, self.session)
            self.assertGreater(check_times(listed), landed_version)
            self.assertTrue(market.is_spoiled(corf.find(self.uid, fish)["caught_at"]))
            self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)

    def test_table_rare_trophy_award_keep_sale_and_replay_use_original_xp(self):
        places.save(self.uid, "level_001_lake")
        guid = uuid.uuid4().bytes
        # Golden tench: 400 silver/kg, rare, trophy at exactly 4 kg.
        corf.conn()
        result = progression.award_catch(
            self.uid, guid, "g_tench", 4000, place="level_001_lake",
            on_award=lambda c: corf.remember_catch(
                self.uid, guid, "g_tench", 4000, 0.6,
                place="level_001_lake", connection=c))
        self.assertEqual(result["gain"], 128_000)  # high-value species: 400 * 4 * 20 * 4
        self.assertTrue(result["breakdown"]["high_value_species"])
        self.assertEqual(result["breakdown"]["price_basis_silver"], "1600.0")
        corf.keep_pending(self.uid, guid)
        before = accounts.get_money(self.uid)
        args = self.market_args([guid])
        quoted = self.h._market(self.session, "20/1", args)
        sold = self.h._market(self.session, "20/2", args)
        # Market tier replaces the valuable tier: 400 * 4 * 2.5 * rare 3.
        for packet in (quoted, sold):
            self.assertEqual(struct.unpack_from("<q", packet, 28)[0], 1_200_000)
        self.assertEqual(accounts.get_money(self.uid), before + 1_200_000)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 128_000)
        dbutil.close_cached()
        # Reconnect/retry must preserve the original award even after prices change.
        with patch.object(market, "lookup_with_source", return_value=({"price_per_kg": 1}, "level_001_lake")):
            duplicate = progression.award_catch(self.uid, guid, "g_tench", 4000,
                                                place="level_001_lake")
        self.assertEqual((duplicate["gain"], duplicate["catch_xp"]), (0, 128_000))
        self.assertEqual(duplicate["breakdown"], result["breakdown"])

    def test_existing_high_xp_award_survives_new_rate_and_int64_profile(self):
        guid = uuid.uuid4().bytes
        # Existing awards made before the reduction must not be recalculated.
        previous_rules = experience.load_rules()
        previous_rules["price_xp"].pop("high_value")
        result = progression.award_catch(self.uid, guid, "cetorhinus_m", 6_000_000,
                                         place="level_ban", rules=previous_rules)
        self.assertEqual(result["gain"], 9_600_000_000)  # 50 * 6000 * 4000 * 8
        dbutil.close_cached()
        replay = progression.award_catch(self.uid, guid, "cetorhinus_m", 6_000_000,
                                         place="level_ban")
        self.assertEqual((replay["gain"], replay["catch_xp"]), (0, 9_600_000_000))
        entry = progression.conn().execute(
            "SELECT xp,breakdown_json FROM catch_xp_awards WHERE userid=? AND guid=?",
            (self.uid, guid)).fetchone()
        self.assertEqual(entry["xp"], 9_600_000_000)
        self.assertEqual(json.loads(entry["breakdown_json"])["grade_multiplier"], 8)
        profile = Handlers(self.templates)._profile(self.session)
        level, total, within, needed = struct.unpack_from("<i3q", profile, 10 + profile[9])
        self.assertEqual(total, 9_600_000_000)
        snap = progression.snapshot(self.uid)
        self.assertEqual(level, snap["level"])
        self.assertEqual(within, total - snap["level_start"])
        # Only new catches use the lower rate, including the same blue grade.
        new_catch = progression.award_catch(self.uid, uuid.uuid4().bytes,
                                           "cetorhinus_m", 6_000_000, place="level_ban")
        self.assertEqual(new_catch["gain"], 48_000_000)  # 50 * 6000 * 20 * 8

    def test_profile_uses_persisted_progress_after_reconnect_and_high_legacy_level(self):
        progression.award_catch(self.uid, uuid.uuid4().bytes, "c.carp", 10000)
        self.session.level = 1  # simulate a stale session after another connection earned XP
        profile = self.h._profile(self.session)
        start = 10 + profile[9]
        level, total, within, needed = struct.unpack_from("<i3q", profile, start)
        snap = progression.snapshot(self.uid)
        self.assertEqual((level, total), (snap["level"], snap["total"]))
        self.assertEqual(within, total - snap["level_start"])
        self.assertEqual(needed, snap["next_level_xp"] - snap["level_start"])
        accounts.set_level(self.uid, 100)
        profile = self.h._profile(self.session)
        self.assertEqual(struct.unpack_from("<i", profile, 10 + profile[9])[0], 100)

    def test_invalid_fish_packet_does_not_commit_catch_or_experience(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 1000,
               "length_m": 0.3, "catch_fish_size": 2, "sync_progress": False}
        self.h._rig_state(self.uid, rod).update(
            in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
            fight_state=(1.0, 1.0, 1.0))
        with patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
                patch.object(self.h, "_consume_pva"), \
                patch("rf4server.bitefish.rewrite_catch", side_effect=ValueError("invalid fish timestamp layout")), \
                self.assertLogs("realtime", level="ERROR"):
            with self.assertRaises(RpcError):
                self.h.handle("14/4", b"\x01\x00\x0c" + rod, self.session)
        self.assertIsNone(corf.pending(self.uid, fish))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
        self.assertEqual(progression.conn().execute(
            "SELECT count(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 0)

    def test_profile_injection_is_idempotent_and_preserves_unknown_payload(self):
        payload = self.templates.get("14/4")
        once = self.h._inject_catch_profile(payload, self.session)
        self.assertGreater(len(once), len(payload))
        self.assertEqual(self.h._inject_catch_profile(once, self.session), once)
        self.assertEqual(self.h._inject_catch_profile(b"unknown", self.session), b"unknown")

    def test_landing_commits_owned_same_fish_card_without_separate_push_or_redraw(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 10000,
               "length_m": 0.6, "sync_progress": False}
        state = self.h._rig_state(self.uid, rod)
        state.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                     fight_state=(1.0, 1.0, 1.0))
        with patch.object(self.h, "_skill_bonus", return_value=None), \
             patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
             patch.object(self.h, "_consume_pva"), \
             patch.object(self.h, "_schedule_item_push") as push, \
             patch.object(carddrops._RANDOM, "random", return_value=0.999999) as draw:
            args = b"\x01\x00\x0c" + rod + b"\x00"
            self.h.handle("14/4", args, self.session)
            cards = card_state.list_cards(self.uid)
            self.assertEqual(len(cards), 1)
            self.assertEqual((cards[0]["item_id"], cards[0]["fish_guid"]), ("card_c_carp", fish))
            self.assertEqual((cards[0]["weight_g"], cards[0]["length_m"]), (10000, 0.6))
            self.assertIsNotNone(corf.pending(self.uid, fish))
            self.assertGreater(accounts.get_by_userid(self.uid)["exp"], 0)
            self.assertEqual(draw.call_count, 1)
            push.assert_not_called()
            state["fight_state"] = (1.0, 1.0, 1.0)
            self.h.handle("14/4", args, self.session)
            self.assertEqual(draw.call_count, 1)
            self.assertEqual(card_state.list_cards(self.uid), cards)
            push.assert_not_called()
        self.assertEqual(card_state.conn().execute(
            "SELECT count(*) FROM catch_card_rolls WHERE userid=?", (self.uid,)).fetchone()[0], 1)
        from rf4state import cardstorage
        self.assertEqual(inventory.list_items(self.uid), [])
        owned = cardstorage.list_pending(self.uid)
        self.assertEqual(len(owned), 1)
        self.assertEqual((owned[0]["guid"], owned[0]["item_id"]), (cards[0]["guid"], "card_c_carp"))
        self.assertEqual(progression.conn().execute(
            "SELECT count(*) FROM ranking_catches WHERE userid=?", (self.uid,)).fetchone()[0], 1)

    def test_unavailable_extra_push_cannot_affect_personal_card_or_catch(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 10000,
               "length_m": 0.6, "sync_progress": False}
        state = self.h._rig_state(self.uid, rod)
        state.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                     fight_state=(1.0, 1.0, 1.0))
        args = b"\x01\x00\x0c" + rod + b"\x00"
        with patch.object(self.h, "_skill_bonus", return_value=None), \
             patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
             patch.object(self.h, "_consume_pva"), \
             patch.object(self.h, "_schedule_item_push", side_effect=RuntimeError("queue unavailable")) as push, \
             patch.object(carddrops._RANDOM, "random", return_value=0.999999) as draw:
            reply = self.h.handle("14/4", args, self.session)
            start = reply.index(keepnet.CATCH_TYPE)
            name_len = reply[start + 5]
            self.assertEqual(reply[start + 6:start + 6 + name_len], b"c.carp")
            self.assertEqual(struct.unpack_from("<i", reply, start + 6 + name_len)[0], 10000)
            self.assertIn(fish, reply)
            total = accounts.get_by_userid(self.uid)["exp"]
            self.assertGreater(total, 0)
            self.assertEqual(len(card_state.list_cards(self.uid)), 1)
            self.assertEqual(draw.call_count, 1)
            state["fight_state"] = (1.0, 1.0, 1.0)
            self.h.handle("14/4", args, self.session)
            push.assert_not_called()
            self.assertEqual(draw.call_count, 1)
            self.assertEqual(accounts.get_by_userid(self.uid)["exp"], total)
        saved = card_state.list_cards(self.uid)[0]
        from rf4state import cardstorage
        self.assertEqual(inventory.list_items(self.uid), [])
        owned = cardstorage.list_pending(self.uid)
        self.assertEqual(len(owned), 1)
        self.assertEqual((owned[0]["guid"], owned[0]["item_id"]), (saved["guid"], "card_c_carp"))
        self.assertIn(saved["guid"], reply)
        self.assertEqual(len(card_state.list_cards(self.uid)), 1)
        self.assertEqual(card_state.conn().execute(
            "SELECT count(*) FROM catch_card_rolls WHERE userid=?", (self.uid,)).fetchone()[0], 1)
        self.assertEqual(progression.conn().execute(
            "SELECT count(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 1)

    def test_card_failure_rolls_back_landed_fish_and_xp_without_push(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 1000,
               "length_m": 0.3, "sync_progress": False}
        state = self.h._rig_state(self.uid, rod)
        state.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                     fight_state=(1.0, 1.0, 1.0))
        with patch.object(self.h, "_skill_bonus", return_value=None), \
             patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
             patch.object(self.h, "_consume_pva"), \
             patch.object(self.h, "_schedule_item_push") as push, \
             patch.object(carddrops, "award_catch", side_effect=RuntimeError("card storage failed")), \
             self.assertLogs("realtime", level="ERROR"):
            with self.assertRaises(RpcError):
                self.h.handle("14/4", b"\x01\x00\x0c" + rod + b"\x00", self.session)
            push.assert_not_called()
        self.assertIsNone(corf.pending(self.uid, fish))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
        self.assertEqual(progression.conn().execute(
            "SELECT count(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 0)

        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 0)

    def test_history_failure_rolls_back_landed_fish_and_xp(self):
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 1000,
               "length_m": 0.3, "catch_fish_size": 2, "sync_progress": False}
        self.h._rig_state(self.uid, rod).update(
            in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
            fight_state=(1.0, 1.0, 1.0))
        with patch.object(self.h, "_skill_bonus", return_value=None), \
             patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
             patch.object(self.h, "_consume_pva"), \
             patch.object(playerrecords, "record_capture", side_effect=RuntimeError("history unavailable")), \
             self.assertLogs("realtime", level="ERROR"):
            with self.assertRaises(RpcError):
                self.h.handle("14/4", b"\x01\x00\x0c" + rod + b"\x00", self.session)
        self.assertIsNone(corf.pending(self.uid, fish))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 0)
        self.assertEqual(progression.conn().execute(
            "SELECT count(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 0)

    def test_profile_award_commits_on_landing_and_rolls_back_with_failed_response(self):
        catalogue = {"level_001_lake": ("c.carp",)}
        places.save(self.uid, "level_001_lake")
        profileawards.conn()
        rod, fish = uuid.uuid4().bytes, uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": "c.carp", "weight_g": 30000,
               "length_m": 0.8, "catch_fish_size": 4, "sync_progress": False}
        rig = self.h._rig_state(self.uid, rod)
        rig.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                   fight_state=(1.0, 1.0, 1.0))
        args = b"\x01\x00\x0c" + rod + b"\x00"
        with patch.object(trophytables, "definitions", return_value=catalogue), \
             patch.object(self.h, "_skill_bonus", return_value=None), \
             patch.object(self.h, "_wear_fish"), patch.object(self.h, "_consume_bait"), \
             patch.object(self.h, "_consume_pva"):
            with patch("rf4server.handlers.catchprogress.inject", side_effect=ValueError("bad response")), \
                 self.assertLogs("realtime", level="ERROR"):
                with self.assertRaises(RpcError):
                    self.h.handle("14/4", args, self.session)
            self.assertEqual(profileawards.conn().execute(
                "SELECT count(*) FROM profile_awards WHERE userid=?", (self.uid,)).fetchone()[0], 0)
            self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 0)
            self.assertIsNone(corf.pending(self.uid, fish))
            self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
            rig.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                       fight_state=(1.0, 1.0, 1.0))
            self.h.handle("14/4", args, self.session)
            # Read the ledger directly: opening the profile must not be needed
            # to turn this successful landing into a completed-table award.
            rows = profileawards.conn().execute(
                "SELECT item_id,guid FROM profile_awards WHERE userid=?", (self.uid,)).fetchall()
            self.assertCountEqual([row["item_id"] for row in rows],
                                  ["trophy_level_001_lake", "statuette_supertrophy_1"])
            rig["fight_state"] = (1.0, 1.0, 1.0)
            self.h.handle("14/4", args, self.session)
            self.assertEqual(profileawards.conn().execute(
                "SELECT count(*) FROM profile_awards WHERE userid=?", (self.uid,)).fetchone()[0], 2)

    def test_atomic_registration_rolls_back_fish_on_xp_failure(self):
        corf.conn()
        guid = uuid.uuid4().bytes
        def failing_registration(c):
            corf.remember_catch(self.uid, guid, "c.carp", 500, 0.3, connection=c)
            raise RuntimeError("simulated save failure")
        with self.assertRaises(RuntimeError):
            progression.award_catch(self.uid, guid, "c.carp", 500, on_award=failing_registration)
        self.assertIsNone(corf.pending(self.uid, guid))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], 0)
        self.assertEqual(progression.conn().execute("SELECT count(*) FROM catch_xp_awards").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
