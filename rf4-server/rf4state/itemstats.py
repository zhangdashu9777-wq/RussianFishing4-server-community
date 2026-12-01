"""统计页「制作」「食物」两页的物品次数（按产物/食物 systemId 累计）。

客户端统计页这两页读的是同一个 321 里的不同数组：
  * 318（aencaeapdpp）走 `RUIStatisticsFoodPanel`，列 = 物件名称 / 吃完；
  * 319（iplfdflplfp）走 `RUIStatisticsCraftPanel`，列 = 物件名称 / 做完（获取）。

数据只能从真实事件累计：制作成功一次 `craft` +1，吃掉一份 `eat` +1。
事件按请求 id 去重，重放同一条 RPC 不会重复加数；空请求 id 时用随机
UUID（客户端每个请求都带 id，随机只用于离线脚本）。
"""
from __future__ import annotations

import sqlite3
import time
import uuid

from rf4state import accounts, dbutil


KINDS = ("craft", "eat")


def _schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS item_counters(
        userid INTEGER NOT NULL, kind TEXT NOT NULL, item_id TEXT NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(userid,kind,item_id)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS item_counter_events(
        userid INTEGER NOT NULL, kind TEXT NOT NULL, event_id TEXT NOT NULL,
        at INTEGER NOT NULL, PRIMARY KEY(userid,kind,event_id)
    )""")


def _init_conn(c):
    accounts._init_conn(c)
    _schema(c)


def conn() -> sqlite3.Connection:
    return dbutil.cached(accounts.DB, "itemstats", _init_conn)


def _event_id(value):
    if value is None or value == "":
        return uuid.uuid4().hex
    if not isinstance(value, str) or len(value) > 200:
        raise ValueError("invalid item counter event id")
    return value


def bump(userid, kind, item_id, event_id=None, *, connection=None) -> bool:
    """记一次真实事件；同一 event_id 重放返回 False 且不加数。"""
    if kind not in KINDS:
        raise ValueError("unknown item counter kind")
    if not isinstance(item_id, str) or not item_id or len(item_id) > 254:
        raise ValueError("invalid item id")
    userid = int(userid)
    event_id = _event_id(event_id)
    c = connection if connection is not None else conn()
    with dbutil.write_transaction(c):
        _schema(c)
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise LookupError("account does not exist")
        changed = c.execute("INSERT OR IGNORE INTO item_counter_events VALUES(?,?,?,?)",
                            (userid, kind, event_id, int(time.time()))).rowcount
        if not changed:
            return False
        c.execute("""INSERT INTO item_counters(userid,kind,item_id,count) VALUES(?,?,?,1)
            ON CONFLICT(userid,kind,item_id) DO UPDATE SET count=count+1""",
                  (userid, kind, item_id))
        return True


def totals(userid, kind, *, connection=None) -> list[dict]:
    """按次数从多到少列出某一类的全部条目。"""
    if kind not in KINDS:
        raise ValueError("unknown item counter kind")
    c = connection if connection is not None else conn()
    return [dict(row) for row in c.execute(
        "SELECT item_id,count FROM item_counters WHERE userid=? AND kind=? "
        "ORDER BY count DESC,item_id ASC", (int(userid), kind))]
