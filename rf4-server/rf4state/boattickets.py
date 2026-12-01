"""Owned boat/quad tickets count down real time only while the owner is online.

票面时长按客户端游戏时钟折算：游戏时钟是 24 倍速，1 游戏天 = 1 现实小时。
`ticket_boat_*_24` 是 1 天票（1 小时）、`_48` = 2 小时、`_72` = 3 小时、
`_120` = 5 小时；`ticket_quad_*`（琥珀湖四轮摩托车票）同一规则。

计时只累计账号真正连着的现实时间：登录、心跳、请求和正常断线共同结算，
下线期间余额不动（离线暂停）。余额归零后票从背包移除（`expire`），
继续租船/租车必须用背包里的新票重新激活（`state(activate=True)`），
同一张票不能重新起租。
"""
from __future__ import annotations

import json
import os
import time

from rf4state import dbutil, inventory

# 类别 39 里按租期计时的物品前缀。钓鱼之旅发放的租借票虽然也是
# `ticket_boat_*`，但租期归旅行权益（inventory._rental_source），这里返回
# None 交给旅行逻辑，不参与本表计时。
TICKET_ITEM_PREFIXES = ("ticket_boat_", "ticket_quad_")

# 票面「一天」（游戏内 24 小时）折合多少现实秒。客户端
# `kdcpbdibcnk.hnfdenakipa` 里 (真实秒 * 24.0) = 游戏秒，即 1 游戏天 =
# 1 现实小时；需要放宽时可以改 data/boat_ticket_rules.json。
DEFAULT_RULES = {
    "real_seconds_per_game_day": 3600.0,
    # 到期后是否把票从背包删掉。用户口径：倒计时结束票消失，续租要买新票。
    "expire_removes_item": True,
}
RULES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "boat_ticket_rules.json")
_RULES_CACHE: tuple[float | None, dict | None] = (None, None)


def rules() -> dict:
    """读取船票计时规则；文件变化后自动重载，坏文件退回内置默认值。"""
    global _RULES_CACHE
    try:
        mtime = os.path.getmtime(RULES_PATH)
    except OSError:
        return dict(DEFAULT_RULES)
    if _RULES_CACHE[0] == mtime and _RULES_CACHE[1] is not None:
        return _RULES_CACHE[1]
    try:
        with open(RULES_PATH, encoding="utf-8") as source:
            loaded = json.load(source)
    except Exception:  # noqa: BLE001 - 配置坏了不能阻断玩家状态
        loaded = {}
    merged = dict(DEFAULT_RULES)
    if isinstance(loaded, dict):
        for key in DEFAULT_RULES:
            if key in loaded:
                merged[key] = loaded[key]
    _RULES_CACHE = (mtime, merged)
    return merged


def ticket_game_hours(item_id: str) -> float:
    """票面时长（游戏内小时）：后缀 24/48/72/120，调试票 2min = 2 分钟。"""
    tail = (item_id or "").rsplit("_", 1)[-1]
    if tail == "2min":
        return 2.0 / 60.0
    if tail.isdigit():
        return float(int(tail))
    return 24.0


def duration_seconds(item_id: str) -> int:
    """票面折算成现实在线秒数（1 游戏天 = 1 现实小时 -> 24 小时票 = 3600 秒）。"""
    try:
        per_day = float(rules()["real_seconds_per_game_day"])
    except (KeyError, TypeError, ValueError):
        per_day = DEFAULT_RULES["real_seconds_per_game_day"]
    per_day = max(1.0, per_day)
    return max(1, int(round(ticket_game_hours(item_id) / 24.0 * per_day)))


def _is_ticket(item_id: str) -> bool:
    return str(item_id or "").startswith(TICKET_ITEM_PREFIXES)


def schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS boat_ticket_time(
        userid INTEGER NOT NULL, guid BLOB NOT NULL,
        remaining_seconds INTEGER NOT NULL,
        PRIMARY KEY(userid,guid)
    )""")


def elapse(c, userid, seconds):
    c.execute("UPDATE boat_ticket_time SET remaining_seconds=MAX(0,remaining_seconds-?) "
              "WHERE userid=? AND remaining_seconds>0", (max(0, int(seconds)), userid))


def _init(c):
    inventory._init_conn(c)
    schema(c)


def conn():
    return dbutil.cached(inventory.DB, "boat_ticket_time", _init)


def state(userid, guid, *, activate=False, now=None):
    """Return None for a non-ticket/foreign item; migration never bills offline time.

    首次激活时按票面时长建立余额（旧 used_at 没有在线历史，同样只补一次）。
    旧版本曾把所有型号统一按五小时计时，读到超过当前票面的余额时收紧到
    票面值，避免 24 小时票还挂着 5 小时余额。
    """
    now = int(time.time()) if now is None else int(now)
    if activate:
        from rf4state import progression
        progression.session_touch(userid, now=now)
    with dbutil.write_transaction(conn()) as c:
        row = c.execute("SELECT item_id,used_at,count FROM inventory WHERE userid=? AND guid=?",
                        (userid, guid)).fetchone()
        if row is None or row["count"] <= 0 or not _is_ticket(row["item_id"]):
            return None
        if inventory._rental_source(c, userid, guid):
            return None  # Fishing-tour equipment retains the tour's own expiry.
        limit = duration_seconds(str(row["item_id"]))
        old = c.execute("SELECT remaining_seconds FROM boat_ticket_time WHERE userid=? AND guid=?",
                        (userid, guid)).fetchone()
        active = old is not None or bool(row["used_at"]) or activate
        if old is None and active:
            c.execute("INSERT INTO boat_ticket_time VALUES(?,?,?)", (userid, guid, limit))
            c.execute("UPDATE inventory SET used_at=? WHERE userid=? AND guid=? AND used_at=0",
                      (max(1, now), userid, guid))
            remaining = limit
        elif old is not None:
            remaining = int(old[0])
            if remaining > limit:
                remaining = limit
                c.execute("UPDATE boat_ticket_time SET remaining_seconds=? "
                          "WHERE userid=? AND guid=?", (limit, userid, guid))
        else:
            remaining = limit
        return dict(active=active, remaining_seconds=remaining,
                    duration_seconds=limit, item_id=row["item_id"],
                    expired=active and remaining <= 0)


def expire(userid) -> list[dict]:
    """删除余额归零的票，返回 [{guid,item_id}] 供调用方推 4/21。

    同一事务里清掉票本身和它的实例元数据；物品已经被丢弃/卖掉的孤儿计时
    行也一并清理。旅行租借票只清计时行（理论上不会进本表），物品保留给
    旅行到期逻辑处理。`expire_removes_item=false` 时只清零余额、不删物品。

    保活线程每 5 秒调用一次，所以先做一次只读探测：没有到期/孤儿行就直接
    返回，避免每个心跳都抢 SQLite 写锁（BEGIN IMMEDIATE 最长等 10 秒，
    会拖慢 4/22 保活推送并让客户端重连）。
    """
    db = conn()
    pending = db.execute(
        "SELECT 1 FROM boat_ticket_time t LEFT JOIN inventory i "
        "ON i.userid=t.userid AND i.guid=t.guid "
        "WHERE t.userid=? AND (t.remaining_seconds<=0 OR i.guid IS NULL) LIMIT 1",
        (int(userid),)).fetchone()
    if pending is None:
        return []
    drop = bool(rules().get("expire_removes_item", True))
    with dbutil.write_transaction(db) as c:
        rows = c.execute(
            "SELECT t.guid,t.remaining_seconds,i.item_id FROM boat_ticket_time t "
            "LEFT JOIN inventory i ON i.userid=t.userid AND i.guid=t.guid "
            "WHERE t.userid=? AND (t.remaining_seconds<=0 OR i.guid IS NULL)",
            (int(userid),)).fetchall()
        out: list[dict] = []
        for row in rows:
            guid = bytes(row["guid"])
            item_id = str(row["item_id"] or "")
            c.execute("DELETE FROM boat_ticket_time WHERE userid=? AND guid=?",
                      (int(userid), guid))
            if not item_id or not _is_ticket(item_id) or not drop:
                continue
            if inventory._rental_source(c, userid, guid) is not None:
                continue
            c.execute("DELETE FROM inventory WHERE userid=? AND guid=?",
                      (int(userid), guid))
            inventory._delete_metadata(c, userid, guid)
            out.append({"guid": guid, "item_id": item_id})
        return out
