"""Configurable fish-force and stamina planning, without game or database state.

The kgf values are balance targets. ``odbiihjlfop`` contributes to the client's
initial stamina pool, so the adapter combines the target peak and stamina points
into a client strength budget. This is not a measurement of client tension.
Burst/recovery durations describe the plan; this module does not claim to drive
a real-time client stamina, line-tension, or drag simulation.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import struct
import threading


CONFIG_PATH = Path(__file__).resolve().parents[1] / "data" / "fish_fight.json"
log = logging.getLogger(__name__)
_cache: dict = {}
_cache_lock = threading.RLock()
_MODES = ("bottom", "lure", "sea")
_NATIVE_PROFILE_FIELDS = frozenset({
    "hlmajchojod", "hdbmdboaecp", "mgcgpgcjmil", "oeflihacoij",
    "gjebjkpbigo", "obephhmklbi",
})


def _number(value, label: str, *, zero: bool = False, maximum=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{label} must be finite") from None
    if (not math.isfinite(result) or result < 0 or (not zero and result == 0)
            or (maximum is not None and result > maximum)):
        raise ValueError(f"{label} is outside its valid range")
    return result


def _mapping(value, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def _native_float(value, label: str, *, zero: bool = False, maximum=None) -> float:
    """Validate the actual float32 wire range before accepting native values."""
    result = _number(value, label, zero=zero, maximum=maximum)
    try:
        wire_value = struct.unpack("<f", struct.pack("<f", result))[0]
    except (OverflowError, struct.error):
        raise ValueError(f"{label} cannot be encoded as a native float32") from None
    if not math.isfinite(wire_value) or (not zero and wire_value <= 0):
        raise ValueError(f"{label} is outside the native float32 range")
    return result


def _structure(raw: dict) -> tuple[dict, dict]:
    """Reject broken shared rules; individual profiles/species are separate."""
    _mapping(raw, "config")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ValueError("schema_version must be 1")
    if type(raw.get("enabled")) is not bool:
        raise ValueError("enabled must be a boolean")
    globals_ = dict(_mapping(raw.get("globals"), "globals"))
    for key in ("small_exponent", "knee_load_ratio", "stamina_weight_exponent"):
        globals_[key] = _number(globals_.get(key), "globals." + key, maximum=1)
    for key in ("stamina_base", "overload_stamina_factor"):
        globals_[key] = _number(globals_.get(key), "globals." + key)
    modes = _mapping(raw.get("modes"), "modes")
    checked_modes = {}
    for key in _MODES:
        mode = dict(_mapping(modes.get(key), "modes." + key))
        for field in ("equipment_limit_kgf", "weight_knee_kg",
                      "reference_upper_multiplier"):
            mode[field] = _number(mode.get(field), f"modes.{key}.{field}")
        mode["large_exponent"] = _number(
            mode.get("large_exponent"), f"modes.{key}.large_exponent",
            maximum=globals_["small_exponent"])
        # 钓法级原生行为覆盖（例如底杆把冲刺触发 mgcgpgcjmil 锁成 1.0）：
        # 优先级高于性格默认值，只影响该钓法下的鱼，不改 profile 本身。
        override = mode.get("native_override")
        if override is not None:
            override = dict(_mapping(override, f"modes.{key}.native_override"))
            for name, value in override.items():
                if name not in _NATIVE_PROFILE_FIELDS:
                    raise ValueError(
                        f"modes.{key}.native_override has an unsupported field: {name}")
                maximum = 1 if name in ("oeflihacoij", "mgcgpgcjmil") else None
                override[name] = _native_float(
                    value, f"modes.{key}.native_override.{name}",
                    zero=True, maximum=maximum)
            mode["native_override"] = override
        checked_modes[key] = mode
    _mapping(raw.get("profiles"), "profiles")
    _mapping(raw.get("species"), "species")
    return globals_, checked_modes


def _profile(raw: dict, name: str) -> dict:
    if not isinstance(name, str) or not name:
        raise ValueError("profile name must be a nonempty string")
    result = dict(_mapping(raw, "profile " + name))
    result["steady_ratio"] = _number(
        result.get("steady_ratio"), name + ".steady_ratio", maximum=0.78)
    for key in ("stamina_multiplier", "burst_seconds", "recovery_seconds"):
        result[key] = _number(result.get(key), name + "." + key)
    native = _mapping(result.get("native"), name + ".native")
    result["native"] = {}
    for key, value in native.items():
        # rewrite_bite writes behaviour keys into the DTO directly. Never
        # allow profiles to overwrite fish identity, mass, location, stages,
        # or the stamina fields calculated by this adapter.
        if key not in _NATIVE_PROFILE_FIELDS:
            raise ValueError(name + ".native has an unsupported field: " + str(key))
        maximum = 1 if key in ("oeflihacoij", "mgcgpgcjmil") else None
        result["native"][key] = _native_float(
            value, name + ".native." + key, zero=True, maximum=maximum)
    return result


def _species(raw: dict, species: str, modes: dict, profiles: dict) -> dict:
    if not isinstance(species, str) or not species:
        raise ValueError("species ID must be a nonempty string")
    result = dict(_mapping(raw, "species " + species))
    if not isinstance(result.get("name"), str) or not result["name"]:
        raise ValueError(species + ".name must be a nonempty string")
    for key, choices in (("mode", modes), ("profile", profiles)):
        if not isinstance(result.get(key), str) or result[key] not in choices:
            raise ValueError(species + "." + key + " has no valid reference")
    for key in ("upper_multiplier", "valuable_kg", "trophy_kg", "max_kg"):
        result[key] = _number(result.get(key), species + "." + key)
    if not result["valuable_kg"] < result["trophy_kg"] < result["max_kg"]:
        raise ValueError(species + " weight thresholds must increase")
    if "super_kg" not in result:
        raise ValueError(species + ".super_kg must be a number or null")
    if result["super_kg"] is not None:
        result["super_kg"] = _number(result["super_kg"], species + ".super_kg")
        if not result["trophy_kg"] < result["super_kg"] < result["max_kg"]:
            raise ValueError(species + " super threshold must lie between trophy and max")
    return result


def _validated_config(raw: dict) -> dict:
    globals_, modes = _structure(raw)
    profiles = {}
    for name, item in raw["profiles"].items():
        try:
            profiles[name] = _profile(item, name)
        except ValueError as exc:
            log.warning("Fish fight: ignoring invalid profile %r: %s", name, exc)
    species = {}
    for name, item in raw["species"].items():
        try:
            species[name] = _species(item, name, modes, profiles)
        except ValueError as exc:
            log.warning("Fish fight: ignoring invalid species %r: %s", name, exc)
    result = dict(raw)
    result.update(globals=globals_, modes=modes, profiles=profiles, species=species)
    return result


def load_config(path=None) -> dict | None:
    """Load rules by nanosecond mtime; missing/disabled/invalid rules fail closed.

    A malformed replacement clears the previous rules immediately. Bad profile
    or species rows are excluded while valid fish remain available. The cache
    is process-local and never loads state modules or initializes a database.
    """
    try:
        config_path = Path(CONFIG_PATH if path is None else path).resolve()
    except (TypeError, ValueError, OSError) as exc:
        log.warning("Fish fight: invalid config path: %s", exc)
        return None
    with _cache_lock:
        try:
            stat = config_path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError as exc:
            if _cache.get("path") != config_path or _cache.get("stamp") != "missing":
                log.warning("Fish fight: config unavailable at %s: %s", config_path, exc)
            _cache.update(path=config_path, stamp="missing", config=None)
            return None
        if _cache.get("path") == config_path and _cache.get("stamp") == stamp:
            return _cache["config"]
        # Invalidate first: no exception may silently preserve older rules.
        _cache.update(path=config_path, stamp=stamp, config=None)
        try:
            with config_path.open(encoding="utf-8-sig") as source:
                raw = json.load(source)
            _mapping(raw, "config")
            if raw.get("enabled") is False:
                return None
            checked = _validated_config(raw)
            after = config_path.stat()
            if (after.st_mtime_ns, after.st_size) != stamp:
                _cache["stamp"] = None
                raise ValueError("config changed while being read; retry on next request")
            _cache["config"] = checked
            return checked
        except (OSError, UnicodeError, ValueError, OverflowError, RecursionError) as exc:
            log.warning("Fish fight: rejecting config %s: %s", config_path, exc)
            return None


def plan(species: str, weight_g: int, *, config: dict | None = None,
         strength_mult: float = 1.0) -> dict | None:
    """Plan one fish without changing its weight, rewards, or the input rules.

    Unknown/invalid fish return None so callers can retain the legacy behavior.
    Skill strength affects force exactly once. Overload stamina is initialized
    from the unmodified fish force and fixed mode limit, never player drag.
    Actual weight may exceed the table's reference maximum after size skills.
    """
    if not isinstance(species, str) or not species:
        return None
    try:
        if type(weight_g) is not int:
            raise ValueError("weight_g must be a positive integer number of grams")
        weight = _number(weight_g, "weight_g") / 1000.0
        strength = _number(strength_mult, "strength_mult")
        rules = load_config() if config is None else config
        if rules is None:
            return None
        _mapping(rules, "config")
        if rules.get("enabled") is False:
            return None
        globals_, modes = _structure(rules)
        if species not in rules["species"]:
            return None
        row = _species(rules["species"][species], species, modes, rules["profiles"])
        profile = _profile(rules["profiles"][row["profile"]], row["profile"])
        mode = modes[row["mode"]]
        relative_weight = weight / mode["weight_knee_kg"]
        exponent = (globals_["small_exponent"] if relative_weight <= 1
                    else mode["large_exponent"])
        base_peak = (mode["equipment_limit_kgf"] * globals_["knee_load_ratio"]
                     * relative_weight ** exponent
                     * math.sqrt(row["upper_multiplier"] / mode["reference_upper_multiplier"]))
        overload = max(0.0, base_peak / mode["equipment_limit_kgf"] - 1.0)
        stamina_factor = 1.0 / (1.0 + globals_["overload_stamina_factor"] * overload)
        stamina = (globals_["stamina_base"]
                   * (weight / row["trophy_kg"]) ** globals_["stamina_weight_exponent"]
                   * profile["stamina_multiplier"] * stamina_factor)
        peak = base_peak * strength
        steady = peak * profile["steady_ratio"]
        recovery = steady * 0.45
        native = dict(profile["native"])
        # 钓法级覆盖最后合并：配置里显式写了的字段（如底杆的
        # mgcgpgcjmil=1.0）压过性格默认值，但不影响力量/体力预算。
        native.update(mode.get("native_override") or {})
        client_strength_budget = peak * 1000.0 * (stamina / 100.0)
        native["odbiihjlfop"] = client_strength_budget
        # Keep this uncertain native coefficient at the fixed calibration
        # value: the confirmed pool input above already includes stamina.
        native["lcejaaenejf"] = 1.5
        for name, value in (("base_peak", base_peak), ("peak", peak),
                            ("steady", steady), ("recovery", recovery),
                            ("stamina", stamina), ("stamina_factor", stamina_factor),
                            ("client strength budget", client_strength_budget)):
            _number(value, "calculated " + name)
        _number(overload, "calculated overload", zero=True)
        for name, value in native.items():
            _native_float(value, "calculated native." + name,
                          zero=name not in ("odbiihjlfop", "lcejaaenejf"))
        return {
            "mode": row["mode"], "profile": row["profile"],
            "peak_kgf": peak, "steady_kgf": steady, "recovery_kgf": recovery,
            "stamina_points": stamina, "overload_ratio": overload,
            "stamina_factor": stamina_factor,
            "burst_seconds": profile["burst_seconds"],
            "recovery_seconds": profile["recovery_seconds"],
            "client_strength_budget": client_strength_budget,
            "native_calibration": "design_target_not_measured_tension",
            "native_behaviour": native,
        }
    except (ValueError, OverflowError, ZeroDivisionError) as exc:
        log.warning("Fish fight: no plan for %r: %s", species, exc)
        return None
