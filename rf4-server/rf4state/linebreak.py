"""Persist a lost line segment and its extra wear in one transaction.

This is the local server rule requested by the player, not a recovered official
breakage formula. A validated cast distance varies by +/-5%; missing/invalid
distance loses one metre. Remaining line keeps its GUID and proportionally
loses condition. The caller validates ownership/category, updates the rig and
removes a zero-length item using the normal inventory cleanup path.
"""
from __future__ import annotations

import math
import os
import random
import time

from rf4state import dbutil, inventory, wear


def apply(userid: int, guid: bytes, before_m: int, distance: float | None) -> dict:
    """Lose line, returning ``lost_m``, ``remaining_m`` and ``condition``.

    Stored lengths are read again after acquiring the write lock. ``before_m``
    supplies only a template line's initial length before it has a saved count.
    Both explicit breakage and exhausted wear are rejected; this operation must
    never repair previously destroyed equipment. Zero length is stored as zero,
    with exhausted wear, until the caller removes the item and its metadata.
    """
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16 or not any(guid):
        raise ValueError("invalid line GUID")
    if type(before_m) is not int or not 0 < before_m <= 0x7FFFFFFF:
        raise ValueError("line length must be a positive int32 metre count")
    if os.path.normcase(os.path.abspath(inventory.DB)) != os.path.normcase(os.path.abspath(wear.DB)):
        raise ValueError("line inventory and wear must share one database")
    guid = bytes(guid)
    limit = wear.limit_for("line")
    factor = wear.wear_factor("line")
    if not limit or limit <= 0 or factor <= 0:
        raise ValueError("line wear must have a positive limit and factor")
    cap = float(limit) / float(factor)
    # Use one connection even for a cold nested call. wear.conn() would try to
    # acquire another write lock while an outer inventory transaction owns it.
    connection = inventory.conn()
    with dbutil.write_transaction(connection):
        wear._init_conn(connection)
        record = connection.execute(
            "SELECT id,count FROM inventory WHERE userid=? AND guid=?",
            (int(userid), guid)).fetchone()
        if record is None:
            discarded = connection.execute(
                "SELECT 1 FROM discarded WHERE userid=? AND guid=?",
                (int(userid), guid)).fetchone()
            if discarded:
                raise ValueError("line has already been discarded")
            saved = connection.execute(
                "SELECT count FROM template_count WHERE userid=? AND guid=?",
                (int(userid), guid)).fetchone()
            current = int(saved["count"]) if saved else before_m
        else:
            current = int(record["count"])
        if not 0 < current <= 0x7FFFFFFF:
            raise ValueError("line has no valid remaining length")
        old = connection.execute(
            "SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part='line'",
            (int(userid), guid)).fetchone()
        used = float(old["used"]) if old else 0.0
        if not math.isfinite(used) or used < 0:
            raise ValueError("invalid stored line wear")
        if (old and old["broken"]) or used >= cap:
            raise ValueError("line is already unusable")
        valid_distance = (isinstance(distance, (int, float)) and not isinstance(distance, bool)
                          and 0 < distance <= 120.0 and math.isfinite(distance))
        proposed = round(float(distance) * random.uniform(.95, 1.05)) if valid_distance else 1
        lost = min(current, max(1, proposed))
        remaining = current - lost
        old_condition = max(0.0, 1.0 - used / cap)
        updated_used = cap if remaining == 0 else min(
            cap, used + cap * old_condition * lost / current)
        condition = max(0.0, 1.0 - updated_used / cap)
        if record is None:
            connection.execute(
                "INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) "
                "ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count",
                (int(userid), guid, remaining))
        else:
            connection.execute("UPDATE inventory SET count=? WHERE id=?",
                               (remaining, record["id"]))
        connection.execute(
            "INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,'line',?,0,?) "
            "ON CONFLICT(userid,owner_guid,part) DO UPDATE SET "
            "used=excluded.used,broken=excluded.broken,at=excluded.at",
            (int(userid), guid, updated_used, int(time.time())))
        return {"lost_m": lost, "remaining_m": remaining, "condition": condition}
