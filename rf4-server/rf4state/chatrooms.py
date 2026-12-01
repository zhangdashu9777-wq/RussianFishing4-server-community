"""Player-created chat rooms and the account's selected room."""
import hashlib
import hmac
import os
import time
import uuid

from rf4proto.wire import RpcError, RpcOperationError
from rf4state import accounts, dbutil, progression


# Native operation-result localization table (dchjlkidjdc, RVA 0xfc2130).
ROOM_NOT_FOUND = 146
BAD_ROOM_PASSWORD = 147
ROOM_NAME_EXISTS = 154


def _init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS chat_rooms(
        id TEXT PRIMARY KEY, region TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE,
        owner INTEGER NOT NULL, salt BLOB, password_hash BLOB, UNIQUE(region,name))""")
    c.execute("""CREATE TABLE IF NOT EXISTS chat_room_members(
        userid INTEGER PRIMARY KEY, room TEXT NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS chat_members_by_room ON chat_room_members(room)")
    c.execute("""CREATE TABLE IF NOT EXISTS chat_room_create_requests(
        userid INTEGER NOT NULL, request_id TEXT NOT NULL, room TEXT NOT NULL,
        PRIMARY KEY(userid,request_id))""")


def conn():
    return dbutil.cached(accounts.DB, "chatrooms", _init)


def current(userid):
    return conn().execute("""SELECT r.* FROM chat_rooms r JOIN chat_room_members m
                          ON r.id=m.room WHERE m.userid=?""", (userid,)).fetchone()


def selected_users():
    return {r[0] for r in conn().execute("SELECT userid FROM chat_room_members")}


def members(room):
    return [r[0] for r in conn().execute(
        "SELECT userid FROM chat_room_members WHERE room=? ORDER BY userid", (room,))]


def _matches(row, password):
    if row["salt"] is None:
        return not password
    digest = hashlib.scrypt(password.encode(), salt=row["salt"], n=16384, r=8, p=1)
    return hmac.compare_digest(row["password_hash"], digest)


def _select(c, userid, room):
    c.execute("""INSERT INTO chat_room_members(userid,room) VALUES(?,?)
              ON CONFLICT(userid) DO UPDATE SET room=excluded.room""", (userid, room))


def create(userid, region, name, password, request_id):
    # Load the entitlement before opening the chat write transaction. The
    # progression module may need its own connection for schema initialization.
    premium_until = progression.premium_until(userid)
    c = conn()
    with dbutil.write_transaction(c):
        if request_id is not None:
            prior = c.execute("SELECT room FROM chat_room_create_requests WHERE userid=? AND request_id=?",
                              (userid, request_id)).fetchone()
            if prior:
                row = c.execute("SELECT * FROM chat_rooms WHERE id=?", (prior[0],)).fetchone()
                if row is None or row["region"] != region or row["name"] != name or not _matches(row, password):
                    raise RpcError("该频道创建请求已失效。")
                selection = current(userid)
                if selection is None or selection["id"] != row["id"]:
                    raise RpcError("您已切换频道，请刷新频道列表。")
                return row
        if premium_until <= time.time():
            raise RpcError("创建个人频道需要有效的高级账号。")
        if c.execute("SELECT 1 FROM chat_rooms WHERE region=? AND name=?", (region, name)).fetchone():
            raise RpcOperationError(ROOM_NAME_EXISTS)
        ident = uuid.uuid4().hex
        salt = os.urandom(16) if password else None
        digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1) if salt else None
        c.execute("INSERT INTO chat_rooms VALUES(?,?,?,?,?,?)", (ident, region, name, userid, salt, digest))
        _select(c, userid, ident)
        if request_id is not None:
            c.execute("INSERT INTO chat_room_create_requests VALUES(?,?,?)", (userid, request_id, ident))
        return current(userid)


def list_rooms(query):
    return conn().execute("""SELECT * FROM chat_rooms WHERE instr(lower(name),lower(?))>0
                          ORDER BY name,region LIMIT 500""", (query,)).fetchall()


def join(userid, ident, password):
    c = conn()
    with dbutil.write_transaction(c):
        row = c.execute("SELECT * FROM chat_rooms WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise RpcOperationError(ROOM_NOT_FOUND)
        if row["salt"] and row["owner"] != userid and not _matches(row, password):
            raise RpcOperationError(BAD_ROOM_PASSWORD)
        _select(c, userid, ident)
        return row


def leave(userid):
    c = conn()
    with dbutil.write_transaction(c):
        c.execute("DELETE FROM chat_room_members WHERE userid=?", (userid,))


def delete(userid, ident):
    c = conn()
    with dbutil.write_transaction(c):
        row = c.execute("SELECT owner FROM chat_rooms WHERE id=?", (ident,)).fetchone()
        if row is None:
            return
        if row[0] != userid:
            raise RpcError("只有创建者可以删除频道。")
        c.execute("DELETE FROM chat_room_members WHERE room=?", (ident,))
        c.execute("DELETE FROM chat_rooms WHERE id=?", (ident,))
