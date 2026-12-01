"""Server-owned catch XP from spreadsheet price, weight, rarity and fish grade.

The default formula is the operator's custom rule, not the RF4 production
formula. Its base uses the table's silver/kg before market or freshness factors.
Species whose theoretical fresh sale exceeds the configured threshold use a
reduced XP rate in every location, using the maximum possible sale across maps.
Old configs can still explicitly select the legacy local estimate. Premium,
equipment and Happy Hour bonuses remain controlled by server-owned settings.
"""
from __future__ import annotations

from bisect import bisect_right
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import json
from pathlib import Path

from rf4server import market


RULES_PATH = Path(__file__).resolve().parent.parent / "data" / "experience_rules.json"
MAX_TOTAL = (1 << 63) - 1
# Both the catch ledger and the profile's three XP fields use signed int64.
# No per-catch int32 XP is serialized; large fish must not be rejected at 2^31.
MAX_GAIN = MAX_TOTAL


def drink_cap() -> Decimal:
    """合法饮品倍率上限：封顶口数 × 配置里最高的单口百分比。

    规则来自 ``data/drink_xp_rules.json``（``drinkxp`` 按 mtime 热加载：
    默认 50 口、最高 30%/口 → 16 倍）。旧实现写死 3.5，会把
    12%/口 × 50 口（7.0 倍）这类合法组合判成超限，14/4 结算直接失败。
    """
    from rf4server import drinkxp
    config = drinkxp.rules()
    limit = int(config.get("max_portions", 50))
    # 总口数封顶 50 口，最坏情况全是单口加成最高的那款。
    top = max((Decimal(str(spec.get("percent_per_serving") or 0))
               for spec in (config.get("items") or {}).values()), default=Decimal(0))
    return Decimal(1) + top * limit / 100


def _number(value, name: str, *, positive: bool = False) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(name + " must be numeric")
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(name + " must be numeric") from None
    if not n.is_finite() or n < 0 or (positive and n == 0):
        raise ValueError(name + " must be finite and " + ("positive" if positive else "nonnegative"))
    return n


def _integer(value, name: str, *, minimum: int = 0, maximum: int = MAX_TOTAL) -> int:
    n = _number(value, name)
    if n != n.to_integral_value() or not minimum <= n <= maximum:
        raise ValueError(name + " is outside its integer range")
    return int(n)


def load_rules(path: str | Path | None = None) -> dict:
    """Load and validate server-owned rules. Invalid config fails visibly.

    ``level_threshold_scaling``（可选）按玩家口径把高等级段升级所需经验放大：
    ``{"after_level": 25, "factor": 10}`` 表示 26 级起每级增量 ×10，累积值
    同步重算；25 级及以前保持社区表原值。未配置时原样返回。
    ``catch_xp_multiplier``（可选，默认 1）是上鱼总经验倍率，作用于
    :func:`calculate` 的最终数值，不含技能进度加成。
    """
    with open(path or RULES_PATH, encoding="utf-8") as stream:
        rules = json.load(stream)
    validate_rules(rules)
    if _apply_level_scaling(rules):
        validate_rules(rules)
    return rules


def _apply_level_scaling(rules: dict) -> bool:
    """把 ``level_threshold_scaling`` 应用到等级表的每级增量上。

    返回是否发生了缩放。配置缺失或无效时抛错（不静默忽略），与其它配置
    字段一样“无效即报错”。缩放后的累积值四舍五入到整数，仍然严格递增。
    """
    scaling = rules.get("level_threshold_scaling")
    if scaling is None:
        return False
    after_level = _integer(scaling.get("after_level"),
                           "level_threshold_scaling.after_level", minimum=1)
    factor = _number(scaling.get("factor"), "level_threshold_scaling.factor",
                     positive=True)
    previous = Decimal(0)
    total = Decimal(0)
    scaled = []
    for row in rules["level_thresholds"]:
        original = Decimal(str(row["total_xp"]))
        delta = original - previous
        previous = original
        if row["level"] > after_level:
            delta *= factor
        total += delta
        scaled.append({**row, "total_xp": int(total.to_integral_value(rounding=ROUND_HALF_UP))})
    rules["level_thresholds"] = scaled
    return True


def validate_rules(rules: dict) -> None:
    if not isinstance(rules, dict) or rules.get("schema_version") != 1:
        raise ValueError("unsupported experience rules schema")
    mode = rules.get("mode", "legacy_estimate")
    if mode == "price_weight":
        price_rules = rules["price_xp"]
        if not isinstance(price_rules, dict):
            raise ValueError("price_xp must be an object")
        for key in ("ordinary_xp_per_silver", "rare_xp_per_silver",
                    "trophy_multiplier", "super_extra_multiplier"):
            _number(price_rules[key], "price_xp." + key, positive=True)
        rarities = price_rules["rare_rarities"]
        if (not isinstance(rarities, list) or not rarities
                or any(not isinstance(value, str) or not value for value in rarities)
                or len(set(rarities)) != len(rarities)):
            raise ValueError("price_xp.rare_rarities must contain distinct rarity names")
        if "high_value" in price_rules:
            high_value = price_rules["high_value"]
            if not isinstance(high_value, dict):
                raise ValueError("price_xp.high_value must be an object")
            for key in ("threshold_silver", "xp_per_silver"):
                _number(high_value.get(key), "price_xp.high_value." + key, positive=True)
    elif mode == "legacy_estimate":
        _number(rules["default_xp_per_kg"], "default_xp_per_kg", positive=True)
        for species, value in rules.get("species_xp_per_kg", {}).items():
            if not isinstance(species, str) or not species:
                raise ValueError("invalid species ID")
            _number(value, "species coefficient", positive=True)
        previous = -1
        for bracket in rules["weight_brackets"]:
            minimum = _integer(bracket["min_weight_g"], "min_weight_g")
            if minimum <= previous:
                raise ValueError("weight brackets must be strictly increasing")
            _number(bracket["multiplier"], "weight multiplier", positive=True)
            previous = minimum
        if not rules["weight_brackets"] or rules["weight_brackets"][0]["min_weight_g"] != 0:
            raise ValueError("weight brackets must start at zero")
    else:
        raise ValueError("unsupported experience formula mode")
    for group in ("method_multipliers", "equipment_multipliers"):
        for value in rules.get(group, {}).values():
            _number(value, group, positive=True)
    for key in ("premium_multiplier", "happy_hour_multiplier"):
        _number(rules[key], key, positive=True)
    # 上鱼经验总倍率：可选，默认 1；管理台/配置改这里即可整体调快慢。
    _number(rules.get("catch_xp_multiplier", 1), "catch_xp_multiplier", positive=True)
    scaling = rules.get("level_threshold_scaling")
    if scaling is not None:
        if not isinstance(scaling, dict):
            raise ValueError("level_threshold_scaling must be an object")
        _integer(scaling.get("after_level"), "level_threshold_scaling.after_level", minimum=1)
        _number(scaling.get("factor"), "level_threshold_scaling.factor", positive=True)
    levels = rules["level_thresholds"]
    if not levels or levels[0] != {"level": 1, "total_xp": 0}:
        raise ValueError("level thresholds must start at level 1 / zero XP")
    previous = -1
    for expected, row in enumerate(levels, start=1):
        if _integer(row["level"], "level", minimum=1) != expected:
            raise ValueError("level thresholds must be contiguous")
        total = _integer(row["total_xp"], "level XP")
        if total <= previous:
            raise ValueError("level thresholds must strictly increase")
        previous = total


def level_progress(total: int, current_level: int = 1, *, rules: dict | None = None) -> dict:
    rules = load_rules() if rules is None else rules
    total = _integer(total, "total XP")
    current_level = _integer(current_level, "current level", minimum=1)
    thresholds = rules["level_thresholds"]
    values = [row["total_xp"] for row in thresholds]
    earned_level = bisect_right(values, total)
    # Legacy saves and manually granted levels must never be demoted.
    level = max(current_level, earned_level)
    start = values[level - 1] if level <= len(values) else None
    target = values[level] if level < len(values) else None
    progress = (min(1.0, max(0.0, (total - start) / (target - start)))
                if start is not None and target is not None else None)
    return {"total": total, "level": level, "level_start": start,
            "next_level_xp": target, "progress": progress,
            "threshold_source": rules.get("threshold_source", "local_estimate")}


def _theoretical_species_price(species: str) -> tuple[Decimal | None, str | None]:
    """Highest fresh sale across all maps, limited to each row's maximum weight.

    Catch weights are whole grams. Consider the maximum and the last gram
    before every reachable tier boundary, so custom descending tariffs also
    cannot hide an expensive fish behind a cheaper final tier. Do not cache
    the classification: price and tariff edits must affect the next new catch.
    """
    highest_cents, highest_place = None, None
    for source_place, rows in market._load_prices().items():
        row = rows.get(species)
        if row is None or row.get("max_kg") is None:
            continue
        maximum_g = int(_number(row["max_kg"], "table max_kg", positive=True) * 1000)
        if maximum_g < 1:
            continue
        quote = market.quote_fish(source_place, species, maximum_g, use_market_snapshot=False)
        if quote["reason"] != "ok":
            raise ValueError("cannot calculate theoretical maximum fish price: " + quote["reason"])
        candidates = {maximum_g: quote}
        # Use effective market thresholds, including any per-map overrides.
        for key in ("valuable_kg", "large_kg", "trophy_kg", "super_kg"):
            threshold = quote["row"].get(key)
            if threshold is None:
                continue
            last_g = int((_number(threshold, key, positive=True) * 1000).to_integral_value(rounding=ROUND_CEILING)) - 1
            if 1 <= last_g < maximum_g:
                candidates[last_g] = market.quote_fish(
                    source_place, species, last_g, use_market_snapshot=False)
        for candidate in candidates.values():
            if candidate["reason"] != "ok":
                raise ValueError("cannot calculate theoretical maximum fish price: " + candidate["reason"])
            if highest_cents is None or candidate["price_cents"] > highest_cents:
                highest_cents, highest_place = candidate["price_cents"], source_place
    return (Decimal(highest_cents) / 100 if highest_cents is not None else None), highest_place


def _price_base(species: str, weight_g: int, place: str | None, rules: dict) -> dict:
    """Use raw table silver for XP; theoretical sale only selects the XP rate."""
    row, source_place = market.lookup_with_source(place, species)
    result = {"base": Decimal(0), "coefficient": Decimal(0),
              "grade_multiplier": Decimal(1), "grade": None,
              "price_per_kg": None, "price_basis_silver": "0", "rarity": None,
              "xp_per_silver": None, "reason": "unknown_species",
              "source_place": source_place,
              "location_fallback": source_place is not None and source_place != place,
              "high_value_species": False, "theoretical_max_price_silver": None,
              "theoretical_price_place": None}
    if row is None:
        return result
    result["rarity"] = row.get("rarity")
    if row.get("price_per_kg") in (None, ""):
        result["reason"] = "missing_price"
        return result
    per_kg = _number(row["price_per_kg"], "table price_per_kg")
    kg = Decimal(weight_g) / 1000
    grade = market.GRADE_UNDER
    previous = Decimal(0)
    for key, candidate in (("valuable_kg", market.GRADE_VALUABLE),
                           ("trophy_kg", market.GRADE_TROPHY),
                           ("super_kg", market.GRADE_SUPER)):
        if row.get(key) is None:
            continue
        threshold = _number(row[key], "table " + key, positive=True)
        if threshold < previous:
            raise ValueError("table weight thresholds must be ordered")
        previous = threshold
        if kg >= threshold:
            grade = candidate
    price_rules = rules["price_xp"]
    rare = row.get("rarity") in price_rules["rare_rarities"]
    rate_key = "rare_xp_per_silver" if rare else "ordinary_xp_per_silver"
    rate = _number(price_rules[rate_key], rate_key, positive=True)
    high_value = price_rules.get("high_value")
    if high_value is not None and per_kg > 0:
        maximum_price, maximum_place = _theoretical_species_price(species)
        if maximum_price is not None:
            qualifies = maximum_price > _number(high_value["threshold_silver"], "high-value threshold", positive=True)
            result.update(high_value_species=qualifies,
                          theoretical_max_price_silver=str(maximum_price),
                          theoretical_price_place=maximum_place)
            if qualifies:
                rate = _number(high_value["xp_per_silver"], "high-value XP rate", positive=True)
    grade_multiplier = Decimal(1)
    if grade >= market.GRADE_TROPHY:
        grade_multiplier *= _number(price_rules["trophy_multiplier"], "trophy multiplier", positive=True)
    if grade == market.GRADE_SUPER:
        grade_multiplier *= _number(price_rules["super_extra_multiplier"], "super extra multiplier", positive=True)
    basis = per_kg * kg
    result.update(base=basis * rate, coefficient=per_kg * rate,
                  grade_multiplier=grade_multiplier, grade=grade,
                  price_per_kg=str(per_kg), price_basis_silver=str(basis),
                  xp_per_silver=str(rate), reason="ok" if per_kg else "zero_price")
    return result


def calculate(species: str, weight_g: int, *, place: str | None = None,
              fishing_method: str | None = None,
              equipment_ids=(), premium: bool = False, happy_hour: bool = False,
              drink_multiplier: float = 1,
              rules: dict | None = None) -> dict:
    """Calculate XP from the catch's authoritative species, weight and place.

    Equipment IDs must be resolved from the server's equipped inventory. Only
    IDs in equipment_multipliers have an effect; duplicates apply once. This
    function is not a network API and must not receive client bonus claims.
    """
    rules = load_rules() if rules is None else rules
    validate_rules(rules)
    if not isinstance(species, str) or not species or len(species) > 128:
        raise ValueError("invalid species ID")
    weight_g = _integer(weight_g, "fish weight", minimum=1, maximum=2_147_483_647)
    mode = rules.get("mode", "legacy_estimate")
    weight_multiplier = Decimal(1)
    method_multiplier = Decimal(1)
    grade_multiplier = Decimal(1)
    price_details = {}
    if mode == "price_weight":
        price_details = _price_base(species, weight_g, place, rules)
        base = price_details.pop("base")
        coefficient = price_details.pop("coefficient")
        grade_multiplier = price_details.pop("grade_multiplier")
    else:
        coefficient = _number(rules.get("species_xp_per_kg", {}).get(
            species, rules["default_xp_per_kg"]), "XP coefficient", positive=True)
        for bracket in rules["weight_brackets"]:
            if weight_g >= bracket["min_weight_g"]:
                weight_multiplier = _number(bracket["multiplier"], "weight multiplier", positive=True)
        method_multiplier = _number(rules.get("method_multipliers", {}).get(
            fishing_method, 1), "method multiplier", positive=True)
        base = coefficient * Decimal(weight_g) / Decimal(1000)
    equipment = {}
    equipment_multiplier = Decimal(1)
    # 完整、去重后的装备快照也写进不可变经验账本。14/4 传入本次实际
    # 使用的唯一鱼竿（包括没有经验加成的手竿），排行榜据此区分竿型；
    # 只保存有加成的 equipment 字典会让无加成手竿永远进不了手竿榜。
    equipment_ids = sorted(set(equipment_ids))
    for item_id in equipment_ids:
        if item_id in rules.get("equipment_multipliers", {}):
            value = _number(rules["equipment_multipliers"][item_id], "equipment multiplier", positive=True)
            equipment[item_id] = float(value)
            equipment_multiplier *= value
    premium_multiplier = _number(rules["premium_multiplier"], "premium multiplier", positive=True) if premium else Decimal(1)
    happy_multiplier = _number(rules["happy_hour_multiplier"], "happy multiplier", positive=True) if happy_hour else Decimal(1)
    drink_factor = _number(drink_multiplier, "drink multiplier", positive=True)
    if not Decimal(1) <= drink_factor <= drink_cap():
        raise ValueError("drink multiplier exceeds configured serving cap")
    # 全局经验倍率：只放大上鱼经验，不参与技能进度（技能进度另按
    # premium/happy 计算，见 handlers 的 skill_multiplier）。
    catch_multiplier = _number(rules.get("catch_xp_multiplier", 1),
                               "catch_xp_multiplier", positive=True)
    amount = drink_factor * base * grade_multiplier * weight_multiplier * method_multiplier * equipment_multiplier * premium_multiplier * happy_multiplier * catch_multiplier
    # Unknown/zero table prices must remain zero rather than inventing XP.
    gain = max(0 if mode == "price_weight" else 1,
               int(amount.to_integral_value(rounding=ROUND_HALF_UP)))
    if gain > MAX_GAIN:
        raise ValueError("catch XP exceeds the supported protocol range")
    return {"xp": gain, "species": species, "weight_g": weight_g,
            "mode": mode, "place": place, **price_details,
            "base_xp": float(base), "xp_per_kg": float(coefficient),
            "grade_multiplier": float(grade_multiplier),
            "weight_multiplier": float(weight_multiplier),
            "fishing_method": fishing_method or "unknown",
            "method_multiplier": float(method_multiplier),
            "equipment": equipment, "equipment_ids": equipment_ids,
            "equipment_multiplier": float(equipment_multiplier),
            "premium_multiplier": float(premium_multiplier),
            "drink_multiplier": float(drink_factor),
            "happy_hour_multiplier": float(happy_multiplier),
            "catch_xp_multiplier": float(catch_multiplier),
            "formula_source": rules.get("formula_source", "local_estimate")}
