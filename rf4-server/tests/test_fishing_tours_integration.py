"""Real tour RPC flow using temporary accounts; no game or socket is started."""
import importlib
import math
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import baitplan, dtomodel, fishing_tours, items, travel as map_travel, tutorial
from rf4server.handlers import Handlers, PlayerSession, template_map_name
from rf4server.templates import Templates
from rf4state import (accounts, boattickets, dbutil, equipment, fishing_tours as state,
                      inventory, places, playerstats, progression, rigs)


class FishingToursIntegrationTests(unittest.TestCase):
    COPPER = "level_018_moskitnoe"
    SEA = "level_012_north_sea"

    @classmethod
    def setUpClass(cls):
        cls.tpl = Templates()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-tour-rpc-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.tmp.name) / "test.db"))
                p.start(); self.patches.append(p)
        self.clock = patch("time.time", return_value=1700000000.0)
        self.now = self.clock.start()
        self.uid = accounts.create("tour-rpc", level=1)
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        accounts.set_money(self.uid, 1000000)
        accounts.set_gold(self.uid, 1000)
        self.sess = PlayerSession("tour-rpc", self.uid, "traveler", 1)
        self.h = Handlers(self.tpl)
        self.h._conn = Mock()
        # Keep production payload generation, disable background push threads.
        self.h._push_element_refresh = Mock()
        self.h._schedule_inventory_sync = Mock()
        self.h._schedule_rig_push = Mock()
        places.save(self.uid, "level_001_lake")

    def tearDown(self):
        # Close while the temporary DB and deterministic clock are still bound.
        progression.session_close(self.uid, self.sess.token)
        self.clock.stop()
        dbutil.close_cached()
        for p in reversed(self.patches): p.stop()
        self.tmp.cleanup()

    def call(self, cmd, args):
        return self.h.handle(cmd, px.REQUEST_PREFIX + px.encode_args(args, tail=0), self.sess)

    def buy(self, place, gold=False, price=None):
        rec = fishing_tours.offer(place)
        price = rec["gold" if gold else "silver_cents"] if price is None else price
        return self.call("3/38", [px.enc_string(place), b"\x0e" if gold else b"\x0f", px.enc_long(price)])

    def enter(self, place):
        return self.call("1/14", [px.enc_string(place), bytes((px.T_UINT32,)) + px.u32(0)])

    def assert_native_remaining(self, payload, place, seconds, *, active=True):
        """Read the native 1506 wire order, then run its countdown formula.

        Unlike a state-only test this checks the final map response, including
        its nested profile, account clock, typed array and raw Boolean byte.
        """
        if payload[:5] == px.enc_object(98765, b""):
            start, end = tutorial.entry_profile_span(payload)
            payload = payload[start:end]
        spans = fishing_tours.profile_spans(payload)
        start, end = spans[fishing_tours.TOURS_FIELD]
        raw = payload[start:end]
        self.assertEqual(raw[:5], b"\x03\x03181")
        count = struct.unpack_from("<H", raw, 5)[0]
        pos, found = 7, None
        for _ in range(count):
            self.assertEqual(raw[pos:pos + 5], px.enc_object(1506, b""))
            pos += 5
            size = raw[pos]
            name = raw[pos + 1:pos + 1 + size].decode("utf-8")
            pos += 1 + size
            purchases, duration, enabled, origin = struct.unpack_from("<iiBi", raw, pos)
            self.assertIn(enabled, (0, 1))
            pos += 13
            if name == place:
                found = (purchases, duration, enabled, origin)
        self.assertEqual(pos, len(raw))
        self.assertIsNotNone(found)
        _, duration, enabled, origin = found
        self.assertEqual(bool(enabled), active)
        clock = fishing_tours.clock_base(payload)
        displayed = duration + min(origin, clock + 3) - (clock + 3) if enabled else duration
        self.assertEqual(displayed, math.ceil(max(0, seconds) * 24 / 60))
        return clock

    def check_map_change_and_five_hour_deadline(self, place, *, coupon):
        # A pre-existing account clock catches comparisons with stale captured
        # clocks that a new account's zero-minute fixture would conceal.
        progression.session_open(self.uid, self.sess.token, now=int(self.now.return_value) - 60000)
        self.h._schedule_ticket_sync = Mock()
        if coupon:
            item_id = fishing_tours.offer(place)["ticket_id"]
            guid, _ = inventory.add_purchase(self.uid, item_id, stackable=False)
            reply = self.call("4/8", [bytes((px.T_INT32,)) + px.i32(0), b"\x0c" + guid])
            self.assertEqual(reply[:5], px.enc_object(800, b""))
            self.assertIsNone(inventory.find_by_guid(self.uid, guid))
            # The one-use paper coupon is consumed now; its persisted travel
            # right is what must survive leaving the map and reconnecting.
            self.assertEqual(state.active(self.uid, place)["source"], "coupon")
        else:
            self.buy(place)
        self.now.return_value += 7200
        self.assertEqual(state.active(self.uid, place)["status"], "pending")
        first = self.enter(place)
        first_clock = self.assert_native_remaining(first, place, 18000)
        self.assertGreaterEqual(first_clock, 24000)
        initial = state.active(self.uid, place)
        started, deadline, grant = initial["started_at"], initial["expires_at"], initial["grant_id"]
        self.assertEqual(deadline - started, 18000)
        assets = {bytes(row["asset_guid"]) for row in state.asset_rows(self.uid, place)}

        # Match the native map-selection RPC sequence, including a fresh scene
        # initialization and ordinary inventory reads on the destination map.
        self.now.return_value = started + 60
        for target in ("level_001_lake", "level_003_viiveri_lake", place):
            self.call("1/12", [px.enc_string(target)])
        self.assert_native_remaining(self.enter("level_001_lake"), place, 17940)
        # 离图收回：在别的地图背包里看不到租赁装备。
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) is None for guid in assets))
        # 账本行保留但旧实例作废；回图重新配发一批新实例（初始状态）。
        self.assertTrue(all(row["revoked_at"] is not None
                            for row in state.asset_rows(self.uid, place, include_revoked=True)
                            if bytes(row["asset_guid"]) in assets))
        self.call("3/18", [])
        self.call("4/4", [])
        self.call("4/5", [])
        self.assert_native_remaining(self.enter(place), place, 17940)
        fresh = {bytes(row["asset_guid"]) for row in state.asset_rows(self.uid, place)}
        self.assertEqual(len(fresh), len(assets))
        self.assertTrue(fresh.isdisjoint(assets))
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) is not None for guid in fresh))

        # 离线约三小时：旅行计时暂停，重连后仍剩在线消耗后的 17940 秒。
        # Recreate connections/handlers instead of retaining a session clock
        # anchor or an open SQLite connection across reconnect.
        progression.session_close(self.uid, self.sess.token)
        dbutil.close_cached()
        self.now.return_value = started + 10800
        self.h = Handlers(self.tpl)
        self.h._conn = Mock()
        self.h._push_element_refresh = Mock()
        self.h._schedule_inventory_sync = Mock()
        self.h._schedule_rig_push = Mock()
        self.h._schedule_ticket_sync = Mock()
        self.sess = PlayerSession("tour-reconnected", self.uid, "traveler", 1)
        progression.session_open(self.uid, self.sess.token)
        self.assert_native_remaining(self.call("3/1", []), place, 17940)
        self.call("3/18", [])
        self.assert_native_remaining(self.enter("level_001_lake"), place, 17940)
        self.assertEqual(places.load(self.uid), place)  # automatic login restoration
        current = state.active(self.uid, place)
        self.assertEqual((current["started_at"], current["expires_at"], current["grant_id"]),
                         (started, deadline, grant))

        # 在线再玩到第 17999 秒仍然有效；第 18000 秒到期并回收配发装备。
        self.now.return_value = started + 10800 + 17939
        self.assert_native_remaining(self.enter(place), place, 0.1)
        live_assets = {bytes(row["asset_guid"])
                       for row in state.asset_rows(self.uid, place)}
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) is not None
                            for guid in live_assets))
        self.now.return_value += 1
        self.assert_native_remaining(self.call("3/1", []), place, 0, active=False)
        self.assertIsNone(state.active(self.uid, place))
        self.assertTrue(all(inventory.find_by_guid(self.uid, guid) is None
                            for guid in live_assets))
        expired = state.get_entitlement(self.uid, place)
        self.assertEqual((expired["started_at"], expired["expires_at"], expired["grant_id"]),
                         (started, deadline, grant))

    def test_copper_coupon_survives_map_changes_and_expires_after_five_real_hours(self):
        self.check_map_change_and_five_hour_deadline(self.COPPER, coupon=True)

    def test_sea_coupon_survives_map_changes_and_expires_after_five_real_hours(self):
        self.check_map_change_and_five_hour_deadline(self.SEA, coupon=True)

    def test_copper_purchase_survives_map_changes_and_expires_after_five_real_hours(self):
        self.check_map_change_and_five_hour_deadline(self.COPPER, coupon=False)

    def test_sea_purchase_survives_map_changes_and_expires_after_five_real_hours(self):
        self.check_map_change_and_five_hour_deadline(self.SEA, coupon=False)

    def test_entry_slots_never_reference_rental_gear_after_reconnect(self):
        """重登进图时装备槽不能引用租赁竿，否则客户端场景初始化会卡住。"""
        self.buy(self.SEA)
        self.enter(self.SEA)
        rod = next(bytes(row["asset_guid"]) for row in state.asset_rows(self.uid, self.SEA)
                   if row["slot"] == "rod")
        equipment.set_slot(self.uid, 4, rod)
        equipment.remember_rod(self.uid, rod)
        payload = self.h._fix_place_slots(self.tpl.get("1/14"), self.sess)
        self.assertIsNotNone(payload)
        lay, pos = items.layouts(), 5
        for field in lay.get(98765)["fields"]:
            end = map_travel._skip_field(lay, 98765, field, payload, pos)
            if field["name"] == "mffkgngcfgb":
                raw = payload[pos:end]
                self.assertEqual(raw[:4], b"\x03\x0265")
                count = struct.unpack_from("<H", raw, 4)[0]
                at = 6
                for _ in range(count):
                    self.assertEqual(raw[at:at + 5], b"\x01\x88\x00\x00\x00")
                    self.assertNotEqual(raw[at + 7:at + 23], rod)
                    at += 23
                break
            pos = end
        else:
            self.fail("map entry equipment slots are missing")

    def test_purchase_returns_profile_and_first_entry_is_free_with_prepared_gear(self):
        reply = self.buy(self.COPPER)
        self.assertEqual(reply[:5], b"\x01\x33\x01\x00\x00")
        self.assertEqual(accounts.get_money(self.uid), 1000000 - 29800)
        self.assertEqual(state.active(self.uid, self.COPPER)["status"], "pending")
        self.assertEqual(inventory.list_items(self.uid), [])
        self.assertEqual(template_map_name(self.enter(self.COPPER)), self.COPPER)
        self.assertEqual(accounts.get_money(self.uid), 1000000 - 29800)
        rec = state.active(self.uid, self.COPPER)
        self.assertEqual(rec["expires_at"] - rec["started_at"], 18000)
        assets = state.asset_rows(self.uid, self.COPPER)
        self.assertEqual(len(assets), len(fishing_tours.offer(self.COPPER)["rental_items"]))
        rods = rigs.list_all(self.uid)
        self.assertEqual(len(rods), 1)
        for guid, _ in rods:
            self.assertIsNotNone(self.h._element_for_guid(self.sess, guid))

    def test_stale_quote_and_insufficient_money_have_no_effect(self):
        with self.assertRaises(RpcError): self.buy(self.COPPER, price=1)
        accounts.set_gold(self.uid, 1)
        with self.assertRaises(RpcError): self.buy(self.SEA, gold=True)
        self.assertEqual(state.list_entitlements(self.uid), [])
        self.assertEqual(accounts.get_money(self.uid), 1000000)

    def test_duplicate_transport_request_deduplicates_but_new_calls_extend_to_limit(self):
        self.sess.rpc_request_id = "connection:1"
        self.buy(self.COPPER); self.buy(self.COPPER)
        self.assertEqual(accounts.get_money(self.uid), 1000000 - 29800)
        self.enter(self.COPPER)
        deadline = state.active(self.uid, self.COPPER)["expires_at"]
        for n in (2, 3):
            self.sess.rpc_request_id = f"connection:{n}"
            self.buy(self.COPPER)
        self.assertEqual(state.active(self.uid, self.COPPER)["expires_at"], deadline + 36000)
        self.sess.rpc_request_id = "connection:4"
        with self.assertRaises(RpcError): self.buy(self.COPPER)
        self.assertEqual(accounts.get_money(self.uid), 1000000 - 3 * 29800)

    def test_coupon_response_removes_ticket_and_grants_only_its_map(self):
        ticket = fishing_tours.offer(self.COPPER)["ticket_id"]
        guid, _ = inventory.add_purchase(self.uid, ticket, stackable=False)
        reply = self.call("4/8", [bytes((px.T_INT32,)) + px.i32(0), b"\x0c" + guid])
        self.assertEqual(reply[:5], b"\x01\x20\x03\x00\x00")
        self.assertIn(guid, reply)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        self.assertIsNone(state.active(self.uid, self.SEA))
        self.assertEqual(accounts.get_money(self.uid), 1000000)
        self.enter(self.COPPER)
        self.assertTrue(state.active(self.uid, self.COPPER)["active"])

    def test_expiry_reclaims_rentals_and_preserves_same_item_owned_by_player(self):
        self.buy(self.COPPER); self.enter(self.COPPER)
        assets = state.asset_rows(self.uid, self.COPPER)
        owned, _ = inventory.add_purchase(self.uid, assets[0]["item_id"], stackable=False)
        self.now.return_value += 18000
        self.call("3/1", [])
        self.assertIsNotNone(inventory.find_by_guid(self.uid, owned))
        self.assertTrue(all(inventory.find_by_guid(self.uid, a["asset_guid"]) is None for a in assets))
        self.assertIsNone(state.active(self.uid, self.COPPER))
        self.assertEqual(state.get_entitlement(self.uid, self.COPPER)["purchase_count"], 1)
        self.assertTrue(any(c.args[:2] == (4, 21) for c in self.h._conn.push.call_args_list))

    def test_norway_boat_ticket_uses_tour_deadline_and_game_clock(self):
        self.buy(self.SEA, gold=True); self.enter(self.SEA)
        self.assertEqual(accounts.get_gold(self.uid), 905)
        boat = next(a for a in state.asset_rows(self.uid, self.SEA) if a["item_id"].startswith("ticket_boat_"))
        self.now.return_value += 15000
        self.call("3/1", [])
        active, start = self.h._tour_boat_state(self.sess, boat["asset_guid"])
        anchor = self.sess.tour_clock_anchor
        clock = anchor[0] + (self.now.return_value - anchor[1]) * 24 / 60
        self.assertTrue(active)
        self.assertEqual(7200 + min(start, clock - 1) - (clock - 1), 1200)
        response = self.call("3/7", [bytes((px.T_INT32,)) + px.i32(1), b"\x0c" + boat["asset_guid"]])
        self.assertEqual(response[:5], b"\x01\xa2\x00\x00\x00")
        self.now.return_value += 3000
        self.call("3/1", [])
        self.assertIsNone(inventory.find_by_guid(self.uid, boat["asset_guid"]))

    def test_active_tour_grants_place_access_in_profile(self):
        """旅行有效期间把该水体写进 307 永久访问数组，供客户端访问检查。"""
        profile = self.tpl.get("3/1")
        self.buy(self.SEA)
        self.enter(self.SEA)
        out = fishing_tours.inject_tour_access(profile, self.uid)
        start, end = map_travel._ownership_spans(out)[map_travel.PERMANENT_FIELD]
        self.assertIn(b"level_012_north_sea", out[start:end])
        self.now.return_value += 18000
        state.tick(self.uid, self.now.return_value)
        expired = fishing_tours.inject_tour_access(profile, self.uid)
        start, end = map_travel._ownership_spans(expired)[map_travel.PERMANENT_FIELD]
        self.assertNotIn(b"level_012_north_sea", expired[start:end])

    def test_boat_ticket_clock_uses_account_clock_without_session_anchor(self):
        """重连后还没有进图锚点时，3/7 船票要用账号累计在线时间当客户端
        时钟，不能回落模板 3/1 的官服数值（229 分钟）。否则 start 会算成
        负数，船票显示的剩余时间远小于飞机票（用户 2026-11-15 实测：
        船票剩 1 天 5 小时、飞机票剩 3 天 8 小时）。"""
        self.buy(self.SEA)
        self.enter(self.SEA)
        boat = next(bytes(row["asset_guid"]) for row in state.asset_rows(self.uid, self.SEA)
                    if row["item_id"].startswith("ticket_boat_"))
        with dbutil.write_transaction(playerstats.conn()) as c:
            playerstats.add_online_seconds(self.uid, 9000, connection=c)
        # 新会话模拟客户端重连/重新登录：tour_clock_anchor 尚未建立。
        self.sess = PlayerSession("tour-relogin", self.uid, "traveler", 1)
        active, start = self.h._tour_boat_state(self.sess, boat)
        self.assertTrue(active)
        online = int(playerstats.snapshot(self.uid)["online_seconds"])
        clock = online * 24 / 60
        remaining = state.active(self.uid, self.SEA)["remaining_game_minutes"]
        self.assertAlmostEqual(7200 + min(start, clock - 1) - (clock - 1),
                               remaining, delta=1.0)
        # 登录后的第一份 3/1 必须记录同一 322 基准，供后续 3/7 复用。
        self.call("3/1", [])
        anchor = self.sess.tour_clock_anchor
        self.assertIsNotNone(anchor)
        self.assertEqual(anchor[0], int(online) * 24 // 60)

    def test_boat_query_prefers_tour_rental_ticket_over_ordinary(self):
        """旅行期间优先使用租赁票（跟随飞机票剩余），不要选中普通票的独立倒计时。"""
        self.buy(self.SEA)
        self.enter(self.SEA)
        rented = next(bytes(row["asset_guid"]) for row in state.asset_rows(self.uid, self.SEA)
                      if row["slot"] == "boat_ticket_a")
        ordinary, _ = inventory.add_purchase(self.uid, "ticket_boat_norw_sea_a_24",
                                             stackable=False)
        boattickets.state(self.uid, ordinary, activate=True)
        row = self.h._boat_ticket_row(self.sess, 2)
        self.assertEqual(bytes(row["guid"]), rented)
        response = self.h._boat_ticket_response(
            self.sess, bytes.fromhex("02000d020000001700"))
        self.assertIn(rented, response)

    def test_expiry_repushes_profile_so_permanent_access_can_be_bought(self):
        """飞机票到期后即使装备已被收回，也要重推 profile 把旅行图从永久
        访问数组里去掉，否则客户端一直显示已拥有并挡住购买无限访问。"""
        self.buy(self.SEA)
        self.enter(self.SEA)
        profile = self.tpl.get("3/1")
        self.assertIn(b"level_012_north_sea",
                      fishing_tours.inject_tour_access(profile, self.uid))
        self.h._push_profile = Mock()
        self.now.return_value += 18000
        self.call("3/1", [])
        self.h._push_profile.assert_called()
        out = fishing_tours.inject_tour_access(profile, self.uid,
                                               now=self.now.return_value)
        self.assertNotIn(b"level_012_north_sea", out)
        purchased = map_travel.state.purchase(self.uid, self.SEA, "permanent", 0, "gold")
        self.assertTrue(purchased["allowed"])
        self.assertTrue(purchased["owned"])

    def test_norway_tour_gives_both_boat_ticket_classes_for_ab_boats(self):
        """旅行券含租船：A/B 两种船都要有对应类型的租赁票。"""
        self.buy(self.SEA)
        self.enter(self.SEA)
        tickets = {row["item_id"]: bytes(row["asset_guid"])
                   for row in state.asset_rows(self.uid, self.SEA)
                   if row["item_id"].startswith("ticket_boat_")}
        self.assertEqual(set(tickets), {"ticket_boat_norw_sea_a_120",
                                        "ticket_boat_norw_sea_b_120"})
        for kind, item_id in ((1, "ticket_boat_norw_sea_b_120"),
                              (2, "ticket_boat_norw_sea_a_120")):
            # 3/7 的两个参数：票类型 int32、Guid.Empty（0x17 00）。
            reply = self.call("3/7", [bytes((px.T_INT32,)) + px.i32(kind), b"\x17\x00"])
            self.assertIn(tickets[item_id], reply, kind)

    def test_marine_rental_uses_one_eligible_giant_lure(self):
        self.buy(self.SEA)
        self.enter(self.SEA)
        rod, _ = rigs.list_all(self.uid)[0]
        context = self.h._bait_context(self.uid, rod)
        self.assertEqual(context["rig_type"], 53)
        self.assertEqual([food["id"] for food in context["foods"]], ["monojig_2450"])
        # 海图：给一个真实水深与抽停动作，避免落入「20% 接口」的空杆分支。
        context = {**context, "bait_depth_m": 100.0,
                   "animation": baitplan.ANIM_LITTLE_JERK}
        self.assertTrue(baitplan.distribution(self.SEA, context)["weights"])

    def test_rental_lure_cannot_turn_default_hooks_into_owned_inventory(self):
        self.buy(self.SEA); self.enter(self.SEA)
        lure = next(a for a in state.asset_rows(self.uid, self.SEA) if a["item_id"].startswith("monojig_"))
        guid = lure["asset_guid"]
        hook = items._lure_hook_guid(guid, 0)
        with patch("rf4server.handlers.lure_hook_args", return_value=(0, guid, 0, hook)):
            with self.assertRaises(RpcError): self.h._swap_lure_hook(self.sess, "15/2", b"")
        self.assertIsNone(inventory.find_by_guid(self.uid, hook))

    def test_replacement_does_not_clear_fish_on_an_unrelated_owned_rod(self):
        self.buy(self.COPPER); self.enter(self.COPPER)
        spare = next(a for a in state.asset_rows(self.uid, self.COPPER) if a["slot"] == "spare_bait")
        rod = bytes.fromhex("00112233445566778899aabbccddeeff")
        own_state = self.h._rig_state(self.uid, rod)
        own_state.update(in_water=True, fish={"species": "owned-rod-fish"}, gen=7)
        inventory.consume(self.uid, spare["asset_guid"], spare["count"])
        self.h._maintain_tours(self.sess, force=True)
        self.assertIs(self.h._rig_state(self.uid, rod), own_state)
        self.assertEqual(own_state["gen"], 7)
        self.assertEqual(own_state["fish"]["species"], "owned-rod-fish")

    def test_replacement_invalidates_only_affected_fishing_states(self):
        removed, affected, unaffected = b"a" * 16, b"b" * 16, b"c" * 16
        states = {g: self.h._rig_state(self.uid, g) for g in (removed, affected, unaffected)}
        self.h._sync_tour_delta(self.sess, {"removed_guids": [removed], "changed_rods": [affected]})
        self.assertEqual(states[removed]["gen"], 1)
        self.assertEqual(states[affected]["gen"], 1)
        self.assertIs(self.h._rig_state(self.uid, unaffected), states[unaffected])

    def test_broken_factory_hook_replaces_the_rental_lure_assembly(self):
        self.buy(self.SEA); self.enter(self.SEA)
        lure = next(a for a in state.asset_rows(self.uid, self.SEA) if a["item_id"].startswith("monojig_"))
        guid = lure["asset_guid"]
        element = self.h._element_for_guid(self.sess, guid)
        hook = items.lure_hooks_in_element(element)[0]
        rod, rig = rigs.list_all(self.uid)[0]
        with patch("rf4server.handlers.wear.pick_weakest", return_value=(1.0, hook["guid"], "hook", "lure_hook")):
            result = self.h._break_weakest_piece(self.sess, rod, rig, 100, force=True)
        self.assertTrue(result["broken"])
        self.h._maintain_tours(self.sess, force=True)
        self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        replacement = next(a for a in state.asset_rows(self.uid, self.SEA) if a["slot"] == lure["slot"])
        self.assertNotEqual(replacement["asset_guid"], guid)
        self.assertTrue(items.lure_hooks_in_element(self.h._element_for_guid(self.sess, replacement["asset_guid"])))

    def test_failed_background_refresh_does_not_fail_committed_entry_or_purchase(self):
        self.buy(self.SEA); self.enter(self.SEA)
        self.h._push_element_refresh = Handlers._push_element_refresh.__get__(self.h)
        with patch("rf4server.handlers.threading.Thread", side_effect=RuntimeError("thread unavailable")):
            with self.assertLogs("realtime", level="ERROR"):
                response = self.buy(self.SEA)
        self.assertEqual(response[:5], b"\x01\x33\x01\x00\x00")
        self.assertEqual(accounts.get_money(self.uid), 1000000 - 2 * 139500)
        self.assertEqual(state.active(self.uid, self.SEA)["purchase_count"], 2)

    def test_delayed_refresh_does_not_replay_equipment_removed_between_pushes(self):
        self.buy(self.SEA); self.enter(self.SEA)
        boat = next(a for a in state.asset_rows(self.uid, self.SEA) if a["slot"] == "boat_ticket")
        guid = boat["asset_guid"]
        self.h._conn.reset_mock()
        callbacks = []
        def fake_thread(*, target, daemon):
            callbacks.append(target)
            return Mock()
        def fake_sleep(delay):
            if delay == 1.5:
                self.now.return_value += 18000
                state.tick(self.uid, self.now.return_value)
                state.expire(self.uid)
        with patch("rf4server.handlers.threading.Thread", side_effect=fake_thread):
            Handlers._push_element_refresh(self.h, self.sess, [guid])
        with patch("rf4server.handlers.time.sleep", side_effect=fake_sleep):
            callbacks[0]()
        self.assertEqual(self.h._conn.push.call_count, 1)


if __name__ == "__main__":
    unittest.main()
