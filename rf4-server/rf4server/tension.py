"""Per-rod overload timing from continuous 17/9 reports.

The client keeps physical tension locally. This preserves the server's existing
continuous-report approximation; the DTO23 strength is not a measured load.
Right-click attempts to release a snag do not make continued overload harmless.
"""
from __future__ import annotations


def observe(state: dict, now: float, *, gap_seconds: float,
            fight_active_seconds: float, snag_hold_seconds: float) -> float:
    """Update this rod's report window and return its continuous duration."""
    last = state["tension_last"]
    continuous = (last > 0 or state["tension_count"] > 0) and 0 <= now - last <= gap_seconds
    if not continuous:
        state["tension_since"] = now
    state["tension_last"] = now
    state["tension_count"] += 1
    if continuous:
        last_fight = state["fight_last"]
        fighting = last_fight > 0 and 0 <= now - last_fight <= fight_active_seconds
        if not fighting:
            state["snag_until"] = now + snag_hold_seconds
    # Zero can be a valid initial timestamp in an isolated clock. Do not turn
    # it into "now" on every subsequent report and lose the whole window.
    return max(0.0, now - state["tension_since"])


def ready(state: dict, duration: float, minimum_seconds: float) -> bool:
    """A prior snag-release click must not suppress sustained overload."""
    return duration >= minimum_seconds and not state["tension_fired"]


def mark_broken(state: dict, result: dict | None) -> bool:
    """Consume this cast's one-break allowance only after a successful break."""
    if result is None or not result.get("broken"):
        return False
    state["tension_fired"] = True
    return True
