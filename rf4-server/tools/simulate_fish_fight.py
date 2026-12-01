"""Deterministic OFFLINE design model, not observed native-client physics.

The model never connects to a server or imports account/state modules.  It helps
compare a proposed fish plan and tackle settings; it must not authorize catches,
break equipment, or feed invented tension/stamina observations to RPC handlers.

Run from rf4-server, for example::

    python tools/simulate_fish_fight.py --species carp --weight-kg 10 \
        --drag 50 --max-drag 80 --weakest 90 --line-length 250 --distance 40

All forces are virtual kgf, all lengths metres, and all times seconds.  A fixed
20 ms integrator retains fractional time, so splitting a time interval with the
same controls produces the same result.  Controls take effect at the next tick;
sub-tick control changes are deliberately outside this simplified model.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from decimal import Decimal
import json
import math
from pathlib import Path
import sys


STEP_SECONDS = 0.02
STEP_DECIMAL = Decimal("0.02")
NORMAL_SECONDS = 8.0
WARNING_SECONDS = 0.6
OVERLOAD_SECONDS = 3.0
MAX_ADVANCE_SECONDS = 60.0
MAX_STEPS = 180_000  # At most one hour per instance, including repeated calls.
LOW_LOAD_RATIO = 0.15
FORCE_FLOOR = 0.30
EXHAUSTED_RETRIEVE_MPS = 0.05  # Offline tuning default, not a native-client measurement.
RECOVERY_BUDGET_RATIO = 0.10
MAX_INPUT = 1_000_000_000.0
MODEL_KIND = "offline_design_model"


def _number(value: object, name: str, *, positive: bool = False,
            maximum: float = MAX_INPUT) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not a boolean")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    minimum = 0.000001 if positive else 0.0
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f"{name} must be finite and in [{minimum:g}, {maximum:g}]")
    return result


class FightSimulator:
    """An in-memory, bounded model accepting a plain fish-plan mapping.

    F is the fish's fatigue-adjusted force; D is min(requested drag, reel drag
    limit); T is min(F, D) when the line is taut, otherwise zero.  Equipment
    strength is an independent weakest-link input.  The 80/130/205 group design
    ceilings are deliberately not used as tackle breaking strengths.
    """

    def __init__(self, plan: Mapping, *, drag_kgf: float, max_drag_kgf: float,
                 weakest_kgf: float, line_length_m: float,
                 distance_m: float = 40.0, reel_speed_mps: float = 1.2):
        if not isinstance(plan, Mapping):
            raise ValueError("plan must be a mapping")
        required = ("peak_kgf", "steady_kgf", "recovery_kgf", "stamina_points",
                    "burst_seconds", "recovery_seconds")
        missing = [field for field in required if field not in plan]
        if missing:
            raise ValueError("plan is missing: " + ", ".join(missing))
        self._plan = {key: _number(plan[key], key, positive=True) for key in required}
        if not self._plan["recovery_kgf"] <= self._plan["steady_kgf"] <= self._plan["peak_kgf"]:
            raise ValueError("plan requires recovery_kgf <= steady_kgf <= peak_kgf")
        for field in ("burst_seconds", "recovery_seconds"):
            _number(self._plan[field], field, positive=True, maximum=120.0)
        self._requested_drag = _number(drag_kgf, "drag_kgf")
        self._max_drag = _number(max_drag_kgf, "max_drag_kgf")
        self._weakest = _number(weakest_kgf, "weakest_kgf", positive=True)
        self._line_length = _number(line_length_m, "line_length_m", positive=True)
        self._distance = _number(distance_m, "distance_m")
        self._reel_speed = _number(reel_speed_mps, "reel_speed_mps", maximum=20.0)
        if self._distance > self._line_length:
            raise ValueError("distance_m cannot exceed line_length_m")
        self._initial_stamina = self._plan["stamina_points"]
        self._stamina = self._initial_stamina
        self._recovery_left = self._initial_stamina * RECOVERY_BUDGET_RATIO
        self._spent = 0.0
        self._recovered = 0.0
        self._paid_out = 0.0
        self._reeled_in = 0.0
        self._max_force = 0.0
        self._max_tension = 0.0
        self._max_distance = self._distance
        self._ticks = 0
        self._overload_ticks = 0
        self._pending = Decimal(0)
        self._taut = True
        self._reeling = True
        self._outcome = "runout" if self._distance == self._line_length else "running"
        self._phase_durations = (
            ("normal", Decimal(str(NORMAL_SECONDS))),
            ("warning", Decimal(str(WARNING_SECONDS))),
            ("burst", Decimal(str(self._plan["burst_seconds"]))),
            ("recovery", Decimal(str(self._plan["recovery_seconds"]))),
        )
        self._cycle_seconds = sum(duration for _, duration in self._phase_durations)

    def _phase(self) -> str:
        phase_time = (self._ticks * STEP_DECIMAL) % self._cycle_seconds
        for name, duration in self._phase_durations:
            if phase_time < duration:
                return name
            phase_time -= duration
        raise AssertionError("phase must lie within cycle")

    def _forces(self) -> tuple[str, float, float, float]:
        phase = self._phase()
        key = {"burst": "peak_kgf", "recovery": "recovery_kgf"}.get(phase, "steady_kgf")
        fatigue = FORCE_FLOOR + (1.0 - FORCE_FLOOR) * self._stamina / self._initial_stamina
        fish_force = self._plan[key] * fatigue
        if self._stamina == 0:
            # Active-fish force floor must not keep an exhausted giant pulling
            # forever. This is an offline rule, not an emulated native clock.
            fish_force = 0.0
        effective_drag = min(self._requested_drag, self._max_drag)
        tension = min(fish_force, effective_drag) if self._taut else 0.0
        return phase, fish_force, effective_drag, tension

    def advance(self, seconds: float, *, drag_kgf: float | None = None,
                reeling: bool = True, taut: bool = True) -> dict:
        """Advance up to 60 seconds and return a JSON-compatible snapshot.

        Terminal results are immutable: later valid calls cannot change time,
        tackle settings, stamina, or the outcome.  Input/step limits are checked
        before mutating a running instance, so rejected calls are atomic.
        """
        seconds = _number(seconds, "seconds", maximum=MAX_ADVANCE_SECONDS)
        requested_drag = (self._requested_drag if drag_kgf is None
                          else _number(drag_kgf, "drag_kgf"))
        if not isinstance(reeling, bool) or not isinstance(taut, bool):
            raise ValueError("reeling and taut must be booleans")
        if self._outcome != "running":
            return self.snapshot()
        pending = self._pending + Decimal(str(seconds))
        # Ignore sub-picosecond float representation noise at tick boundaries.
        ticks = int((pending + Decimal("0.000000000001")) / STEP_DECIMAL)
        if self._ticks + ticks > MAX_STEPS:
            raise ValueError("simulation exceeds the total one-hour step budget")
        self._pending = max(Decimal(0), pending - ticks * STEP_DECIMAL)
        self._requested_drag, self._reeling, self._taut = requested_drag, reeling, taut
        for _ in range(ticks):
            self._tick()
            if self._outcome != "running":
                self._pending = Decimal(0)
                break
        return self.snapshot()

    def _tick(self) -> None:
        phase, fish_force, drag, tension = self._forces()
        steady = self._plan["steady_kgf"]
        load = tension / steady
        self._max_force = max(self._max_force, fish_force)
        self._max_tension = max(self._max_tension, tension)
        self._overload_ticks = self._overload_ticks + 1 if tension > self._weakest else 0

        # No automatic fatigue at zero/very low pressure: opening the drag is
        # useful to survive a burst, but cannot exhaust a fish without a fight.
        if load >= LOW_LOAD_RATIO:
            phase_cost = {"burst": 1.6, "recovery": 0.5}.get(phase, 1.0)
            cost = min(self._stamina, load * phase_cost * STEP_SECONDS)
            self._stamina -= cost
            self._spent += cost
        # Only actual restored points consume the one-time 10% recovery budget.
        if phase == "recovery" and load < 0.5:
            rate = self._initial_stamina * 0.005 * (1.0 - load / 0.5)
            restored = min(self._recovery_left, rate * STEP_SECONDS,
                           self._initial_stamina - self._stamina)
            self._stamina += restored
            self._recovery_left -= restored
            self._recovered += restored

        resistance = drag if self._taut else 0.0
        payout_speed = min(6.0, 2.0 * max(0.0, fish_force - resistance) / steady)
        retrieve_speed = 0.0
        if self._reeling and self._taut and drag > 0:
            retrieve_speed = self._reel_speed * max(0.0, 1.0 - 0.85 * fish_force / drag)
            if self._stamina == 0:
                # Model slow dragging of a dead-weight fish, not unloaded
                # full-speed retrieval or a full-stamina winch override.
                retrieve_speed = min(self._reel_speed, EXHAUSTED_RETRIEVE_MPS)
        paid_out = payout_speed * STEP_SECONDS
        reeled_in = min(retrieve_speed * STEP_SECONDS, self._distance + paid_out)
        # Evaluate the combined net line change; testing payout before retrieve
        # would falsely empty a nearly-full spool while net line is coming in.
        next_distance = self._distance + paid_out - reeled_in
        self._paid_out += paid_out
        self._reeled_in += reeled_in
        self._distance = min(self._line_length, max(0.0, next_distance))
        self._max_distance = max(self._max_distance, self._distance)
        self._ticks += 1
        if self._overload_ticks >= round(OVERLOAD_SECONDS / STEP_SECONDS):
            self._outcome = "broken"
        elif next_distance >= self._line_length - 1e-9:
            self._outcome = "runout"
        elif self._distance <= 2.0 and self._stamina <= self._initial_stamina * 0.20:
            self._outcome = "captured"

    def snapshot(self) -> dict:
        phase, fish_force, drag, tension = self._forces()
        values = {
            "model_kind": MODEL_KIND,
            "native_client_observed": False,
            "outcome": self._outcome,
            "elapsed_seconds": self._ticks * STEP_SECONDS,
            "pending_seconds": float(self._pending),
            "phase": phase,
            "fish_force_kgf": fish_force,
            "requested_drag_kgf": self._requested_drag,
            "effective_drag_kgf": drag,
            "line_tension_kgf": tension,
            "weakest_kgf": self._weakest,
            "stamina_points": self._stamina,
            "stamina_fraction": self._stamina / self._initial_stamina,
            "stamina_spent": self._spent,
            "stamina_recovered": self._recovered,
            "recovery_budget_remaining": self._recovery_left,
            "distance_m": self._distance,
            "line_remaining_m": self._line_length - self._distance,
            "line_paid_out_m": self._paid_out,
            "line_reeled_in_m": self._reeled_in,
            "continuous_overload_seconds": self._overload_ticks * STEP_SECONDS,
            "max_fish_force_kgf": self._max_force,
            "max_line_tension_kgf": self._max_tension,
            "max_distance_m": self._max_distance,
        }
        return {key: round(value, 9) if isinstance(value, float) else value
                for key, value in values.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--species", required=True, help="fish species ID accepted by fishfight.plan")
    parser.add_argument("--weight-kg", type=float, required=True)
    parser.add_argument("--drag", type=float, required=True, help="requested drag in virtual kgf")
    parser.add_argument("--max-drag", type=float, required=True, help="actual reel drag limit")
    parser.add_argument("--weakest", type=float, required=True, help="weakest tackle strength, NOT group ceiling")
    parser.add_argument("--line-length", type=float, default=250.0, help="total spool line in metres")
    parser.add_argument("--distance", type=float, default=40.0, help="initial line out/distance in metres")
    parser.add_argument("--seconds", type=float, default=180.0, help="simulation horizon, at most 3600 seconds")
    parser.add_argument("--reel-speed", type=float, default=1.2, help="unloaded retrieve speed in metres/second")
    args = parser.parse_args(argv)
    try:
        weight_kg = _number(args.weight_kg, "weight_kg", positive=True, maximum=1_000_000.0)
        seconds = _number(args.seconds, "seconds", maximum=MAX_STEPS * STEP_SECONDS)
        # The optional catalogue is only imported by the CLI.  The simulator and
        # its unit tests work from plain dictionaries and never need a database.
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        from rf4server.fishfight import plan as fish_plan
        weight_g = int(round(weight_kg * 1000.0))
        if weight_g < 1:
            raise ValueError("weight_kg must round to at least one gram")
        plan = fish_plan(args.species, weight_g)
        if plan is None:
            raise ValueError("species is unknown, or its fish-fight configuration is disabled/invalid")
        sim = FightSimulator(plan, drag_kgf=args.drag, max_drag_kgf=args.max_drag,
                             weakest_kgf=args.weakest, line_length_m=args.line_length,
                             distance_m=args.distance, reel_speed_mps=args.reel_speed)
        remaining = Decimal(str(seconds))
        while remaining > 0 and sim.snapshot()["outcome"] == "running":
            portion = min(remaining, Decimal(str(MAX_ADVANCE_SECONDS)))
            sim.advance(float(portion))
            remaining -= portion
    except (ValueError, KeyError) as exc:
        parser.error(str(exc))
    result = {"species": args.species, "weight_kg": weight_kg, **sim.snapshot()}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
