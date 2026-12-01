"""Per-model reel balance values; only confirmed DTO fields affect the client.

Manual retrieve length and gear ratio are design references. The known wire
layout cannot replace the client's local gear/spool definitions with them.
This module is pure configuration loading and never accesses account state.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import struct
import threading


CONFIG_PATH = Path(__file__).resolve().parents[1] / "data" / "reel_parameters.json"
log = logging.getLogger(__name__)
_cache: dict = {}
_cache_lock = threading.RLock()
_REQUIRED = ("brake_kg", "locked_strength_kg")
_REFERENCE = ("retrieve_m_per_turn", "gear_ratio")


def _positive_float32(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected a positive finite number")
    try:
        number = float(value)
        wire = struct.unpack("<f", struct.pack("<f", number))[0]
    except (OverflowError, ValueError, struct.error):
        raise ValueError("number is outside the native float32 range") from None
    if not math.isfinite(number) or not math.isfinite(wire) or wire <= 0:
        raise ValueError("number is outside the positive native float32 range")
    return number


def _row(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("reel entry must be an object")
    result = {key: _positive_float32(raw.get(key)) for key in _REQUIRED}
    # Metadata cannot name arbitrary wire fields. Missing or malformed design
    # references do not disable otherwise valid brake/strength adjustments.
    for key in _REFERENCE:
        if raw.get(key) is not None:
            try:
                result[key] = _positive_float32(raw[key])
            except ValueError:
                pass
    ratios = raw.get("gear_ratios")
    if isinstance(ratios, list) and ratios:
        try:
            result["gear_ratios"] = tuple(_positive_float32(x) for x in ratios)
        except ValueError:
            pass
    return result


def _load(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8-sig") as stream:
        raw = json.load(stream)
    if not isinstance(raw, dict):
        raise ValueError("configuration must be an object")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ValueError("schema_version must be 1")
    if type(raw.get("enabled")) is not bool:
        raise ValueError("enabled must be a boolean")
    if not raw["enabled"]:
        return {}
    reels = raw.get("reels")
    if not isinstance(reels, dict):
        raise ValueError("reels must be an object")
    result = {}
    # `reels_supplement` 是补充规格段：只收录主表（CSV 458 型）没有、但官方
    # 精确锁轮表（tier=exact）有值的型号。两段同一套校验，**主表优先**；
    # 主表没有的型号仍由 items.reel_strength_kg 的 ext[7]*1.2 兜底，兜底不改。
    for section in ("reels", "reels_supplement"):
        entries = raw.get(section)
        if entries is None:
            continue
        if not isinstance(entries, dict):
            raise ValueError("%s must be an object" % section)
        for system_id, values in entries.items():
            if not isinstance(system_id, str) or not system_id.strip():
                continue
            if system_id in result:
                continue
            try:
                result[system_id] = _row(values)
            except ValueError as exc:
                log.warning("Invalid reel parameters for %s; using original values: %s",
                            system_id, exc)
    return result


def reload_config() -> None:
    """Forget cached configuration (normal calls also detect file changes)."""
    with _cache_lock:
        _cache.clear()


def lookup(system_id: str) -> dict | None:
    """Return validated values, or None to preserve the existing item rules."""
    if not isinstance(system_id, str) or not system_id:
        return None
    path = Path(CONFIG_PATH)
    with _cache_lock:
        try:
            stat = path.stat()
            signature = (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            _cache.clear()
            return None
        if _cache.get("signature") != signature:
            try:
                rows = _load(path)
            except (OSError, UnicodeError, ValueError, TypeError, RecursionError) as exc:
                log.warning("Invalid reel parameter configuration; using original values: %s", exc)
                rows = {}
            _cache.update(signature=signature, rows=rows)
        row = _cache.get("rows", {}).get(system_id)
        return dict(row) if row is not None else None
