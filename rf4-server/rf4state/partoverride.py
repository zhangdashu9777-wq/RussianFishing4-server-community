"""工作坊换件状态：每件装备的某个部件槽位当前安装的替代型号。

物品 DTO 是服务端按 BOM 动态构造的（`items.build_element`），换件不能
写回模板或库存：这里记录「账号 + 物品 guid + 部件键 -> 新件 systemId」，
下发前由 `items.apply_part_overrides` 覆盖元素里的对应子件。

部件键沿用 `wear.ROD_FIELD_PARTS` / `wear.REEL_FIELD_PARTS` 的值
（rod.blank / reel.brake …）。同一件装备同一槽位只保留最后一次换上的
型号；换件扣款、清耐久和写覆盖在同一个事务里完成
（见 `wear.repair_and_swap_paid`）。
"""
from __future__ import annotations

import os
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "accounts.db")

# 写入会使进程内的读取缓存整体失效。换件是低频操作，用全局版本号足够。
_VERSION = 0
_CACHE: dict[tuple[int, bytes], tuple[int, dict[str, str]]] = {}


def version() -> int:
    """覆盖表的进程内版本号（每次写入递增）。"""
    return _VERSION


def _bump() -> None:
    global _VERSION
    _VERSION += 1


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_part_override(
            userid INTEGER NOT NULL,
            owner_guid BLOB NOT NULL,
            part TEXT NOT NULL,
            system_id TEXT NOT NULL,
            at INTEGER NOT NULL,
            PRIMARY KEY(userid, owner_guid, part)
        )"""
    )


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "partoverride", _init_conn)


def _guid(value) -> bytes | None:
    if isinstance(value, (bytes, bytearray)) and len(value) == 16:
        return bytes(value)
    return None


def load(userid: int, owner_guid: bytes) -> dict[str, str]:
    """该装备当前所有换件槽位（空 dict 表示全是出厂件）。"""
    guid = _guid(owner_guid)
    if guid is None:
        return {}
    c = conn()
    rows = c.execute(
        "SELECT part,system_id FROM item_part_override "
        "WHERE userid=? AND owner_guid=?", (int(userid), guid))
    return {str(row[0]): str(row[1]) for row in rows if row[0] and row[1]}


def load_cached(userid: int, owner_guid: bytes) -> dict[str, str]:
    """带进程内缓存的 `load`；写入后由 `version()` 统一失效。"""
    guid = _guid(owner_guid)
    if guid is None:
        return {}
    key = (int(userid), guid)
    stamp = _VERSION
    hit = _CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    data = load(userid, guid)
    _CACHE[key] = (stamp, data)
    return data


def set_many(userid: int, owner_guid: bytes, parts: dict[str, str], *,
             connection: sqlite3.Connection | None = None) -> None:
    """写入/覆盖若干槽位（``connection`` 可在调用方事务内复用）。"""
    guid = _guid(owner_guid)
    if guid is None:
        raise ValueError("part override requires a valid item GUID")
    clean = {str(part): str(sid) for part, sid in (parts or {}).items()
             if part and sid}
    if not clean:
        return
    c = connection if connection is not None else conn()
    if connection is None:
        _init_conn(c)
    now = int(time.time())
    with dbutil.write_transaction(c):
        for part, sid in clean.items():
            c.execute(
                """INSERT INTO item_part_override
                       (userid,owner_guid,part,system_id,at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(userid,owner_guid,part) DO UPDATE SET
                     system_id=excluded.system_id, at=excluded.at""",
                (int(userid), guid, part, sid, now),
            )
    _bump()


def clear(userid: int, owner_guid: bytes, part: str | None = None, *,
          connection: sqlite3.Connection | None = None) -> None:
    """删除换件记录：清空整件，或只清一个槽位。"""
    guid = _guid(owner_guid)
    if guid is None:
        return
    c = connection if connection is not None else conn()
    if connection is None:
        _init_conn(c)
    with dbutil.write_transaction(c):
        if part is None:
            c.execute("DELETE FROM item_part_override "
                      "WHERE userid=? AND owner_guid=?", (int(userid), guid))
        else:
            c.execute("DELETE FROM item_part_override "
                      "WHERE userid=? AND owner_guid=? AND part=?",
                      (int(userid), guid, str(part)))
    _bump()
