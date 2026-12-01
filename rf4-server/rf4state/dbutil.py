"""SQLite 连接的线程本地复用。

改造前每个状态模块的 ``conn()`` 都会重新执行：

    os.makedirs(dirname(DB))          # 每个连接都 stat 目录
    sqlite3.connect(DB)               # 打开文件 + 解析 WAL
    PRAGMA journal_mode=WAL           # 需要写锁
    CREATE TABLE IF NOT EXISTS ...    # 每张表一次 schema 查询

单次 2~4ms。而一次 14/4 上鱼结算要开几百次连接（海杆 rig_MarinePilker
有 17 个配件，每个配件在 `_element_for_guid` / `_wear_parts` /
`_break_weakest_piece` 里各要查好几次 wear/inventory/rigs），实测整条
链路 1.7~1.9 秒——客户端收鱼界面就一直转圈。

这里按（数据库路径, 模块名）复用连接：建表与 PRAGMA 只在首次连接时
执行一次，之后直接复用。sqlite3 连接本身不是线程安全的，所以缓存放在
``threading.local`` 里，每个线程各自一条连接（服务端每个客户端连接
一个线程，WAL 下多连接并发读写没有问题）。

``with conn() as c:`` 的语义保持不变（进入/退出仍由 sqlite3.Connection
的事务上下文管理 commit/rollback），``__exit__`` 不会关闭连接。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
import uuid

_local = threading.local()


def cached(db_path: str, key: str, init=None) -> sqlite3.Connection:
    """取（数据库, 模块）对应的线程本地连接，没有就建一条并初始化。"""
    cache = getattr(_local, "conns", None)
    if cache is None:
        cache = _local.conns = {}
    cache_key = (os.path.abspath(db_path), key)
    c = cache.get(cache_key)
    if c is not None:
        # 有模块（corf/cafe）在 finally 里 close() 连接：被关掉的连接
        # 留在缓存里会让后续请求全部报 closed database，这里探测一下。
        try:
            c.execute("SELECT 1")
            return c
        except sqlite3.ProgrammingError:
            cache.pop(cache_key, None)
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    c = sqlite3.connect(db_path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        if init is not None:
            # Serialize schema inspection and ALTER TABLE across client threads.
            with write_transaction(c):
                init(c)
    except BaseException:
        c.close()
        raise
    cache[cache_key] = c
    return c


@contextmanager
def write_transaction(c: sqlite3.Connection):
    """Lock before reading values that will be updated; preserve an outer transaction."""
    nested = c.in_transaction
    savepoint = "state_" + uuid.uuid4().hex
    c.execute("SAVEPOINT " + savepoint if nested else "BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        if nested:
            c.execute("ROLLBACK TO " + savepoint)
            c.execute("RELEASE " + savepoint)
        else:
            c.rollback()
        raise
    else:
        if nested:
            c.execute("RELEASE " + savepoint)
        else:
            c.commit()


def close_cached() -> None:
    """Close this thread's cached connections (worker shutdown and isolated tests)."""
    cache = getattr(_local, "conns", {})
    for c in cache.values():
        c.close()
    cache.clear()
