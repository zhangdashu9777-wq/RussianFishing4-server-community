"""Native landed-fish XP and profile updates through the real 14/4 handler.

All state uses temporary saves. Equipment effects and delayed pushes are
isolated; the catch award, history transaction and result codec stay real.
"""

import importlib
import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from test_chat_protocol import read_notice

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import carddrops, catchprogress, dtomodel, experience, rankings, skills, travel, vitals
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, catchrecords, corf, dbutil, places, playerrecords, progression, skillpoints
from rf4state import carddrops as card_state
from rf4state import skills as skill_state
from rf4state import travel as travel_state, vitals as vital_state


class CatchProgressIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()
        cls.layouts = dtomodel.Layouts()
        # Native DTO 600 is a three-Int32 value inside the fish. Its original
        # extracted layout is empty, so supply the verified wire widths here
        # independently of catchprogress's replacement-boundary implementation.
        cls.layouts.by_type[600] = {
            "fields": [{"kind": "val", "size": 4} for _ in range(3)]}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-catch-progress-")
        self.patches = []
        db = str(Path(self.temp.name) / "accounts.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", db)
                p.start()
                self.patches.append(p)
        self.clock = patch("time.time", return_value=1_700_000_001.125)
        self.now = self.clock.start()
        self.uid = accounts.create("catch-progress", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.sess = PlayerSession("catch-progress", self.uid, "catch-progress", 1)
        self.h = Handlers(self.templates)
        self.h._conn = Mock(_sessions=None, session=self.sess, active=True)
        self.sess.place = "level_001_lake"
        for name in ("_schedule_item_push", "_schedule_inventory_sync",
                     "_schedule_rig_push", "_push_element_refresh"):
            setattr(self.h, name, Mock())
        places.save(self.uid, "level_001_lake")

    def tearDown(self):
        self.clock.stop()
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def fields(self, raw, tid):
        """Walk the entire object, including native str16 profile URLs."""
        self.assertEqual(raw[:5], px.enc_object(tid, b""))
        pos, result = 5, {}
        for field in self.layouts.get(tid)["fields"]:
            end = self.skip_field(raw, tid, field, pos)
            result[field["name"]] = raw[pos:end]
            pos = end
        self.assertEqual(pos, len(raw), "response contains unconsumed bytes")
        return result

    def skip_field(self, raw, tid, field, pos):
        if field["kind"] not in ("obj", "arr"):
            return travel._skip_field(self.layouts, tid, field, raw, pos)
        return self.skip_value(raw, pos)

    def skip_value(self, raw, pos):
        """Independent nested walk, including native Int32 enum arrays (07)."""
        marker, pos = raw[pos], pos + 1
        if marker in (0, 14, 15):
            return pos
        if marker == 1:
            tid = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
            for field in self.layouts.get(tid)["fields"]:
                pos = self.skip_field(raw, tid, field, pos)
            return pos
        self.assertIn(marker, (3, 4, 6, 7))
        if marker in (3, 7):
            length = raw[pos]
            alias = raw[pos + 1:pos + 1 + length]
            pos += 1 + length
            if marker == 7:
                self.assertEqual(alias, b"245")
        count = struct.unpack_from("<H", raw, pos)[0]
        pos += 2
        if marker in (6, 7):
            end = pos + count * (16 if marker == 6 else 4)
            self.assertLessEqual(end, len(raw))
            return end
        for _ in range(count):
            if marker == 4:
                length = struct.unpack_from("<I", raw, pos)[0]
                pos += 4 + length
            else:
                pos = self.skip_value(raw, pos)
        self.assertLessEqual(pos, len(raw))
        return pos

    def result_parts(self, raw):
        outer = self.fields(raw, 801)
        caught = outer["podhopicbnc"]
        self.assertEqual(caught[:7], b"\x03\x03174\x01\x00")
        details = self.fields(caught[7:], 813)
        progress = details["fjjpipgimlc"]
        self.assertEqual(progress[:5], px.enc_object(310, b""))
        progress_fields = self.fields(progress, 310)
        return outer, details, progress_fields

    def category_snapshot(self, raw):
        outer = self.fields(raw, 801)
        categories = outer["fmnfmoeopif"]
        self.assertEqual(categories[:5], b"\x03\x03121")
        _, decoded, end = dtomodel.decode_value(self.layouts, categories)
        self.assertEqual(end, len(categories))
        return {item["fields"]["ndnngghaelp"]: item["fields"] for item in decoded["items"]}

    def badge(self, raw):
        outer = self.fields(raw, 801)
        return struct.unpack("<i", self.fields(outer["bjipldipkph"], 307)["kgpgemhhiik"])[0]

    def land(self, weight_g, *, fish_guid=None, card_roll=.99,
             skill_categories=None, rod_id="tele_10112_4", species="c.carp"):
        rod, fish = uuid.uuid4().bytes, fish_guid or uuid.uuid4().bytes
        cfg = {"replace_species": "c.carp", "species": species,
               "weight_g": weight_g, "length_m": .3,
               "catch_fish_size": 2, "catch_rarity": 0, "sync_progress": False}
        state = self.h._rig_state(self.uid, rod)
        state.update(in_water=True, accepted_fish=cfg, fish=cfg, fish_guid=fish,
                     fight_state=(1.0, 1.0, weight_g / 1000))
        args = b"\x01\x00\x0c" + rod + b"\x00"
        bonus = {"categories": list(skill_categories)} if skill_categories is not None else None
        with patch.object(self.h, "_skill_bonus", return_value=bonus), \
                patch.object(self.h, "_wear_fish"), \
                patch.object(self.h, "_consume_bait"), \
                patch.object(self.h, "_consume_pva"), \
                patch.object(self.h, "_rig_bait", return_value="worm_01"), \
                patch.object(self.h, "_system_id_of", return_value=rod_id), \
                patch.object(carddrops._RANDOM, "random", return_value=card_roll):
            reply = self.h.handle("14/4", args, self.sess)
        return fish, reply

    def assert_result(self, raw, *, catch_xp, levels_gained, level, total,
                      points_gained=None):
        outer = self.fields(raw, 801)
        caught = outer["podhopicbnc"]
        self.assertEqual(caught[:7], b"\x03\x03174\x01\x00")
        details = self.fields(caught[7:], 813)
        progress = details["fjjpipgimlc"]
        self.assertEqual(progress[:5], px.enc_object(310, b""))
        # Read native Int64 XP / Int32 level delta directly, without relying
        # on the production read_progress helper or a total-XP difference.
        self.assertEqual(struct.unpack_from("<qi", progress, 5),
                         (catch_xp, levels_gained))
        _, decoded, end = dtomodel.decode_value(self.layouts, progress)
        self.assertEqual(end, len(progress))
        self.assertEqual(decoded["fields"]["chcoimbpmbc"], catch_xp)
        self.assertEqual(decoded["fields"]["iamiobmnmlo"], levels_gained)
        self.assertEqual(decoded["fields"]["cgpjmblcjif"],
                         levels_gained if points_gained is None else points_gained)
        profile = outer["bjipldipkph"]
        fields = self.fields(profile, 307)
        self.assertEqual(struct.unpack("<i", fields["kbobbfmmibp"])[0], level)
        self.assertEqual(struct.unpack("<q", fields["chcoimbpmbc"])[0], total)
        self.assertEqual(struct.unpack("<i", fields["hciiidieffn"])[0],
                         skillpoints.available(self.uid))
        self.assertEqual(profile, self.h._profile(self.sess))
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], total)
        self.assertEqual(accounts.get_by_userid(self.uid)["level"], level)
        # An early profile push can swallow the native old->new transition.
        self.assertFalse(any(call.args[:2] == (2, 1)
                             for call in self.h._conn.push.call_args_list))
        return fields

    def test_record_notices_are_sent_only_after_commit_and_not_on_replay(self):
        snapshots = []
        def observe(main, sub, payload):
            if (main, sub) != (24, 27):
                return
            with sqlite3.connect(accounts.DB) as connection:
                saved = connection.execute("SELECT COUNT(*) FROM catch_xp_awards").fetchone()[0]
                claimed = connection.execute(
                    "SELECT COUNT(*) FROM catch_record_notifications WHERE claimed_at IS NOT NULL").fetchone()[0]
            snapshots.append((saved, claimed, read_notice(payload)["kind"]))
        self.h._conn.push.side_effect = observe
        fish, _ = self.land(120)
        self.assertEqual(snapshots, [(1, 1, kind) for kind in (21, 19, 17)])
        self.land(120, fish_guid=fish)
        self.land(120)  # Another genuine fish with equal weight is not a record.
        self.assertEqual(len(snapshots), 3)

    def test_result_encoding_failure_rolls_back_notices_and_retry_can_notify(self):
        fish = uuid.uuid4().bytes
        with patch.object(catchprogress, "inject", side_effect=ValueError("test bad encoding")), \
                self.assertLogs("realtime", level="ERROR"), \
                self.assertRaises(RpcError):
            self.land(120, fish_guid=fish)
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_record_notifications").fetchone()[0], 0)
        self.assertFalse(any(call.args[:2] == (24, 27) for call in self.h._conn.push.call_args_list))
        self.land(120, fish_guid=fish)
        self.assertEqual(sum(call.args[:2] == (24, 27) for call in self.h._conn.push.call_args_list), 3)

    def test_optional_notice_failure_keeps_catch_and_never_replays(self):
        self.h._conn.push.side_effect = ConnectionError("offline recipient")
        with self.assertLogs("realtime", level="ERROR"):
            fish, raw = self.land(120)
        self.result_parts(raw)
        self.assertIsNotNone(corf.pending(self.uid, fish))
        attempts = self.h._conn.push.call_count
        self.h._conn.push.side_effect = None
        self.land(120, fish_guid=fish)
        self.assertEqual(self.h._conn.push.call_count, attempts)

    def test_weekly_ledger_uses_the_captured_time_when_settlement_crosses_midnight(self):
        sunday = int(datetime(2026, 11, 8, 23, 59, 59, tzinfo=timezone.utc).timestamp())
        self.now.return_value = sunday + .875
        award = progression.award_catch
        def cross_midnight(*args, **kwargs):
            self.now.return_value = sunday + 2
            return award(*args, **kwargs)
        with patch.object(progression, "award_catch", side_effect=cross_midnight):
            fish, _ = self.land(120)
        row = progression.conn().execute(
            "SELECT awarded_at FROM catch_xp_awards WHERE userid=? AND guid=?", (self.uid, fish)).fetchone()
        self.assertEqual(row[0], sunday)
        events = json.loads(progression.conn().execute(
            "SELECT events_json FROM catch_record_notifications WHERE userid=? AND guid=?",
            (self.uid, fish)).fetchone()[0])
        self.assertTrue(any(event["kind"] == "weekly" for event in events))
        self.assertTrue(all(event["awarded_at"] == sunday and event["caught_at"] == sunday + .875
                            for event in events))

    def test_single_level_boundary_displays_catch_xp_and_one_upgrade(self):
        fish, raw = self.land(60)  # 5 silver/kg * .060 kg * 1000 = 300 XP.
        self.assert_result(raw, catch_xp=300, levels_gained=1, level=2, total=300)
        self.assertIsNotNone(corf.pending(self.uid, fish))
        history = playerrecords.profile(self.uid)
        self.assertEqual(history["overall"]["total_count"], 1)
        self.assertEqual(history["best_weight"]["xp"], 300)
        receipt = progression.conn().execute(
            "SELECT changes_json FROM catch_skill_awards WHERE userid=? AND guid=?",
            (self.uid, fish)).fetchone()
        self.assertIsNotNone(receipt)
        self.assertEqual(json.loads(receipt[0]), [])

    def test_multiple_levels_in_one_catch_report_the_exact_delta(self):
        _, raw = self.land(140)
        self.assert_result(raw, catch_xp=700, levels_gained=2, level=3, total=700)

    def test_point_brackets_update_result_and_cached_skill_balance_without_relogin(self):
        thresholds = experience.load_rules()["level_thresholds"]
        for level, gain, total_points in ((20, 2, 20), (30, 3, 41), (40, 4, 72)):
            target = thresholds[level - 1]["total_xp"]
            with self.subTest(level=level):
                with accounts.conn() as connection:
                    connection.execute("UPDATE accounts SET exp=?,level=? WHERE userid=?",
                                       (target - 100, level - 1, self.uid))
                _, raw = self.land(20)
                fields = self.assert_result(raw, catch_xp=100, levels_gained=1,
                                            level=level, total=target, points_gained=gain)
                self.assertEqual(struct.unpack("<i", fields["hciiidieffn"])[0], total_points)
                tree = self.h.handle("5/1", b"\x00\x00", self.sess)
                _, obj, end = dtomodel.decode_value(self.layouts, tree)
                self.assertEqual(end, len(tree))
                self.assertEqual(obj["fields"]["ifieemgdomp"], total_points)
        self.assertFalse(any(call.args[:2] == (5, 1)
                             for call in self.h._conn.push.call_args_list))

    def test_newly_earned_point_can_be_spent_immediately_and_survives_next_profile(self):
        self.land(60)
        self.h._add_skill_point(self.sess, 1, 501)
        self.assertEqual(skill_state.get_points(self.uid, 1).get(501), 1)
        self.assertEqual(skillpoints.available(self.uid), 0)
        self.h._add_skill_point(self.sess, 1, 501)
        self.assertEqual(skill_state.get_points(self.uid, 1).get(501), 1)
        self.assertEqual(struct.unpack("<i", self.fields(self.h._profile(self.sess), 307)
                                      ["hciiidieffn"])[0], 0)

    def test_below_level_boundary_still_displays_nonzero_catch_xp(self):
        _, raw = self.land(50)
        self.assert_result(raw, catch_xp=250, levels_gained=0, level=1, total=250)

    def test_level_sixty_keeps_int64_total_and_has_no_upgrade(self):
        total = experience.load_rules()["level_thresholds"][-1]["total_xp"] + 17
        with accounts.conn() as c:
            c.execute("UPDATE accounts SET level=60,exp=? WHERE userid=?", (total, self.uid))
        _, raw = self.land(50)
        fields = self.assert_result(raw, catch_xp=250, levels_gained=0,
                                    level=60, total=total + 250)
        self.assertEqual(struct.unpack("<q", fields["kpepdpjebjf"])[0], 0)

    def test_legacy_level_baseline_is_not_reported_as_fish_experience(self):
        accounts.set_level(self.uid, 2)
        _, raw = self.land(1)
        self.assert_result(raw, catch_xp=5, levels_gained=0, level=2, total=305)

    def test_original_ledger_replay_keeps_catch_xp_without_extra_award_or_upgrade(self):
        fish, first = self.land(60)
        self.assert_result(first, catch_xp=300, levels_gained=1, level=2, total=300)
        self.land(120)  # A newer catch has already moved the profile to level 3.
        dbutil.close_cached()
        self.now.return_value += 30
        _, replay = self.land(60, fish_guid=fish)
        self.assert_result(replay, catch_xp=300, levels_gained=0, level=3, total=900)
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 2)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 2)
        self.assertEqual(corf.pending(self.uid, fish)["caught_at"], 1_700_000_001.125)

    def test_non_template_species_replay_preserves_guid_and_original_capture_times(self):
        original_time = self.now.return_value
        fish, first = self.land(1000, species="n.pike")
        _, details, _ = self.result_parts(first)
        first_fish = self.fields(details["dgnoilmagpc"], 25)
        expected_filetime = 116_444_736_000_000_000 + 17_000_000_011_250_000
        for name in ("dgnoilmagpc", "iingicaldbk"):
            self.assertEqual(struct.unpack("<q", first_fish[name])[0], expected_filetime)
        self.assertEqual(first_fish["cahhdnicmbn"], fish)
        self.assertEqual(first_fish["gmafbfjkjpb"], b"\x06n.pike")

        dbutil.close_cached()
        self.now.return_value += 86400 + 600
        _, replay = self.land(1000, fish_guid=fish, species="n.pike")
        _, replay_details, _ = self.result_parts(replay)
        replay_fish = self.fields(replay_details["dgnoilmagpc"], 25)
        for name in ("cahhdnicmbn", "gmafbfjkjpb", "dgnoilmagpc", "iingicaldbk"):
            with self.subTest(field=name):
                self.assertEqual(replay_fish[name], first_fish[name])
        self.assertGreater(struct.unpack("<q", replay_fish["adhajflcpcd"])[0],
                           struct.unpack("<q", first_fish["adhajflcpcd"])[0])
        self.assertEqual(corf.pending(self.uid, fish)["caught_at"], original_time)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)
        self.assertEqual(progression.conn().execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 1)

    def test_result_profile_preserves_long_avatar_ownership_wallet_and_vitals(self):
        place = "level_003_viiveri_lake"
        for kind in ("permanent", "house"):
            self.assertTrue(travel_state.purchase(self.uid, place, kind, 0)["allowed"])
        accounts.set_money(self.uid, 123456)
        accounts.set_gold(self.uid, 789)
        vital_state.update_activity(self.uid, {"energy_cost": 0, "elapsed": 0})
        with vital_state.conn() as c:
            c.execute("UPDATE player_vitals SET energy=.25,hunger=.35,comfort=.45 WHERE userid=?",
                      (self.uid,))

        original_get = self.templates.get
        template = original_get("3/1")
        original_fields = self.fields(template, 307)
        avatar = ("https://example.invalid/" + "a" * 280).encode()
        replacements = {"jpjpjellifi": struct.pack("<H", len(avatar)) + avatar,
                        "pglnncllkih": b"\xff\xff"}
        template = template[:5] + b"".join(
            replacements.get(name, value) for name, value in original_fields.items())
        with patch.object(self.templates, "get",
                          side_effect=lambda cmd: template if cmd == "3/1" else original_get(cmd)):
            before = self.fields(self.h._profile(self.sess), 307)
            _, raw = self.land(60)
            after = self.assert_result(raw, catch_xp=300, levels_gained=1, level=2, total=300)
        for name in ("jpjpjellifi", "pglnncllkih", "nnhccgdhkfl", "cfnabcoaakm",
                     "kadfpolbmlh", "hljfpolpjeg", "dpccpdkjhjm"):
            self.assertEqual(after[name], before[name], name)
        self.assertEqual(after["jpjpjellifi"], replacements["jpjpjellifi"])
        self.assertIn(place.encode(), after["cfnabcoaakm"])
        self.assertIn((place + "_house").encode(), after["nnhccgdhkfl"])
        condition = after[vitals.PROFILE_FIELD]
        self.assertEqual(condition[:5], px.enc_object(308, b""))
        self.assertAlmostEqual(struct.unpack_from("<f", condition, 5)[0], .25)
        self.assertAlmostEqual(struct.unpack_from("<f", condition, 9)[0], .35)
        self.assertAlmostEqual(struct.unpack_from("<f", condition, 17)[0], .45)

    def assert_no_catch_award(self, fish):
        account = accounts.get_by_userid(self.uid)
        self.assertEqual(account["exp"], 0)
        self.assertEqual(account["level"], 1)
        self.assertEqual(self.sess.level, 1)
        self.assertIsNone(corf.pending(self.uid, fish))
        self.assertIsNone(corf.find(self.uid, fish))
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 0)
        connection = progression.conn()
        existing = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("catch_xp_awards", "catch_pending", "corf", "catch_history",
                      "ranking_catches", "catch_card_rolls", "player_fish_cards",
                      "catch_skill_awards", "inventory"):
            if table in existing:
                with self.subTest(table=table):
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM " + table + " WHERE userid=?",
                        (self.uid,)).fetchone()[0], 0)
        self.h._schedule_item_push.assert_not_called()

    def test_missing_null_or_failed_profile_cannot_register_or_award_a_fish(self):
        for bad_profile in (None, b"", b"\x00", RuntimeError("profile unavailable")):
            with self.subTest(profile=repr(bad_profile)):
                fish = uuid.uuid4().bytes
                fault = ({"side_effect": bad_profile} if isinstance(bad_profile, Exception)
                         else {"return_value": bad_profile})
                with patch.object(self.h, "_profile", **fault), \
                        patch.object(progression, "award_catch", wraps=progression.award_catch) as award, \
                        self.assertLogs("realtime", level="ERROR"):
                    with self.assertRaises(RpcError):
                        self.land(60, fish_guid=fish)
                award.assert_not_called()
                self.assert_no_catch_award(fish)

    def test_result_encoding_failure_rolls_back_fish_xp_history_and_card_grant(self):
        # Force a successful card draw so rollback also covers the collection
        # row created by the same catch transaction, not only XP accounting.
        fish = uuid.uuid4().bytes
        with patch.object(corf, "remember_catch", wraps=corf.remember_catch) as remember, \
                patch.object(catchprogress, "inject", side_effect=ValueError("cannot encode result")) as encode, \
                self.assertLogs("realtime", level="ERROR"):
            with self.assertRaises(RpcError):
                self.land(60, fish_guid=fish, card_roll=0)
        remember.assert_called_once()
        encode.assert_called_once()
        self.assert_no_catch_award(fish)

    def test_card_enters_personal_storage_through_result_without_separate_item_push(self):
        self.h._schedule_item_push.side_effect = RuntimeError("item push unavailable")
        fish, raw = self.land(60, card_roll=0)
        self.h._schedule_item_push.assert_not_called()
        self.assert_result(raw, catch_xp=300, levels_gained=1, level=2, total=300)
        self.assertIsNotNone(corf.pending(self.uid, fish))
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)
        connection = progression.conn()
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?", (self.uid,)).fetchone()[0], 1)
        reward = connection.execute(
            "SELECT item_guid,item_id FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
            (self.uid, fish)).fetchone()
        self.assertIsNotNone(reward)
        self.assertIsNotNone(reward["item_guid"])
        item = connection.execute(
            "SELECT item_id FROM inventory WHERE userid=? AND guid=?",
            (self.uid, reward["item_guid"])).fetchone()
        self.assertIsNone(item)
        from rf4state import cardstorage
        saved = cardstorage.get_instance(self.uid, reward["item_guid"])
        self.assertEqual((saved["item_id"], saved["state"]), (reward["item_id"], "pending"))
        start, stop = catchprogress._fields(raw, 801, 5)["iingicaldbk"]
        _, added, end = dtomodel.decode_value(catchprogress._layouts(), raw, start)
        self.assertEqual(end, stop)
        card = next(obj["fields"] for obj in added["items"] if obj["type"] == 11301)
        self.assertEqual(card[dtomodel.FIELD_GUID], reward["item_guid"])
        self.assertEqual(card[dtomodel.FIELD_CONTAINER], 18)
        self.assertIsNone(card["odflendafcg"])
        collection = card_state.list_cards(self.uid)
        self.assertEqual(len(collection), 1)
        self.assertEqual(collection[0]["item_id"], "card_c_carp")
        self.assertEqual(collection[0]["fish_guid"], fish)
        self.assertEqual(collection[0]["guid"], reward["item_guid"])

    def test_four_rod_families_show_skill_gain_and_current_category_progress(self):
        for category, rod in ((1, "tele_10112_4"), (2, "spin_6041"),
                              (3, "feeder_1001"), (11, "pilkr_1001")):
            with self.subTest(category=category, rod=rod):
                before = {cat: skill_state.get_progress(self.uid, cat) for cat in (1, 2, 3, 11)}
                _, raw = self.land(50, skill_categories=[category], rod_id=rod)
                _, _, progress = self.result_parts(raw)
                self.assertEqual(progress["ndnngghaelp"], bytes((category,)))
                self.assertAlmostEqual(struct.unpack("<f", progress["ooahcfmdjec"])[0], .1, places=6)
                self.assertEqual(progress["hfahneklkcp"], b"\x00")
                categories = self.category_snapshot(raw)
                for cat, initial in before.items():
                    expected = initial + (.1 if cat == category else 0)
                    self.assertAlmostEqual(skill_state.get_progress(self.uid, cat), expected)
                    self.assertAlmostEqual(categories[cat]["ggflehiachl"], expected, places=4)

    def test_capped_skill_has_current_total_without_false_gain(self):
        skill_state.set_progress(self.uid, 200, 3)
        _, raw = self.land(50, skill_categories=[3], rod_id="carp_1001")
        _, _, progress = self.result_parts(raw)
        self.assertEqual(progress["ndnngghaelp"], b"\x00")
        self.assertEqual(struct.unpack("<f", progress["ooahcfmdjec"])[0], 0)
        self.assertEqual(progress["hfahneklkcp"], b"\x00")
        self.assertEqual(self.category_snapshot(raw)[3]["ggflehiachl"], 200)
        self.assertEqual(skill_state.get_progress(self.uid, 3), 200)

    def test_trophy_and_super_trophy_increment_badge_but_regular_fish_does_not(self):
        for weight, grade, stars in ((1000, 2, 0), (1800, 3, 1), (2900, 4, 2)):
            with self.subTest(weight=weight):
                fish, raw = self.land(weight)
                self.assertEqual(corf.pending(self.uid, fish)["fish_size"], grade)
                self.assertEqual(self.badge(raw), stars)
                self.assertEqual(playerrecords.trophy_count(self.uid), stars)
                self.assertEqual(self.fields(self.h._profile(self.sess), 307)["kgpgemhhiik"],
                                 struct.pack("<i", stars))
        totals = playerrecords.profile(self.uid)["overall"]
        self.assertEqual((totals["trophy_count"], totals["super_count"]), (1, 1))

    def test_replay_after_newer_catch_never_reawards_skills_stars_or_history(self):
        fish, _ = self.land(1800, skill_categories=[3], rod_id="picker_1001")
        self.land(2900, skill_categories=[3], rod_id="carp_1001")
        self.assertAlmostEqual(skill_state.get_progress(self.uid, 3), .2)
        dbutil.close_cached()
        self.now.return_value += 30
        _, raw = self.land(1800, fish_guid=fish, skill_categories=[2], rod_id="spin_6041")
        _, _, progress = self.result_parts(raw)
        self.assertEqual(progress["ndnngghaelp"], b"\x00")
        self.assertEqual(struct.unpack("<f", progress["ooahcfmdjec"])[0], 0)
        self.assertEqual(progress["hfahneklkcp"], b"\x00")
        self.assertAlmostEqual(self.category_snapshot(raw)[3]["ggflehiachl"], .2, places=4)
        self.assertEqual(skill_state.get_progress(self.uid, 2), 0)
        self.assertAlmostEqual(skill_state.get_progress(self.uid, 3), .2)
        self.assertEqual(self.badge(raw), 2)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 2)
        for table in ("catch_xp_awards", "catch_skill_awards", "catch_history"):
            with self.subTest(table=table):
                self.assertEqual(progression.conn().execute(
                    "SELECT COUNT(*) FROM " + table + " WHERE userid=?", (self.uid,)).fetchone()[0], 2)

    def test_crossing_native_unlock_threshold_updates_notification_and_skill_tree(self):
        # The captured float tree unlocks Bolognese fishing (503) at 30%.
        skill_state.set_progress(self.uid, 29.9, 1)
        _, raw = self.land(50, skill_categories=[1])
        _, _, progress = self.result_parts(raw)
        self.assertEqual(progress["hfahneklkcp"], b"\x07\x03245\x01\x00" + struct.pack("<i", 503))
        self.assertEqual(progress["ndnngghaelp"], b"\x01")
        self.assertAlmostEqual(struct.unpack("<f", progress["ooahcfmdjec"])[0], .1, places=6)
        category = self.category_snapshot(raw)[1]
        self.assertEqual(category["ggflehiachl"], 30)
        children = {item["fields"]["iiijkdapekg"]: item["fields"]
                    for item in category["hfahneklkcp"]["items"]}
        self.assertTrue(children[503]["amfiahegdje"])
        self.assertFalse(children[504]["amfiahegdje"])
        self.assertEqual(children[503]["dlmaaeecbci"], 30)

    def test_skill_encoding_failure_rolls_back_skills_and_entire_catch(self):
        skill_state.set_progress(self.uid, 100, 1)
        fish = uuid.uuid4().bytes
        with patch.object(skills, "build_categories_array", return_value=None), \
                self.assertLogs("realtime", level="ERROR"):
            with self.assertRaises(RpcError):
                self.land(1800, fish_guid=fish, card_roll=0, skill_categories=[1])
        self.assertEqual(skill_state.get_progress(self.uid, 1), 100)
        self.assert_no_catch_award(fish)

    def public_board(self, name, kind="DEF"):
        args = px.encode_args([px.enc_string(name), bytes((px.T_INT32,)) + px.i32(0),
                               px.enc_string(kind), px.enc_string("zh-CN")], tail=0)
        raw = rankings.records_reply(args, now=int(self.now.return_value))
        self.assertEqual(raw[:1], b"\x08")
        self.assertEqual(struct.unpack_from("<I", raw, 1)[0], len(raw) - 5)
        return json.loads(raw[5:])["records"]

    def test_landed_rod_updates_all_tackle_boards_and_replay_keeps_original(self):
        self.land(6000, rod_id="spin_10001_S60ML")
        ul_fish, _ = self.land(2000, rod_id="spin_10003_S60UL")
        self.land(3000, rod_id="tele_10012_tl16")
        self.land(4000, rod_id="picker_10052_P300-MH")
        self.land(5000, rod_id="pilkr_10208_f88")
        self.land(1000, rod_id="spin_10001_S60L")
        for board in ("absolute", "weekly", "level_001_lake"):
            # L 包含 UL 竿，所以同一鱼种的最佳仍是 2000 的超轻鱼。
            for kind, weight in (("DEF", 6000), ("UL", 2000), ("L", 2000),
                                 ("TL", 3000), ("BL", 4000), ("SEA", 5000)):
                with self.subTest(board=board, kind=kind):
                    records = self.public_board(board, kind)[0]["records"]
                    self.assertEqual([r["weight"] for r in records], [weight])
                    self.assertEqual(records[0]["user"]["id"], self.uid)
        # A later replay with another rod cannot alter the committed equipment.
        self.land(2000, fish_guid=ul_fish, rod_id="tele_10012_tl16")
        dbutil.close_cached()
        self.assertEqual(self.public_board("absolute", "UL")[0]["records"][0]["weight"], 2000)
        self.assertEqual(self.public_board("absolute", "TL")[0]["records"][0]["weight"], 3000)

    def test_public_reset_keeps_personal_history_and_new_catches_update_ruler_and_boards(self):
        old = uuid.uuid4().bytes
        with dbutil.write_transaction(progression.conn()) as c:
            c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (self.uid, old, "c_carp", 6000, 10, 10, 1,
                       json.dumps({"grade": 4}), "level_001_lake", int(self.now.return_value) - 60))
            playerrecords.record_capture(c, self.uid, old, grade=4)
        # Establish the one-time reset with an old, current-week record present.
        cutoff = catchrecords.epoch_rowid()
        for board in ("weekly", "absolute", "level_001_lake"):
            self.assertEqual(self.public_board(board), [])
        for weight, prior in ((800, 0), (1000, 800)):
            _, raw = self.land(weight)
            _, details, _ = self.result_parts(raw)
            # Wire order: valuable/trophy/super thresholds, absolute/pond/
            # weekly/personal prior maxima. Never use the newly landed fish
            # as its own prior record or leak the captured sample values.
            wanted = {"npcplhcecoo": 138, "gcfbpdfcdil": 1800, "neknpkeljld": 2900,
                      "mjccpipjmbe": prior, "jkjoaibjnpf": prior,
                      "jnhhafmonen": prior, "cljakkphone": 6000}
            for name, expected in wanted.items():
                with self.subTest(weight=weight, field=name):
                    self.assertEqual(struct.unpack("<i", details[name])[0], expected)
            for board in ("weekly", "absolute", "level_001_lake"):
                records = self.public_board(board)
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["records"][0]["weight"], weight)
            self.assertEqual(catchrecords.epoch_rowid(), cutoff)
        dbutil.close_cached()
        self.assertEqual(catchrecords.epoch_rowid(), cutoff)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 3)
        for board in ("weekly", "absolute", "level_001_lake"):
            self.assertEqual(self.public_board(board)[0]["records"][0]["weight"], 1000)


if __name__ == "__main__":
    unittest.main()
