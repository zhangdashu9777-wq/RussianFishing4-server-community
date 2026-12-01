"""鱼护（Corf / садок，协议容器 id = 5）里的鱼。

协议真值全部来自官服逆向 + 抓包，不是猜的：

* 客户端 `bbpmdcodcee.ehebgacmaom(Guid 钓组, Guid 鱼)` 是 **14/5** 请求
  （RVA 0x5f53c0，反汇编里 `mov r9b,0xe` + `mov byte [rsp+0x20],5`），
  调用者是鱼获结果界面 `RUIGameResultWidget.oedkkioihbm(bool)`。
* 官服同一会话里，**同一条鱼**在 14/4 响应里的容器字段
  `mfllbndghhe` 是 4，在随后的 14/5 响应里变成 **5**：
  ```
  14/4  ...<fish guid> 00 04 00000000 ...   (容器 4 = 挂在钓组/父物件上)
  14/5  ...<fish guid> 00 05 00000000 ...   (容器 5 = 鱼护)
  ```
  所以 14/5 = **入护**，服务端回的 type 800 里就带着这条鱼（容器写 5），
  客户端 `eegjkjenhoe.ppcleebjjpk` 按物品 +0x14 的容器 id 把它加进容器 5。
* 4/1（容器 5）官服三次独立会话都是 `used=0 / 100 / 150`（普通 100、会员 150）。
* 4/4（容器 5）是裸 Guid 数组：`06 <u16 count> <16B guid> × count`。
* 4/5（容器 5）是 `03 02 "61" <u16 count>` + 每个元素 `01 19 00 00 00 <lmeocpochih>`，
  也就是**裸的 type 25 鱼对象**（不是容器 18 里的 11301 包装条目）。

本模块只管持久化：账号 -> 鱼（guid + 鱼种 + 重量/长度/体型档）。
字节的拼装见 `rf4server/keepnet.py`。
"""

from __future__ import annotations
import os
import sqlite3
import time

from rf4state import catchtime, dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "accounts.db")


def _init_conn(c: sqlite3.Connection) -> None:
    # 鱼护里的鱼（玩家在鱼获界面点了「入护」之后）。
    c.execute(
        """CREATE TABLE IF NOT EXISTS corf(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            system_id TEXT NOT NULL,
            weight_g INTEGER NOT NULL,
            length_m REAL NOT NULL,
            fish_size INTEGER NOT NULL DEFAULT 0,
            place TEXT,
            caught_at REAL NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 已经上鱼（14/4 下发过）、但玩家还没点「入护」的鱼。
    # 14/5 只带鱼的 guid，鱼的属性（鱼种/重量/长度/体型档）必须在这里查。
    c.execute(
        """CREATE TABLE IF NOT EXISTS catch_pending(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            system_id TEXT NOT NULL,
            weight_g INTEGER NOT NULL,
            length_m REAL NOT NULL,
            fish_size INTEGER NOT NULL DEFAULT 0,
            place TEXT,
            caught_at REAL NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_corf_user ON corf(userid)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_pending_user ON catch_pending(userid)")
    # Keep/release receipts survive removal from the keepnet. A retried 14/4
    # must not resurrect a catch after its successful final disposition.
    c.execute("""CREATE TABLE IF NOT EXISTS catch_dispositions(
        userid INTEGER NOT NULL, guid BLOB NOT NULL,
        action TEXT NOT NULL, namedfish_id TEXT,
        PRIMARY KEY(userid, guid)
    )""")
    from rf4state import namedfish
    namedfish._init_conn(c)
    # 上鱼时用的饵（systemId）。鱼护详情的「鱼饵」一栏来自鱼对象自己的
    # `jnbeeajgopa`；不记住的话只能沿用官服模板里的 worm_01（蚯蚓），
    # 玩家用拟饵钓上来的鱼也会显示“蚯蚓”。
    for table in ("corf", "catch_pending"):
        cols = [row[1] for row in c.execute(f"PRAGMA table_info({table})")]
        if "bait" not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN bait TEXT")
        # 鱼种的罕见性（14/4 的 `bnldkolamai`，0=常见/1=罕见/2=极其罕见）。
        # 不记住的话 14/5 入护时只能沿用母版银鲫的 0，鱼护详情永远“常见鱼种”。
        # NULL = 沿用母版（服务端没配 catch_rarity 时的旧行为）。
        if "rarity" not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN rarity INTEGER")
        # 明星居民 id（``named_fish.id``）：这条鱼是某条明星居民再次被钓
        # 时记下来——14/5 入户要让它从水域里消失，14/6 放生要追加历史。
        if "namedfish_id" not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN namedfish_id TEXT")
    return c


# 未入护的上鱼记录保留时长：超过就清掉，避免无限累积（14/5 不会再带它们）。
PENDING_TTL = 24 * 3600
# 每人最多保留的待入护记录条数。
PENDING_MAX = 64


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "corf", _init_conn)


def remember_catch(userid: int, guid: bytes, system_id: str, weight_g: int,
                   length_m: float, fish_size: int = 0,
                   place: str | None = None, bait: str | None = None,
                   rarity: int | None = None, *, connection=None,
                   caught_at: float | None = None,
                   namedfish_id: str | None = None) -> None:
    """登记首次上鱼时间和属性；重复回执不能刷新鱼龄或替换这条鱼。

    ``caught_at`` 是带亚秒的 UTC Unix 秒。旧库的 INTEGER 列有数值亲和性，
    可以直接保存 REAL，不必重建玩家的鱼护表或修改已有整数秒记录。
    """
    now = time.time()
    caught_at = catchtime.validate(now if caught_at is None else caught_at)
    c = connection if connection is not None else conn()
    if connection is not None and not c.in_transaction:
        raise ValueError("external catch connection requires an active transaction")
    try:
        c.execute(
            "INSERT OR IGNORE INTO catch_pending"
            "(userid, guid, system_id, weight_g, length_m, fish_size, place,"
            " caught_at, bait, rarity, namedfish_id)"
            " SELECT ?,?,?,?,?,?,?,?,?,?,?"
            " WHERE NOT EXISTS (SELECT 1 FROM corf WHERE userid=? AND guid=?)"
            " AND NOT EXISTS (SELECT 1 FROM catch_dispositions WHERE userid=? AND guid=?)",
            (userid, bytes(guid), system_id, int(weight_g), float(length_m),
             int(fish_size), place, caught_at, bait,
             None if rarity is None else int(rarity), namedfish_id,
             userid, bytes(guid), userid, bytes(guid)),
        )
        c.execute("DELETE FROM catch_pending WHERE userid=? AND caught_at<?",
                  (userid, now - PENDING_TTL))
        c.execute(
            "DELETE FROM catch_pending WHERE userid=? AND guid NOT IN ("
            " SELECT guid FROM catch_pending WHERE userid=?"
            " ORDER BY caught_at DESC, guid ASC LIMIT " + str(PENDING_MAX) + ")",
            (userid, userid),
        )
        if connection is None:
            c.commit()
    finally:
        if connection is None:
            c.close()


def pending(userid: int, guid: bytes) -> dict | None:
    """查一条待入护的鱼（不删除）。"""
    c = conn()
    try:
        row = c.execute(
            "SELECT * FROM catch_pending WHERE userid=? AND guid=?",
            (userid, bytes(guid)),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        c.close()


def add(userid: int, guid: bytes, system_id: str, weight_g: int,
        length_m: float, fish_size: int = 0, place: str | None = None,
        bait: str | None = None, rarity: int | None = None, *,
        caught_at: float | None = None) -> bool:
    """把一条鱼放进鱼护（幂等）；导入时可指定原始 UTC Unix 秒。"""
    caught_at = catchtime.validate(time.time() if caught_at is None else caught_at)
    c = conn()
    try:
        cur = c.execute(
            "INSERT OR IGNORE INTO corf"
            "(userid, guid, system_id, weight_g, length_m, fish_size, place,"
            " caught_at, bait, rarity) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (userid, bytes(guid), system_id, int(weight_g), float(length_m),
             int(fish_size), place, caught_at, bait,
             None if rarity is None else int(rarity)),
        )
        c.commit()
        return cur.rowcount == 1
    finally:
        c.close()


def release(userid: int, guid: bytes) -> bool:
    """把鱼从鱼护里拿走（放生/卖出/丢弃）。返回 True 表示原本在鱼护里。"""
    c = conn()
    try:
        cur = c.execute("DELETE FROM corf WHERE userid=? AND guid=?",
                        (userid, bytes(guid)))
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def sell(userid: int, guids: list[bytes], price_for, *, cents: bool = False,
         on_pending_sell=None, prepare=None):
    """Sell owned fish and credit silver in one transaction.

    ``price_for(fish)`` returns integer silver, or cents when ``cents=True``.
    The returned amount uses the same unit. Production quotes use cents to
    preserve small-fish prices and avoid truncating wallet credits.
    Pending residents require an atomic claim via ``on_pending_sell``; stale
    in-flight copies stay pending for release and return not_found. ``prepare``
    encodes the result before committing. Duplicate guids cannot pay twice.
    """
    from rf4state import accounts, namedfish
    if os.path.normcase(os.path.abspath(DB)) != os.path.normcase(os.path.abspath(accounts.DB)):
        raise ValueError("accounts and corf must use the same database")
    accounts.conn()
    with dbutil.write_transaction(conn()) as c:
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            rows = [(bytes(g), 0, "no_account") for g in guids]
            return prepare(rows) if prepare is not None else rows
        rows = []
        total = 0
        for guid in guids:
            guid = bytes(guid)
            fish = c.execute("SELECT * FROM corf WHERE userid=? AND guid=?",
                             (userid, guid)).fetchone()
            pending_sale = fish is None
            if fish is None:
                fish = c.execute("SELECT * FROM catch_pending WHERE userid=? AND guid=?",
                                 (userid, guid)).fetchone()
            if fish is None:
                rows.append((guid, 0, "not_found"))
                continue
            silver = int(price_for(dict(fish)) or 0)
            if silver <= 0:
                rows.append((guid, 0, "no_price"))
                continue
            if pending_sale and fish["namedfish_id"]:
                # A direct 20/2 must obey the same one-resident ownership rule
                # as 14/5. A rejected snapshot remains available for 14/6.
                if on_pending_sell is None:
                    rows.append((guid, 0, "not_found"))
                    continue
                try:
                    on_pending_sell(dict(fish), c)
                except namedfish.NamedFishUnavailable:
                    rows.append((guid, 0, "not_found"))
                    continue
            c.execute("INSERT OR IGNORE INTO catch_dispositions VALUES(?,?,?,?)",
                      (userid, guid, "sale", fish["namedfish_id"]))
            c.execute("DELETE FROM corf WHERE userid=? AND guid=?", (userid, guid))
            c.execute("DELETE FROM catch_pending WHERE userid=? AND guid=?", (userid, guid))
            total += silver if cents else silver * 100
            rows.append((guid, silver, "ok"))
        if total:
            c.execute("UPDATE accounts SET money=money+? WHERE userid=?", (total, userid))
        return prepare(rows) if prepare is not None else rows


def take_pending(userid: int, guid: bytes) -> dict | None:
    """取出并删除一条待入护记录。"""
    c = conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT * FROM catch_pending WHERE userid=? AND guid=?",
            (userid, bytes(guid)),
        ).fetchone()
        c.execute("DELETE FROM catch_pending WHERE userid=? AND guid=?",
                  (userid, bytes(guid)))
        c.commit()
    finally:
        c.close()
    return dict(row) if row is not None else None


def release_pending(userid: int, guid: bytes, *, process, prepare):
    """Dispose of a catch, its resident state and reply in one transaction."""
    guid = bytes(guid)
    with dbutil.write_transaction(conn()) as c:
        previous = c.execute(
            "SELECT action FROM catch_dispositions WHERE userid=? AND guid=?",
            (userid, guid)).fetchone()
        if previous is not None:
            return prepare() if previous["action"] == "release" else None
        pending_row = c.execute(
            "SELECT * FROM catch_pending WHERE userid=? AND guid=?",
            (userid, guid)).fetchone()
        if pending_row is None:
            return None
        row = dict(pending_row)
        process(row, c)
        reply = prepare()  # Encoding failure must also roll back disposition.
        c.execute("INSERT INTO catch_dispositions VALUES(?,?,?,?)",
                  (userid, guid, "release", row.get("namedfish_id")))
        c.execute("DELETE FROM catch_pending WHERE userid=? AND guid=?", (userid, guid))
        return reply


def keep_pending(userid: int, guid: bytes, normalize=None, *, prepare=None, on_keep=None):
    """Move a pending catch to the keepnet without resurrecting a concurrently sold fish.

    ``normalize`` can fill legacy display fields on the row, without state writes.
    An already kept fish is returned unchanged; a missing/sold fish returns None.
    If supplied, ``prepare`` returns the reply before the transaction commits.
    """
    guid = bytes(guid)
    with dbutil.write_transaction(conn()) as c:
        existing = c.execute("SELECT * FROM corf WHERE userid=? AND guid=?",
                             (userid, guid)).fetchone()
        if existing is not None:
            c.execute("DELETE FROM catch_pending WHERE userid=? AND guid=?", (userid, guid))
            row = dict(existing)
            return prepare(row) if prepare is not None else row
        if c.execute("SELECT 1 FROM catch_dispositions WHERE userid=? AND guid=?",
                     (userid, guid)).fetchone() is not None:
            return None
        pending_row = c.execute("SELECT * FROM catch_pending WHERE userid=? AND guid=?",
                                (userid, guid)).fetchone()
        if pending_row is None:
            return None
        row = dict(pending_row)
        if normalize is not None:
            row = normalize(row) or row
        if on_keep is not None:
            on_keep(row, c)
        c.execute(
            "INSERT INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,place,"
            "caught_at,bait,rarity,namedfish_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (userid, guid, row["system_id"], int(row["weight_g"]), float(row["length_m"]),
             int(row["fish_size"] or 0), row.get("place"), row["caught_at"],
             row.get("bait"), row.get("rarity"), row.get("namedfish_id")),
        )
        c.execute("INSERT INTO catch_dispositions VALUES(?,?,?,?)",
                  (userid, guid, "keep", row.get("namedfish_id")))
        c.execute("DELETE FROM catch_pending WHERE userid=? AND guid=?", (userid, guid))
        row = dict(c.execute("SELECT * FROM corf WHERE userid=? AND guid=?",
                             (userid, guid)).fetchone())
        return prepare(row) if prepare is not None else row


def list_all(userid: int, newest_first: bool = True) -> list[dict]:
    """按上鱼时间排序；相同时间按 Guid 稳定排序，不依赖入护顺序。"""
    order = "DESC" if newest_first else "ASC"
    c = conn()
    try:
        rows = c.execute(
            "SELECT * FROM corf WHERE userid=? ORDER BY caught_at " + order
            + ", guid ASC",
            (userid,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        c.close()


def count(userid: int) -> int:
    c = conn()
    try:
        return int(c.execute("SELECT COUNT(*) FROM corf WHERE userid=?",
                             (userid,)).fetchone()[0])
    finally:
        c.close()


def find(userid: int, guid: bytes) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM corf WHERE userid=? AND guid=?",
                        (userid, bytes(guid))).fetchone()
        return dict(row) if row is not None else None
    finally:
        c.close()


def clear(userid: int) -> int:
    c = conn()
    try:
        cur = c.execute("DELETE FROM corf WHERE userid=?", (userid,))
        c.commit()
        return cur.rowcount
    finally:
        c.close()
