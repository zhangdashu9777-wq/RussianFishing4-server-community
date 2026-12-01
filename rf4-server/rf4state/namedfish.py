"""明星居民（Named fish）：蓝冠鱼命名放生后变成该水域的「明星居民」。

数据模型
--------
一条明星居民 = 一次「给蓝冠鱼起名并放生」留下的永久记录：

* ``id``        客户端 Guid 字符串（上鱼界面 / 明星居民页都用它）
* ``place``     水域 key（``level_001_lake`` 之类）
* ``system_id`` 鱼种（``n_carp`` 之类，客户端的 ``systemID``）
* ``name``      玩家起的名字，明星居民页显示
* ``owner``     命名者（userid + 昵称），再次钓到时的提示文案要引用
* ``base_*``    放生那一刻的体重/长度（增长基数）
* ``history``   捕获历史：每次「再次钓到并放生」追加一条
* ``active``    0 = 已经被人入户（入护），从水域里消失

体重随时间增长：读的时候按 ``base_weight_g`` 与放生时间算出当前体重，
不写回数据库（避免每个查询都要写库，也让规则调整即时生效）。

``conn()`` 会建表/迁移，按项目约定只能用于临时库（真实账号库不要在
「只读检查」名义下调用）。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import uuid

from rf4state import accounts, dbutil

log = logging.getLogger("realtime")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES_PATH = os.path.join(ROOT, "data", "namedfish_rules.json")

DEFAULT_RULES = {
    "enabled": True,
    # 每日增重比例（相对放生时的体重），以及封顶倍数。
    "growth_per_day": 0.004,
    "max_growth_multiplier": 1.6,
    # 每次「再次钓到并放生」额外增重（让反复被钓的鱼长得更快）。
    "generation_bonus": 0.01,
    # 历史记录最多保留多少条（客户端只显示最近若干条）。
    "history_limit": 50,
    "name_min_length": 2,
    "name_max_length": 24,
    # 蓝冠里出明星居民的比例（0.5 = 一半蓝冠来自明星居民池）。
    "bite_share_of_super": 0.5,
    # 14/4 是否写捕获历史数组（``jfhjlnelijm``）。默认关闭：元素类型 2501
    # 不在客户端 OpenTypeResolver 注册表里，下发会被读包线程判为未知类型
    # 并断线（Player.log：OpenTypeResolver.GetType not found: 2501）。
    "catch_history": False,
    # 24/24 的 JSON 里是否带 history 元素。必须开着：客户端单元格对
    # history 直接调 Enumerable.First()，空数组会抛
    # InvalidOperationException 并停在 Prefab 占位文本（2026-11-16 实测）。
    "listing_history": True,
    # 24/24 历史条目的字段预设（full / no_catched / only_id / only_weight /
    # only_length / only_bait / only_catched / blank）。客户端只要有一个字段
    # 解析失败就整个响应作废，用这些预设逐字段二分。
    "listing_preset": "full",
    # history 的 ``id`` 发玩家 userid（true）还是序号（false）。客户端把
    # 它当玩家引用查昵称，但大数值会不会被拒还没实测，先留开关。
    "listing_history_userid": False,
    # 调试：只允许钓上指定鱼种（None = 不限制）。
    "debug_species": None,
    # 调试发鱼模式（见 MODES）：
    #   normal    正常概率（蓝冠里按 bite_share_of_super 掺明星居民）
    #   all_super 全蓝模式：每次咬钩都必出蓝冠，且不掺明星居民
    #   named     明星模式：每次咬钩都必出蓝冠，并强制替换成明星居民
    "mode": "normal",
}

# 调试发鱼模式。测完记得切回 normal。
MODES = ("normal", "all_super", "named")
MODE_NAMES = {"normal": "正常", "all_super": "全蓝模式", "named": "明星模式"}


class NamedFishUnavailable(ValueError):
    """An in-flight copy cannot be kept after another player kept this resident."""

_rules_cache: tuple[tuple, dict] | None = None


def mode() -> str:
    """当前发鱼模式；非法值按 normal 处理。"""
    value = str(rules().get("mode") or "normal").strip().lower()
    return value if value in MODES else "normal"


def set_mode(value: str) -> dict:
    """把模式写回规则文件（调试热切换），返回新的规则。

    只改 ``mode`` 一个键，其它字段与 ``_说明`` 原样保留；写文件后立刻
    清缓存，下一次发鱼就按新模式走，不需要重启服务端。
    """
    text = str(value or "").strip().lower()
    if text not in MODES:
        raise ValueError("模式必须是 %s 之一" % "/".join(MODES))
    raw: dict = {}
    try:
        with open(RULES_PATH, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            raw = loaded
    except (OSError, ValueError):
        raw = {}
    raw["mode"] = text
    directory = os.path.dirname(RULES_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(RULES_PATH, "w", encoding="utf-8") as fh:
        json.dump(raw, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    reset_cache()
    log.info("明星居民发鱼模式切换为：%s（%s）", text, MODE_NAMES.get(text, text))
    return rules()


def rules() -> dict:
    """读 ``data/namedfish_rules.json``（改了文件即生效）。"""
    global _rules_cache
    try:
        st = os.stat(RULES_PATH)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return dict(DEFAULT_RULES)
    if _rules_cache and _rules_cache[0] == key:
        return _rules_cache[1]
    try:
        with open(RULES_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        log.warning("命名鱼规则读取失败，使用默认值：%s", RULES_PATH)
        raw = {}
    out = dict(DEFAULT_RULES)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k in DEFAULT_RULES})
    _rules_cache = (key, out)
    return out


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS named_fish(
        id TEXT PRIMARY KEY,
        place TEXT NOT NULL,
        system_id TEXT NOT NULL,
        name TEXT NOT NULL,
        owner_userid INTEGER NOT NULL,
        owner_name TEXT,
        bait_id TEXT,
        created_at INTEGER NOT NULL,
        base_weight_g INTEGER NOT NULL,
        base_length_m REAL NOT NULL,
        caught_count INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        history TEXT NOT NULL DEFAULT '[]'
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_named_fish_place "
              "ON named_fish(place, active)")


def conn() -> sqlite3.Connection:
    """会话外单独使用时才调用；handler 一律传入现有连接。"""
    return dbutil.cached(accounts.DB, "namedfish", _init_conn)


def _now(now: int | float | None = None) -> int:
    return int(now if now is not None else time.time())


def _growth_multiplier(created_at: int, caught: int, now: int,
                       conf: dict) -> float:
    days = max(0.0, (now - int(created_at)) / 86400.0)
    mult = 1.0 + float(conf.get("growth_per_day") or 0.0) * days
    mult += float(conf.get("generation_bonus") or 0.0) * max(0, int(caught))
    return min(float(conf.get("max_growth_multiplier") or 1.0), max(1.0, mult))


def current_size(base_weight_g: int, base_length_m: float, created_at: int,
                 caught: int, now: int, conf: dict | None = None) -> tuple[int, float]:
    """返回 (当前体重克, 当前长度米)：长度按体重立方根缩放。"""
    conf = conf or rules()
    mult = _growth_multiplier(created_at, caught, now, conf)
    weight = max(1, int(round(int(base_weight_g) * mult)))
    length = float(base_length_m) * (mult ** (1.0 / 3.0))
    return weight, length


def _row_dict(row: sqlite3.Row | tuple, layout: list[str]) -> dict:
    data = dict(zip(layout, row))
    try:
        data["history"] = json.loads(data.get("history") or "[]")
    except ValueError:
        data["history"] = []
    return data


_LAYOUT = ["id", "place", "system_id", "name", "owner_userid", "owner_name",
           "bait_id", "created_at", "base_weight_g", "base_length_m",
           "caught_count", "active", "history"]


def _select(c: sqlite3.Connection, where: str = "", params: tuple = (),
            limit: int | None = None) -> list[dict]:
    sql = ("SELECT id, place, system_id, name, owner_userid, owner_name, "
           "bait_id, created_at, base_weight_g, base_length_m, caught_count, "
           "active, history FROM named_fish")
    if where:
        sql += " WHERE " + where
    sql += " ORDER BY created_at DESC"
    if limit:
        sql += " LIMIT %d" % int(limit)
    return [_row_dict(row, _LAYOUT) for row in c.execute(sql, params).fetchall()]


def new_id() -> str:
    """生成客户端能解析的 Guid 字符串（.NET ``Guid.ToString("D")``）。"""
    return str(uuid.UUID(bytes=os.urandom(16)))


def create(userid: int, place: str, system_id: str, name: str,
           weight_g: int, length_m: float, *, bait_id: str | None = None,
           owner_name: str | None = None, history: list[dict] | None = None,
           now: int | float | None = None,
           connection: sqlite3.Connection | None = None) -> dict:
    """新增一条明星居民，返回落库后的记录（带上当前体重）。"""
    conf = rules()
    stamp = _now(now)
    fish_id = new_id()
    history = list(history or [])
    if len(history) > int(conf.get("history_limit") or 50):
        history = history[-int(conf.get("history_limit") or 50):]
    c = conn() if connection is None else connection
    with dbutil.write_transaction(c):
        c.execute(
            "INSERT INTO named_fish(id, place, system_id, name, owner_userid, "
            "owner_name, bait_id, created_at, base_weight_g, base_length_m, "
            "caught_count, active, history) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fish_id, place, system_id, name, int(userid), owner_name or "",
             bait_id or "", stamp, int(weight_g), float(length_m), 0, 1,
             json.dumps(history, ensure_ascii=False)))
    log.info("命名鱼创建：%s（%s）%s %.3fkg 由 userid=%s 放生",
             name, system_id, place, int(weight_g) / 1000.0, userid)
    return {
        "id": fish_id, "place": place, "system_id": system_id, "name": name,
        "owner_userid": int(userid), "owner_name": owner_name or "",
        "bait_id": bait_id or "", "created_at": stamp,
        "base_weight_g": int(weight_g), "base_length_m": float(length_m),
        "caught_count": 0, "active": 1, "history": history,
    }


def get(fish_id: str, connection: sqlite3.Connection | None = None) -> dict | None:
    c = conn() if connection is None else connection
    rows = _select(c, "id=?", (str(fish_id),), limit=1)
    return rows[0] if rows else None


def list_place(place: str, now: int | float | None = None,
               connection: sqlite3.Connection | None = None) -> list[dict]:
    """某水域的活跃明星居民，附带按时间增长的当前体重/长度。"""
    conf = rules()
    stamp = _now(now)
    c = conn() if connection is None else connection
    out = []
    for row in _select(c, "place=? AND active=1", (place,)):
        weight, length = current_size(row["base_weight_g"], row["base_length_m"],
                                      row["created_at"], row["caught_count"],
                                      stamp, conf)
        row["weight_g"] = weight
        row["length_m"] = length
        out.append(row)
    return out


def list_all(now: int | float | None = None,
             connection: sqlite3.Connection | None = None) -> list[dict]:
    """所有水域的活跃明星居民（调试页用），同样带上增长后的体重。"""
    conf = rules()
    stamp = _now(now)
    c = conn() if connection is None else connection
    out = []
    for row in _select(c, "active=1", ()):
        weight, length = current_size(row["base_weight_g"], row["base_length_m"],
                                      row["created_at"], row["caught_count"],
                                      stamp, conf)
        row["weight_g"] = weight
        row["length_m"] = length
        out.append(row)
    return out


def count(place: str | None = None,
          connection: sqlite3.Connection | None = None) -> int:
    c = conn() if connection is None else connection
    if place is None:
        row = c.execute("SELECT COUNT(*) FROM named_fish WHERE active=1").fetchone()
    else:
        row = c.execute("SELECT COUNT(*) FROM named_fish WHERE place=? AND active=1",
                        (place,)).fetchone()
    return int(row[0]) if row else 0


def pick_for_bite(place: str, rng, species: str | None = None,
                  now: int | float | None = None,
                  connection: sqlite3.Connection | None = None) -> dict | None:
    """从水域里随机挑一条可以咬钩的明星居民（发鱼用）。"""
    conf = rules()
    if not conf.get("enabled"):
        return None
    pool = list_place(place, now, connection)
    debug = conf.get("debug_species")
    if debug:
        pool = [row for row in pool if row["system_id"] == debug]
    elif species:
        # 优先同鱼种（同一片水域同种鱼更自然），没有就整池随机。
        same = [row for row in pool if row["system_id"] == species]
        if same:
            pool = same
    if not pool:
        return None
    return pool[int(rng.random() * len(pool))] if len(pool) > 1 else pool[0]


def append_history(fish_id: str, entry: dict, *, released: bool = False,
                   weight_g: int | None = None,
                   connection: sqlite3.Connection | None = None) -> dict | None:
    """记录一次「再次钓到」；``released`` 时同时 +1 代增重次数。

    ``weight_g`` 是本次被钓上时的体重（明星居民的当前体重），写进历史里。
    """
    conf = rules()
    c = conn() if connection is None else connection
    with dbutil.write_transaction(c):
        # Lock before reading: concurrent anglers must append to the latest
        # history, not overwrite each other's JSON and generation count.
        row = get(fish_id, c)
        if row is None:
            return None
        history = list(row.get("history") or [])
        history.append(entry)
        limit = int(conf.get("history_limit") or 50)
        if len(history) > limit:
            history = history[-limit:]
        caught = int(row["caught_count"]) + (1 if released else 0)
        c.execute("UPDATE named_fish SET history=?, caught_count=? WHERE id=?",
                  (json.dumps(history, ensure_ascii=False), caught, str(fish_id)))
    row["history"] = history
    row["caught_count"] = caught
    return row


def deactivate(fish_id: str,
               connection: sqlite3.Connection | None = None) -> bool:
    """玩家把明星居民「入户」（入护）后，它就从水域里消失。"""
    c = conn() if connection is None else connection
    with dbutil.write_transaction(c):
        cur = c.execute("UPDATE named_fish SET active=0 WHERE id=? AND active=1",
                        (str(fish_id),))
        changed = cur.rowcount > 0
    if changed:
        log.info("命名鱼消失（已被入户）：%s", fish_id)
    return changed


def rename(fish_id: str, name: str,
           connection: sqlite3.Connection | None = None) -> dict | None:
    """玩家再次钓到并改名：更新明星居民的名字（id 与历史都保留）。"""
    text = str(name or "").strip()
    if not text:
        return None
    c = conn() if connection is None else connection
    with dbutil.write_transaction(c):
        cur = c.execute("UPDATE named_fish SET name=? WHERE id=?",
                        (text, str(fish_id)))
        changed = cur.rowcount > 0
    if not changed:
        return None
    log.info("命名鱼改名：%s -> %s", fish_id, text)
    return get(fish_id, c)


def reset_cache() -> None:
    """测试用：清掉规则缓存。"""
    global _rules_cache
    _rules_cache = None
