"""Persistent operator restrictions. No account data is rewritten by reads."""
from __future__ import annotations

import time

from rf4state import accounts, dbutil


def _schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS admin_restrictions(
        userid INTEGER PRIMARY KEY, banned_until INTEGER NOT NULL DEFAULT 0,
        muted_until INTEGER NOT NULL DEFAULT 0, confined_until INTEGER NOT NULL DEFAULT 0,
        return_place TEXT, reason TEXT NOT NULL DEFAULT '')""")
    c.execute("""CREATE TABLE IF NOT EXISTS admin_audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT UNIQUE NOT NULL,
        at INTEGER NOT NULL, operator TEXT NOT NULL, userid INTEGER NOT NULL,
        action TEXT NOT NULL, reason TEXT NOT NULL, before_json TEXT NOT NULL,
        after_json TEXT NOT NULL, request_json TEXT NOT NULL)""")


def conn():
    return dbutil.cached(accounts.DB, "admincontrol", _schema)


def policy(userid, *, connection=None, now=None):
    # Gameplay reads must never create admin tables as a side effect of a
    # rejected game operation. The management service initializes them.
    c = connection if connection is not None else accounts.conn()
    exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_restrictions'").fetchone()
    row = c.execute("SELECT * FROM admin_restrictions WHERE userid=?", (userid,)).fetchone() if exists else None
    result = dict(row) if row else dict(userid=userid, banned_until=0, muted_until=0,
                                      confined_until=0, return_place=None, reason="")
    now = int(time.time()) if now is None else now
    for kind in ("banned", "muted", "confined"):
        value = result[kind + "_until"]
        result[kind] = value == -1 or value > now
    return result


def forced_place(userid):
    return "level_ban" if policy(userid)["confined"] else None


def destination(userid, requested):
    state = policy(userid)
    if state["confined"]:
        return "level_ban"
    if requested == "level_ban":
        return state.get("return_place") or "level_001_lake"
    return requested


def check_login(userid):
    if policy(userid)["banned"]:
        raise ValueError("该账号已被管理员封禁。")
