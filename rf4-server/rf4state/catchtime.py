"""UTC catch timestamps and independent client object revision timestamps."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import math
import threading
import time

TICKS_PER_SECOND = 10_000_000
FILETIME_EPOCH_TICKS = 116444736000000000
DOTNET_EPOCH_TICKS = 621355968000000000
MAX_UNIX_SECONDS = 253402300800  # 10000-01-01, outside .NET DateTime
_revision_lock = threading.Lock()
_last_revision = 0


def validate(value) -> float:
    """Validate UTC Unix seconds, retaining subsecond capture order."""
    if isinstance(value, bool):
        raise ValueError("caught_at must be finite positive Unix seconds")
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("caught_at must be finite positive Unix seconds") from None
    if not math.isfinite(seconds) or not 0 < seconds < MAX_UNIX_SECONDS:
        raise ValueError("caught_at must be finite positive Unix seconds")
    return seconds


def filetime(value) -> int:
    """Encode a stored catch time; invalid legacy values use the zero sentinel.

    Add the integer epoch after converting the small Unix value, avoiding loss
    of precision from multiplying a large floating point epoch sum.
    """
    try:
        validate(value)
        return FILETIME_EPOCH_TICKS + int(Decimal(str(value)) * TICKS_PER_SECOND)
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        return 0


def modified_ticks() -> int:
    """Strictly increasing .NET revisions, separate from immutable catch age."""
    global _last_revision
    now = DOTNET_EPOCH_TICKS + time.time_ns() // 100
    with _revision_lock:
        _last_revision = max(now, _last_revision + 1)
        return _last_revision
