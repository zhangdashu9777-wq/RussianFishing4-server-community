"""Activity persistence/protocol and real event hooks, always disposable saves."""
from concurrent.futures import ThreadPoolExecutor
import importlib
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from rf4server import dtomodel, playerrecords as protocol
from rf4state import accounts, cafe, corf, dbutil, playerrecords, playerstats, progression, wear


class PlayerStatisticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-activity-")
        self.db = str(Path(self.tmp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", self.db)
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("statistics", level=1)
        self.other = accounts.create("other-statistics", level=1)

    def tearDown(self):
        dbutil.close_cached()
        with progression._online_lock:
            for key in list(progression._online):
                if key[0] == str(Path(self.db).absolute()):
                    progression._online.pop(key)
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def stats(self, uid=None):
        return playerstats.snapshot(self.uid if uid is None else uid)

    def test_first_account_is_zero_and_replay_is_account_scoped(self):
        self.assertTrue(all(self.stats()[field] == 0 for field in playerstats.COUNTERS))
        for uid in (self.uid, self.other):
            self.assertTrue(playerstats.record_escape(uid, b"F" * 16))
            self.assertFalse(playerstats.record_escape(uid, b"F" * 16))
        dbutil.close_cached()
        self.assertEqual(self.stats()["escaped_fish"], 1)
        self.assertEqual(self.stats(self.other)["escaped_fish"], 1)

    def test_cast_record_keeps_longest_equipment_and_does_not_upgrade_replay(self):
        types = protocol.casting_equipment_types("boatr_10213_012", "bclp_5004")
        self.assertEqual(types, (16, 2))
        playerstats.record_cast(self.uid, "one", distance_m=25, rod_id="boatr_10213_012",
                                reel_id="bclp_5004", rod_type=types[0], reel_type=types[1])
        playerstats.record_cast(self.uid, "one", distance_m=999, rod_id="other")
        playerstats.record_cast(self.uid, "short", distance_m=10, rod_id="short-rod")
        self.assertEqual(self.stats()["casts"], 2)
        self.assertEqual(self.stats()["cast_distance_m"], 25)
        self.assertEqual(self.stats()["cast_rod_id"], "boatr_10213_012")
        playerstats.record_cast(self.uid, "long", distance_m=50.5, rod_id="long-rod")
        self.assertEqual(self.stats()["cast_distance_m"], 50.5)
        self.assertIsNone(self.stats()["cast_reel_id"])

    def test_invalid_cast_or_rolled_back_event_has_no_partial_counter(self):
        for distance in (float("nan"), float("inf"), -1, 10001):
            with self.assertRaises(ValueError):
                playerstats.record_cast(self.uid, "bad", distance_m=distance)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with dbutil.write_transaction(playerstats.conn()) as c:
                playerstats.record_cast(self.uid, "retry", distance_m=30, rod_id="rod", connection=c)
                raise RuntimeError("rollback")
        self.assertEqual(self.stats()["casts"], 0)
        self.assertTrue(playerstats.record_cast(self.uid, "retry"))

    def test_parallel_event_replays_count_once(self):
        def award(_):
            try:
                return playerstats.record_escape(self.uid, "concurrent")
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(award, range(8))), 1)
        self.assertEqual(self.stats()["escaped_fish"], 1)

    def test_online_accumulates_union_of_sessions_and_excludes_offline(self):
        progression.session_open(self.uid, "a", now=100)
        progression.session_open(self.uid, "b", now=120)
        progression.session_touch(self.uid, now=140)
        progression.session_touch(self.uid, now=130)  # clock regression cannot charge twice
        progression.session_close(self.uid, "a", now=150)
        progression.session_close(self.uid, "b", now=160)
        progression.session_touch(self.uid, now=9999)
        progression.session_open(self.uid, "next", now=10000)
        progression.session_close(self.uid, "next", now=10010)
        self.assertEqual(self.stats()["online_seconds"], 70)
        self.assertEqual(self.stats(self.other)["online_seconds"], 0)
        self.assertEqual(protocol.activity_object(self.stats())["fields"]["dijnfpacgko"], 28)

    def test_total_online_is_not_limited_to_happy_hour(self):
        progression.session_open(self.uid, "a", now=100)
        progression.session_close(self.uid, "a", now=7300)
        self.assertEqual(self.stats()["online_seconds"], 7200)
        self.assertEqual(protocol.activity_object(self.stats())["fields"]["dijnfpacgko"], 2880)

    def test_gear_counts_new_damage_not_component_replays_or_normal_wear(self):
        rod, reel = b"R" * 16, b"W" * 16
        wear.set_broken(self.uid, rod, "rod.blank")
        wear.set_broken(self.uid, rod, "rod.blank")
        wear.set_broken(self.uid, reel, "reel.gear")
        wear.set_broken(self.uid, reel, "reel.bearing")
        wear.tick(self.uid, b"O" * 16, "reel.oil", wear.LIMITS["reel.oil"])
        self.assertEqual((self.stats()["broken_rods"], self.stats()["broken_reels"]), (1, 1))
        wear.repair_gear(self.uid, reel, "reel.gear")
        wear.set_broken(self.uid, reel, "reel.gear")
        self.assertEqual(self.stats()["broken_reels"], 1)
        wear.repair_gear(self.uid, reel, "reel.gear")
        wear.repair_gear(self.uid, reel, "reel.bearing")
        wear.set_broken(self.uid, reel, "reel.gear")
        self.assertEqual(self.stats()["broken_reels"], 2)
        self.assertEqual(self.stats(self.other)["broken_reels"], 0)

    def test_damage_and_statistics_roll_back_together(self):
        playerstats.conn()
        with patch.object(playerstats, "record", side_effect=RuntimeError("event failure")):
            with self.assertRaisesRegex(RuntimeError, "event failure"):
                wear.set_broken(self.uid, b"R" * 16, "rod.blank")
        self.assertFalse(wear.is_broken(self.uid, b"R" * 16, "rod.blank"))
        self.assertEqual(self.stats()["broken_rods"], 0)

    def offer(self):
        place, order, fish = "level_001_lake", b"O" * 16, b"F" * 16
        now = int(time.time())
        offer = dict(guid=order, place=place, species="c.carp", grade=2,
                     weight_g=1000, count=1, reward_cents=100, expires_at=now+1000, created_at=now)
        with cafe.conn() as c:
            cafe._insert(c, self.uid, place, offer)
        corf.add(self.uid, fish, "c.carp", 1200, .5, place=place)
        return place, order, fish

    def test_cafe_count_only_successful_order_and_survives_replay(self):
        place, order, fish = self.offer()
        with patch.object(cafe, "make_offer", return_value=None):
            self.assertEqual(cafe.deliver(self.other, place, order, [fish])["status"], "no_offer")
            self.assertEqual(cafe.deliver(self.uid, place, order, [b"X"*16])["status"], "bad_fish")
            self.assertEqual(cafe.deliver(self.uid, place, order, [fish])["status"], "ok")
            self.assertEqual(cafe.deliver(self.uid, place, order, [fish])["status"], "no_offer")
        self.assertEqual(self.stats()["cafe_orders"], 1)
        self.assertEqual(self.stats(self.other)["cafe_orders"], 0)

    def test_cafe_money_fish_order_and_statistics_are_atomic(self):
        place, order, fish = self.offer()
        before = accounts.get_money(self.uid)
        with patch.object(cafe, "make_offer", return_value=None), \
             patch.object(playerstats, "record", side_effect=RuntimeError("event failure")):
            with self.assertRaises(RuntimeError):
                cafe.deliver(self.uid, place, order, [fish])
        self.assertEqual(accounts.get_money(self.uid), before)
        self.assertIsNotNone(corf.find(self.uid, fish))
        self.assertIsNotNone(cafe.find_offer(self.uid, order))
        self.assertEqual(self.stats()["cafe_orders"], 0)

    def test_competition_hook_requires_authoritative_result_and_deduplicates(self):
        with dbutil.write_transaction(playerstats.conn()) as c:
            self.assertTrue(playerstats.record_competition_result(self.uid, "lost", won=False, connection=c))
            self.assertFalse(playerstats.record_competition_result(self.uid, "lost", won=True, connection=c))
            self.assertTrue(playerstats.record_competition_result(self.uid, "win", won=True, connection=c))
            self.assertFalse(playerstats.record_competition_result(self.uid, "win", won=True, connection=c))
        self.assertEqual((self.stats()["competitions_played"], self.stats()["competitions_won"]), (2, 1))

    def test_activity_and_lost_fish_use_native_fields_and_strict_length(self):
        playerstats.record_escape(self.uid, "lost")
        playerstats.record_cast(self.uid, "cast", distance_m=41.5, rod_id="rod", reel_id="reel",
                                rod_type=3, reel_type=2)
        for key in ("broken_rods", "broken_reels", "cafe_orders"):
            playerstats.record(self.uid, key, key)
        snapshot = playerrecords.profile(self.uid)
        self.assertEqual(protocol.statistics_object(snapshot)["fields"]["lhfgbohodag"], 1)
        activity = protocol.activity_object(snapshot["activity"])
        encoded = dtomodel.encode_value(protocol._layouts(), activity)
        # Independently walk 322 and nested 315, proving all wire byte widths.
        self.assertEqual(encoded[:5], b"\x01\x42\x01\x00\x00")
        # 第 2 个 Int32 是奖励卡开关（322.idlonejkjfo，客户端要求 >15），
        # 与 templates.build_profile 的 max(level,16) 同口径，不是统计计数。
        self.assertEqual(struct.unpack_from("<4i", encoded, 5), (0, 16, 1, 1))
        self.assertEqual(encoded[21:26], b"\x01\x3b\x01\x00\x00")
        self.assertEqual(struct.unpack_from("<fB", encoded, 26), (41.5, 3))
        self.assertEqual(encoded[31:35], b"\x03rod")
        self.assertEqual(encoded[35:41], b"\x02\x04reel")
        self.assertEqual(struct.unpack_from("<3i", encoded, 41), (1, 0, 0))
        self.assertEqual(len(encoded), 53)

    def test_real_login_and_entry_profile_bytes_preserve_all_other_fields(self):
        from rf4server import fishing_tours
        from rf4server.templates import Templates
        templates = Templates()
        playerstats.record_cast(self.uid, "cast", distance_m=41.5, rod_id="rod", reel_id="reel")
        expected = dtomodel.encode_value(protocol._layouts(), protocol.activity_object(self.stats()))
        for cmd in ("3/1", "1/14"):
            with self.subTest(cmd=cmd):
                original = templates.get(cmd)
                offset = original.index(b"\x01\x33\x01\x00\x00")
                profile = original[offset:]
                start, end = fishing_tours.profile_spans(profile)["doibcbkdbee"]
                after = protocol.inject_profile(profile, self.uid)
                new_start, new_end = fishing_tours.profile_spans(after)["doibcbkdbee"]
                self.assertEqual(after[new_start:new_end], expected)
                self.assertEqual(after[:new_start], profile[:start])
                self.assertEqual(after[new_end:], profile[end:])

    def handler(self):
        from rf4server.handlers import Handlers, PlayerSession, USE_ITEM_OK
        from rf4server.templates import Templates
        h = Handlers(Templates())
        sess = PlayerSession("activity", self.uid, "statistics", 1)
        rod, reel = b"R" * 16, b"W" * 16
        h._system_id_of = Mock(side_effect=lambda _sess, guid:
                               "boatr_10213_012" if guid == rod else "bclp_5004")
        h._load_rig = Mock(return_value={"reel": reel})
        h._assert_rig_usable = Mock()
        h._rig_hook = Mock(return_value=(b"H" * 16, 100))
        h._throw_response = Mock(return_value=USE_ITEM_OK)
        h._schedule_bite = Mock()
        h._skill_bonus = Mock(return_value=None)
        h._learn_skill = Mock(return_value=None)
        return h, sess, rod

    def test_real_cast_protocol_counts_14_2_once_not_ready_or_failed_cast(self):
        from rf4proto.wire import RpcError
        h, sess, rod = self.handler()
        def cast_args(distance):
            return (b"\x03\x00\x0c" + rod + b"\x01\x13\x00\x00\x00"
                    + struct.pack("<2f", distance, 0) + b"\x00")
        sess.rpc_request_id = "cast-1"
        h.handle("14/2", cast_args(25), sess)
        h.handle("14/3", b"\x02\x00\x0c" + rod, sess)
        h.handle("14/3", b"\x02\x00\x0c" + rod, sess)
        h.handle("14/2", cast_args(99), sess)  # duplicate request does not replace record
        self.assertEqual((self.stats()["casts"], self.stats()["cast_distance_m"]), (1, 25))
        sess.rpc_request_id = "cast-2"
        h.handle("14/2", cast_args(40), sess)
        self.assertEqual((self.stats()["casts"], self.stats()["cast_distance_m"]), (2, 40))
        self.assertEqual((self.stats()["cast_rod_type"], self.stats()["cast_reel_type"]), (16, 2))
        h._assert_rig_usable.side_effect = RpcError("broken")
        sess.rpc_request_id = "cast-failed"
        with self.assertRaises(RpcError):
            h.handle("14/2", cast_args(60), sess)
        self.assertEqual(self.stats()["casts"], 2)

    def test_real_loss_hooks_ignore_empty_pending_settled_and_repeated_fish(self):
        h, sess, rod = self.handler()
        st = h._rig_state(self.uid, rod)
        st.update(in_water=True, fish_guid=b"E"*16)
        h._record_fish_loss(sess, st)
        self.assertEqual(self.stats()["escaped_fish"], 0)
        st.update(accepted_fish={"species": "perch"}, landing_pending=True)
        h._record_fish_loss(sess, st)
        self.assertEqual(self.stats()["escaped_fish"], 0)
        st["landing_pending"] = False
        with patch.object(progression, "catch_awarded", return_value=True):
            h._record_fish_loss(sess, st)
        self.assertEqual(self.stats()["escaped_fish"], 0)
        self.assertTrue(h._maybe_rehook(sess, rig=rod, confirmed_loss=True))
        self.assertEqual(self.stats()["escaped_fish"], 1)
        st.update(in_water=True, fish_guid=b"E"*16, accepted_fish={"species": "perch"})
        h._end_broken_cast(sess, rod)
        h._end_broken_cast(sess, rod)
        self.assertEqual(self.stats()["escaped_fish"], 1)
        st.update(in_water=True, fish_guid=b"N"*16, fight_had_fish=True)
        h._end_broken_cast(sess, rod)
        self.assertEqual(self.stats()["escaped_fish"], 2)

    def test_cast_record_and_broken_gear_refresh_native_cached_profile(self):
        from rf4server import fishing_tours, vitals
        h, sess, rod = self.handler()
        h._conn = Mock(session=sess)
        sess.rpc_request_id = "record-push"
        h._record_cast(sess, rod, 42.5)
        h._record_cast(sess, rod, 60)  # replay cannot create another stat push
        wear.set_broken(self.uid, rod, "rod.blank")
        h._rig_state(self.uid, rod)["in_water"] = True
        h._end_broken_cast(sess, rod)
        pushes = [call.args[2] for call in h._conn.push.call_args_list if call.args[:2] == (2, 1)]
        self.assertEqual(len(pushes), 2)
        for index, payload in enumerate(pushes):
            self.assertEqual(payload[-1:], b"\x01")
            profile = payload[7:-1]
            start, end = fishing_tours.profile_spans(profile)["doibcbkdbee"]
            _, activity, stop = dtomodel.decode_value(protocol._layouts(), profile, start)
            self.assertEqual(stop, end)
            fields = activity["fields"]
            self.assertEqual(fields["kcffmbgklni"], index)
            self.assertEqual(fields["bmddmjhnpgc"]["fields"]["cdhmoecfblh"], 42.5)
            self.assertEqual(vitals.read_profile(profile)["gnijkfnhcbl"], 0)


if __name__ == "__main__":
    unittest.main()
