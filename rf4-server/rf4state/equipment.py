"""装备槽（手持物品及服装）状态。

客户端 11/1 拉取装备槽列表，11/2 装、11/3 卸。槽位约定（官服模板）：

* 4 = 鱼竿
* 5 = 帽子，6 = 上衣，7 = 裤子，8 = 鞋
* 9 = 手套，10 = 类别 24 的服装

服装槽来自原生 bkkfhbgipnp.ooidcboefli；初始模板 6/7/8 的 GUID
分别属于衬衣、牛仔裤和靴子。装备槽号不是 4/x 的存储容器号。

官方在换竿时发 11/2（槽 4 + 竿 guid），卸下时发 11/3（只有槽号）。
服务端必须记住槽位，否则重新登录后 11/1 回模板，玩家换过的竿会退回
模板里的旧竿（表现为“鱼竿换不了/重登又变回去”）。
"""

from __future__ import annotations
import os
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS equipment_slots(
            userid INTEGER NOT NULL,
            slot INTEGER NOT NULL,
            guid BLOB,
            at INTEGER NOT NULL,
            PRIMARY KEY(userid, slot)
        )"""
    )
    # 最近一次手持的鱼竿。槽 4 被玩家明确卸下（11/3）后仍然要记住它：
    # 进图 3/30 需要按这根竿重建钓组（客户端的 rig 选择按竿 guid 存），
    # 否则会退回“库存里最新的一根竿”，玩家看到的钓组配置就变了。
    # 单独建表而不是占用 equipment_slots 的槽位号：11/1 会把 slots 里
    # 所有记录原样下发给客户端，伪造槽位会让快捷栏多出空槽。
    c.execute(
        """CREATE TABLE IF NOT EXISTS held_rod(
            userid INTEGER PRIMARY KEY,
            guid BLOB NOT NULL,
            at INTEGER NOT NULL
        )"""
    )
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "equipment", _init_conn)


def load_all(userid: int) -> dict[int, bytes | None]:
    """槽位 -> 物品 guid；None 表示玩家明确卸下了该槽。"""
    with conn() as c:
        rows = c.execute(
            "SELECT slot,guid FROM equipment_slots WHERE userid=?",
            (int(userid),),
        ).fetchall()
    out: dict[int, bytes | None] = {}
    for row in rows:
        guid = row["guid"]
        out[int(row["slot"])] = bytes(guid) if guid is not None else None
    return out


def slots_ordered(userid: int) -> list[tuple[int, bytes | None, int]]:
    """(槽位, guid, 修改时间) 按时间从新到旧。

    客户端不一定把鱼竿放在槽 4：实测 11/1 会在 1/2/3/4 多个槽位放竿
    （槽 3 是玩家常用的手持位）。找“当前手持竿”时不能只看槽 4，
    要按最近一次 11/2 的顺序挑出真正是鱼竿的那个槽。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT slot,guid,at FROM equipment_slots WHERE userid=? ORDER BY at DESC",
            (int(userid),),
        ).fetchall()
    out = []
    for row in rows:
        guid = row["guid"]
        out.append((int(row["slot"]),
                    bytes(guid) if guid is not None else None,
                    int(row["at"] or 0)))
    return out


def set_slot(userid: int, slot: int, guid: bytes | None) -> None:
    with conn() as c:
        c.execute(
            """INSERT INTO equipment_slots(userid,slot,guid,at) VALUES(?,?,?,?)
               ON CONFLICT(userid,slot) DO UPDATE SET
                 guid=excluded.guid, at=excluded.at""",
            (int(userid), int(slot), guid, int(time.time())),
        )


def remember_rod(userid: int, guid: bytes) -> None:
    """记住最近手持的鱼竿（与快捷栏槽 4 是否装着它无关）。"""
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16:
        return
    with conn() as c:
        c.execute(
            """INSERT INTO held_rod(userid,guid,at) VALUES(?,?,?)
               ON CONFLICT(userid) DO UPDATE SET
                 guid=excluded.guid, at=excluded.at""",
            (int(userid), bytes(guid), int(time.time())),
        )


def last_rod(userid: int) -> bytes | None:
    """最近一次手持的鱼竿 guid；没有记录返回 None。"""
    with conn() as c:
        row = c.execute(
            "SELECT guid FROM held_rod WHERE userid=?", (int(userid),)
        ).fetchone()
    if row is None or row["guid"] is None:
        return None
    guid = bytes(row["guid"])
    return guid if len(guid) == 16 else None


def forget_rod(userid: int, guid: bytes | None = None) -> None:
    """忘掉最近手持竿；guid 不为空时只在记录匹配时删除。"""
    with conn() as c:
        if guid is None:
            c.execute("DELETE FROM held_rod WHERE userid=?", (int(userid),))
        else:
            c.execute("DELETE FROM held_rod WHERE userid=? AND guid=?",
                      (int(userid), bytes(guid)))
