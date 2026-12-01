"""Persistent local competition lobbies, scoped to authenticated accounts.

The lobby does not settle fish scores or awards. Creating a lobby must not
charge a fee until a complete, auditable settlement path exists.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from rf4state import accounts, dbutil


class CompetitionError(ValueError):
    pass


def _init_conn(c):
    accounts._init_conn(c)
    c.execute("""CREATE TABLE IF NOT EXISTS competition_lobbies(
        id TEXT PRIMARY KEY, owner INTEGER NOT NULL, parameters TEXT NOT NULL,
        fingerprint TEXT NOT NULL, created_at INTEGER NOT NULL,
        cancelled_at INTEGER)""")
    c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS competition_owner_active
        ON competition_lobbies(owner) WHERE cancelled_at IS NULL""")
    c.execute("""CREATE TABLE IF NOT EXISTS competition_create_requests(
        userid INTEGER NOT NULL, request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, competition_id TEXT NOT NULL,
        PRIMARY KEY(userid, request_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS competition_cancel_requests(
        userid INTEGER NOT NULL, request_id TEXT NOT NULL,
        competition_id TEXT, PRIMARY KEY(userid, request_id))""")


def conn():
    return dbutil.cached(accounts.DB, "competitions", _init_conn)


def _record(row):
    if row is None:
        return None
    result = dict(row)
    result["parameters"] = json.loads(result["parameters"])
    return result


def _userid(userid):
    if type(userid) is not int or not 0 < userid <= 0x7fffffff:
        raise CompetitionError("比赛账号无效。")
    return userid


def _request_id(request_id):
    if request_id is not None and (not isinstance(request_id, str)
                                   or not 0 < len(request_id) <= 256):
        raise CompetitionError("比赛请求标识无效。")


def create(userid, parameters, *, request_id=None, now=None, prepare=None):
    """Persist a validated lobby once, including concurrent/reconnected retries."""
    userid = _userid(userid)
    _request_id(request_id)
    if not isinstance(parameters, dict):
        raise CompetitionError("比赛参数无效。")
    name = parameters.get("name")
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 32:
        raise CompetitionError("请输入不超过32字的比赛名称。")
    if parameters.get("fee", 0) != 0:
        raise CompetitionError("本地比赛暂未接入奖金结算，请将报名费设为0。")
    packed = json.dumps(parameters, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"), allow_nan=False)
    if len(packed.encode("utf-8")) > 8192:
        raise CompetitionError("比赛参数过长。")
    fingerprint = hashlib.sha256(packed.encode("utf-8")).hexdigest()
    at = int(time.time()) if now is None else now
    if type(at) is not int or at < 0:
        raise CompetitionError("比赛时间无效。")
    c = conn()
    with dbutil.write_transaction(c):
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise CompetitionError("比赛账号不存在。")
        if request_id is not None:
            prior = c.execute("""SELECT fingerprint,competition_id
                FROM competition_create_requests WHERE userid=? AND request_id=?""",
                              (userid, request_id)).fetchone()
            if prior is not None:
                if prior["fingerprint"] != fingerprint:
                    raise CompetitionError("重复比赛请求的参数不一致。")
                result = _record(c.execute("SELECT * FROM competition_lobbies WHERE id=?",
                                           (prior["competition_id"],)).fetchone())
                return prepare(result) if prepare is not None else result
        active = c.execute("""SELECT * FROM competition_lobbies
            WHERE owner=? AND cancelled_at IS NULL""", (userid,)).fetchone()
        if active is not None:
            if active["fingerprint"] != fingerprint:
                raise CompetitionError("您已有未结束的比赛，请先取消当前比赛。")
            ident = active["id"]
        else:
            ident = uuid.uuid4().hex
            c.execute("INSERT INTO competition_lobbies VALUES(?,?,?,?,?,NULL)",
                      (ident, userid, packed, fingerprint, at))
        if request_id is not None:
            c.execute("INSERT INTO competition_create_requests VALUES(?,?,?,?)",
                      (userid, request_id, fingerprint, ident))
        result = _record(c.execute("SELECT * FROM competition_lobbies WHERE id=?", (ident,)).fetchone())
        return prepare(result) if prepare is not None else result


def current(userid):
    return _record(conn().execute("""SELECT * FROM competition_lobbies
        WHERE owner=? AND cancelled_at IS NULL""", (_userid(userid),)).fetchone())


def get(ident):
    if not isinstance(ident, str) or not 0 < len(ident) <= 128:
        raise CompetitionError("比赛标识无效。")
    return _record(conn().execute("SELECT * FROM competition_lobbies WHERE id=?", (ident,)).fetchone())


def list_open(*, name="", place="", region="", formats=(), conditions=(), durations=(), fees=()):
    result = []
    for row in conn().execute("""SELECT * FROM competition_lobbies
        WHERE cancelled_at IS NULL ORDER BY created_at DESC,id"""):
        record = _record(row)
        params = record["parameters"]
        fields = params.get("fields", {})
        if (name.casefold() not in params["name"].casefold()
                or (place and fields.get("dhaenhabecc") != place)
                or (region and fields.get("cddnjehkknm") != region)
                or (formats and 0 not in formats and fields.get("nlgdmdafmpj") not in formats)
                or (conditions and fields.get("pkicepplhca") not in conditions)
                or (durations and fields.get("ecdgbohiooi") not in durations)
                or (fees and 0 not in fees and 100 not in fees)):
            continue
        result.append(record)
        if len(result) == 500:
            break
    return result


def cancel(userid, ident, *, now=None):
    userid = _userid(userid)
    c = conn()
    with dbutil.write_transaction(c):
        record = get(ident)
        if record is None:
            raise CompetitionError("该比赛不存在。")
        if record["owner"] != userid:
            raise CompetitionError("只有创建者可以取消比赛。")
        c.execute("""UPDATE competition_lobbies SET cancelled_at=?
            WHERE id=? AND cancelled_at IS NULL""",
                  (int(time.time()) if now is None else now, ident))
        return get(ident)


def leave(userid, *, request_id=None):
    """Bind a no-argument cancel to its first target, even when there is none."""
    userid = _userid(userid)
    _request_id(request_id)
    c = conn()
    with dbutil.write_transaction(c):
        if request_id is not None and c.execute("""SELECT 1
            FROM competition_cancel_requests WHERE userid=? AND request_id=?""",
                (userid, request_id)).fetchone() is not None:
            return
        row = c.execute("""SELECT id FROM competition_lobbies
            WHERE owner=? AND cancelled_at IS NULL""", (userid,)).fetchone()
        ident = row["id"] if row is not None else None
        if ident is not None:
            c.execute("UPDATE competition_lobbies SET cancelled_at=? WHERE id=?",
                      (int(time.time()), ident))
        if request_id is not None:
            c.execute("INSERT INTO competition_cancel_requests VALUES(?,?,?)",
                      (userid, request_id, ident))
