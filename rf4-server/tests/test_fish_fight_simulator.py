"""Pure offline design-model checks: no handlers, accounts, or databases."""
import contextlib
import io
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import simulate_fish_fight as model


class FishFightSimulatorTests(unittest.TestCase):
    def make(self, *, plan=None, **settings):
        config = dict(peak_kgf=150.0, steady_kgf=100.0, recovery_kgf=50.0,
                      stamina_points=100.0, burst_seconds=2.0, recovery_seconds=3.0)
        config.update(plan or {})
        options = dict(drag_kgf=60.0, max_drag_kgf=80.0, weakest_kgf=100.0,
                       line_length_m=10000.0, distance_m=1000.0)
        options.update(settings)
        return model.FightSimulator(config, **options)

    def test_high_fish_force_and_safe_drag_do_not_break_tackle(self):
        sim = self.make(plan={"stamina_points": 1_000_000.0}, drag_kgf=500,
                        max_drag_kgf=40, weakest_kgf=50)
        result = sim.advance(10)
        self.assertEqual(result["outcome"], "running")
        self.assertGreater(result["fish_force_kgf"], 140)
        self.assertEqual(result["effective_drag_kgf"], 40)
        self.assertEqual(result["max_line_tension_kgf"], 40)
        self.assertEqual(result["continuous_overload_seconds"], 0)

    def test_zero_drag_pays_out_without_exhausting_fish(self):
        result = self.make(drag_kgf=0).advance(30)
        self.assertEqual(result["stamina_points"], 100)
        self.assertEqual(result["stamina_spent"], 0)
        self.assertEqual(result["line_tension_kgf"], 0)
        self.assertEqual(result["line_reeled_in_m"], 0)
        self.assertGreater(result["line_paid_out_m"], 0)
        self.assertEqual(result["recovery_budget_remaining"], 10)

    def test_low_load_and_slack_do_not_grind_stamina(self):
        for options, controls in (({"drag_kgf": 5}, {}), ({}, {"taut": False})):
            with self.subTest(options=options, controls=controls):
                result = self.make(**options).advance(30, **controls)
                self.assertEqual(result["stamina_spent"], 0)
                self.assertEqual(result["stamina_points"], 100)

    def test_break_requires_three_continuous_seconds_of_actual_tension(self):
        sim = self.make(plan={"stamina_points": 1_000_000.0}, drag_kgf=100,
                        max_drag_kgf=100, weakest_kgf=50)
        self.assertEqual(sim.advance(2.98)["outcome"], "running")
        result = sim.advance(0.02)
        self.assertEqual(result["outcome"], "broken")
        self.assertEqual(result["elapsed_seconds"], 3)

    def test_releasing_overload_resets_three_second_timer(self):
        sim = self.make(plan={"stamina_points": 1_000_000.0}, drag_kgf=100,
                        max_drag_kgf=100, weakest_kgf=50)
        sim.advance(2)
        self.assertEqual(sim.advance(0.02, drag_kgf=20)["continuous_overload_seconds"], 0)
        self.assertEqual(sim.advance(2.98, drag_kgf=100)["outcome"], "running")
        self.assertEqual(sim.advance(0.02)["outcome"], "broken")

    def test_time_partition_does_not_change_result_or_drop_fraction(self):
        whole, split = self.make(), self.make()
        expected = whole.advance(17.37)
        for _ in range(100):
            split.advance(0.13)
        actual = split.advance(4.37)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["elapsed_seconds"], 17.36)
        self.assertEqual(actual["pending_seconds"], 0.01)
        self.assertEqual(split.advance(0.01), whole.advance(0.01))

    def test_fixed_phase_cycle_includes_nonzero_recovery_force(self):
        sim = self.make(drag_kgf=0)
        self.assertEqual(sim.advance(8)["phase"], "warning")
        self.assertEqual(sim.advance(0.6)["phase"], "burst")
        recovery = sim.advance(2)
        self.assertEqual(recovery["phase"], "recovery")
        self.assertEqual(recovery["fish_force_kgf"], 50)
        self.assertEqual(sim.advance(3)["phase"], "normal")

    def test_empty_spool_is_terminal(self):
        sim = self.make(drag_kgf=0, line_length_m=11, distance_m=10)
        result = sim.advance(1)
        self.assertEqual(result["outcome"], "runout")
        self.assertEqual(result["elapsed_seconds"], 0.5)
        self.assertEqual(result["line_remaining_m"], 0)
        self.assertEqual(result["distance_m"], 11)

    def test_payout_and_retrieve_are_combined_before_spool_limit(self):
        sim = self.make(drag_kgf=90, max_drag_kgf=90, line_length_m=10,
                        distance_m=9.999, reel_speed_mps=10)
        result = sim.advance(0.02)
        self.assertEqual(result["outcome"], "running")
        self.assertGreater(result["line_paid_out_m"], 0.001)
        self.assertGreater(result["line_reeled_in_m"], result["line_paid_out_m"])
        self.assertAlmostEqual(result["distance_m"],
                               9.999 + result["line_paid_out_m"] - result["line_reeled_in_m"], places=8)

    def test_capture_requires_both_close_distance_and_low_stamina(self):
        options = dict(drag_kgf=1000, max_drag_kgf=1000, weakest_kgf=1000)
        fresh = self.make(distance_m=1.9, **options).advance(0.02)
        self.assertEqual(fresh["outcome"], "running")
        far = self.make(plan={"stamina_points": 1}, **options).advance(3)
        self.assertLessEqual(far["stamina_fraction"], 0.2)
        self.assertEqual(far["outcome"], "running")
        landed = self.make(plan={"stamina_points": 1}, distance_m=1.9, **options).advance(3)
        self.assertEqual(landed["outcome"], "captured")
        self.assertLessEqual(landed["distance_m"], 2)
        self.assertLessEqual(landed["stamina_fraction"], 0.2)

    def test_all_terminal_outcomes_are_idempotent(self):
        cases = [
            (self.make(drag_kgf=0, distance_m=10, line_length_m=11), "runout"),
            (self.make(drag_kgf=100, max_drag_kgf=100, weakest_kgf=10), "broken"),
            (self.make(plan={"stamina_points": 1}, drag_kgf=1000,
                       max_drag_kgf=1000, weakest_kgf=1000, distance_m=1), "captured"),
        ]
        for sim, outcome in cases:
            with self.subTest(outcome=outcome):
                terminal = sim.advance(10)
                self.assertEqual(terminal["outcome"], outcome)
                self.assertEqual(sim.advance(10, drag_kgf=7, taut=False, reeling=False), terminal)

    def test_recovery_can_never_exceed_ten_percent_of_initial_stamina(self):
        sim = self.make(plan={"stamina_points": 20, "recovery_kgf": 25}, drag_kgf=30)
        for _ in range(6):
            result = sim.advance(60, reeling=False)
            self.assertLessEqual(result["stamina_recovered"], 2)
            self.assertGreaterEqual(result["recovery_budget_remaining"], 0)
            self.assertGreaterEqual(result["stamina_points"], 0)
        self.assertEqual(result["stamina_recovered"], 2)
        self.assertEqual(result["recovery_budget_remaining"], 0)
        self.assertEqual(result["stamina_points"], 0)
        self.assertEqual(result["outcome"], "running")

    def test_exhaustion_does_not_keep_giant_fish_pulling_in_every_phase(self):
        sim = self.make(plan={"stamina_points": 1}, drag_kgf=100,
                        max_drag_kgf=100, weakest_kgf=200)
        result = sim.advance(8, reeling=False)
        self.assertEqual(result["stamina_points"], 0)
        self.assertEqual(result["fish_force_kgf"], 0)
        self.assertEqual(sim.advance(0.6, reeling=False)["fish_force_kgf"], 0)
        self.assertEqual(sim.advance(2, reeling=False)["fish_force_kgf"], 0)

    def test_exhausted_giant_can_be_retrieved_slowly_below_its_original_force(self):
        sim = self.make(plan={"stamina_points": .01}, drag_kgf=20,
                        max_drag_kgf=20, weakest_kgf=25)
        tired = sim.advance(1)
        self.assertEqual(tired["stamina_points"],0)
        self.assertEqual(tired["outcome"],"running")
        later = sim.advance(3)
        self.assertAlmostEqual(tired["distance_m"]-later["distance_m"],.05*3)
        self.assertEqual(later["fish_force_kgf"],0)
        self.assertLessEqual(later["max_line_tension_kgf"],20)

    def test_minimum_retrieve_does_not_apply_to_fresh_fish_or_slack_controls(self):
        fresh = self.make(plan={"stamina_points":1_000_000},drag_kgf=20,max_drag_kgf=20)
        self.assertGreater(fresh.advance(1)["distance_m"],1000)
        for controls in ({"reeling":False},{"taut":False},{"drag_kgf":0}):
            sim=self.make(plan={"stamina_points":.01},drag_kgf=20,max_drag_kgf=20)
            tired=sim.advance(1)
            later=sim.advance(3,**controls)
            self.assertEqual(tired["distance_m"],later["distance_m"])

    def test_invalid_numbers_and_time_budgets_fail_without_state_mutation(self):
        for value in (float("nan"), float("inf"), -1, True):
            for field in ("drag_kgf", "max_drag_kgf", "weakest_kgf", "line_length_m",
                          "distance_m", "reel_speed_mps"):
                with self.subTest(value=value, field=field):
                    with self.assertRaises(ValueError):
                        self.make(**{field: value})
            for field in ("peak_kgf", "steady_kgf", "recovery_kgf", "stamina_points",
                          "burst_seconds", "recovery_seconds"):
                with self.subTest(value=value, field=field):
                    with self.assertRaises(ValueError):
                        self.make(plan={field: value})
            sim = self.make()
            before = sim.snapshot()
            with self.assertRaises(ValueError):
                sim.advance(value)
            self.assertEqual(sim.snapshot(), before)
        sim = self.make()
        before = sim.snapshot()
        with self.assertRaises(ValueError):
            sim.advance(60.01)
        with patch.object(model, "MAX_STEPS", 3):
            with self.assertRaises(ValueError):
                sim.advance(0.08)
        self.assertEqual(sim.snapshot(), before)
        with self.assertRaises(ValueError):
            self.make(line_length_m=5, distance_m=6)
        with self.assertRaises(ValueError):
            self.make(plan={"steady_kgf": 200})

    def test_cli_emits_explicit_offline_label_and_converts_weight_to_grams(self):
        calls = []
        def fish_plan(species, weight_g):
            self.assertIs(type(weight_g), int)
            calls.append((species, weight_g))
            return dict(peak_kgf=150, steady_kgf=100, recovery_kgf=50,
                        stamina_points=100, burst_seconds=2, recovery_seconds=3)
        output = io.StringIO()
        with patch.dict(sys.modules, {"rf4server.fishfight": SimpleNamespace(plan=fish_plan)}):
            with contextlib.redirect_stdout(output):
                code = model.main(["--species", "fixture-fish", "--weight-kg", "12.5",
                                   "--drag", "0", "--max-drag", "80", "--weakest", "90",
                                   "--line-length", "250", "--distance", "40", "--seconds", "0.1"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("fixture-fish", 12500)])
        result = json.loads(output.getvalue())
        self.assertEqual(result["model_kind"], "offline_design_model")
        self.assertIs(result["native_client_observed"], False)
        self.assertEqual(result["elapsed_seconds"], 0.1)

    def test_cli_real_catalog_plan_accepts_converted_integer_grams(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = model.main(["--species", "carp", "--weight-kg", "12.5",
                               "--drag", "50", "--max-drag", "80", "--weakest", "90",
                               "--line-length", "250", "--distance", "40", "--seconds", "0.1"])
        self.assertEqual(code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["species"], "carp")
        self.assertEqual(result["outcome"], "running")
        self.assertEqual(result["elapsed_seconds"], 0.1)
        self.assertGreater(result["fish_force_kgf"], 0)
        self.assertEqual(result["model_kind"], "offline_design_model")
        self.assertIs(result["native_client_observed"], False)


if __name__ == "__main__":
    unittest.main()
