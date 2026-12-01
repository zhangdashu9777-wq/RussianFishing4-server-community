"""鱼市（fmarket）价格计算与协议拼装。

协议全部来自官服抓包 + 客户端反汇编（不是猜的）：

**请求**（`packets.log` 实测，typed args 去掉 `03 03 "524"` 头之后）::

    20/1  02 00 14 <len> <marketId> 06 <u16 n> <16B guid>×n 00   # asks & sell
    20/2  同 20/1
    20/3  01 00 14 <len> <marketId> 00
    20/4  03 00 14 <len> <marketId> 0c <16B> 06 <u16 n> <16B>×n 00

`marketId` 是场景里 ``FishMarket.marketID``（``fmarket_01`` /
``level_004_fishmarket`` …），**不是**地图 key；地图要按账号当前所在图或
鱼自己的 ``corf.place`` 取。

**响应**（容器名 + 元素；元素 = ``01 <u32 网络类型> <body>``）::

    20/1 → 03 03 "111" <u16 n> [01 2e010000 <guid> <i64 分> <u8 bool>]×n
    20/2 → 03 03 "112" <u16 n> [01 2f010000 <guid> <i64 分> <u8 结果码>]×n
    20/3 → 03 03 "110" <u16 n> [01 2d010000 <guid> <str8 地图> <i64 FILETIME>
                                <u8 bool> <str8 鱼种> <u8 档> <f32 重量>
                                <i32 数量> <i64 价格>]×n
    20/4 → 01 2c010000 <i64> <u8>          # 单个 300 对象，没有容器头

依据：

* 302/303/301/300 的字段顺序由客户端写入函数反汇编确认
  （301 = ``0x508c50``：Guid → string → i64 → bool → string → u8 →
  f32 → i32 → i64）；
* ``RUIMarketTrayWidget.OnInvalidate`` 把选中条目里 **302 的 +0x18
  (int64) 直接求和**写进 ``m_cost``、元素个数写进 ``m_count`` —— 所以
  302 的 int64 就是**这条鱼的最终卖价**；
* ``oeejfloiadc.fiddlpcepbj.ilknihnkeho(hhkmahplcpj[])``（20/2 的回调）
  只累加 ``[+0x28]==0`` 的条目，所以 **303 的 u8 = 0 表示卖出成功**，
  非 0 表示这条鱼失败；
* 20/1 官服样本 ``...<guid> 0500000000000000 00``、20/2 样本
  ``...<guid> 0c00000000000000 00``。金额单位是**分**（与钱包 2/3 一致）：
  实测卖 6000 银币的鱼若下发 6000，客户端界面显示 60（`RUIMarketTrayWidget`
  的 ``0x18081b360`` 把 int64 当分拆成元/角分），所以拼包时 ×100。

``price_cents`` 是游戏结算入口，以 Decimal 算到分；``price_silver``
仅保留旧脚本的整数银币口径。官方手册确认地点、鱼种、体重档位影响价格，
并规定超过 24 个真实小时的鱼腐败降价，但未公开完整价格表或折扣比例。

``data/fish_economy_rules.json`` 支持逐地图/鱼种/体重档每公斤价格覆盖，
覆盖值是完整档位单价，不再次叠加稀有倍率。默认档位价来自用户鱼种体重表，
未达标/达标/星/蓝分别按基价的 0.4/1.5/2.5/4.5 倍计算，跨线替换。
物种稀有倍率已计入生成档位价。缺项使用 ``fish_prices.json`` 和配置兜底；
这些自定义数值、腐败折扣与表内达标线不是已验证官服公式。
large 档位只有显式配置阈值才启用。
规则表和价格表均按文件修改时间热加载，来源随报价返回。
"""

from __future__ import annotations

import json
import os
import struct
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
PRICES_PATH = os.path.join(DATA_DIR, "fish_prices.json")
RULES_PATH = os.path.join(DATA_DIR, "fish_economy_rules.json")

# ---- 响应容器名（客户端按名字选反序列化器） ----
# 20/1、20/2、20/3 都返回数组（客户端回调是 Action<T[]>），实测容器名
# 分别是 "111"/"112"/"110"。20/4 的回调是 Action<nkppcppknfe>（单对象），
# 所以响应**不套容器**，直接 `01 2c010000 <body>`。
CONTAINER_PRICE = "111"     # 302[]
CONTAINER_SOLD = "112"      # 303[]
CONTAINER_LISTINGS = "110"  # 301[]

TYPE_PRICE = 302
TYPE_SOLD = 303
TYPE_LISTING = 301
TYPE_BUY = 300

# 倍率（用户口径，2026-11-01 确认）
# 达标 1.5 / 未达标 0.4 / 星鱼 2.5 / 蓝冠 4.5 / 稀有 3 / 罕见 4
VALUABLE_MULT = 1.5
UNDER_VALUABLE_MULT = 0.4
TROPHY_MULT = 2.5
SUPER_TROPHY_MULT = 4.5
RARITY_MULT = {"稀有": 3.0, "罕见": 4.0}

# 303 的结果码：客户端只把 0 计入“成功”，其余自己忽略。
SELL_OK = 0
SELL_NOT_FOUND = 1   # 服务端没有这条鱼的记录
SELL_NO_PRICE = 2    # 鱼种不在本图价目表里

# 300（咖啡厅交付 20/4）的结果码：0 = 成功，其余客户端按失败处理。
CAFE_OK = 0
CAFE_NO_OFFER = 1    # 订单不存在 / 没有地图映射
CAFE_EXPIRED = 2     # 订单已过期
CAFE_BAD_FISH = 3    # 鱼不符（种类/重量/数量/不在鱼护）

_cache: dict = {"mtime": None, "places": {}}
_rules_cache: dict = {"stamp": None, "rules": None}
_TIERS = ("under", "valuable", "large", "trophy", "super")
_THRESHOLD_KEYS = ("valuable_kg", "large_kg", "trophy_kg", "super_kg")
_MAX_CENTS = (1 << 63) - 1


# ---------------------------------------------------------------- 数据表


def _load_prices() -> dict[str, dict[str, dict]]:
    """按 mtime 热加载价目表；文件缺失时返回空表（价格一律算 0）。"""
    try:
        mtime = os.path.getmtime(PRICES_PATH)
    except OSError:
        return {}
    if _cache["mtime"] == mtime:
        return _cache["places"]
    with open(PRICES_PATH, encoding="utf-8") as fh:
        raw = json.load(fh)
    places = raw.get("places") or {}
    _cache["places"] = places
    _cache["mtime"] = mtime
    return places


def lookup_with_source(place: str | None, system_id: str | None) -> tuple[dict | None, str | None]:
    """返回价目行及实际来源地图，保留未知水域的同鱼种回退兼容。"""
    if not system_id:
        return None, None
    places = _load_prices()
    if place:
        row = (places.get(place) or {}).get(system_id)
        if row is not None:
            return row, place
    for source_place, rows in places.items():
        row = rows.get(system_id)
        if row is not None:
            return row, source_place
    return None, None


def lookup(place: str | None, system_id: str | None) -> dict | None:
    """兼容入口：按地图、鱼种取价目；地图缺失时退回其他地图同一鱼种。

    回退不代表官方各地同价；需要展示来源的调用方使用 lookup_with_source。
    """
    return lookup_with_source(place, system_id)[0]


def price_silver(place: str | None, system_id: str | None,
                 weight_g: int | float) -> tuple[int, dict | None]:
    """旧脚本兼容入口（本地旧倍率、整数银币）；生产结算用 price_cents。"""
    row = lookup(place, system_id)
    if row is None:
        return 0, None
    kg = max(0.0, float(weight_g) / 1000.0)
    value = kg * float(row.get("price_per_kg") or 0)
    mult = 1.0
    valuable = row.get("valuable_kg")
    if valuable:
        # 旧本地配置：达标 1.5 / 未达标 0.4
        mult *= VALUABLE_MULT if kg >= float(valuable) else UNDER_VALUABLE_MULT
    super_kg = row.get("super_kg")
    trophy_kg = row.get("trophy_kg")
    if super_kg and kg >= float(super_kg):
        mult *= SUPER_TROPHY_MULT          # 蓝冠取代星鱼，不叠加
    elif trophy_kg and kg >= float(trophy_kg):
        mult *= TROPHY_MULT
    mult *= RARITY_MULT.get(row.get("rarity") or "", 1.0)
    silver = int(round(value * mult))
    return (silver if silver > 0 else 1), row


# --------------------------------------------------------- 分币报价规则


def _decimal(value, name: str, *, positive: bool = False) -> Decimal:
    """配置/存档数值必须有限；避免 NaN、负价及 bool 被视为数字。"""
    try:
        if isinstance(value, bool):
            raise ValueError(name)
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{name} must be a finite non-negative number") from None
    if (not result.is_finite() or result < 0 or result > _MAX_CENTS
            or (positive and result == 0)):
        raise ValueError(f"{name} must be a finite {'positive' if positive else 'non-negative'} number within int64 range")
    return result


def _validate_thresholds(row: dict, name: str) -> None:
    previous = Decimal(0)
    for key in _THRESHOLD_KEYS:
        if row.get(key) is None:
            continue
        value = _decimal(row[key], f"{name}.{key}", positive=True)
        if value < previous:
            raise ValueError(f"{name}: weight thresholds must be ordered")
        previous = value


def validate_economy_rules(raw: dict) -> dict:
    """校验规则，不修正错误配置；只有完整校验通过后才替换热加载缓存。"""
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ValueError("fish economy rules require schema_version 1")
    for key in ("freshness", "fallback", "places"):
        if not isinstance(raw.get(key), dict):
            raise ValueError(f"fish economy rules require {key} object")
    fresh = raw["freshness"]
    _decimal(fresh.get("after_hours"), "freshness.after_hours", positive=True)
    if _decimal(fresh.get("spoiled_multiplier"), "freshness.spoiled_multiplier") > 1:
        raise ValueError("freshness.spoiled_multiplier must be between 0 and 1")
    fallback = raw["fallback"]
    if not isinstance(fallback.get("allow_other_location"), bool):
        raise ValueError("fallback.allow_other_location must be boolean")
    factors = fallback.get("multipliers")
    rarity = fallback.get("rarity_multipliers")
    if not isinstance(factors, dict) or not isinstance(rarity, dict):
        raise ValueError("fallback requires multipliers and rarity_multipliers objects")
    for tier in _TIERS:
        _decimal(factors.get(tier), f"fallback.multipliers.{tier}")
    for name, value in rarity.items():
        _decimal(value, f"fallback.rarity_multipliers.{name}")
    minimum = fallback.get("minimum_cents")
    if type(minimum) is not int or minimum < 0 or minimum > _MAX_CENTS:
        raise ValueError("fallback.minimum_cents must be a non-negative int64")
    for place, species in raw["places"].items():
        if not isinstance(place, str) or not place or not isinstance(species, dict):
            raise ValueError("places must contain named location objects")
        for sid, tariff in species.items():
            path = f"places.{place}.{sid}"
            if not isinstance(sid, str) or not sid or not isinstance(tariff, dict):
                raise ValueError(f"{path} must be a fish tariff object")
            thresholds = tariff.get("thresholds", {})
            if not isinstance(thresholds, dict) or set(thresholds) - set(_THRESHOLD_KEYS):
                raise ValueError(f"{path}.thresholds contains unknown keys")
            _validate_thresholds(thresholds, path)
            rates = tariff.get("silver_per_kg", {})
            if not isinstance(rates, dict) or set(rates) - set(_TIERS):
                raise ValueError(f"{path}.silver_per_kg contains unknown tiers")
            for tier, amount in rates.items():
                _decimal(amount, f"{path}.silver_per_kg.{tier}")
            minimum = tariff.get("minimum_cents", 0)
            if type(minimum) is not int or minimum < 0 or minimum > _MAX_CENTS:
                raise ValueError(f"{path}.minimum_cents must be a non-negative int64")
            provenance = tariff.get("provenance")
            if not isinstance(provenance, dict) or not provenance.get("source"):
                raise ValueError(f"{path}.provenance.source is required")
            if provenance.get("kind") not in ("local_estimate", "observation", "official", "user_spreadsheet"):
                raise ValueError(f"{path}.provenance.kind must identify the evidence")
    snapshot = raw.get("market_snapshot")
    if snapshot is not None:
        if not isinstance(snapshot, dict) or not snapshot.get("source"):
            raise ValueError("market_snapshot.source is required")
        for sid, thresholds in snapshot["thresholds"].items():
            if set(thresholds) != set(_THRESHOLD_KEYS):
                raise ValueError(f"market_snapshot.{sid}: incomplete thresholds")
            _validate_thresholds(thresholds, f"market_snapshot.{sid}")
        for place, species in snapshot["rates"].items():
            for sid, rates in species.items():
                if sid not in snapshot["thresholds"] or set(rates) - set(_TIERS[1:]):
                    raise ValueError(f"market_snapshot.{place}.{sid}: unknown fish or tier")
                for tier, rate in rates.items():
                    _decimal(rate, f"market_snapshot.{place}.{sid}.{tier}")
    return raw


def _load_rules() -> dict:
    # Include path and nanosecond mtime to support replacement files and tests.
    stat = os.stat(RULES_PATH)
    stamp = (os.path.abspath(RULES_PATH), stat.st_mtime_ns, stat.st_size)
    if _rules_cache.get("stamp") == stamp:
        return _rules_cache["rules"]
    with open(RULES_PATH, encoding="utf-8") as fh:
        rules = validate_economy_rules(json.load(fh))
    _rules_cache.update(stamp=stamp, rules=rules)
    return rules


def _spoiled(caught_at, now, rules: dict) -> bool:
    # Unknown legacy timestamps remain unknown, rather than expiring at epoch 0.
    # This is a compatibility policy, not an official grace period.
    if caught_at is None:
        return False
    try:
        caught = _decimal(caught_at, "caught_at", positive=True)
        current = _decimal(time.time() if now is None else now, "now")
    except ValueError:
        return False
    return current - caught > _decimal(rules["freshness"]["after_hours"], "after_hours") * 3600


def is_spoiled(caught_at, now=None) -> bool:
    """Unix 秒时间戳超过规则中的真实时长才腐败；默认严格大于 24 小时。"""
    return _spoiled(caught_at, now, _load_rules())


def quote_fish(place: str | None, system_id: str | None,
               weight_g: int | float, *, caught_at=None, now=None,
               use_market_snapshot: bool = True) -> dict:
    """含出处的报价。silver_per_kg 覆盖值为完整档位价，不叠加任何稀有倍率。

    五个可配置价格档与客户端 1..4 的体型枚举无关；large 无阈值时不启用。
    旧表未提供真实 large 阈值，不由 trophy/固定系数推导。
    """
    rules = _load_rules()
    try:
        _decimal(caught_at, "caught_at", positive=True)
        freshness_known = True
    except ValueError:
        freshness_known = False
    result = {"price_cents": 0, "row": None, "tier": None,
              "requested_place": place, "source_place": None,
              "is_spoiled": _spoiled(caught_at, now, rules),
              "freshness_known": freshness_known,
              "freshness_multiplier": "1", "estimated": True,
              "provenance": None, "reason": "unknown_species"}
    if not system_id:
        return result
    places = _load_prices()
    row = (places.get(place) or {}).get(system_id)
    source_place = place if row is not None else None
    tariff = (rules["places"].get(place) or {}).get(system_id, {})
    snapshot = rules.get("market_snapshot", {}) if use_market_snapshot else {}
    observed_rates = snapshot.get("rates", {}).get(place, {}).get(system_id, {})
    observed_thresholds = snapshot.get("thresholds", {}).get(system_id, {})
    if row is None and rules["fallback"]["allow_other_location"]:
        for other_place, species in places.items():
            if system_id in species:
                row, source_place = species[system_id], other_place
                break
    if row is None and not (tariff or observed_rates):
        return result
    row = dict(row or {})
    thresholds = {**tariff.get("thresholds", {}), **observed_thresholds}
    if observed_thresholds and "large" not in observed_rates:
        thresholds["large_kg"] = tariff.get("thresholds", {}).get("large_kg")
    row.update(thresholds)
    _validate_thresholds(row, f"{place}/{system_id}")
    thresholds_estimated = any(row.get(key) is not None
                               and key not in thresholds
                               for key in _THRESHOLD_KEYS)
    result.update(row=row, source_place=source_place,
                  thresholds_estimated=thresholds_estimated)
    try:
        kg = _decimal(weight_g, "weight_g", positive=True) / 1000
    except ValueError:
        result["reason"] = "invalid_weight"
        return result
    tier = "under"
    for threshold, name in zip(_THRESHOLD_KEYS, _TIERS[1:]):
        if row.get(threshold) is not None and kg >= _decimal(row[threshold], threshold):
            tier = name
    result["tier"] = tier
    rates = tariff.get("silver_per_kg", {})
    if tier in observed_rates:
        per_kg = _decimal(observed_rates[tier], "silver_per_kg")
        result.update(source_place=place, estimated=True,
                      provenance={"kind": "observation", "source": snapshot.get(
                          "species_sources", {}).get(system_id, snapshot["source"])})
    elif tier in rates:
        per_kg = _decimal(rates[tier], "silver_per_kg")
        result.update(source_place=place, provenance=dict(tariff["provenance"]),
                      estimated=thresholds_estimated or tariff["provenance"]["kind"] == "local_estimate")
    else:
        fallback = rules["fallback"]
        per_kg = _decimal(row.get("price_per_kg", 0), "price_per_kg")
        per_kg *= _decimal(fallback["multipliers"][tier], "tier multiplier")
        per_kg *= _decimal(fallback["rarity_multipliers"].get(row.get("rarity"), 1),
                           "rarity multiplier")
        result["provenance"] = {"kind": "local_estimate",
                                "source": "fish_prices.json + fish_economy_rules.json fallback"}
    fresh = rules["freshness"]
    factor = _decimal(fresh["spoiled_multiplier"], "spoiled_multiplier") if result["is_spoiled"] else Decimal(1)
    result["freshness_multiplier"] = str(factor)
    if result["is_spoiled"]:
        result["estimated"] = True  # no official numerical spoiled multiplier available
    amount = kg * per_kg * factor * 100
    if amount > _MAX_CENTS:
        result["reason"] = "price_overflow"
        return result
    cents = int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if amount > 0 and tier not in observed_rates:
        minimum = tariff.get("minimum_cents", 0) if tier in rates else rules["fallback"]["minimum_cents"]
        cents = max(minimum, cents)
    result.update(price_cents=cents, reason="ok", silver_per_kg=str(per_kg))
    return result


def price_cents(place: str | None, system_id: str | None,
                weight_g: int | float, *, caught_at=None, now=None) -> tuple[int, dict | None]:
    """最终鱼价（分）及价目行，供鱼市报价和原子卖鱼事务共同使用。"""
    quote = quote_fish(place, system_id, weight_g, caught_at=caught_at, now=now)
    return quote["price_cents"], quote["row"]


# ---------------------------------------------------------------- 请求解析


def parse_request(args: bytes) -> tuple[str, list[bytes]]:
    """解析 20/x 的 typed args：``<n> <flag> (14 str | 06 guid[] | 0c guid)* 00``。

    返回 (marketId, 鱼 guid 列表)。
    """
    market = ""
    guids: list[bytes] = []
    if len(args) < 2:
        return market, guids
    n = args[0]
    pos = 2
    for _ in range(n):
        if pos >= len(args):
            return "", []
        tag = args[pos]
        pos += 1
        if tag == 0x14:                      # str8
            if pos >= len(args):
                return "", []
            ln = args[pos]
            pos += 1
            if pos + ln > len(args):
                return "", []
            market = bytes(args[pos:pos + ln]).decode("utf-8", "replace")
            pos += ln
        elif tag == 0x06:                    # guid[]
            if pos + 2 > len(args):
                return "", []
            cnt = struct.unpack_from("<H", args, pos)[0]
            pos += 2
            if pos + 16 * cnt > len(args):
                return "", []
            for _ in range(cnt):
                if pos + 16 > len(args):
                    break
                guids.append(bytes(args[pos:pos + 16]))
                pos += 16
        elif tag == 0x0C:                    # 单个 guid
            if pos + 16 > len(args):
                return "", []
            guids.append(bytes(args[pos:pos + 16]))
            pos += 16
        else:
            return "", []
    if args[pos:] not in (b"\x00", b"\x00\x00"):
        return "", []
    return market, guids


# ---------------------------------------------------------------- 响应拼装


def _container(name: str, elements: list[bytes]) -> bytes:
    raw = name.encode("ascii")
    return (b"\x03" + bytes([len(raw)]) + raw
            + struct.pack("<H", len(elements)) + b"".join(elements))


def _element(type_id: int, body: bytes) -> bytes:
    return b"\x01" + struct.pack("<I", type_id) + body


def price_reply(rows: list[tuple[bytes, int, bool]], *, cents: bool = False) -> bytes:
    """20/1：每条鱼一个 302（guid, 金额, bool）。

    金额按**分**下发:客户端 ``RUIMarketTrayWidget.OnInvalidate`` 用
    ``0x18081b360`` 格式化总价,该函数把 int64 当"分"拆成 元.角分;实测
    默认输入仍为旧整数银币；生产调用 cents=True，直接下发分币数。
    """
    elements = [
        _element(TYPE_PRICE, guid + struct.pack("<q", int(silver) * (1 if cents else 100))
                 + (b"\x01" if flagged else b"\x00"))
        for guid, silver, flagged in rows
    ]
    return _container(CONTAINER_PRICE, elements)


def sold_reply(rows: list[tuple[bytes, int, int]], *, cents: bool = False) -> bytes:
    """20/2：每条鱼一个 303（guid, 金额, 结果码）。金额单位同上（分）。"""
    elements = [
        _element(TYPE_SOLD, guid + struct.pack("<q", int(silver) * (1 if cents else 100))
                 + bytes([int(code) & 0xFF]))
        for guid, silver, code in rows
    ]
    return _container(CONTAINER_SOLD, elements)


def listing_element(guid: bytes, place: str, created: float, species: str,
                    grade: int, weight_kg: float, count: int,
                    total_silver: int, flag: bool = False) -> bytes:
    """301 市场挂单元素（20/3）。

    ``created`` 用 Windows FILETIME（1601-01-01 起的 100ns）；官服样本
    ``0x01dd647e76b30667`` 正好等于 2026-10-31 的 FILETIME。
    """
    filetime = int((created + 11644473600) * 10_000_000)
    raw_place = place.encode("utf-8")
    raw_species = (species or "").encode("utf-8")
    body = (guid
            + bytes([len(raw_place)]) + raw_place
            + struct.pack("<q", filetime)
            + (b"\x01" if flag else b"\x00")
            + bytes([len(raw_species)]) + raw_species
            + bytes([int(grade) & 0xFF])
            + struct.pack("<f", float(weight_kg))
            + struct.pack("<i", int(count))
            + struct.pack("<q", int(total_silver)))
    return _element(TYPE_LISTING, body)


def listings_reply(entries: list[bytes]) -> bytes:
    """20/3：市场挂单列表（目前没有玩家挂单系统，默认空数组）。"""
    return _container(CONTAINER_LISTINGS, entries)


def buy_reply(silver: int = 0, code: int = 1) -> bytes:
    """20/4：单个 300 对象（i64 金额 + u8 结果码），**没有容器头**。

    客户端注册的回调是 ``Action<nkppcppknfe>``（`bbpmdcodcee.ggopjkgknin`
    的签名），而 20/1/20/2/20/3 注册的都是 ``Action<T[]>``。也就是说
    20/4 的响应是一个裸的「带类型值」对象，不是 ``"109"`` 容器。
    2026-11-01 之前套了容器（`"109"` 是按「类型−191」猜的），客户端会
    抛 ``InvalidCastException: Unable to cast object of type
    'nkppcppknfe' to type 'nkppcppknfe'`` 并弹「发生内部错误」。
    """
    return _element(TYPE_BUY, struct.pack("<q", int(silver))
                    + bytes([int(code) & 0xFF]))


def now_filetime() -> int:
    return int((time.time() + 11644473600) * 10_000_000)


# ------------------------------------------------------- 鱼对象上的两个标签

# `lmeocpochih.bnldkolamai`（+0x9c）鱼种罕见性：0 常见 / 1 罕见 / 2 极其罕见
RARITY_CODE = {"稀有": 1, "罕见": 2}
# `lmeocpochih.hcgnofefffh`（+0xd0）稀有鱼等级：1 未达标 / 2 达标 /
# 3 稀有鱼 / 4 超级稀有鱼
GRADE_UNDER = 1
GRADE_VALUABLE = 2
GRADE_TROPHY = 3
GRADE_SUPER = 4


def rarity_code(place: str | None, system_id: str | None) -> int | None:
    """按鱼种表给 `bnldkolamai`：稀有→1、罕见→2、普通→0。

    不在表里返回 None（调用方回退到配置值/母版字节）。
    """
    row = lookup(place, system_id)
    if row is None:
        return None
    return RARITY_CODE.get(row.get("rarity") or "", 0)


def grade_code(place: str | None, system_id: str | None,
               weight_g: int | float) -> int | None:
    """按阈值给客户端体型（1~4）；large 价格档不新增协议枚举值。"""
    row = lookup(place, system_id)
    tariff = (_load_rules()["places"].get(place) or {}).get(system_id, {})
    if row is None and not tariff:
        return None
    row = dict(row or {})
    row.update(tariff.get("thresholds", {}))
    _validate_thresholds(row, f"{place}/{system_id}")
    kg = max(0.0, float(weight_g) / 1000.0)
    super_kg = row.get("super_kg")
    trophy_kg = row.get("trophy_kg")
    valuable = row.get("valuable_kg")
    if super_kg and kg >= float(super_kg):
        return GRADE_SUPER
    if trophy_kg and kg >= float(trophy_kg):
        return GRADE_TROPHY
    if valuable and kg >= float(valuable):
        return GRADE_VALUABLE
    return GRADE_UNDER
