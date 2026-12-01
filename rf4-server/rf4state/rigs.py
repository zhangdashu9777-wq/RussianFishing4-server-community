"""鱼竿钓组（rig）状态。

玩家在钓组界面装/卸配件走 17/2（装）、17/3（卸）、17/4（卸卷线器）、
17/1（切换钓组类型）。鱼竿 DTO（网络类型 157）里能挂配件的地方：

* `ahlghkiigkl`（type 153）钓组对象的组件数组 `kifjgajijkb`：钩/拟饵/
  浮漂/鱼饵/前导，每项把「物品类别 + 背包物品 guid + 槽位」绑到竿上；
* `bghbekmllgp`：鱼线 guid（物品类别 11）；
* `neangpifoka`：卷线器 guid（物品类别 6，网络类型 149）。

`ddbadcmdkcl` 是嵌套的网络 type 159（卷线器座），属于竿身固定部件，
客户端从不在 17/x 里单独装/卸它。

官服的配件 guid 全部指向**背包里真实存在的物品实例**（161/161），
配件装上竿后仍留在背包容器 0，不消耗；客户端用物品的 `odflendafcg`
（父物品）表示它装在哪根竿上。服务端记住这份绑定，4/5 详情、
800 回执和 4/22 推送时写回，客户端才能在线看到变化、重登也不回退。
"""

from __future__ import annotations
import json
import os
import sqlite3
import time
from contextlib import nullcontext

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")

# 不属于钓组组件数组、单独存的状态键：line = 鱼线（157.bghbekmllgp），
# reel = 卷线器（157.neangpifoka）；tip = 竿梢（157.kjphlnnlflh，str32）。
# tip 存的是竿梢**定义**的 systemId（如 kam_quiv_0.5），不是物品实例 guid。
# mount = 玩家选的鱼饵安装方式（157 钓组对象的 fihgclhkkci，cacifnemgdl
# 位值，int；客户端「鱼饵 → 安装方式」列表里点选后走 17/6 上报）。
EXTRA_KEYS = ("line", "reel", "tip", "mount", "settings")
GUID_EXTRA_KEYS = ("line", "reel")

# 钓组状态的写入版本号：save/delete 每次 +1。`Handlers._rig_owners`
# 按（账号, 版本）缓存「配件 guid -> 所属竿」，避免每构造一件物品元素
# 都重读该账号所有竿（海杆 17 个配件 × 二十多根竿，收鱼界面会转圈）。
_version = 0


def version() -> int:
    """当前钓组写入版本（缓存失效用）。"""
    return _version


def attached_guids(userid: int, connection=None) -> set[bytes]:
    """Read attachment identities on the caller's transaction when supplied."""
    c = connection if connection is not None else conn()
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rod_rigs'").fetchone():
        return set()
    result = set()
    for row in c.execute("SELECT comps,extra FROM rod_rigs WHERE userid=?", (int(userid),)):
        try:
            comps, extra = json.loads(row["comps"]), json.loads(row["extra"])
            values = [entry[1] for entry in comps if isinstance(entry, list) and len(entry) == 3]
            values.extend(extra.get(key) for key in GUID_EXTRA_KEYS)
            for value in values:
                if isinstance(value, str):
                    try:
                        guid = bytes.fromhex(value)
                    except ValueError:
                        continue
                    if len(guid) == 16 and guid != bytes(16):
                        result.add(guid)
        except (ValueError, TypeError, AttributeError):
            continue
    return result


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS rod_rigs(
            userid INTEGER NOT NULL,
            rod_guid BLOB NOT NULL,
            rig_type INTEGER NOT NULL DEFAULT 0,
            rig_name TEXT,
            comps TEXT NOT NULL DEFAULT '[]',
            extra TEXT NOT NULL DEFAULT '{}',
            at INTEGER NOT NULL,
            PRIMARY KEY(userid, rod_guid)
        )"""
    )
    cols = [row[1] for row in c.execute("PRAGMA table_info(rod_rigs)")]
    if "extra" not in cols:
        c.execute("ALTER TABLE rod_rigs ADD COLUMN extra TEXT NOT NULL DEFAULT '{}'")
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "rigs", _init_conn)


def load(userid: int, rod_guid: bytes) -> dict | None:
    """取某根竿的钓组状态，没有记录返回 None。"""
    with conn() as c:
        row = c.execute(
            "SELECT rig_type,rig_name,comps,extra FROM rod_rigs "
            "WHERE userid=? AND rod_guid=?",
            (int(userid), bytes(rod_guid)),
        ).fetchone()
    if row is None:
        return None
    try:
        comps = json.loads(row["comps"] or "[]")
    except ValueError:
        comps = []
    try:
        extra = json.loads(row["extra"] or "{}")
    except ValueError:
        extra = {}
    out = {"type": int(row["rig_type"] or 0), "name": row["rig_name"], "comps": []}
    for comp in comps:
        if not isinstance(comp, (list, tuple)) or len(comp) != 3:
            continue
        try:
            out["comps"].append([int(comp[0]), bytes.fromhex(str(comp[1])), int(comp[2])])
        except (TypeError, ValueError):
            continue
    for key in EXTRA_KEYS:
        if key not in extra:
            continue
        value = extra[key]
        if key == "settings":
            out[key] = {k: v for k, v in value.items() if type(v) is int} if isinstance(value, dict) else {}
            continue
        if key == "tip":
            # 竿梢是 systemId 原文，不能按 16 字节 guid 解。
            out[key] = value if isinstance(value, str) and value else None
            continue
        if key == "mount":
            # 安装方式是位值（int），不是 guid。
            try:
                out[key] = int(value) if value else None
            except (TypeError, ValueError):
                out[key] = None
            continue
        # 旧版本把卷线器存成 ddbadcmdkcl 嵌套对象摘要（dict）。那个字段是
        # 卷线器座，不是卷线器 guid；读到旧 dict 一律丢弃，避免把座当成轮。
        if isinstance(value, str):
            try:
                out[key] = bytes.fromhex(value)
            except ValueError:
                out[key] = None
        else:
            out[key] = None
    return out


def save(userid: int, rod_guid: bytes, state: dict, *, connection=None) -> None:
    global _version
    comps = [
        [int(cls), bytes(guid).hex(), int(pos)]
        for cls, guid, pos in (state.get("comps") or [])
        if isinstance(guid, (bytes, bytearray)) and len(guid) == 16
    ]
    extra: dict = {}
    for key in EXTRA_KEYS:
        if key not in state:
            continue
        value = state[key]
        if key == "settings":
            extra[key] = {k: v for k, v in value.items() if type(v) is int} if isinstance(value, dict) else {}
        elif key == "tip":
            extra[key] = value if isinstance(value, str) and value else None
        elif key == "mount":
            extra[key] = int(value) if isinstance(value, int) and value > 0 else None
        elif isinstance(value, (bytes, bytearray)) and len(value) == 16:
            extra[key] = bytes(value).hex()
        else:
            extra[key] = None
    with (nullcontext(connection) if connection is not None else conn()) as c:
        c.execute(
            """INSERT INTO rod_rigs(userid,rod_guid,rig_type,rig_name,comps,extra,at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(userid,rod_guid) DO UPDATE SET
                 rig_type=excluded.rig_type, rig_name=excluded.rig_name,
                 comps=excluded.comps, extra=excluded.extra, at=excluded.at""",
            (int(userid), bytes(rod_guid), int(state.get("type") or 0),
             state.get("name"), json.dumps(comps), json.dumps(extra), int(time.time())),
        )
    _version += 1


def delete(userid: int, rod_guid: bytes) -> None:
    global _version
    with conn() as c:
        c.execute("DELETE FROM rod_rigs WHERE userid=? AND rod_guid=?",
                  (int(userid), bytes(rod_guid)))
    _version += 1


def list_all(userid: int) -> list[tuple[bytes, dict]]:
    """该账号所有钓组状态 [(竿 guid, state)]，按修改时间升序（最新在最后）。

    反查配件归属时后写覆盖先写，等价于「最近一次装到哪根竿上就以哪根为准」。
    不排序的话 SQLite 的返回顺序等于 rowid 顺序，UPDATE 过的行不会移动，
    同一配件被两根竿引用时父物品会随机指到旧竿上。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT rod_guid FROM rod_rigs WHERE userid=? ORDER BY at ASC, rowid ASC",
            (int(userid),),
        ).fetchall()
    out = []
    for row in rows:
        guid = bytes(row["rod_guid"])
        state = load(userid, guid)
        if state is not None:
            out.append((guid, state))
    return out


def release(userid: int, item_guid: bytes, except_rod: bytes | None = None) -> list[bytes]:
    """把某件配件从除 ``except_rod`` 外的所有竿上摘掉，返回被改动的竿。

    一件配件（线/卷线器/钩/漂/饵…）物理上只能挂在一根竿上。客户端用物品的
    ``odflendafcg``（父物品）表示它装在哪根竿，服务端若让两根竿同时引用
    同一个 guid，4/22 推送只能写出一个父物品：手上那根竿的配件就会在
    客户端被移走（表现为「换完配件手里的东西消失，重登又好」）。
    所以 17/2 装到新竿时必须先把旧竿上的同一 guid 摘掉，并把旧竿也推一遍。
    """
    target = bytes(item_guid)
    changed: list[bytes] = []
    for rod, state in list_all(userid):
        if except_rod is not None and rod == bytes(except_rod):
            continue
        hit = False
        if state.get("line") == target:
            state["line"] = None
            hit = True
        if state.get("reel") == target:
            state["reel"] = None
            hit = True
        comps = state.get("comps") or []
        kept = [c for c in comps if bytes(c[1]) != target]
        if len(kept) != len(comps):
            state["comps"] = kept
            hit = True
        if hit:
            save(userid, rod, state)
            changed.append(rod)
    return changed


def dedupe(userid: int) -> list[tuple[bytes, list[bytes]]]:
    """按修改时间从新到旧清理重复配件，返回 [(被改竿, 被摘配件)]。

    老版本没有「装到新竿时从旧竿摘掉」的不变量，同一件线/浮漂/饵会被
    多根竿同时引用。推送时父物品只能写一个，另一根竿的配件就会在客户端
    消失。启动/维护时跑一次，把旧竿上的重复引用清掉（最新一次装配为准）。
    """
    seen: dict[bytes, bytes] = {}
    changed: list[tuple[bytes, list[bytes]]] = []
    for rod, state in reversed(list_all(userid)):  # 最新修改的竿先占位
        removed: list[bytes] = []
        for key in EXTRA_KEYS:
            value = state.get(key)
            if not isinstance(value, (bytes, bytearray)) or len(value) != 16:
                continue
            guid = bytes(value)
            if guid in seen:
                state[key] = None
                removed.append(guid)
            else:
                seen[guid] = rod
        comps = []
        for comp in state.get("comps") or []:
            guid = bytes(comp[1])
            if guid in seen:
                removed.append(guid)
                continue
            seen[guid] = rod
            comps.append([int(comp[0]), guid, int(comp[2])])
        if removed:
            state["comps"] = comps
            save(userid, rod, state)
            changed.append((rod, removed))
    return changed
