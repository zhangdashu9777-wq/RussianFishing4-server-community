"""Persistent player condition and atomic food consumption.

Recovery and activity rates below are explicit local-server policy, not recovered
official balance formulas. Time is real Unix seconds. Queries never advance
condition; gaps longer than MAX_ONLINE_GAP are treated as offline time.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time

from rf4state import accounts, dbutil, inventory

DEFAULTS = {"energy": 1.0, "hunger": 1.0, "comfort": 1.0,
            "luck_penalty": 0.0, "gcljiimpfdm": 0.0,
            "cogbdbniaop": 0.0, "temperature": 15.0}
# Rates are local-server policy, not recovered official balance formulas.
# They live in data/vitals_rules.json so a server owner can retune without
# touching code; the defaults below keep the documented 2026-11-02 behaviour.
DEFAULT_RULES = {
    "max_online_gap": 30.0,
    "hunger_loss_per_second": 1.0 / 3600.0,
    # 饱食只为补体力服务：体力已经满了就不再掉饱食。
    "hunger_loss_requires_energy": True,
    # 2026-11-16 用户反馈「体力 20 分钟就到底、摇轮更快」：体力相关的
    # 恢复与两项消耗一起缩放到 1/3；同一饱食度下净变化变为 1/3。
    # 饱食仍按原速下降，实际耗尽时间不是固定三倍，需按动作与补给验收。
    "energy_restore_per_second": 0.004 / 3.0,
    "energy_restore_hunger_floor": 0.1,
    "activity_cost_max_per_second": 0.008 / 3.0,
    # 14/7 摇轮收线：按服务端测得的收线秒数额外扣体力。
    "reel_cost_per_second": 0.0025 / 3.0,
    # 2026-11-16 用户反馈「温度 40 分钟就到底」：基础从 90 分钟放宽到
    # 180 分钟，低温每度惩罚从 0.0001 降到 0.000015 → 17℃ 约 2 小时。
    "comfort_loss_per_second": 1.0 / 10800.0,
    # 温度值只在气温低于 20℃ 时才消耗；高温端默认关掉（100℃ 不会达到）。
    "comfort_cold_below": 20.0,
    "comfort_hot_above": 100.0,
    "comfort_cold_per_degree": 0.000015,
    "comfort_heat_per_degree": 0.000015,
    "temperature_follow_per_second": 0.05,
}
RULES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "vitals_rules.json")
_RULES_CACHE: tuple[float | None, dict | None] = (None, None)

ACTIVITY_RECEIPTS_PER_USER = 128
IDLE_EFFORT_PER_SECOND = 8000.0 * 24.0 / 3600.0
RUNNING_EFFORT_ABOVE_IDLE = 79.0 * IDLE_EFFORT_PER_SECOND
# 野外厨房（3/13）：客户端场景里的热饭点，只有这三张图配置了厨房。
# 物件 ID 的后缀是地图编号：克马羚诺也湖 = kitchen_01、惟有诺克河 =
# kitchen_02、埃尔克湖 = kitchen_19（2026-11-15 从打包场景确认：level27 即
# level_019_american_pond，场景里 FieldKitchen.kitchenID 为 kitchen_19）。
# 漏掉 kitchen_19 时，埃尔克湖对着厨房按 E 会被当成「这里没有厨房」拒绝。
HOT_MEAL_KITCHENS = frozenset({"kitchen_01", "kitchen_02", "kitchen_19"})
HOT_MEAL_PLACES = frozenset({
    "level_001_lake",         # 克马羚诺也湖
    "level_002_kirzah_river", # 惟有诺克河
    "level_019_american_pond",# 埃尔克湖
})


def rules() -> dict:
    """读取消耗规则；文件变化后自动重载，坏文件退回内置默认值。"""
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


def _init_conn(c: sqlite3.Connection) -> None:
    from rf4server import drinkxp
    drinkxp.schema(c)
    accounts._init_conn(c)
    inventory._init_conn(c)
    c.execute("""CREATE TABLE IF NOT EXISTS player_vitals(
        userid INTEGER PRIMARY KEY, energy REAL NOT NULL, hunger REAL NOT NULL,
        comfort REAL NOT NULL, luck_penalty REAL NOT NULL,
        gcljiimpfdm REAL NOT NULL, cogbdbniaop REAL NOT NULL,
        temperature REAL NOT NULL, last_activity_at REAL NOT NULL,
        last_report TEXT, condition_at REAL, last_report_at REAL)""")
    columns = {row[1] for row in c.execute("PRAGMA table_info(player_vitals)")}
    # The first implementation used one anchor for both food and activity.
    # Its old anchor is the best available starting point when upgrading.
    for name in ("condition_at", "last_report_at"):
        if name not in columns:
            c.execute(f"ALTER TABLE player_vitals ADD COLUMN {name} REAL")
            c.execute(f"UPDATE player_vitals SET {name}=last_activity_at")
    c.execute("""CREATE TABLE IF NOT EXISTS vitals_requests(
        userid INTEGER NOT NULL, request_id TEXT NOT NULL,
        operation TEXT NOT NULL, signature TEXT NOT NULL,
        result TEXT NOT NULL, created_at REAL NOT NULL,
        activity_scope TEXT,
        PRIMARY KEY(userid,request_id))""")
    columns = {row[1] for row in c.execute("PRAGMA table_info(vitals_requests)")}
    migrating_requests = "activity_scope" not in columns
    if migrating_requests:
        c.execute("ALTER TABLE vitals_requests ADD COLUMN activity_scope TEXT")
    c.execute("""CREATE TABLE IF NOT EXISTS vitals_activity_scopes(
        userid INTEGER NOT NULL, scope TEXT NOT NULL, last_call_id INTEGER NOT NULL,
        PRIMARY KEY(userid,scope))""")
    # 野外厨房热饭：每个账号每个游戏日只能吃一次，记录最近一次的厨房与游戏日。
    c.execute("""CREATE TABLE IF NOT EXISTS kitchen_meals(
        userid INTEGER PRIMARY KEY, kitchen_id TEXT NOT NULL,
        game_day INTEGER NOT NULL, at REAL NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_vitals_request_operation "
              "ON vitals_requests(userid,operation)")
    if migrating_requests:
        users = set()
        for row in c.execute("SELECT userid,request_id FROM vitals_requests "
                             "WHERE operation='activity'").fetchall():
            scoped = _activity_request(row["request_id"])
            if scoped is not None:
                scope, call_id = scoped
                c.execute("UPDATE vitals_requests SET activity_scope=? WHERE userid=? AND request_id=?",
                          (scope, row["userid"], row["request_id"]))
                _remember_activity(c, row["userid"], scope, call_id)
                users.add(row["userid"])
        for userid in users:
            _prune_activity_receipts(c, userid)


def conn() -> sqlite3.Connection:
    # Follow accounts.DB dynamically; never write through another module's conn.
    return dbutil.cached(accounts.DB, "vitals", _init_conn)


def _number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def _now(value) -> float:
    value = _number(time.time() if value is None else value, "now")
    if value < 0:
        raise ValueError("now must not be negative")
    return value


def _uid(userid) -> int:
    if type(userid) is not int or userid <= 0:
        raise ValueError("userid must be a positive integer")
    return userid


def _request(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("request_id must be a nonempty string of at most 512 characters")
    return value


def _activity_request(request_id):
    """Transport ids are server-generated scope:call_id, stable across reconnects."""
    if request_id is None or ":" not in request_id:
        return None
    scope, sequence = request_id.rsplit(":", 1)
    if not scope or not sequence.isascii() or not sequence.isdecimal():
        return None
    call_id = int(sequence)
    return (scope, call_id) if call_id < 2**63 else None


def _remember_activity(c, userid, scope, call_id):
    # Retain one small high-water row per transport scope. Deleting retired
    # scopes would allow an old report whose full receipt was pruned to repeat.
    c.execute("INSERT INTO vitals_activity_scopes(userid,scope,last_call_id) VALUES(?,?,?) "
              "ON CONFLICT(userid,scope) DO UPDATE SET "
              "last_call_id=MAX(last_call_id,excluded.last_call_id)",
              (userid, scope, call_id))


def _prune_activity_receipts(c, userid):
    # Unstructured request ids have no safe sequence watermark; keep those.
    # Consumption receipts are never pruned by activity maintenance.
    c.execute("DELETE FROM vitals_requests WHERE userid=? AND operation='activity' "
              "AND activity_scope IS NOT NULL AND rowid NOT IN "
              "(SELECT rowid FROM vitals_requests WHERE userid=? AND operation='activity' "
              "AND activity_scope IS NOT NULL ORDER BY rowid DESC LIMIT ?)",
              (userid, userid, ACTIVITY_RECEIPTS_PER_USER))


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _exists(c, userid: int) -> bool:
    return c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is not None


def _read(c, userid: int):
    row = c.execute("SELECT * FROM player_vitals WHERE userid=?", (userid,)).fetchone()
    if row is None:
        return dict(DEFAULTS), None, None, None
    state = {key: float(row[key]) for key in DEFAULTS}
    condition_at = row["condition_at"]
    report_at = row["last_report_at"]
    return (state, float(condition_at) if condition_at is not None else None,
            float(report_at) if report_at is not None else None, row["last_report"])


def _elapsed(previous: float | None, now: float) -> float:
    limit = float(rules()["max_online_gap"])
    elapsed = 0.0 if previous is None else now - previous
    return elapsed if 0.0 <= elapsed <= limit else 0.0


def _advance(state: dict, previous: float | None, now: float,
             air_temperature: float | None = None) -> float:
    """Advance hunger, energy, comfort and (optionally) ambient temperature.

    Only server-observed online time drives the model: a gap longer than
    max_online_gap is treated as offline and changes nothing. Ambience is the
    map's live weather temperature in Celsius; it eases toward the target so a
    map change does not snap the HUD. Comfort stays unchanged in the comfortable
    band; outside it, the base drain and temperature penalty both apply.
    """
    cfg = rules()
    elapsed = _elapsed(previous, now)
    if air_temperature is not None:
        target = _number(air_temperature, "air_temperature")
        if previous is None:
            # First observation of an account: adopt the map's real air
            # temperature instead of showing the 15.0 template value.
            state["temperature"] = target
        elif elapsed > 0:
            follow = float(cfg["temperature_follow_per_second"])
            state["temperature"] += (target - state["temperature"]) * min(1.0, elapsed * follow)
    # 饱食只为补体力服务：体力满时不再继续掉饱食（配置项可关掉）。
    if not cfg.get("hunger_loss_requires_energy", True) or float(state["energy"]) < 1.0:
        state["hunger"] = _clamp(
            state["hunger"] - elapsed * float(cfg["hunger_loss_per_second"]))
    # The caller clamps after the simultaneous activity cost or food delta;
    # clamping regeneration first would overcharge activity at full energy.
    state["energy"] += (elapsed * float(cfg["energy_restore_per_second"])
                        * max(float(cfg["energy_restore_hunger_floor"]), state["hunger"]))
    temperature = float(state["temperature"])
    cold_below = float(cfg["comfort_cold_below"])
    hot_above = float(cfg["comfort_hot_above"])
    # 温度值只在气温低于 cold_below（默认 20℃）时消耗，高于 hot_above 才额外掉，
    # 中间区间完全不掉。
    loss = 0.0
    if temperature < cold_below:
        loss = (float(cfg["comfort_loss_per_second"])
                + (cold_below - temperature) * float(cfg["comfort_cold_per_degree"]))
    elif temperature > hot_above:
        loss = (float(cfg["comfort_loss_per_second"])
                + (temperature - hot_above) * float(cfg["comfort_heat_per_degree"]))
    state["comfort"] = _clamp(state["comfort"] - elapsed * loss)
    return elapsed


def _save(c, userid: int, state: dict, timestamp: float, report: str | None,
          report_at: float | None) -> None:
    fields = list(DEFAULTS)
    c.execute(
        "INSERT INTO player_vitals(userid," + ",".join(fields)
        + ",last_activity_at,last_report,condition_at,last_report_at) VALUES("
        + ",".join("?" for _ in range(12))
        + ") ON CONFLICT(userid) DO UPDATE SET "
        + ",".join(f"{key}=excluded.{key}" for key in fields
                   + ["last_activity_at", "last_report", "condition_at", "last_report_at"]),
        [userid] + [state[key] for key in fields] + [timestamp, report, timestamp, report_at])


def _failure(reason: str) -> dict:
    return {"ok": False, "reason": reason, "replayed": False}


def _unpack_result(value: str) -> dict:
    result = json.loads(value)
    if "item" in result:
        result["item"]["guid"] = bytes.fromhex(result["item"]["guid"])
    result["replayed"] = True
    return result


def _replay(c, userid, request_id, operation, signature):
    if request_id is None:
        return None
    row = c.execute("SELECT * FROM vitals_requests WHERE userid=? AND request_id=?",
                    (userid, request_id)).fetchone()
    if row is None:
        return None
    if row["operation"] != operation or row["signature"] != signature:
        return _failure("request_mismatch")
    return _unpack_result(row["result"])


def _record(c, userid, request_id, operation, signature, result, now):
    if request_id is None:
        return
    serializable = dict(result)
    if "item" in result:
        serializable["item"] = {**result["item"], "guid": result["item"]["guid"].hex()}
    scoped = _activity_request(request_id) if operation == "activity" else None
    c.execute("INSERT INTO vitals_requests(userid,request_id,operation,signature,result,created_at,"
              "activity_scope) VALUES(?,?,?,?,?,?,?)",
              (userid, request_id, operation, signature,
               json.dumps(serializable, sort_keys=True, allow_nan=False), now,
               scoped[0] if scoped is not None else None))
    if scoped is not None:
        _remember_activity(c, userid, *scoped)
        _prune_activity_receipts(c, userid)


def snapshot(userid: int, now=None) -> dict:
    """Read saved condition without counting offline time or changing state."""
    userid = _uid(userid)
    if now is not None:
        _now(now)
    c = conn()
    if not _exists(c, userid):
        raise LookupError("account_missing")
    return _read(c, userid)[0]


def refresh_environment(userid: int, air_temperature, now=None) -> dict:
    """Login/map-change entry point: advance time and adopt the map's air temp.

    Unlike snapshot() this is a write: it lets the HUD show the destination
    map's real temperature immediately, without waiting for the next 3/9
    report. Offline gaps do not accrue hunger because _advance bounds elapsed.
    """
    userid, timestamp = _uid(userid), _now(now)
    air = _number(air_temperature, "air_temperature")
    with dbutil.write_transaction(conn()) as c:
        if not _exists(c, userid):
            raise LookupError("account_missing")
        state, previous, previous_report_at, report = _read(c, userid)
        _advance(state, previous, timestamp, air)
        anchor = timestamp if previous is None else max(timestamp, previous)
        report_anchor = (timestamp if previous_report_at is None
                         else max(timestamp, previous_report_at))
        _save(c, userid, state, anchor, report, report_anchor)
        return state


def hot_meal(userid: int, kitchen_id: str, game_day: int, now=None,
             air_temperature=None) -> dict:
    """野外厨房热饭（3/13）：每个账号每个游戏日一次，体力/饱食/舒适回满。

    game_day 是服务端世界日编号（1 游戏日 = 3600 现实秒），由调用方从
    weather.day_number() 取，不能信客户端。冷却与状态回满在同一事务里，
    重放或跨日判断都不会出现“吃了两次”。
    """
    userid, timestamp = _uid(userid), _now(now)
    if not isinstance(kitchen_id, str) or kitchen_id not in HOT_MEAL_KITCHENS:
        raise ValueError("unknown kitchen")
    if type(game_day) is not int or game_day < 0:
        raise ValueError("game_day must be a non-negative integer")
    if air_temperature is not None:
        air_temperature = _number(air_temperature, "air_temperature")
    with dbutil.write_transaction(conn()) as c:
        if not _exists(c, userid):
            return _failure("account_missing")
        row = c.execute("SELECT game_day FROM kitchen_meals WHERE userid=?",
                        (userid,)).fetchone()
        if row is not None and int(row["game_day"]) >= game_day:
            return {"ok": False, "reason": "cooldown", "replayed": False,
                    "game_day": int(row["game_day"]), "state": _read(c, userid)[0]}
        state, previous, previous_report_at, report = _read(c, userid)
        _advance(state, previous, timestamp, air_temperature)
        state["energy"] = state["hunger"] = state["comfort"] = 1.0
        anchor = timestamp if previous is None else max(timestamp, previous)
        report_anchor = (timestamp if previous_report_at is None
                         else max(timestamp, previous_report_at))
        _save(c, userid, state, anchor, report, report_anchor)
        c.execute("INSERT INTO kitchen_meals(userid,kitchen_id,game_day,at) "
                  "VALUES(?,?,?,?) ON CONFLICT(userid) DO UPDATE SET "
                  "kitchen_id=excluded.kitchen_id,game_day=excluded.game_day,at=excluded.at",
                  (userid, kitchen_id, game_day, timestamp))
        return {"ok": True, "replayed": False, "state": state,
                "kitchen_id": kitchen_id, "game_day": game_day}


def spend_reeling(userid: int, seconds, speed_ratio: float = 1.0, now=None) -> dict:
    """摇轮收线额外消耗体力（14/7 每秒一包）。

    seconds 是服务端测到的收线时长（已由调用方钳制），speed_ratio 是
    收线速度相对常规 1.2 m/s 的比例。只扣体力，不推进饥饿/舒适：时间
    推进仍由 3/9 统一负责，避免同一段时间被两处重复计算。
    """
    userid, timestamp = _uid(userid), _now(now)
    seconds = _number(seconds, "seconds")
    ratio = _number(speed_ratio, "speed_ratio")
    if seconds < 0 or ratio < 0:
        raise ValueError("reeling time and ratio must not be negative")
    cost = (min(seconds, 5.0) * float(rules()["reel_cost_per_second"])
            * min(ratio, 3.0))
    with dbutil.write_transaction(conn()) as c:
        if not _exists(c, userid):
            return _failure("account_missing")
        state, previous, previous_report_at, report = _read(c, userid)
        if cost > 0:
            state["energy"] = _clamp(state["energy"] - cost)
        anchor = timestamp if previous is None else max(timestamp, previous)
        _save(c, userid, state, anchor, report, previous_report_at)
        return {"ok": True, "state": state, "cost": cost}


def update_activity(userid: int, activity: dict, now=None, request_id=None,
                    air_temperature=None) -> dict:
    """Apply one DTO309 report using a bounded local effort-to-energy policy.

    energy_cost is the client's raw cumulative effort, not a 0..1 delta.
    elapsed is its real-second report interval. Only server-observed time can
    drive recovery/cost; client effort can change intensity but cannot exceed
    activity_cost_max_per_second. Client time/tick suppress identical reports.
    air_temperature is the current map's weather temperature in Celsius; it
    never comes from the client report.
    """
    userid, timestamp, request_id = _uid(userid), _now(now), _request(request_id)
    if not isinstance(activity, dict):
        raise ValueError("activity must be a dictionary")
    if air_temperature is not None:
        air_temperature = _number(air_temperature, "air_temperature")
    effort = _number(activity.get("energy_cost", 0.0), "energy_cost")
    interval = _number(activity.get("elapsed", 0.0), "elapsed")
    if effort < 0 or interval < 0:
        raise ValueError("activity effort and elapsed must not be negative")
    try:
        signature = json.dumps(activity, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ValueError("activity must contain finite JSON values") from exc
    marker = None
    if activity.get("client_time") is not None and activity.get("client_tick") is not None:
        marker = json.dumps([activity["client_time"], activity["client_tick"]], allow_nan=False)
    with dbutil.write_transaction(conn()) as c:
        replay = _replay(c, userid, request_id, "activity", signature)
        if replay is not None:
            return replay
        if not _exists(c, userid):
            return _failure("account_missing")
        state, previous, previous_report_at, last_report = _read(c, userid)
        scoped = _activity_request(request_id)
        if scoped is not None:
            watermark = c.execute("SELECT last_call_id FROM vitals_activity_scopes "
                                  "WHERE userid=? AND scope=?", (userid, scoped[0])).fetchone()
            if watermark is not None and scoped[1] <= watermark["last_call_id"]:
                return {"ok": True, "state": state, "replayed": True, "elapsed": 0.0}
        if marker is not None and marker == last_report:
            result = {"ok": True, "state": state, "replayed": True, "elapsed": 0.0}
            _record(c, userid, request_id, "activity", signature, result, timestamp)
            return result
        _advance(state, previous, timestamp, air_temperature)
        elapsed = _elapsed(previous_report_at, timestamp)
        intensity = 0.0
        if interval > 0:
            intensity = _clamp((effort / interval - IDLE_EFFORT_PER_SECOND)
                               / RUNNING_EFFORT_ABOVE_IDLE)
        state["energy"] = _clamp(state["energy"] - elapsed * float(
            rules()["activity_cost_max_per_second"]) * intensity)
        # A backwards wall clock must not move the activity anchor backwards.
        anchor = timestamp if previous is None else max(timestamp, previous)
        report_anchor = timestamp if previous_report_at is None else max(timestamp, previous_report_at)
        _save(c, userid, state, anchor, marker or last_report, report_anchor)
        result = {"ok": True, "state": state, "replayed": False, "elapsed": elapsed}
        _record(c, userid, request_id, "activity", signature, result, timestamp)
        return result


def recall_consume(userid: int, request_id) -> dict | None:
    """Recover the committed receipt even when its last portion was removed."""
    userid, request_id = _uid(userid), _request(request_id)
    if request_id is None:
        return None
    row = conn().execute("SELECT result FROM vitals_requests WHERE userid=? "
                         "AND request_id=? AND operation='consume'",
                         (userid, request_id)).fetchone()
    return _unpack_result(row["result"]) if row is not None else None


def consume(userid: int, guid: bytes, effect: dict, request_id=None, now=None,
            template: dict | None = None, *, food_kind: int = 1) -> dict:
    """Atomically consume one owned portion and apply server-selected effects.

    The handler verifies food class, edible definition, container and parent.
    This transaction rechecks ownership/quantity/discarded state and satiety.
    template is a server-resolved {item_id, count}, never an arbitrary client
    item definition. food_kind is the server-selected food/drink/special kind.
    """
    userid, timestamp, request_id = _uid(userid), _now(now), _request(request_id)
    if not isinstance(guid, (bytes, bytearray)) or len(guid) != 16 or not any(guid):
        raise ValueError("guid must be a nonzero 16-byte GUID")
    guid = bytes(guid)
    if type(food_kind) is not int or food_kind not in (1, 2, 3):
        raise ValueError("food_kind must be 1 (food), 2 (drink), or 3 (special)")
    if not isinstance(effect, dict) or set(effect) - {
            "energy_delta", "hunger_delta", "comfort_delta", "cure"}:
        raise ValueError("unsupported food effect")
    deltas = {key: _number(effect.get(key + "_delta", 0.0), key + "_delta")
              for key in ("energy", "hunger", "comfort")}
    if "cure" in effect and type(effect["cure"]) is not bool:
        raise ValueError("cure must be a boolean")
    if template is not None:
        if (not isinstance(template, dict) or not isinstance(template.get("item_id"), str)
                or not template["item_id"] or type(template.get("count")) is not int
                or template["count"] < 0):
            raise ValueError("template must have an item_id and nonnegative integer count")
    # Bind the request to the action. Effects are server policy and may have
    # changed after a successful request; replays still recover its old receipt.
    signature = guid.hex()
    with dbutil.write_transaction(conn()) as c:
        replay = _replay(c, userid, request_id, "consume", signature)
        if replay is not None:
            return replay
        if not _exists(c, userid):
            return _failure("account_missing")
        if c.execute("SELECT 1 FROM discarded WHERE userid=? AND guid=?",
                     (userid, guid)).fetchone():
            return _failure("discarded")
        rows = c.execute("SELECT id,item_id,count FROM inventory WHERE userid=? AND guid=?",
                         (userid, guid)).fetchall()
        if len(rows) > 1:
            return _failure("ambiguous_inventory")
        row = rows[0] if rows else None
        if row is None:
            if c.execute("SELECT 1 FROM inventory WHERE guid=?", (guid,)).fetchone():
                return _failure("not_owned")
            if template is None:
                return _failure("not_owned")
            stored = c.execute("SELECT count FROM template_count WHERE userid=? AND guid=?",
                               (userid, guid)).fetchone()
            count = int(stored["count"]) if stored is not None else template["count"]
            item_id = template["item_id"]
        else:
            count, item_id = int(row["count"]), str(row["item_id"])
            if template is not None and template["item_id"] != item_id:
                return _failure("item_mismatch")
        if count <= 0:
            return _failure("empty")
        state, previous, previous_report_at, report = _read(c, userid)
        # Use the last synchronized condition. Advancing time for this request
        # first would let repeated clicks manufacture a tiny hunger deficit.
        # Drinks and special consumables do not use the food satiety gate.
        if food_kind == 1 and state["hunger"] >= 1.0:
            result = {**_failure("player_full"), "state": state,
                      "item": {"guid": guid, "item_id": item_id, "remaining": count,
                               "template": row is None}, "removed": False}
            _record(c, userid, request_id, "consume", signature, result, timestamp)
            return result
        remaining = count - 1
        if row is not None:
            if remaining:
                c.execute("UPDATE inventory SET count=? WHERE id=?", (remaining, row["id"]))
            else:
                c.execute("DELETE FROM inventory WHERE id=?", (row["id"],))
                inventory._delete_metadata(c, userid, guid)
        else:
            c.execute("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) "
                      "ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count",
                      (userid, guid, remaining))
            if not remaining:
                c.execute("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)",
                          (userid, guid, int(timestamp)))
        from rf4server import drinkxp
        drinkxp.grant(c, userid, item_id)
        _advance(state, previous, timestamp)
        for key, delta in deltas.items():
            state[key] = _clamp(state[key] + delta)
        if effect.get("cure"):
            state["gcljiimpfdm"] = state["cogbdbniaop"] = 0.0
        anchor = timestamp if previous is None else max(timestamp, previous)
        _save(c, userid, state, anchor, report, previous_report_at)
        result = {"ok": True, "replayed": False, "state": state,
                  "item": {"guid": guid, "item_id": item_id, "remaining": remaining,
                           "template": row is None}, "removed": remaining == 0}
        _record(c, userid, request_id, "consume", signature, result, timestamp)
        return result
