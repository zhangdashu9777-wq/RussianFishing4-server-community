"""First-bite identity and recoverable settlement failures using disposable saves."""
from rf4server.fixtureids import fixture_id
import importlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid


class InlineThread:
    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


class FirstCatchIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rf4-first-catch-")
        self.patches = []
        root = Path(__file__).resolve().parents[1]
        self.environment = patch.dict(os.environ, {
            "RF4_LOG_DIR": str(Path(self.tmp.name) / "logs"),
            "RF4_STREAM_STATE_FILE": str(Path(self.tmp.name) / "streams.pkl")})
        self.environment.start()
        db = str(Path(self.tmp.name) / "accounts.db")
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", db)
                redirect.start()
                self.patches.append(redirect)
        from rf4server import bitefish, dtomodel, handlers, items
        from rf4server.templates import Templates
        from rf4state import accounts, places
        self.handlers, self.bitefish, self.dto, self.items = handlers, bitefish, dtomodel, items
        self.uid = accounts.create("first-catch", level=1)
        places.save(self.uid, "level_001_lake")
        self.h = handlers.Handlers(Templates())
        self.sess = handlers.PlayerSession("first-catch", self.uid, "first-catch", 1)
        self.rod, self.hook = uuid.uuid4().bytes, uuid.uuid4().bytes
        self.st = self.h._rig_state(self.uid, self.rod)
        self.st["in_water"] = True
        self.h._conn = Mock(session=self.sess)
        self.h._skill_bonus = Mock(return_value=None)
        self.h._rig_hook = Mock(return_value=(self.hook, 100))
        self.h._bait_context = Mock(return_value={"rig_type": 1,
            "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": self.hook}],
            "arms": [], "main": {"id": "bloodworm", "hook_guid": self.hook}})
        self.h._rig_bait = Mock(return_value="bloodworm_01")
        self.h._system_id_of = Mock(return_value="tele_10112_4")
        self.h._assert_rig_usable = Mock()
        for method in ("_wear_fish", "_consume_bait", "_consume_pva", "_schedule_rig_push",
                       "_schedule_item_push", "_schedule_inventory_sync", "_push_element_refresh"):
            setattr(self.h, method, Mock())
        self.bites = []
        self.h._conn.push.side_effect = self.accept_wire_bite
        self.cfg = json.loads((root / "data" / "bite_fish.json").read_text("utf-8"))
        self.cfg.update(species="perch", weight_g=1234, physical_weight_g=1234,
                        length_m=.41, fish_size=2, catch_fish_size=2,
                        raw_sample=False, randomized=False, sync_progress=False,
                        replace_species="c.carp")

    def test_real_equipment_context_includes_selected_and_default_bait_mount(self):
        state={'type':24,'mount':8,'comps':[[12,self.hook,250],
               [27,uuid.uuid4().bytes,350],[27,uuid.uuid4().bytes,351]]}
        self.h._system_id_of=Mock(return_value='boils_cb_mc16')
        self.h._item_count_of=Mock(return_value=1)
        with patch.object(self.handlers.rigs,'load',return_value=state):
            ctx=self.handlers.Handlers._bait_context(self.h,self.uid,self.rod)
            self.assertEqual(ctx['mount'],8)
            self.assertEqual([f['slot'] for f in ctx['foods']],[350,351])
            # 17/12 的浮漂深度（厘米）→ 米；没收到过就是 None（发鱼时按
            # baitplan.UNKNOWN_BOBBER_DEPTH_M 宽容处理）。
            self.assertIsNone(ctx['bobber_depth_m'])
            self.assertIsNone(ctx['depth_m'])
            state['settings']={'cjdcmkigbce':250}
            ctx=self.handlers.Handlers._bait_context(self.h,self.uid,self.rod)
            self.assertAlmostEqual(ctx['bobber_depth_m'],2.5)
            state.pop('mount')
            default=self.handlers.Handlers._bait_context(self.h,self.uid,self.rod)
            self.assertEqual(default['mount'],32)

    def tearDown(self):
        from rf4state import dbutil
        dbutil.close_cached()
        for item in reversed(self.patches):
            item.stop()
        self.environment.stop()
        self.tmp.cleanup()

    def accept_wire_bite(self, main, sub, payload):
        if (main, sub) != (14, 14):
            return
        fields, end = self.dto.decode_body(self.items.layouts(), 27, payload, 29)
        self.assertEqual(payload[end:], b"\x01")
        self.bites.append(fields)
        rod = payload[8:24]
        fields["_test_rod"] = rod
        event = (b"\x03\x00\x0c" + rod + b"\x0c" + fields["cahhdnicmbn"]
                 + b"\x01\x18\x00\x00\x00\x08" + bytes(12))
        self.h.handle("14/12", event, self.sess)

    def push_first_bite(self, *, raw=False, allow_refusal=False):
        if raw:
            self.h._bite_cfg = None
        with patch.object(self.handlers.biterandom, "pick", return_value=None if raw else dict(self.cfg)), \
             patch.object(self.bitefish, "load_config", return_value=None if raw else dict(self.cfg)), \
             patch.object(self.handlers.threading, "Thread", InlineThread), \
             patch.object(self.handlers, "BITE_ACK_WINDOW", 0):
            self.h._schedule_bite(self.rod, self.uid, delay=0, hook_guid=self.hook,
                                 hook_strength=100, distance=25, in_water=True)
        if allow_refusal and not self.bites:
            self.assertIsNone(self.st["accepted_fish"])
            self.assertIsNone(self.st["push_cfg"])
            return None
        self.assertEqual(len(self.bites), 1)
        bite = self.bites[0]
        args = (b"\x03\x00\x0c" + self.rod + b"\x01\x15\x00\x00\x00"
                + struct.pack("<3f", 1, 1, bite["daknlhmlpbj"] / 1000))
        self.h.handle("14/8", args, self.sess)
        return bite

    def land(self):
        return self.h.handle("14/4", b"\x01\x00\x0c" + self.rod + b"\x00", self.sess)

    def fish_fields(self, payload):
        from rf4server import catchprogress
        self.assertIsInstance(payload, bytes)
        catchprogress.validate(payload)
        start, stop = catchprogress._fields(payload, 813, 17)["dgnoilmagpc"]
        _, fish, end = self.dto.decode_value(catchprogress._layouts(), payload, start)
        self.assertEqual(end, stop)
        self.assertEqual(fish["type"], 25)
        return fish["fields"]

    def test_landing_old_bait_policy_fish_restores_catalog_label_and_keeps_quality(self):
        from rf4server import market
        from rf4state import corf
        bite=self.push_first_bite()
        cfg=self.st['accepted_fish']
        expected=market.rarity_code('level_001_lake',cfg['species'])
        self.assertIsNotNone(expected)
        cfg['catch_rarity']=(expected+1)%3
        cfg['bait_policy']={'caught_bait':'bloodworm'}
        grade=cfg['catch_fish_size']
        fish=self.fish_fields(self.land())
        self.assertEqual(fish['bnldkolamai'],expected)
        self.assertEqual(fish['hcgnofefffh'],grade)
        self.assertEqual(corf.pending(self.uid,bite['cahhdnicmbn'])['rarity'],expected)

    def test_raw_sample_first_bite_keeps_the_wire_species_weight_and_guid(self):
        from rf4state import corf
        bite = self.push_first_bite(raw=True)
        fish = self.fish_fields(self.land())
        self.assertEqual((fish["gmafbfjkjpb"], fish["daknlhmlpbj"], fish["cahhdnicmbn"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"], bite["cahhdnicmbn"]))
        pending = corf.pending(self.uid, bite["cahhdnicmbn"])
        self.assertIsNotNone(pending)
        self.assertEqual(pending["system_id"], bite["nhjofmmmngl"])

    def test_new_account_first_login_without_map_switch_uses_default_species_pool(self):
        from rf4state import places
        # Prior fixtures always saved a place, hiding the real first-login path.
        with places.conn() as c:
            c.execute("DELETE FROM last_place WHERE userid=?", (self.uid,))
        self.assertIsNone(places.load(self.uid))
        self.h.handle("1/13", b"", self.sess)
        self.assertEqual(places.load(self.uid), places.DEFAULT_PLACE)
        self._assert_real_default_pool_bite()

    def test_bite_pool_has_default_even_if_initial_location_request_was_skipped(self):
        from rf4state import places
        with places.conn() as c:
            c.execute("DELETE FROM last_place WHERE userid=?", (self.uid,))
        self._assert_real_default_pool_bite()

    def _assert_real_default_pool_bite(self):
        from rf4state import places
        self.h._bite_cfg = None
        with patch.object(self.handlers.biterandom, "pick", wraps=self.handlers.biterandom.pick) as pick, \
             patch.object(self.handlers.threading, "Thread", InlineThread), \
             patch.object(self.handlers, "BITE_ACK_WINDOW", 0):
            self.h._schedule_bite(self.rod, self.uid, delay=0, hook_guid=self.hook,
                                 hook_strength=100, distance=25, in_water=True)
        self.assertEqual(pick.call_args.args, (places.DEFAULT_PLACE,))
        self.assertTrue(self.st["accepted_fish"]["randomized"])
        self.assertFalse(self.st["accepted_fish"].get("raw_sample"))
        self.assertEqual(len(self.bites), 1)
        bite = self.bites[0]
        args = (b"\x03\x00\x0c" + self.rod + b"\x01\x15\x00\x00\x00"
                + struct.pack("<3f", 1, 1, bite["daknlhmlpbj"] / 1000))
        self.h.handle("14/8", args, self.sess)
        fish = self.fish_fields(self.land())
        self.assertEqual((fish["gmafbfjkjpb"], fish["daknlhmlpbj"], fish["cahhdnicmbn"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"], bite["cahhdnicmbn"]))

    def test_profile_entry_catch_and_hud_use_one_live_clock(self):
        from rf4server import tutorial, vitals
        from rf4proto import phoenix as px
        now = 1793712345.0
        with patch("time.time", return_value=now):
            entry = self.h.handle("1/14", px.REQUEST_PREFIX + px.encode_args([
                px.enc_string("level_001_lake"), bytes((px.T_UINT32,)) + px.u32(0)], tail=0), self.sess)
            lo, hi = tutorial.entry_profile_span(entry)
            entered = vitals.read_profile(entry[lo:hi])
            refreshed = vitals.read_profile(self.h._profile(self.sess))
            self.st = self.h._rig_state(self.uid, self.rod)
            self.st["in_water"] = True
            self.push_first_bite()
            landed = self.land()
            at = landed.index(b"\x01\x33\x01\x00\x00")
            caught = vitals.read_profile(landed[at:])
            server_time = self.h.handle("1/2", b"", self.sess)
            self.h._push_vitals(self.sess)
        for state in (entered, refreshed, caught):
            self.assertEqual(state["gnijkfnhcbl"], 0)
            self.assertEqual(state["kjfbhckmolp"], int((now + vitals.FILETIME_EPOCH)*10_000_000))
        self.assertEqual(server_time, px.enc_long(entered["kjfbhckmolp"]))
        pushes = [call.args[2] for call in self.h._conn.push.call_args_list if call.args[:2] == (2, 2)]
        self.assertEqual(struct.unpack_from("<qi", pushes[-1], 7+5+28),
                         (entered["kjfbhckmolp"], 0))
        with patch("time.time", return_value=now+60):
            later = vitals.read_profile(self.h._profile(self.sess))
        self.assertEqual(later["gnijkfnhcbl"], 0)
        self.assertEqual(later["kjfbhckmolp"]-entered["kjfbhckmolp"], 600_000_000)

    def test_diagnostic_entry_modes_cannot_replay_a_stale_world_clock(self):
        from rf4server import tutorial, vitals
        from rf4proto import phoenix as px
        now = 1793712345.0
        args = px.REQUEST_PREFIX + px.encode_args([
            px.enc_string("level_001_lake"), bytes((px.T_UINT32,)) + px.u32(0)], tail=0)
        for mode in ("base", "map", "full"):
            with self.subTest(mode=mode), patch.object(self.handlers, "PLACE_MODE", mode), \
                    patch("time.time", return_value=now):
                entry = self.h.handle("1/14", args, self.sess)
                lo, hi = tutorial.entry_profile_span(entry)
                clock = vitals.read_profile(entry[lo:hi])
                self.assertEqual(clock["gnijkfnhcbl"], 0)
                self.assertEqual(clock["kjfbhckmolp"], int((now+vitals.FILETIME_EPOCH)*10_000_000))

    def test_ambiguous_unacknowledged_bites_award_neither_fish(self):
        old = dict(self.cfg, _bite_guid=uuid.uuid4().bytes)
        new = dict(self.cfg, species="n.pike", _bite_guid=uuid.uuid4().bytes)
        self.st.update(fish=new, fish_guid=new["_bite_guid"],
                       pushed_fish=[old, new], fight_state=(1.0, 1.0, 1.234))
        with patch.object(self.handlers.progression, "award_catch") as award:
            self.land()
        award.assert_not_called()
        self.assertFalse(self.st["in_water"])

    def test_bite_and_result_use_the_same_grade_even_if_catalog_changes(self):
        self.cfg.update(fish_size=1)
        bite = self.push_first_bite()
        self.assertEqual(bite["hpjeeckiokf"], 2)
        with patch.object(self.handlers.fish_market, "grade_code", return_value=4):
            result = self.fish_fields(self.land())
        self.assertEqual(result["hcgnofefffh"], bite["hpjeeckiokf"])
        self.assertEqual(result["cahhdnicmbn"], bite["cahhdnicmbn"])

    def test_first_valid_bite_keeps_the_wire_species_weight_and_guid(self):
        bite = self.push_first_bite()
        response = self.land()
        # The capture contains loose worms from another player's inventory.
        # Landing a real catch must never introduce that unowned stack.
        captured_worms = fixture_id("STARTER_WORMS")
        self.assertIn(captured_worms, self.h.tpl.get("14/4"))
        self.assertNotIn(captured_worms, response)
        fish = self.fish_fields(response)
        self.assertEqual((fish["gmafbfjkjpb"], fish["daknlhmlpbj"], fish["cahhdnicmbn"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"], bite["cahhdnicmbn"]))

    def test_failed_bite_rewrite_does_not_accept_an_identity_that_was_never_sent(self):
        with patch.object(self.bitefish, "rewrite_bite", side_effect=ValueError("invalid bite configuration")):
            bite = self.push_first_bite(allow_refusal=True)
        if bite is None:
            return
        self.assertEqual(self.st["fish_guid"], bite["cahhdnicmbn"])
        accepted = self.st["accepted_fish"]
        self.assertEqual((accepted["species"], accepted["physical_weight_g"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"]))

    def test_silent_bite_rewrite_failure_does_not_accept_an_unsent_identity(self):
        with patch.object(self.bitefish, "rewrite_bite", side_effect=lambda template, *a, **kw: template):
            bite = self.push_first_bite(allow_refusal=True)
        if bite is None:
            return
        self.assertEqual(self.st["fish_guid"], bite["cahhdnicmbn"])
        accepted = self.st["accepted_fish"]
        self.assertEqual((accepted["species"], accepted["physical_weight_g"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"]))

    def test_failed_reschedule_cancels_earlier_worker_before_it_can_send_an_orphan_fish(self):
        queued = []

        class QueuedThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                queued.append(self.target)

        def schedule():
            self.h._schedule_bite(self.rod, self.uid, delay=0, hook_guid=self.hook,
                                  hook_strength=100, distance=25, in_water=True,
                                  cfg=dict(self.cfg))

        with patch.object(self.handlers.threading, "Thread", QueuedThread), \
                patch.object(self.handlers, "BITE_ACK_WINDOW", 0):
            # The cast fallback is queued before the later rod-ready attempt.
            schedule()
            self.assertEqual(len(queued), 1)
            self.assertIsNotNone(self.st["fish_guid"])
            self.h._conn.push.assert_not_called()
            with patch.object(self.bitefish, "rewrite_bite",
                              side_effect=ValueError("second schedule cannot encode")), \
                    self.assertLogs(self.handlers.log, level="ERROR"):
                schedule()
            self.assertEqual(len(queued), 1)
            queued.pop(0)()
        self.h._conn.push.assert_not_called()
        self.assertEqual(self.bites, [])
        for field in ("fish", "fish_guid", "accepted_fish", "push_cfg", "push_fish_guid", "push_at"):
            self.assertIsNone(self.st[field], field)
        self.h._wear_fish.assert_not_called()
        self.h._consume_bait.assert_not_called()

    def complete_three_rod_sequence(self, *, ready_before_bite):
        """Exercise real cast/ready/catch/keep responses; only delays are virtual."""
        from rf4server import catchprogress
        from rf4state import corf, inventory, rigs
        for method in ("_system_id_of", "_rig_hook", "_rig_bait", "_assert_rig_usable"):
            delattr(self.h, method)
        rods = []
        for _ in range(3):
            rod, _ = inventory.add_purchase(self.uid, "spin_10001_S60L")
            hook, _ = inventory.add_purchase(self.uid, "orig_20008_14")
            line, _ = inventory.add_purchase(self.uid, "mono_15065")
            rigs.save(self.uid, rod, {"type": 1, "name": "offline test",
                      "comps": [[12, hook, 1]], "line": line, "reel": None})
            rods.append(rod)
        queued = []

        class QueuedThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                queued.append(self.target)

        def run_workers():
            while queued:
                queued.pop(0)()

        configs = [dict(self.cfg, species=species, weight_g=weight, physical_weight_g=weight)
                   for species, weight in (("perch", 1234), ("tench", 5500), ("c.carp", 777))]
        self.h._bite_cfg = None
        with patch.object(self.handlers.biterandom, "pick", side_effect=lambda *a, **kw: dict(self.cfg)), \
             patch.object(self.bitefish, "load_config", side_effect=lambda *a, **kw: dict(self.cfg)), \
             patch.object(self.handlers.threading, "Thread", QueuedThread), \
             patch.object(self.handlers, "BITE_ACK_WINDOW", 0), \
             patch.object(self.handlers, "BITE_POLE_DELAY", 0), \
             patch.object(self.handlers, "BITE_CAST_DELAY", 0):
            for rod, cfg in zip(rods, configs):
                self.cfg = cfg
                body = self.dto.encode_body(self.items.layouts(), 19, {
                    "fipljlpnfmc": 25.0, "cdhmoecfblh": 0.0,
                    "bopigefkkom": 800.0, "ceicchfhpld": -500.0,
                    "kjfbhckmolp": 123.0, "gedbgppklao": "test_water"})
                args = (b"\x03\x00\x0c" + rod + b"\x01\x13\x00\x00\x00"
                        + body + b"\x0d" + struct.pack("<i", 123) + b"\x00")
                thrown = self.h.handle("14/2", args, self.sess)
                _, decoded, end = self.dto.decode_value(catchprogress._layouts(), thrown)
                self.assertEqual(end, len(thrown))
                self.assertEqual(decoded["type"], 800)
                if not ready_before_bite:
                    run_workers()
                self.h.handle("14/3", b"\x02\x00\x0c" + rod, self.sess)
                run_workers()
        self.assertEqual(len(self.bites), 3)
        by_rod = {bite["_test_rod"]: bite for bite in self.bites}
        self.assertEqual(set(by_rod), set(rods))
        for rod in reversed(rods):
            bite = by_rod[rod]
            snapshot = (b"\x03\x00\x0c" + rod + b"\x01\x15\x00\x00\x00"
                        + struct.pack("<3f", 1, 1, bite["daknlhmlpbj"] / 1000))
            self.h.handle("14/8", snapshot, self.sess)
            landed = self.h.handle("14/4", b"\x01\x00\x0c" + rod + b"\x00", self.sess)
            fish = self.fish_fields(landed)
            identity = (bite["nhjofmmmngl"], bite["daknlhmlpbj"], bite["cahhdnicmbn"])
            self.assertEqual((fish["gmafbfjkjpb"], fish["daknlhmlpbj"], fish["cahhdnicmbn"]), identity)
            request = b"\x02\x00\x0c" + rod + b"\x0c" + bite["cahhdnicmbn"] + b"\x00"
            kept = self.h.handle("14/5", request, self.sess)
            _, decoded, end = self.dto.decode_value(catchprogress._layouts(), kept)
            self.assertEqual(end, len(kept), "keep response contains unconsumed bytes")
            self.assertEqual(decoded["type"], 800)
            updated = decoded["fields"]["iingicaldbk"] or decoded["fields"]["pbhkmflbgfb"]
            self.assertIsNotNone(updated)
            kept_fish = updated["items"][0]["fields"]
            self.assertEqual((kept_fish["gmafbfjkjpb"], kept_fish["daknlhmlpbj"], kept_fish["cahhdnicmbn"]), identity)
            repeated = self.h.handle("14/5", request, self.sess)
            _, _, end = self.dto.decode_value(catchprogress._layouts(), repeated)
            self.assertEqual(end, len(repeated))
        self.assertEqual(corf.count(self.uid), 3)
        self.assertEqual(len({bytes(row["guid"]) for row in corf.list_all(self.uid)}), 3)

    def test_three_rods_ready_before_bite_and_reverse_collection(self):
        self.complete_three_rod_sequence(ready_before_bite=True)

    def test_three_rods_late_ready_after_bite_and_reverse_collection(self):
        self.complete_three_rod_sequence(ready_before_bite=False)

    def test_unmatched_catch_template_never_commits_different_fish_than_response(self):
        from rf4proto.wire import RpcError
        from rf4state import progression
        self.cfg["replace_species"] = "unmatched-template-species"
        bite = self.push_first_bite()
        try:
            payload = self.land()
        except RpcError:
            self.assertFalse(progression.catch_awarded(self.uid, bite["cahhdnicmbn"]))
            return
        fish = self.fish_fields(payload)
        self.assertEqual((fish["gmafbfjkjpb"], fish["daknlhmlpbj"], fish["cahhdnicmbn"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"], bite["cahhdnicmbn"]))

    def test_first_settlement_failure_preserves_fish_for_retry_without_old_template(self):
        from rf4proto.wire import RpcError
        from rf4state import corf, playerrecords, progression
        bite = self.push_first_bite()
        with patch.object(playerrecords, "record_capture", side_effect=RuntimeError("first catch schema failure")):
            try:
                payload = self.land()
            except RpcError:
                payload = None
        if payload is not None:
            self.assertNotEqual(payload[:5], b"\x01\x21\x03\x00\x00",
                                "failed catch must not return a captured DTO801 fish")
        self.assertFalse(progression.catch_awarded(self.uid, bite["cahhdnicmbn"]))
        self.assertIsNone(corf.pending(self.uid, bite["cahhdnicmbn"]))
        self.assertTrue(self.st["in_water"])
        self.assertIsNotNone(self.st["accepted_fish"])
        self.assertIsNotNone(self.st["fight_state"])
        fish = self.fish_fields(self.land())
        self.assertEqual((fish["gmafbfjkjpb"], fish["daknlhmlpbj"], fish["cahhdnicmbn"]),
                         (bite["nhjofmmmngl"], bite["daknlhmlpbj"], bite["cahhdnicmbn"]))
        self.h._wear_fish.assert_called_once()
        self.h._consume_bait.assert_called_once()

    def test_first_template_preparation_failure_preserves_current_fish_for_retry(self):
        from rf4proto.wire import RpcError
        from rf4state import progression
        bite = self.push_first_bite()
        with patch.object(self.h, "_sanitize_rig_arrays", side_effect=RuntimeError("first inventory schema failure")):
            with self.assertRaises(RpcError):
                self.land()
        self.assertFalse(progression.catch_awarded(self.uid, bite["cahhdnicmbn"]))
        self.assertTrue(self.st["in_water"])
        self.assertIsNotNone(self.st["accepted_fish"])
        self.assertIsNotNone(self.st["fight_state"])
        self.h._wear_fish.assert_not_called()
        self.h._consume_bait.assert_not_called()
        fish = self.fish_fields(self.land())
        self.assertEqual(fish["cahhdnicmbn"], bite["cahhdnicmbn"])

    def test_weight_match_recovers_the_fish_the_client_reports(self):
        """14/8 快照重量优先：客户端拉的是哪条就结算哪条。

        2026-11-17：咬钩保持超时换鱼后 accepted 是新鱼，玩家拉的是旧鱼；
        旧口径“accepted 优先”会把 5.85kg 欧鳊结算成 1.447kg 拟鲤。
        """
        older = {"species": "perch", "weight_g": 1234, "physical_weight_g": 1234}
        accepted = {"species": "tench", "weight_g": 5500, "physical_weight_g": 5500}
        matched = self.handlers.match_landed_fish(accepted, accepted, [older, accepted], 1.234)
        self.assertIs(matched, older)

    def test_unmatched_weight_falls_back_to_accepted(self):
        """快照重量与所有历史都不符（回执丢了/重量异常）时回退 accepted。"""
        accepted = {"species": "tench", "weight_g": 5500, "physical_weight_g": 5500}
        matched = self.handlers.match_landed_fish(accepted, accepted, [accepted], 1.234)
        self.assertIs(matched, accepted)

    def test_late_cast_bite_and_pull_events_cannot_erase_failed_settlement(self):
        from rf4proto.wire import RpcError
        bite = self.push_first_bite()
        with patch.object(self.h, "_sanitize_rig_arrays", side_effect=ValueError("bad template")):
            with self.assertRaises(RpcError):
                self.land()
        snapshot = self.st["fight_state"]
        accepted = self.st["accepted_fish"]
        for cmd in ("14/11", "14/9", "14/3"):
            self.h.handle(cmd, b"\x02\x00\x0c" + self.rod, self.sess)
        empty_fight = (b"\x03\x00\x0c" + self.rod + b"\x01\x15\x00\x00\x00"
                       + struct.pack("<3f", 0, 0, 0))
        self.h.handle("14/8", empty_fight, self.sess)
        lost = (b"\x03\x00\x0c" + self.rod + b"\x0c" + bite["cahhdnicmbn"]
                + b"\x01\x18\x00\x00\x00\x01" + bytes(12))
        self.h.handle("14/12", lost, self.sess)
        self.assertEqual(self.st["fight_state"], snapshot)
        self.assertIs(self.st["accepted_fish"], accepted)
        self.assertTrue(self.st["landing_pending"])
        self.assertEqual(self.fish_fields(self.land())["cahhdnicmbn"], bite["cahhdnicmbn"])
        self.assertFalse(self.st["landing_pending"])
        self.h._consume_pva.assert_called_once()
        self.h._wear_fish.assert_called_once()
        self.h._consume_bait.assert_called_once()

    def test_missing_latest_guid_uses_the_acknowledged_wire_identity(self):
        from rf4state import corf, progression
        bite = self.push_first_bite()
        self.st["fish_guid"] = None
        fish_guid = bite["cahhdnicmbn"]
        result = self.fish_fields(self.land())
        self.assertEqual(result["cahhdnicmbn"], fish_guid)
        self.assertEqual(corf.pending(self.uid, fish_guid)["system_id"], bite["nhjofmmmngl"])
        self.assertTrue(progression.catch_awarded(self.uid, fish_guid))


if __name__ == "__main__":
    unittest.main()
