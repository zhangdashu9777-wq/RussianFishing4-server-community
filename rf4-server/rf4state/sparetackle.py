"""Atomic spare-tackle grants, distinct from purchases and temporary rentals.

The one-hour interval is this server's policy. Native requests 3/14 and 3/15
do not expose the official server's complete eligibility/cooldown rules.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
import uuid

from rf4state import accounts, dbutil, inventory, rigs


DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "accounts.db")
COOLDOWN_SECONDS = 3600
KINDS = frozenset({"float", "spin"})


def _init_conn(c):
    c.execute("""CREATE TABLE IF NOT EXISTS spare_tackle_claims(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        userid INTEGER NOT NULL,
        kind TEXT NOT NULL,
        request_id TEXT,
        claimed_at REAL NOT NULL,
        rod_guid BLOB NOT NULL,
        entries_json TEXT NOT NULL,
        rig_json TEXT NOT NULL,
        UNIQUE(userid,request_id))""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_spare_tackle_account_kind "
              "ON spare_tackle_claims(userid,kind,id)")


def conn() -> sqlite3.Connection:
    """Initialize every participating schema before taking the grant write lock."""
    wanted = os.path.normcase(os.path.abspath(DB))
    if any(os.path.normcase(os.path.abspath(module.DB)) != wanted
           for module in (accounts, inventory, rigs)):
        raise ValueError("spare tackle must use the shared account database")
    accounts.conn()
    inventory.conn()
    rigs.conn()
    return dbutil.cached(DB, "sparetackle", _init_conn)


def _text(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise ValueError(label + " must be a nonempty string of at most 160 characters")
    return value


def _specs(specs, rig_spec):
    if not isinstance(specs, (list, tuple)) or not specs or len(specs) > 32:
        raise ValueError("spare tackle requires a bounded server-side item preset")
    entries, slots = [], set()
    for spec in specs:
        if not isinstance(spec, dict):
            raise ValueError("invalid spare item preset")
        slot, item_id = _text(spec.get("slot"), "slot"), _text(spec.get("item_id"), "item_id")
        count = spec.get("count", 1)
        if slot in slots or type(count) is not int or not 1 <= count < 2**31:
            raise ValueError("spare item slots must be unique and quantities positive Int32")
        slots.add(slot)
        entries.append({"slot": slot, "item_id": item_id, "count": count})
    if not isinstance(rig_spec, dict):
        raise ValueError("spare tackle requires a rig preset")
    rod = rig_spec.get("rod", "rod")
    line, reel = rig_spec.get("line"), rig_spec.get("reel")
    if rod not in slots or line not in slots or (reel is not None and reel not in slots):
        raise ValueError("rod, line and reel must reference granted slots")
    kind = rig_spec.get("type")
    if type(kind) is not int or not 0 < kind <= 255:
        raise ValueError("invalid rig type")
    name = _text(rig_spec.get("name"), "rig name")
    referenced, comps = [rod, line] + ([reel] if reel is not None else []), []
    for comp in rig_spec.get("comps", ()):
        if not isinstance(comp, (list, tuple)) or len(comp) != 3:
            raise ValueError("invalid rig component")
        cls, slot, pos = comp
        if (type(cls) is not int or not 0 < cls <= 255 or slot not in slots
                or type(pos) is not int or not 0 <= pos < 2**31):
            raise ValueError("invalid rig component reference")
        referenced.append(slot)
        comps.append((cls, slot, pos))
    if len(referenced) != len(set(referenced)):
        raise ValueError("one granted item cannot occupy multiple rig slots")
    return entries, {"rod": rod, "type": kind, "name": name, "line": line,
                     "reel": reel, "comps": comps}


def _rig_json(rig):
    return json.dumps({**rig,
        "line": rig["line"].hex(),
        "reel": rig["reel"].hex() if rig["reel"] else None,
        "comps": [[cls, guid.hex(), pos] for cls, guid, pos in rig["comps"]]})


def _replay(row):
    entries = json.loads(row["entries_json"])
    for entry in entries:
        entry["guid"] = bytes.fromhex(entry["guid"])
    rig = json.loads(row["rig_json"])
    rig["line"] = bytes.fromhex(rig["line"])
    rig["reel"] = bytes.fromhex(rig["reel"]) if rig["reel"] else None
    rig["comps"] = [[cls, bytes.fromhex(guid), pos] for cls, guid, pos in rig["comps"]]
    return {"allowed": True, "reason": "replayed", "awarded": False,
            "entries": entries, "rod_guid": bytes(row["rod_guid"]), "rig": rig,
            "remaining": 0, "kind": row["kind"], "claimed_at": row["claimed_at"]}


def claim(userid, kind, specs, rig_spec, *, now=None, request_id=None, prepare=None):
    """Grant independent items and a fully referenced rig in one transaction.

    Callers acquire the process-wide account operation lock before calling us
    when this is combined with other inventory operations. BEGIN IMMEDIATE also
    serializes claims across connections and processes. Presets are server-side;
    the caller validates actual item definitions and builds native result bytes.
    ``prepare(connection, result)`` runs only for a new grant, before commit.
    It must use the supplied connection and must not commit or open a writer.
    Any encoding error rolls back the entire kit and its cooldown/receipt.
    """
    if type(userid) is not int or userid <= 0 or kind not in KINDS:
        raise ValueError("invalid spare-tackle account or kind")
    instant = time.time() if now is None else now
    if type(instant) not in (int, float) or not math.isfinite(instant) or instant < 0:
        raise ValueError("invalid spare-tackle claim time")
    instant = float(instant)
    if request_id is not None:
        request_id = _text(request_id, "request_id")
    entries, preset = _specs(specs, rig_spec)
    conn()  # No schema initialization while holding the inventory transaction.
    with dbutil.write_transaction(inventory.conn()) as c:
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise LookupError("account does not exist")
        if request_id is not None:
            receipt = c.execute("SELECT * FROM spare_tackle_claims WHERE userid=? AND request_id=?",
                                (userid, request_id)).fetchone()
            if receipt is not None:
                if receipt["kind"] != kind:
                    raise ValueError("spare-tackle request ID belongs to a different kind")
                return _replay(receipt)
        last = c.execute("SELECT claimed_at FROM spare_tackle_claims WHERE userid=? AND kind=? "
                         "ORDER BY id DESC LIMIT 1", (userid, kind)).fetchone()
        remaining = max(0, math.ceil(last["claimed_at"] + COOLDOWN_SECONDS - instant)) if last else 0
        if remaining:
            return {"allowed": False, "reason": "cooldown", "awarded": False,
                    "entries": [], "rod_guid": None, "rig": None, "remaining": remaining,
                    "kind": kind}
        for entry in entries:
            entry["guid"] = uuid.uuid4().bytes
            c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) "
                      "VALUES(?,?,?,0,?,?)",
                      (userid, entry["guid"], entry["item_id"], entry["count"], int(instant)))
        guids = {entry["slot"]: entry["guid"] for entry in entries}
        rod_guid = guids[preset["rod"]]
        rig = {"type": preset["type"], "name": preset["name"],
               "line": guids[preset["line"]],
               "reel": guids[preset["reel"]] if preset["reel"] else None,
               "comps": [[cls, guids[slot], pos] for cls, slot, pos in preset["comps"]]}
        rigs.save(userid, rod_guid, rig, connection=c)
        saved_entries = [{**entry, "guid": entry["guid"].hex()} for entry in entries]
        c.execute("INSERT INTO spare_tackle_claims(userid,kind,request_id,claimed_at,rod_guid,entries_json,rig_json) "
                  "VALUES(?,?,?,?,?,?,?)",
                  (userid, kind, request_id, instant, rod_guid, json.dumps(saved_entries), _rig_json(rig)))
        result = {"allowed": True, "reason": "granted", "awarded": True,
                  "entries": entries, "rod_guid": rod_guid, "rig": rig, "remaining": 0,
                  "kind": kind, "claimed_at": instant}
        if prepare is not None:
            prepare(c, result)
        return result
