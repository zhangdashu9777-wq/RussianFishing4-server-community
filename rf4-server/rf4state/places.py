"""玩家最后进入的地图（place）。

客户端从世界地图/主菜单进图时发 `1/14`（选择地图）或 `1/17`（回到上次
位置），两者都带地图名。`1/17` 的请求名不一定可靠（客户端没有本地地图
记忆时会带默认 `level_001_lake`），所以服务端按账号记录最后一格地图，
收到 `1/17` 时用记录值替换，响应里的 205 对象就是玩家上次所在的地图。
"""

from __future__ import annotations
import os
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")
DEFAULT_PLACE = "level_001_lake"
TUTORIAL_PLACE = "level_tutorial"


def normal_place(place: str | None) -> str | None:
    """Replace only the disabled tutorial map; preserve every other value."""
    return DEFAULT_PLACE if place == TUTORIAL_PLACE else place


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS last_place(
            userid INTEGER PRIMARY KEY,
            place TEXT NOT NULL,
            at INTEGER NOT NULL
        )"""
    )
    # Old saves may still point at the separate tutorial scene. Keep the
    # original timestamp and all ordinary-map records during this migration.
    c.execute("UPDATE last_place SET place=? WHERE place=?", (DEFAULT_PLACE, TUTORIAL_PLACE))


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "places", _init_conn)


def save(userid: int, place: str) -> None:
    place = (place or "").strip()
    if not place:
        return
    place = normal_place(place)
    with conn() as c:
        c.execute(
            """INSERT INTO last_place(userid,place,at) VALUES(?,?,?)
               ON CONFLICT(userid) DO UPDATE SET
                 place=excluded.place, at=excluded.at""",
            (int(userid), place, int(time.time())),
        )


def load(userid: int) -> str | None:
    with conn() as c:
        row = c.execute(
            "SELECT place FROM last_place WHERE userid=?", (int(userid),)
        ).fetchone()
    return normal_place(str(row["place"])) if row is not None else None
