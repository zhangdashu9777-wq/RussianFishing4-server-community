"""严格编译用户鱼种体重表，生成基础鱼价和逐地图完整单价规则。

第九列为银币/公斤。所有有效行必须能导入；重复键、空价或未知地图会
中止且不写输出。表格是用户指定的自定义数据，不是已验证的官服数据。
纯编译函数只依赖标准库；实际读取 XLSX 需要 openpyxl，始终关闭工作簿。

用法: python tools/build_fish_prices.py [--tariff-mode tiered|retain|flat]
tiered 使用用户指定的单一档位倍率；retain 保留当前 fallback 倍率；flat 直接使用表格单价。
"""
from __future__ import annotations

import argparse
import copy
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
F_DATA = ROOT / "data" / "F_DATA"
XLSX = F_DATA / "鱼种体重表.xlsx"
MANUAL = F_DATA / "map_fish_manual.json"
OUT = ROOT / "data" / "fish_prices.json"
RULES_OUT = ROOT / "data" / "fish_economy_rules.json"
SOURCE = "data/F_DATA/鱼种体重表.xlsx"
SHEET = "鱼种体重表"
HEADERS = ("地图", "鱼种", "达标体重(kg)", "星鱼体重(kg)", "蓝冠体重(kg)",
           "最大重量(kg)", "稀有标注", "鱼种ID", "鱼价(银币)每公斤")
RARITIES = ("稀有", "罕见")
TIERS = ("under", "valuable", "large", "trophy", "super")
TIER_MULTIPLIERS = dict(zip(TIERS, (0.4, 1.5, 1.5, 2.5, 4.5)))
WEIGHT_KEYS = ("valuable_kg", "trophy_kg", "super_kg", "max_kg")


def name_map_from_manual(manual: dict) -> dict[str, str]:
    """中文地图名 → level key；歧义地图名必须显式修复。"""
    out: dict[str, str] = {}
    for key, info in manual.items():
        name = str((info or {}).get("name_cn") or "").strip()
        if not name:
            raise ValueError(f"{key}: 地图缺少 name_cn")
        if name in out:
            raise ValueError(f"重复地图名 {name}: {out[name]} / {key}")
        out[name] = key
    return out


def load_name_map() -> dict[str, str]:
    with MANUAL.open(encoding="utf-8") as fh:
        return name_map_from_manual(json.load(fh))


def _number(value, label: str, *, positive=False) -> float:
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError(f"{label} 缺失或不是有效数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} 不是有效数字") from None
    if not math.isfinite(number) or number < 0 or (positive and number == 0):
        raise ValueError(f"{label} 必须是有限{'正' if positive else '非负'}数")
    return number


def compile_prices(rows, name_map: dict[str, str], *, source=SOURCE, sheet=SHEET) -> dict:
    """编译从第 2 行开始的工作表值；保留原始 Excel 行号并拒绝丢行。"""
    places: dict[str, dict[str, dict]] = {}
    errors: list[str] = []
    for row_number, row in enumerate(rows, start=2):
        if not row or all(value is None or value == "" for value in row):
            continue
        try:
            if len(row) != len(HEADERS):
                raise ValueError(f"需要 {len(HEADERS)} 列，实际 {len(row)} 列")
            map_cn, fish_name, valuable, trophy, super_, maximum, rarity, sid, price = row
            map_cn = str(map_cn or "").strip()
            place = name_map.get(map_cn)
            if place is None:
                raise ValueError(f"地图 {map_cn!r} 没有对应 level key")
            sid = str(sid or "").strip()
            if not sid:
                raise ValueError("缺鱼种 ID")
            if sid in places.get(place, {}):
                previous = places[place][sid]["provenance"]["source_row"]
                raise ValueError(f"重复地图/鱼种 {place}/{sid}，前一条在第 {previous} 行")
            if not str(fish_name or "").strip():
                raise ValueError(f"{place}/{sid} 缺鱼种名称")
            weights = [_number(v, k, positive=True) for v, k in
                       zip((valuable, trophy, super_, maximum), WEIGHT_KEYS)]
            # A sentinel blue threshold may exceed the maximum (e.g. Ladoga
            # sturgeon: blue 9999.999 kg, maximum 176.6 kg). Preserve the sheet.
            if weights[:3] != sorted(weights[:3]):
                raise ValueError(f"{place}/{sid} 体重阈值必须按达标、星鱼、蓝冠递增")
            price_kg = _number(price, "单价(银币)每公斤")
            rarity_value = str(rarity or "").strip() or None
            if rarity_value is not None and rarity_value not in RARITIES:
                raise ValueError(f"{place}/{sid} 未知稀有标注 {rarity_value!r}")
            names = str(fish_name).split("/", 1)
            places.setdefault(place, {})[sid] = {
                "name_cn": names[0].strip(),
                "name_en": names[1].strip() if len(names) > 1 else "",
                **dict(zip(WEIGHT_KEYS, weights)),
                "rarity": rarity_value,
                "price_per_kg": price_kg,
                "provenance": {"kind": "user_spreadsheet", "source": source,
                               "sheet": sheet, "source_row": row_number},
            }
        except ValueError as exc:
            errors.append(f"第 {row_number} 行: {exc}")
    if errors:
        raise ValueError("鱼价表校验失败，未生成输出：\n" + "\n".join(errors))
    if not places:
        raise ValueError("鱼价表没有数据行")
    return {
        "_meta": {
            "source": source,
            "map_mapping": "data/F_DATA/map_fish_manual.json",
            "sheet": sheet,
            "status": "user_spreadsheet; custom prices, not verified official market data",
            "threshold_note": "沿用用户表体重阈值；旧表 valuable_kg 由 trophy_kg / 13 推导，未经官服验证",
            "note": "体重单位 kg；price_per_kg 单位银币/公斤；rarity: null/稀有/罕见；每条保留源行号",
            "places": len(places),
            "species": sum(len(species) for species in places.values()),
        },
        "places": places,
    }


def compile_economy_rules(prices: dict, existing: dict, *, tariff_mode="tiered") -> dict:
    """生成完整档位价目；保留新鲜度与未配置地点的兼容规则。"""
    if tariff_mode not in ("tiered", "retain", "flat"):
        raise ValueError("tariff_mode must be tiered, retain or flat")
    result = copy.deepcopy(existing)
    if tariff_mode == "tiered":
        # Each threshold selects a replacement multiplier, never an additional
        # factor on top of the valuable (1.5) tier.
        result["fallback"]["multipliers"] = dict(TIER_MULTIPLIERS)
    result["places"] = {}
    for place, species in prices["places"].items():
        result["places"][place] = {}
        for sid, row in species.items():
            base = Decimal(str(row["price_per_kg"]))
            rarity = Decimal(str(existing["fallback"]["rarity_multipliers"].get(row["rarity"], 1)))
            rates = {
                tier: float(base if tariff_mode == "flat" else
                            base * Decimal(str(result["fallback"]["multipliers"][tier])) * rarity)
                for tier in TIERS
            }
            result["places"][place][sid] = {
                "thresholds": {"valuable_kg": row["valuable_kg"], "large_kg": None,
                               "trophy_kg": row["trophy_kg"], "super_kg": row["super_kg"]},
                "silver_per_kg": rates,
                "minimum_cents": existing["fallback"]["minimum_cents"],
                "provenance": copy.deepcopy(row["provenance"]),
            }
    meta = result.setdefault("_meta", {})
    meta["status"] = "user spreadsheet tariffs; official general freshness mechanism with local spoiled discount"
    meta["price_source"] = copy.deepcopy(prices["_meta"])
    meta["tariff_mode"] = tariff_mode
    meta["pricing_note"] = (
        "用户表每公斤单价直接乘实际重量；所有体重档使用同一表格单价，不叠加档位、稀有估价倍率"
        if tariff_mode == "flat" else
        "用户表每公斤单价乘当前档位倍率（未达标0.4、达标1.5、星2.5、蓝4.5）和独立稀有倍率；跨线替换档位，星蓝不再叠乘达标1.5"
        if tariff_mode == "tiered" else
        "用户表每公斤单价乘原有档位、稀有倍率，展开为完整单价；结算不得再叠加这些倍率")
    meta["unverified"] = [
        "The user spreadsheet defines custom prices and thresholds, not verified official market values; valuable_kg was derived from trophy_kg / 13 in the original sheet.",
        "Fallback multipliers apply only when a location/species lacks a complete tariff; they and the 0.5 spoiled multiplier remain local tuning values.",
        "No large/chat threshold is invented; large_kg is explicitly null for spreadsheet tariffs.",
    ]
    meta.setdefault("tariff_format", {})["provenance"] = (
        "kind: user_spreadsheet/observation/local_estimate/official; source: URL or file; "
        "user_spreadsheet includes sheet and source_row")
    return result


def read_workbook(path=XLSX):
    # Import only for actual XLSX reads, so compile functions/tests need no dependency.
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True, read_only=True)
    try:
        if SHEET not in wb.sheetnames:
            raise ValueError(f"工作簿缺少 {SHEET!r} 工作表")
        rows = wb[SHEET].iter_rows(values_only=True)
        header = tuple(next(rows, ()))
        if header != HEADERS:
            raise ValueError(f"工作表列标题不匹配: {header!r}")
        return list(rows)
    finally:
        wb.close()


def _write_json(path: Path, value: dict, *, indent: int):
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=indent, allow_nan=False)
            fh.write("\n")
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tariff-mode", choices=("tiered", "retain", "flat"), default="tiered")
    args = parser.parse_args(argv)
    try:
        prices = compile_prices(read_workbook(), load_name_map())
        with RULES_OUT.open(encoding="utf-8") as fh:
            rules = compile_economy_rules(prices, json.load(fh), tariff_mode=args.tariff_mode)
        # Validate every row before replacing either generated document.
        sys.path.insert(0, str(ROOT))
        from rf4server.market import validate_economy_rules
        validate_economy_rules(rules)
        _write_json(OUT, prices, indent=1)
        _write_json(RULES_OUT, rules, indent=2)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"写入鱼价与完整价目: {prices['_meta']['places']} 张地图 / "
          f"{prices['_meta']['species']} 条鱼种价目；保留新鲜度规则")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
