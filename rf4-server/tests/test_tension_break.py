"""Sustained overload and snag-release interactions, using full offline RPCs."""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4server import dtomodel, handlers, items, tension
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs, wear


class TensionBreakTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-tension-break-")
        self.addCleanup(self.temp.cleanup)
        db = str(Path(self.temp.name) / "accounts.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", db)
                redirect.start()
                self.addCleanup(redirect.stop)
        self.addCleanup(dbutil.close_cached)
        self.uid = accounts.create("tension-break")
        self.other_uid = accounts.create("tension-isolation")
        self.sess = handlers.PlayerSession("tension", self.uid, "tension-break", 2)
        self.h = handlers.Handlers(Templates())
        for method in ("_maintain_tours", "_schedule_rig_push", "_push_element_refresh",
                       "_push_removed_guids"):
            setattr(self.h, method, Mock())
        for name, value in (("PULL_BREAK_ENABLED", True), ("TENSION_BREAK_ENABLED", True),
                            ("TENSION_BREAK_SECONDS", 3.0), ("TENSION_GAP_SECONDS", 3.0)):
            setting = patch.object(handlers, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.rod = self.buy("spin_10003_S60UL")
        self.reel = self.buy("spin_5274")
        self.line = self.buy("braid_40907", 100)
        self.hook = self.buy("c_hook_20712")
        self.rig = {"type": 5, "name": "overload", "comps": [[12, self.hook, 100]],
                    "line": self.line, "reel": self.reel, "tip": None}
        rigs.save(self.uid, self.rod, self.rig)
        self.st = self.h._rig_state(self.uid, self.rod)
        self.st.update(in_water=True, cast_dist=25)
        self.clock = [100.0]
        clock = patch.object(handlers.time, "time", side_effect=lambda: self.clock[0])
        clock.start()
        self.addCleanup(clock.stop)

    def buy(self, sid, count=1):
        return inventory.add_purchase(self.uid, sid, amount=count)[0]

    def request(self, rod=None, component=None, *, include_container=False,
                load_kg=25.0, threshold_kg=205.0):
        # Complete dboabijkbif DTO23 in its native field order, not the old
        # truncated fixtures that stopped after a GUID or two arbitrary floats.
        body = dtomodel.encode_value(items.layouts(), {"type": 23, "fields": {
            "badpjfpnfkp": 0, "epfoccjnimj": load_kg, "kflopmfokna": threshold_kg,
            "cdjnfjinpom": 0.0, "icdanpcjoch": 100, "eiaffflnfjc": 0.0,
            "gilhgpedkhc": False, "gcejfagalgi": 0.0, "danjplakmhh": 0,
        }})
        _, decoded, end = dtomodel.decode_value(items.layouts(), body)
        self.assertEqual((decoded["type"], end), (23, len(body)))
        args = [b"\x0c" + px.enc_guid(rod or self.rod),
                b"\x0c" + px.enc_guid(component or self.line), body]
        if include_container:
            args.insert(0, b"\x0d" + bytes(4))
        return px.REQUEST_PREFIX + px.encode_args(args, tail=0)

    def report(self, timestamp, **kwargs):
        self.clock[0] = float(timestamp)
        reply = self.h.handle("17/9", self.request(**kwargs), self.sess)
        _, decoded, end = dtomodel.decode_value(items.layouts(), reply)
        self.assertEqual((decoded["type"], end), (800, len(reply)))
        return reply

    def click(self, timestamp):
        self.clock[0] = float(timestamp)
        self.h.handle("14/9", px.REQUEST_PREFIX + px.encode_args([b"\x0c" + px.enc_guid(self.rod)]), self.sess)

    def reach_threshold(self, component=None):
        for timestamp in (100, 100.5, 101, 101.5, 102, 102.5):
            self.report(timestamp, component=component)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))

    def assert_reported_line_broken_not_rod(self):
        # 17/9 的配件 guid 是线：官服按上报件断线，竿标称最弱也不炸竿。
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertEqual(self.h._last_break[self.uid]["kind"], "line")
        self.assertEqual(self.h._last_break[self.uid]["reported"], self.line.hex())
        self.assertTrue(self.st["tension_fired"])
        self.assertFalse(self.st["in_water"])
        left = inventory.find_by_guid(self.uid, self.line)
        self.assertIsNotNone(left)
        self.assertLess(left["count"], 100)
        # 主线断 -> 下游钩随链条丢失。
        self.assertIsNone(inventory.find_by_guid(self.uid, self.hook))
        self.h._schedule_rig_push.assert_called_once_with(
            self.sess, self.rod, {self.line}, delay=0.2, allow_in_water=True)

    def assert_only_rod_broken(self):
        self.assertTrue(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertFalse(wear.is_broken(self.uid, self.reel, "reel.gear"))
        self.assertFalse(wear.is_broken(self.uid, self.line, "line"))
        self.assertFalse(wear.is_broken(self.uid, self.hook, "hook"))
        for guid in (self.rod, self.reel, self.line, self.hook):
            self.assertIsNotNone(inventory.find_by_guid(self.uid, guid))
        self.assertEqual(inventory.find_by_guid(self.uid, self.line)["count"], 100)
        self.assertEqual(rigs.load(self.uid, self.rod), self.rig)
        self.assertTrue(self.st["tension_fired"])
        self.assertFalse(self.st["in_water"])
        fields, end = dtomodel.decode_body(items.layouts(), 157,
                                          self.h._element_for_guid(self.sess, self.rod), 5)
        self.assertEqual(fields[wear.FIELD_COND], 0.0)
        self.assertTrue(fields[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        blank = fields["ajkflmejnih"]["fields"]
        self.assertEqual(blank[wear.FIELD_COND], 0.0)
        self.assertTrue(blank[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        self.h._schedule_rig_push.assert_called_once_with(
            self.sess, self.rod, {self.rod}, delay=0.2, allow_in_water=True)

    def test_reported_line_breaks_line_even_when_rod_is_weaker(self):
        strengths = {kind: wear.element_strength(self.h._element_for_guid(self.sess, guid))
                     for kind, guid in (("rod", self.rod), ("reel", self.reel),
                                        ("line", self.line), ("hook", self.hook))}
        self.assertAlmostEqual(strengths["rod"], 3.0829, places=4)
        self.assertAlmostEqual(strengths["reel"], 127.94, places=4)
        self.assertTrue(all(value > strengths["rod"] for key, value in strengths.items() if key != "rod"))
        # 官服口径：17/9 的配件 guid 是客户端判定的断件（这里=线）。
        self.reach_threshold()
        self.report(103)
        self.assert_reported_line_broken_not_rod()

    def test_reported_rod_guid_breaks_rod(self):
        # 客户端明确上报竿断时才炸竿。
        self.reach_threshold(component=self.rod)
        self.report(103, component=self.rod)
        self.assert_only_rod_broken()

    def test_zero_reported_guid_falls_back_to_non_rod_part(self):
        # 上报件为 zero（“这一条没有具体断件”）：回退最弱件，但竿不参与。
        zero = b"\x00" * 16
        for timestamp in (100, 100.5, 101, 101.5, 102, 102.5):
            self.report(timestamp, component=zero,
                        load_kg=90.0, threshold_kg=20.0)
        self.report(103, component=zero, load_kg=90.0, threshold_kg=20.0)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        # 回退到最弱的**非竿**件（这套装配里钩比线细）。
        self.assertIn(self.h._last_break[self.uid]["kind"], ("line", "leader", "hook"))
        self.assertFalse(self.h._last_break[self.uid]["reported_hit"])

    def test_press_rod_underload_does_not_break_anything(self):
        # 压杆：力度条满红连续 17/9，但客户端线载 10kg 远低于最弱件，
        # 也没有上报具体断件 -> 一件都不炸（官服行为）。
        zero = b"\x00" * 16
        for timestamp in (100, 100.5, 101, 101.5, 102, 102.5, 103):
            self.report(timestamp, component=zero,
                        load_kg=10.0, threshold_kg=205.0)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertFalse(self.st["tension_fired"])
        self.assertEqual(self.h._last_break[self.uid]["skipped"], "underload")
        self.assertIsNotNone(inventory.find_by_guid(self.uid, self.line))
        self.assertIsNotNone(inventory.find_by_guid(self.uid, self.hook))

    def test_snag_right_click_does_not_disable_subsequent_overload_break(self):
        self.report(100)
        self.report(100.5)
        self.click(100.6)
        self.assertEqual(self.st["snag_clicks"], 1)
        for timestamp in (101, 101.5, 102, 102.5):
            self.report(timestamp)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.report(103.1)
        self.assert_reported_line_broken_not_rod()

    def test_one_successful_break_does_not_destroy_reel_on_late_reports(self):
        self.reach_threshold()
        self.report(103)
        for timestamp in (103.5, 104, 110, 111, 112, 113, 114):
            self.report(timestamp)
        self.assert_reported_line_broken_not_rod()

    def test_initial_bite_single_report_does_not_break_or_mark_a_snag(self):
        self.report(100)
        self.assertEqual(self.st["snag_until"], 0)
        self.assertFalse(self.st["tension_fired"])
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.h._schedule_rig_push.assert_not_called()

    def test_report_gap_restarts_three_second_timer(self):
        self.report(100)
        self.report(100.5)
        self.click(100.6)
        self.report(104)
        for timestamp in (104.5, 105, 105.5, 106, 106.5):
            self.report(timestamp)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.report(107)
        self.assert_reported_line_broken_not_rod()

    def test_rig_load_failure_keeps_break_available_for_next_report(self):
        self.reach_threshold()
        with patch.object(self.h, "_load_rig", side_effect=RuntimeError("temporary rig read failure")):
            self.report(103)
        self.assertFalse(self.st["tension_fired"])
        self.report(103.5)
        self.assert_reported_line_broken_not_rod()

    def test_break_failure_keeps_break_available_for_next_report(self):
        self.reach_threshold()
        with patch.object(self.h, "_break_weakest_piece", side_effect=RuntimeError("temporary write failure")), \
                self.assertLogs(handlers.log, level="ERROR"):
            self.report(103)
        self.assertFalse(self.st["tension_fired"])
        self.report(103.5)
        self.assert_reported_line_broken_not_rod()

    def test_no_candidate_does_not_consume_break_allowance(self):
        self.reach_threshold()
        with patch.object(self.h, "_break_weakest_piece", return_value=None):
            self.report(103)
        self.assertFalse(self.st["tension_fired"])
        self.report(103.5)
        self.assert_reported_line_broken_not_rod()

    def test_unbroken_result_does_not_consume_break_allowance(self):
        self.reach_threshold()
        with patch.object(self.h, "_break_weakest_piece", return_value={"broken": False}):
            self.report(103)
        self.assertFalse(self.st["tension_fired"])
        self.report(103.5)
        self.assert_reported_line_broken_not_rod()

    def test_report_identifies_requested_rod_not_last_held_rod(self):
        other_rod = self.buy("spin_10003_S60UL")
        self.h._held_rod = self.h._last_rig = other_rod
        other_state = self.h._rig_state(self.uid, other_rod)
        other_state["in_water"] = True
        foreign = self.h._rig_state(self.other_uid, self.rod)
        foreign["in_water"] = True
        for timestamp in (100, 100.5, 101, 101.5, 102, 102.5, 103):
            self.report(timestamp, include_container=True)
        self.assert_reported_line_broken_not_rod()
        self.assertEqual(other_state["tension_count"], 0)
        self.assertEqual(foreign["tension_count"], 0)
        self.assertFalse(wear.is_broken(self.uid, other_rod, "rod.blank"))
        self.assertFalse(wear.is_broken(self.other_uid, self.rod, "rod.blank"))

    def test_switch_disables_breaking_without_stopping_snag_tracking(self):
        with patch.object(handlers, "TENSION_BREAK_ENABLED", False):
            self.reach_threshold()
            self.report(103)
        self.assertGreater(self.st["snag_until"], 103)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertFalse(self.st["tension_fired"])

    def test_weaker_reel_still_breaks_before_a_stronger_rod(self):
        self.rod = self.buy("spin_10157_M82M")  # 80.0726 kg
        self.hook = self.buy("c_hook_20725")   # 40.04 kg
        # The original spin_5274 now has the user's 127.94 kg lock strength.
        # Use an actual weaker spinning reel to keep this overload scenario.
        self.reel = self.buy("spin_5045")  # Gold 80s: 34.58 kg in the source CSV.
        self.rig["reel"] = self.reel
        self.rig["comps"] = [[12, self.hook, 100]]
        rigs.save(self.uid, self.rod, self.rig)
        self.st = self.h._rig_state(self.uid, self.rod)
        self.st["in_water"] = True
        strengths = {kind: wear.element_strength(self.h._element_for_guid(self.sess, guid))
                     for kind, guid in (("rod", self.rod), ("reel", self.reel),
                                        ("line", self.line), ("hook", self.hook))}
        self.assertAlmostEqual(strengths["reel"], 34.58, places=4)
        self.assertTrue(all(value > strengths["reel"] for key, value in strengths.items()
                            if key != "reel"))
        # 客户端明确上报的是轮（轮最弱），服务端按上报件断轮。
        self.reach_threshold(component=self.reel)
        self.report(103, component=self.reel)
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertTrue(wear.is_broken(self.uid, self.reel, "reel.gear"))
        self.assertFalse(wear.is_broken(self.uid, self.line, "line"))
        self.assertFalse(wear.is_broken(self.uid, self.hook, "hook"))
        self.assertEqual(self.h._last_break[self.uid]["kind"], "reel")
        self.assertTrue(self.st["tension_fired"])
        self.assertFalse(self.st["in_water"])
        for guid in (self.rod, self.reel, self.line, self.hook):
            self.assertIsNotNone(inventory.find_by_guid(self.uid, guid))
        element = self.h._element_for_guid(self.sess, self.reel)
        fields, end = dtomodel.decode_body(items.layouts(), 149, element, 5)
        self.assertEqual(end, len(element))
        self.assertEqual(fields[wear.FIELD_COND], 0.0)
        self.assertTrue(fields[wear.FIELD_KIND] & wear.KIND_BROKEN_FLAG)
        self.h._schedule_rig_push.assert_called_once_with(
            self.sess, self.rod, {self.reel}, delay=0.2, allow_in_water=True)

    def test_successful_quick_snag_release_keeps_equipment_usable(self):
        lure = self.buy("spinnerbaits_1002")
        self.rig["comps"] = [[17, lure, 100]]
        rigs.save(self.uid, self.rod, self.rig)
        self.report(100)
        self.report(100.5)
        with patch.object(handlers.random, "randint", return_value=2):
            self.click(100.6)
            self.click(100.8)
        self.assertEqual(self.st["snag_clicks"], 0)
        self.assertEqual(self.st["snag_until"], 0)
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"], [])
        self.assertIsNotNone(inventory.find_by_guid(self.uid, lure))
        self.assertFalse(wear.is_broken(self.uid, self.rod, "rod.blank"))
        self.assertFalse(wear.is_broken(self.uid, self.reel, "reel.gear"))
        self.assertFalse(self.st["tension_fired"])


class TensionWindowTests(unittest.TestCase):
    def state(self):
        return dict(handlers.Handlers._RIG_STATE_DEFAULTS)

    def observe(self, state, now):
        return tension.observe(state, now, gap_seconds=3,
                               fight_active_seconds=6, snag_hold_seconds=90)

    def test_clock_rollback_starts_new_window(self):
        state = self.state()
        self.observe(state, 100)
        self.observe(state, 101)
        self.assertEqual(self.observe(state, 99), 0)
        self.assertEqual(self.observe(state, 100), 1)

    def test_zero_timestamp_does_not_erase_first_interval(self):
        state = self.state()
        self.observe(state, 0)
        self.assertEqual(self.observe(state, .5), .5)
        self.assertEqual(self.observe(state, 3), 3)

    def test_recent_fight_reports_do_not_create_a_snag(self):
        state = self.state()
        state["fight_last"] = 100
        self.observe(state, 100)
        self.observe(state, 100.5)
        self.assertEqual(state["snag_until"], 0)

    def test_failed_result_leaves_allowance_and_success_locks_it(self):
        state = self.state()
        state["snag_clicks"] = 1
        self.assertTrue(tension.ready(state, 3, 3))
        for result in (None, {"broken": False}):
            self.assertFalse(tension.mark_broken(state, result))
            self.assertTrue(tension.ready(state, 3, 3))
        self.assertTrue(tension.mark_broken(state, {"broken": True}))
        self.assertFalse(tension.ready(state, 10, 3))


if __name__ == "__main__":
    unittest.main()
