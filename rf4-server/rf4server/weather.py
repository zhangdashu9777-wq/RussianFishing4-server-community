"""1/12 地图对象（DTO 205）里的天气计划：按当前时间生成。

客户端 WeatherPlanUpdater 用 ``(beoopenpagb, haajpciicbp)`` 查“当前/下一
小时”。字段语义已用反汇编 ``WeatherOrchestrator.blcchjgigah`` 确认：

* DTO201 ``beoopenpagb`` = 天编号（客户端日志里的 D，每天 +1）；
* DTO201 ``haajpciicbp`` = 小时 0..23；
* DTO201 ``bbhikbamime`` → ``preset.airTemperature``（气温 ℃）；
* DTO201 ``damibkhkjlm`` → ``preset.windSpeed``（风速 km/h）；
* DTO201 ``fjokenmhgml`` → ``preset.waterTemperature``（水温状态枚举）；
* DTO201 ``dlaehohkmap`` = 风向 0..8（switch 到 9 个角度）；
* DTO201 ``pmfdekaclke`` = 雨强，``kbjjjifkhmk`` = 云量。

8 天预报（DTO203 → DTO204，数组名 ``"101"``）每天一条：天编号、天气
类型、气温、风速、水温状态。

抓包模板是 2026-10-25 的（天编号 98482），客户端 2026-11-06 已查到
98767，永远匹配不到，于是每 25 秒报一次
``current & next weather info not found``，天气/温度/风力风向停住。

这里改为程序化生成（规则见 ``data/weather_rules.json``，可按 mtime
热加载）：

* 气温、风速以每张图模板的 24 小时曲线为气候基线做随机波动；
* 天气类型、云量、雨强、风向随机；
* 琥珀湖（level_014_carp_lake）、铜湖（level_018_moskitnoe）的水温按
  13 天周期，正常/升高/降低三段天数在配置区间内随机；
* 其它地图水温恒为正常；
* 同一（地图, 天）用确定性随机，客户端重复请求结果一致。

``enabled=false`` 时保留模板天气并对齐计划和预报的游戏日。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import random
import struct
import time

from rf4server import dtomodel

# 2026-11-06 07:30 UTC 附近观测到 D:98767/H:11 → H:12。
# 按 24 倍速回推，该游戏日约从 07:00 UTC 开始；每现实小时一个游戏日。
# 用此锚点回算 2026-10-25 10:26 UTC 抓包，也得到观测值 98482。
DAY_ANCHOR = _dt.datetime(2026, 11, 6, 7, tzinfo=_dt.timezone.utc).timestamp()
WORLD_DAY_SECONDS = 3600
WORLD_HOUR_SECONDS = WORLD_DAY_SECONDS / 24.0
DAY_NUMBER = 98767

TYPE_MAP_OBJECT = 205
PLAN_FIELD = "cadjolhpemi"
PLAN_ITEMS = "ppdeenelmnb"
ARRAY_NAME = b"98"
ITEM_TYPE = 201
FORECAST_FIELD = "mcachnigehg"
FORECAST_ITEMS = "mgbjgaebnne"
FORECAST_DAY = "infjamehhje"
FORECAST_NAME = b"101"
FORECAST_TYPE = 204
PLAN_CREATE_TYPE = 202  # dgmagbbnekf，小时计划的容器对象
FORECAST_DAYS = 8
CYCLE_DAYS = 13

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES_PATH = os.path.join(ROOT, "data", "weather_rules.json")
MAPS_PATH = os.path.join(ROOT, "data", "templates", "maps.json")

# 8 种天气档位，对应客户端 resources 里的 weather_preset_* 资源：
# clear / partlycloudy / pcloudy / partlycloudy_rain / cloudy / high /
# rain / thunderstorm。档位名只用于服务端生成和调试输出，协议里没有
# 离散天气类型字段：
# * DTO201 小时计划下发 cloud/rain/thunder/fog 四个强度（0 表示关闭），
#   客户端 WeatherOrchestrator 按这些强度给 8 个预设打分选最接近的；
# * DTO204 8 天预报下发 icon（0..5），对应客户端 6 个天气图标。
WEATHER_TYPES = ["clear", "partly", "pcloudy", "little_rain",
                 "cloudy", "high", "rain", "thunderstorm"]
WEATHER_PROFILES = {
    "clear":        {"icon": 0, "cloud": (0.00, 0.12), "rain": (0.00, 0.00),
                     "thunder": (0.00, 0.00), "fog": (0.00, 0.00)},
    "partly":       {"icon": 1, "cloud": (0.20, 0.45), "rain": (0.00, 0.00),
                     "thunder": (0.00, 0.00), "fog": (0.00, 0.04)},
    "pcloudy":      {"icon": 1, "cloud": (0.25, 0.50), "rain": (0.00, 0.00),
                     "thunder": (0.00, 0.00), "fog": (0.00, 0.04)},
    "little_rain":  {"icon": 3, "cloud": (0.45, 0.72), "rain": (0.22, 0.42),
                     "thunder": (0.00, 0.00), "fog": (0.00, 0.10)},
    "cloudy":       {"icon": 2, "cloud": (0.60, 0.90), "rain": (0.00, 0.03),
                     "thunder": (0.00, 0.00), "fog": (0.00, 0.08)},
    "high":         {"icon": 2, "cloud": (0.30, 0.60), "rain": (0.00, 0.00),
                     "thunder": (0.00, 0.00), "fog": (0.00, 0.00)},
    "rain":         {"icon": 3, "cloud": (0.75, 1.00), "rain": (0.55, 0.95),
                     "thunder": (0.00, 0.00), "fog": (0.15, 0.45)},
    "thunderstorm": {"icon": 4, "cloud": (0.85, 1.00), "rain": (0.75, 1.00),
                     "thunder": (0.70, 1.00), "fog": (0.30, 0.70)},
}
WEATHER_WEIGHTS = [20, 10, 8, 12, 18, 10, 17, 5]  # 雷雨 5%，其它按常见程度分配
LEGACY_TYPES = {0: "clear", 1: "cloudy", 2: "rain"}

DEFAULT_RULES = {
    "enabled": True,
    "seed": 20261106,
    "water_temperature": {"normal": 1, "rising": 2, "falling": 3},
    "water_cycles": {},
    "wind_overrides": {},
    "daily": {
        "air_jitter": 3.0,
        "wind_factor": [0.5, 1.5],
        "weather_types": list(WEATHER_TYPES),
        "weather_weights": list(WEATHER_WEIGHTS),
        # 雷雨天风速：下限 7 m/s，上限取地图自己的 range 上限
        #（普通图 15 m/s，挪威海 23 m/s）。
        "thunder_wind": {"min_mps": 7.0, "max_mps": 23.0},
        "profiles": {name: dict(profile) for name, profile in WEATHER_PROFILES.items()},
    },
    "hourly": {"air_jitter": 1.5, "wind_jitter": 0.2},
}

_LAYOUTS = None
_RULES_CACHE = (0.0, None)
_BASELINES = None


def _layouts() -> dtomodel.Layouts:
    global _LAYOUTS
    if _LAYOUTS is None:
        _LAYOUTS = dtomodel.Layouts()
    return _LAYOUTS


def day_number(now: float | None = None) -> int:
    """当前世界日的客户端天编号。"""
    now = time.time() if now is None else float(now)
    return DAY_NUMBER + int((now - DAY_ANCHOR) // WORLD_DAY_SECONDS)


def game_hour(now: float | None = None) -> int:
    """当前世界日的游戏小时 0..23（每 150 现实秒一个小时）。"""
    now = time.time() if now is None else float(now)
    return int((now - DAY_ANCHOR) // WORLD_HOUR_SECONDS) % 24


def air_temperature(place: str | None, now: float | None = None) -> float | None:
    """该地图此刻的气温（℃）；未知地图返回 None。

    DTO 308 的 `afmboidbbaj` 是摄氏度而非 0..1 比例。这里复用 1/12 天气
    计划的同一套确定性曲线，保证玩家看到的气温和天气预报/水温入口一致。
    """
    if not place or place not in _baselines():
        return None
    day = day_number(now)
    hour = game_hour(now)
    rules = _rules()
    daily = _daily(place, day, rules)
    air, _wind, _cloud, _rain, _thunder, _fog = _hourly(
        place, day, hour, rules, daily)
    return float(air)


def rules_version() -> float:
    """规则文件的 mtime；调用方用它做缓存键，规则改动后旧缓存自动失效。"""
    try:
        return os.path.getmtime(RULES_PATH)
    except OSError:
        return 0.0


def _rules() -> dict:
    """读取天气规则；文件变化后自动重载。"""
    global _RULES_CACHE
    try:
        mtime = os.path.getmtime(RULES_PATH)
    except OSError:
        return dict(DEFAULT_RULES)
    if _RULES_CACHE[0] == mtime and _RULES_CACHE[1] is not None:
        return _RULES_CACHE[1]
    try:
        loaded = json.load(open(RULES_PATH, encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 配置坏了退回内置默认
        loaded = {}
    merged = dict(DEFAULT_RULES)
    merged.update(loaded or {})
    for key in ("water_temperature", "daily", "hourly"):
        section = dict(DEFAULT_RULES[key])
        section.update(merged.get(key) or {})
        merged[key] = section
    _RULES_CACHE = (mtime, merged)
    return merged


def _baselines() -> dict[str, list[tuple[float, float]]]:
    """每张图模板的 24 小时 (气温, 风速) 气候基线。"""
    global _BASELINES
    if _BASELINES is not None:
        return _BASELINES
    out: dict[str, list[tuple[float, float]]] = {}
    try:
        raw = json.load(open(MAPS_PATH, encoding="utf-8")).get("maps", {})
    except Exception:  # noqa: BLE001
        raw = {}
    lay = _layouts()
    for place, rec in raw.items():
        try:
            payload = bytes.fromhex(rec["payload"])
            obj, _ = dtomodel.decode_body(lay, TYPE_MAP_OBJECT, payload, 5)
            items = obj[PLAN_FIELD]["fields"][PLAN_ITEMS]["items"]
            hours: dict[int, tuple[float, float]] = {}
            for item in items:
                fields = item["fields"]
                hours[int(fields["haajpciicbp"])] = (
                    float(fields["bbhikbamime"]), float(fields["damibkhkjlm"]))
            if len(hours) == 24:
                out[place] = [hours[hour] for hour in range(24)]
        except Exception:  # noqa: BLE001
            continue
    _BASELINES = out
    return out


def _rng(*parts) -> random.Random:
    """稳定的伪随机源：同样的 (seed, 地图, 天) 总是同一序列。"""
    key = "|".join(str(part) for part in parts)
    seed = int.from_bytes(hashlib.md5(key.encode("utf-8")).digest()[:8], "big")
    return random.Random(seed)


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def _cycle_split(cfg: dict, rng: random.Random) -> tuple[int, int, int]:
    """13 天周期内正常/升高/降低的天数；三段都在配置区间且和为 13。"""
    lo1, hi1 = (int(v) for v in cfg.get("normal", (6, 6)))
    lo2, hi2 = (int(v) for v in cfg.get("rising", (3, 3)))
    lo3, hi3 = (int(v) for v in cfg.get("falling", (4, 4)))
    combos = [(a, b, CYCLE_DAYS - a - b)
              for a in range(lo1, hi1 + 1)
              for b in range(lo2, hi2 + 1)
              if lo3 <= CYCLE_DAYS - a - b <= hi3]
    return rng.choice(combos) if combos else (6, 3, 4)


def water_state(place: str, day: int, rules: dict | None = None) -> int:
    """该地图该天的水温状态枚举值。

    0 是“无数据”，客户端会直接隐藏水温（原版只有琥珀湖/铜湖/梅德韦杰
    湖有水温，其它地图的预报只显示天气和风力）。
    """
    rules = rules or _rules()
    values = rules.get("water_temperature") or {}
    normal = int(values.get("normal", 1))
    cfg = (rules.get("water_cycles") or {}).get(place)
    if not isinstance(cfg, dict) or not cfg:
        return 0
    cycle = (day - DAY_NUMBER) // CYCLE_DAYS
    pos = (day - DAY_NUMBER) % CYCLE_DAYS
    n1, n2, _n3 = _cycle_split(cfg, _rng(rules.get("seed", 0), place, "cycle", cycle))
    if pos < n1:
        return normal
    if pos < n1 + n2:
        return int(values.get("rising", 1))
    return int(values.get("falling", 2))


def _wind_rules(place: str, rules: dict) -> dict | None:
    """该地图的风速规则：专用配置优先，否则回落到 wind_overrides._default。

    _default 用于「除挪威海以外的所有地图」：正常 1~7 m/s 占 80% 的天，
    特殊 8~15 m/s 占 20% 的天，每张图各自随机抽档。
    """
    table = rules.get("wind_overrides") or {}
    cfg = table.get(place)
    if isinstance(cfg, dict) and cfg:
        return cfg
    cfg = table.get("_default")
    return cfg if isinstance(cfg, dict) and cfg else None


def _weather_pick(cfg: dict, rng: random.Random) -> tuple[str, dict]:
    """按权重抽当天的天气档位，返回 (档位名, 强度配置)。

    兼容旧的 ``weather_types: [0,1,2]`` 配置（晴/多云/雨）；权重数量与
    档位数量不一致时退回内置 8 档，避免配置写错导致整天只有一种天气。
    """
    profiles = {name: dict(profile) for name, profile in WEATHER_PROFILES.items()}
    profiles.update(cfg.get("profiles") or {})
    types = list(cfg.get("weather_types") or WEATHER_TYPES)
    weights = list(cfg.get("weather_weights") or WEATHER_WEIGHTS)
    names = [LEGACY_TYPES.get(int(t), str(t)) if isinstance(t, int) else str(t)
             for t in types]
    if (len(names) != len(weights) or not names
            or not any(float(weight) > 0 for weight in weights)):
        names, weights = list(WEATHER_TYPES), list(WEATHER_WEIGHTS)
    name = str(rng.choices(names, weights=[float(w) for w in weights], k=1)[0])
    if name not in profiles:
        name = "clear"
    profile = profiles[name]
    return name, {
        "icon": int(profile.get("icon", 0)),
        "cloud": tuple(float(v) for v in (profile.get("cloud") or (0.0, 0.0))),
        "rain": tuple(float(v) for v in (profile.get("rain") or (0.0, 0.0))),
        "thunder": tuple(float(v) for v in (profile.get("thunder") or (0.0, 0.0))),
        "fog": tuple(float(v) for v in (profile.get("fog") or (0.0, 0.0))),
    }


def _daily(place: str, day: int, rules: dict) -> dict:
    """一天的整体天气：类型、气温偏移、风速基准、风向。"""
    base = _baselines().get(place) or [(15.0, 12.0)] * 24
    cfg = rules.get("daily") or {}
    rng = _rng(rules.get("seed", 0), place, "day", day)
    wtype, profile = _weather_pick(cfg, rng)
    wind_lo, wind_hi = cfg.get("wind_factor") or [0.5, 1.5]
    jitter = float(cfg.get("air_jitter", 3.0))
    wind_cfg = _wind_rules(place, rules)
    wind_base = None
    wind_band = None
    wind_factor = rng.uniform(float(wind_lo), float(wind_hi))
    if isinstance(wind_cfg, dict) and wind_cfg:
        # 有独立风速规则的地图（如挪威海）不再用抓包基线
        typical = wind_cfg.get("typical") or [4.0, 6.0]
        storm = wind_cfg.get("storm") or [12.0, 23.0]
        # strict_band：当天抽中的档位就是全天的小时风区间（正常日不越 7、
        # 特殊日不低于 8）。挪威海不启用，保持原来的抖动行为。
        strict = bool(wind_cfg.get("strict_band"))
        if wtype == "thunderstorm":
            # 雷雨天：下限 7 m/s，上限取该地图自己的风力上限
            # （普通图 15 m/s，挪威海 23 m/s）。
            thunder = cfg.get("thunder_wind") or {}
            lo = max(float((wind_cfg.get("range") or [0.0, 23.0])[0]),
                     float(thunder.get("min_mps", 7.0)) * 3.6)
            hi = min(float((wind_cfg.get("range") or [0.0, 23.0])[1]),
                     float(thunder.get("max_mps", 23.0)) * 3.6)
            if hi < lo:
                hi = lo
            wind_base = rng.uniform(lo, hi)
            wind_band = [lo, hi]
        elif rng.random() < float(wind_cfg.get("extreme_chance", 0.03)):
            wind_base = rng.uniform(float(storm[0]), float(storm[1]))
            if strict:
                wind_band = [float(storm[0]), float(storm[1])]
        else:
            wind_base = rng.uniform(float(typical[0]), float(typical[1]))
            if strict:
                wind_band = [float(typical[0]), float(typical[1])]
    return {
        "type": wtype,
        "icon": profile["icon"],
        "profile": profile,
        "air_offset": rng.uniform(-jitter, jitter),
        "wind_factor": wind_factor,
        "wind_base": wind_base,
        "wind_band": wind_band,
        "wind_dir": rng.randrange(9),
        "mean_air": sum(air for air, _w in base) / 24.0,
        "mean_wind": sum(wind for _a, wind in base) / 24.0,
    }


def _profile_value(profile: dict, key: str, rng: random.Random) -> float:
    lo, hi = profile.get(key) or (0.0, 0.0)
    if hi <= lo:
        return _clamp(lo)
    return _clamp(rng.uniform(lo, hi))


def _hourly(place: str, day: int, hour: int, rules: dict, daily: dict):
    """某小时的 (气温, 风速, 云量, 雨强, 雷暴强度, 雾强度)。"""
    base = _baselines().get(place) or [(15.0, 12.0)] * 24
    air0, wind0 = base[hour]
    cfg = rules.get("hourly") or {}
    rng = _rng(rules.get("seed", 0), place, "hour", day, hour)
    air = air0 + daily["air_offset"] + rng.uniform(
        -float(cfg.get("air_jitter", 1.5)), float(cfg.get("air_jitter", 1.5)))
    wind_cfg = _wind_rules(place, rules)
    if isinstance(wind_cfg, dict) and daily.get("wind_base") is not None:
        # 独立风速规则：以当天基准做小时抖动，clamp 到该图取值范围；
        # 有当天档位时再与档位取交集（正常日 ≤7、特殊日 ≥8 m/s）。
        lo, hi = (float(v) for v in (wind_cfg.get("range") or [0.0, 23.0]))
        band = daily.get("wind_band")
        if band:
            lo = max(lo, float(band[0]))
            hi = min(hi, float(band[1]))
        wind = daily["wind_base"] + rng.gauss(0.0, float(wind_cfg.get("jitter", 1.5)))
        wind = max(lo, min(hi, wind))
    else:
        wind = max(0.0, wind0 * daily["wind_factor"]
                   * rng.uniform(1 - float(cfg.get("wind_jitter", 0.2)),
                                 1 + float(cfg.get("wind_jitter", 0.2))))
    profile = daily.get("profile") or {}
    cloud = _profile_value(profile, "cloud", rng)
    rain = _profile_value(profile, "rain", rng)
    thunder = _profile_value(profile, "thunder", rng)
    fog = _profile_value(profile, "fog", rng)
    return air, wind, cloud, rain, thunder, fog


def _item_201(day: int, hour: int, air: float, cloud: float, rain: float,
              thunder: float, fog: float, wind: float, wind_dir: int,
              water: int) -> bytes:
    """DTO201：wire 顺序与 pbaadcaapog 字段顺序一致。

    第 6 个 float 是 ``cfejimakdcm``，客户端据此设置 thunderstorm 强度；
    第 9 个 float 是 ``ickhcdmdhih``，对应 preset 的 fog。两者发 0 时
    客户端视为“无”，只有雷雨档才写正数。
    """
    return (b"\x01" + struct.pack("<I", ITEM_TYPE)
            + struct.pack("<iifffffBfB", day, hour, air, cloud, rain, thunder,
                          wind, wind_dir, fog, water))


def _encode_plan(place: str, base_day: int, rules: dict) -> bytes:
    """今天/次日各 24 小时；客户端任意小时的查询都能命中。"""
    blocks: list[bytes] = []
    for day in (base_day, base_day + 1):
        daily = _daily(place, day, rules)
        water = water_state(place, day, rules)
        for hour in range(24):
            air, wind, cloud, rain, thunder, fog = _hourly(
                place, day, hour, rules, daily)
            blocks.append(_item_201(day, hour, air, cloud, rain, thunder, fog,
                                    wind, daily["wind_dir"], water))
    head = (b"\x01" + struct.pack("<I", PLAN_CREATE_TYPE)
            + b"\x03" + bytes([len(ARRAY_NAME)]) + ARRAY_NAME
            + struct.pack("<H", len(blocks)))
    return head + b"".join(blocks)


def _encode_forecast(place: str, base_day: int, rules: dict) -> bytes:
    """今天起 8 天的天气预报（DTO203 → DTO204）。

    第二列 ``fbmkojollkc`` 是 6 档天气图标（0..5），不是小时计划里的
    水温枚举；这里写天气档位对应的 icon。
    """
    rows: list[bytes] = []
    for index in range(FORECAST_DAYS):
        day = base_day + index
        daily = _daily(place, day, rules)
        water = water_state(place, day, rules)
        air = daily["mean_air"] + daily["air_offset"]
        if daily.get("wind_base") is not None:
            wind = daily["wind_base"]
        else:
            wind = max(0.0, daily["mean_wind"] * daily["wind_factor"])
        rows.append(b"\x01" + struct.pack("<I", FORECAST_TYPE)
                    + struct.pack("<iBffB", day, daily["icon"], air, wind, water))
    head = (b"\x01" + struct.pack("<I", 203)
            + b"\x03" + bytes([len(FORECAST_NAME)]) + FORECAST_NAME
            + struct.pack("<H", len(rows)))
    return head + b"".join(rows)


def _item_spans(items: list[dict]) -> list[tuple[int, int]]:
    """每个 DTO201 元素在 payload 中的 (start, end)。"""
    spans: list[tuple[int, int]] = []
    for item in items:
        offs = (item.get("fields") or {}).get("_off") or {}
        if not offs:
            raise dtomodel.DecodeError("天气计划元素缺少字段偏移")
        start = min(span[0] for span in offs.values()) - 5
        end = max(span[1] for span in offs.values())
        spans.append((start, end))
    return spans


def _refresh_legacy(payload: bytes, obj: dict, base_day: int) -> bytes:
    """enabled=false：保留模板天气并对齐计划和预报的游戏日。"""
    span = (obj.get("_off") or {}).get(PLAN_FIELD)
    if not span:
        return payload
    plan = obj.get(PLAN_FIELD) or {}
    items = ((plan.get("fields") or {}).get(PLAN_ITEMS) or {}).get("items") or []
    if not items:
        return payload
    spans = _item_spans(items)
    by_hour: dict[int, tuple[dict, tuple[int, int]]] = {}
    for item, span_item in zip(items, spans):
        hour = int((item.get("fields") or {}).get("haajpciicbp", -1))
        by_hour.setdefault(hour, (item, span_item))
    if len(by_hour) != 24:
        return payload
    blocks: list[bytes] = []
    for day in (base_day, base_day + 1):
        for hour in range(24):
            item, (start, end) = by_hour[hour]
            fields = item["fields"]
            raw = bytearray(payload[start:end])
            for name, value in (("beoopenpagb", day), ("haajpciicbp", hour)):
                field_span = (fields.get("_off") or {}).get(name)
                if field_span:
                    struct.pack_into("<i", raw, field_span[0] - start, int(value))
            blocks.append(bytes(raw))
    head = (b"\x01" + struct.pack("<I", int(plan["type"]))
            + b"\x03" + bytes([len(ARRAY_NAME)]) + ARRAY_NAME
            + struct.pack("<H", len(blocks)))
    patched = bytearray(payload)
    forecast = obj.get(FORECAST_FIELD) or {}
    forecast_items = (forecast.get("fields") or {}).get(FORECAST_ITEMS) or {}
    for index, item in enumerate(forecast_items.get("items", ())):
        offset = item["fields"]["_off"][FORECAST_DAY][0]
        struct.pack_into("<i", patched, offset, base_day + index)
    patched[span[0]:span[1]] = head + b"".join(blocks)
    return bytes(patched)


def refresh(payload: bytes, now: float | None = None) -> bytes:
    """按当前时间重写地图对象的 24 小时计划与 8 天预报。

    解析失败时原样返回：天气异常不应该让进图中断。
    """
    if len(payload) < 6 or payload[0] != 0x01:
        return payload
    if struct.unpack_from("<I", payload, 1)[0] != TYPE_MAP_OBJECT:
        return payload
    try:
        obj, _ = dtomodel.decode_body(_layouts(), TYPE_MAP_OBJECT, payload, 5)
        plan_span = (obj.get("_off") or {}).get(PLAN_FIELD)
        forecast_span = (obj.get("_off") or {}).get(FORECAST_FIELD)
        if not plan_span or not obj.get(PLAN_FIELD):
            return payload
        place = obj.get("nhjofmmmngl") or ""
        base_day = day_number(now)
        rules = _rules()
        if not rules.get("enabled", True):
            return _refresh_legacy(payload, obj, base_day)
        new_plan = _encode_plan(place, base_day, rules)
        new_forecast = _encode_forecast(place, base_day, rules) if forecast_span else None
    except Exception:  # noqa: BLE001 - 天气坏数据不阻断进图
        return payload

    # 从后往前替换，避免前面的长度变化影响后面的偏移。
    spans = [(start, end, data) for (start, end), data in
             ((plan_span, new_plan), (forecast_span, new_forecast)) if data]
    out = payload
    for start, end, data in sorted(spans, key=lambda row: row[0], reverse=True):
        out = out[:start] + data + out[end:]
    return out


def debug_info(place: str | None = None, now: float | None = None) -> dict:
    """调试端点用：天编号与指定地图未来 8 天的天气。"""
    rules = _rules()
    base = day_number(now)
    places = [place] if place else list(_baselines())
    rows = []
    for name in places:
        days = []
        for index in range(FORECAST_DAYS):
            day = base + index
            daily = _daily(name, day, rules)
            if daily.get("wind_base") is not None:
                wind = daily["wind_base"]
            else:
                wind = max(0.0, daily["mean_wind"] * daily["wind_factor"])
            days.append({
                "day": day,
                "type": daily["type"],
                "icon": daily["icon"],
                "air": round(daily["mean_air"] + daily["air_offset"], 1),
                "wind": round(wind, 1),
                "water": water_state(name, day, rules),
            })
        rows.append({"place": name, "days": days})
    return {"day": base, "enabled": bool(rules.get("enabled", True)), "places": rows}
