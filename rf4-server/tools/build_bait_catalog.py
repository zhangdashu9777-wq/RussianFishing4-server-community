# -*- coding: utf-8 -*-
"""把 F_DATA 里的鱼饵数据源编译成服务端可直接查询的静态目录。

数据源（全部为人工维护的 Excel/CSV，只读）：

* ``data/F_DATA/饵盘.xlsx`` —— 鱼种 → 鱼饵 / 路亚大系列（数量）/ 底钓味型 / 水层
* ``data/F_DATA/拟饵系列表.xlsx`` —— 大系列 → 小系列（family_id）→ 具体型号
* ``data/F_DATA/底钓饵系列与小系列.xlsx`` —— 味型/颜色 → 具体香煮/颗粒/人造玉米/Zig
* ``data/F_DATA/海钓饵.xlsx`` —— 海钓形式（柳叶亮片/八爪鱼/…）→ 系列 → 型号
* ``data/F_DATA/鱼类概率.xlsx`` —— 地图 → 鱼种目标占比 / 总咬口倍率
* ``baits.csv`` / ``lures.csv`` —— 客户端物品定义导出的中文名与 system_id

输出 ``data/bait_catalog.json``：只包含「鱼种能吃什么」的候选池和各类索引，
不含随机结果。7 天批次由 ``tools/build_bait_plan.py`` 在这个目录上抽样。

用法::

    python -X utf8 tools/build_bait_catalog.py
    python -X utf8 tools/build_bait_catalog.py --out data/bait_catalog.json
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import csv
import io
import json
import os
import re
import sys
import time

try:
    import openpyxl
except ImportError:  # 只有构建目录时需要 openpyxl，服务端运行时不依赖
    print("需要 openpyxl：pip install openpyxl", file=sys.stderr)
    raise

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
F_DATA = os.path.join(SERVER_ROOT, "data", "F_DATA")
DEFAULT_OUT = os.path.join(SERVER_ROOT, "data", "bait_catalog.json")

# 特殊地图：森林湖（教程）与惩戒池塘（惩罚图）。用户 2026-11-14 口径：
# 这两张图**不限制**——不看饵、不看水层、不看海图作动，按概率表直接出鱼。
# （它们的鱼种表里混有竹刀鱼/皱鳃鲨/姥鲨等海图鱼，不能按海图规则处理。）
UNRESTRICTED_PLACES = frozenset({"level_tutorial", "level_ban"})

# 饵盘里的写法与 baits.csv / 底钓表不完全一致的历史别名。
BAIT_ALIASES = {
    "列宁格勒普通蚯蚓": "列宁格勒通普通蚯蚓",
    "浮游幼虫": "蜉蝣幼虫",
    "一束水藻": "一束藻类",
}
FLAVOUR_ALIASES = {
    "桑葚": "桑椹",
    "柑橘": "柑桔",
    "鳌虾": "螯虾",
}

# 饵盘第 4 列的「海：」写在第一个分项上，后续分项同样属于海钓形式。
SEA_PREFIX = "海："

# 水层写法：
#   ``1.2/底深1``    淡水：浮钓深度 >= 1.2m、底钓水深 >= 1m
#   ``50-500``       海图：水深 50~500m
#   ``30-500底层运动`` 海图：水深 30~500m 且需要底层运动状态
FRESH_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*底深\s*(\d+(?:\.\d+)?)\s*$")
SEA_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*(底层运动)?\s*$")
GROUP_RE = re.compile(r"^(海：)?\s*(.+?)\s*[（(]\s*(\d+)\s*[)）]\s*$")


def _split(text) -> list[str]:
    return [part.strip() for part in re.split(r"[、,，]", str(text or "")) if part.strip()]


def _read_csv(path: str) -> list[dict]:
    with io.open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _sheet_rows(wb, name: str) -> list[tuple]:
    return list(wb[name].iter_rows(values_only=True))


def _norm_name(text) -> str:
    return str(text or "").strip()


def build_baits_csv(server_root: str) -> dict:
    """baits.csv：中文名 → system_id 列表（同名多品牌/多规格全部保留）。"""
    by_name: dict[str, list[str]] = collections.defaultdict(list)
    index: dict[str, dict] = {}
    for row in _read_csv(os.path.join(server_root, "baits.csv")):
        sid = _norm_name(row.get("system_id"))
        name = _norm_name(row.get("name_zh"))
        if not sid:
            continue
        if name:
            by_name[name].append(sid)
        index[sid] = {
            "name_zh": name,
            "family_id": _norm_name(row.get("family_id")),
            "system_prefix": _norm_name(row.get("system_prefix")),
            "category": _norm_name(row.get("category")),
        }
    return {"by_name": {k: sorted(set(v)) for k, v in by_name.items()},
            "index": index}


def build_lures_csv(server_root: str) -> dict:
    """lures.csv：system_id → family_id / 大系列候选（用于玩家手持拟饵反查）。"""
    index: dict[str, dict] = {}
    for row in _read_csv(os.path.join(server_root, "lures.csv")):
        sid = _norm_name(row.get("system_id"))
        if not sid:
            continue
        index[sid] = {
            "name_zh": _norm_name(row.get("name_zh")),
            "family_id": _norm_name(row.get("family_id")),
            "system_prefix": _norm_name(row.get("system_prefix")),
        }
    return {"index": index}


def build_lure_families(wb) -> tuple[dict, dict]:
    """拟饵系列表：大系列 → 小系列（family_id）→ 型号 system_id。"""
    small = _sheet_rows(wb, "小系列")
    header = [str(c or "").strip() for c in small[0]]
    col = {name: i for i, name in enumerate(header)}
    models = _sheet_rows(wb, "全部型号")
    mheader = [str(c or "").strip() for c in models[0]]
    mcol = {name: i for i, name in enumerate(mheader)}

    ids_by_family: dict[str, list[str]] = collections.defaultdict(list)
    for row in models[1:]:
        if not row:
            continue
        family = _norm_name(row[mcol.get("family_id", 2)])
        sid = _norm_name(row[mcol.get("system_id", 3)])
        if family and sid:
            ids_by_family[family].append(sid)

    families: dict[str, list[dict]] = collections.defaultdict(list)
    family_index: dict[str, dict] = {}
    for row in small[1:]:
        if not row:
            continue
        group = _norm_name(row[col.get("大系列", 0)])
        name = _norm_name(row[col.get("小系列", 1)])
        fid = _norm_name(row[col.get("family_id", 2)])
        if not group or not fid or group == "合计":
            continue
        try:
            in_store = int(row[col.get("官服在售数", 7)] or 0)
        except (TypeError, ValueError):
            in_store = 0
        try:
            model_count = int(row[col.get("型号数", 3)] or 0)
        except (TypeError, ValueError):
            model_count = 0
        entry = {
            "group": group,
            "family_id": fid,
            "name": name or fid,
            "system_ids": sorted(set(ids_by_family.get(fid, []))),
            "model_count": model_count,
            "in_store": in_store,
        }
        families[group].append(entry)
        family_index.setdefault(fid, entry)
    for group in families:
        families[group].sort(key=lambda e: (-e["in_store"], e["family_id"]))
    return dict(families), family_index


def build_sea_families(wb) -> tuple[dict, dict]:
    """海钓饵表：形式 → 系列（family_id）→ 型号 system_id。"""
    rows = _sheet_rows(wb, "海钓饵总表")
    header = [str(c or "").strip() for c in rows[0]]
    col = {name: i for i, name in enumerate(header)}
    i_cat = col.get("类别", 1)
    i_form = col.get("形式", 2)
    i_name = col.get("系列名", 4)
    i_fid = col.get("系列 ID", 5)
    i_sid = col.get("商品 ID", 8)
    i_price = col.get("价格类型", 13)

    grouped: dict[str, dict[str, dict]] = collections.defaultdict(dict)
    for row in rows[1:]:
        if not row:
            continue
        if _norm_name(row[i_cat]) != "拟饵":
            continue        # 海钓鱼饵（死鱼/鱼片/海饵）走 baits.csv 的 name 匹配
        form = _norm_name(row[i_form])
        fid = _norm_name(row[i_fid])
        sid = _norm_name(row[i_sid])
        if not form or not fid or not sid:
            continue
        entry = grouped[form].setdefault(fid, {
            "form": form, "family_id": fid, "name": _norm_name(row[i_name]) or fid,
            "system_ids": [], "price_kinds": set(),
        })
        entry["system_ids"].append(sid)
        entry["price_kinds"].add(_norm_name(row[i_price]))

    families: dict[str, list[dict]] = {}
    index: dict[str, dict] = {}
    for form, by_fid in grouped.items():
        out = []
        for entry in by_fid.values():
            kinds = entry.pop("price_kinds")
            entry["system_ids"] = sorted(set(entry["system_ids"]))
            entry["sellable"] = bool(kinds - {"无报价", ""})
            out.append(entry)
            index.setdefault(entry["family_id"], entry)
        out.sort(key=lambda e: (not e["sellable"], e["family_id"]))
        families[form] = out
    return families, index


def build_flavours(wb) -> tuple[dict, dict]:
    """底钓饵表：味型/颜色 → 具体饵；以及 system_id → (系列, 味型)。"""
    rows = _sheet_rows(wb, "明细")
    header = [str(c or "").strip() for c in rows[0]]
    col = {name: i for i, name in enumerate(header)}
    i_series = col.get("系列", 0)
    i_flavour = col.get("小系列", 1)
    i_sid = col.get("system_id", 5)

    by_flavour: dict[str, dict] = {}
    by_item: dict[str, dict] = {}
    for row in rows[1:]:
        if not row:
            continue
        series = _norm_name(row[i_series])
        flavour = _norm_name(row[i_flavour])
        sid = _norm_name(row[i_sid])
        if not series or not flavour or not sid:
            continue
        entry = by_flavour.setdefault(flavour, {"name": flavour, "series": {}, "items": []})
        entry["series"].setdefault(series, []).append(sid)
        entry["items"].append({"system_id": sid, "series": series})
        by_item[sid] = {"name": flavour, "series": series}

    out = {}
    for flavour, entry in by_flavour.items():
        ids = sorted({item["system_id"] for item in entry["items"]})
        out[flavour] = {
            "name": flavour,
            "series": sorted(entry["series"]),
            "items": sorted({(item["system_id"], item["series"]) for item in entry["items"]}),
            "system_ids": ids,
        }
    # 元组不能直接进 JSON，转成列表。
    for entry in out.values():
        entry["items"] = [{"system_id": sid, "series": series}
                          for sid, series in entry["items"]]
    return out, by_item


def build_plate(wb, baits_by_name: dict, flavour_index: dict,
                sea_families: dict) -> dict:
    """饵盘：鱼种 → 可吃的鱼饵 / 路亚大系列 / 味型 / 水层。"""
    rows = _sheet_rows(wb, "Sheet1")
    fish: dict[str, dict] = {}
    warnings: list[dict] = []

    for row in rows[1:]:
        if not row:
            continue
        label = _norm_name(row[0])
        sid = _norm_name(row[1])
        if not sid:
            continue
        water_raw = _norm_name(row[5])
        fresh = FRESH_RE.match(water_raw)
        sea = SEA_RE.match(water_raw)
        if fresh:
            water = {"kind": "fresh",
                     "surface_m": float(fresh.group(1)),
                     "bottom_m": float(fresh.group(2))}
        elif sea:
            water = {"kind": "sea",
                     "min_m": float(sea.group(1)),
                     "max_m": float(sea.group(2)),
                     "bottom_motion": bool(sea.group(3))}
        else:
            warnings.append({"fish": sid, "kind": "water", "value": water_raw})
            water = {"kind": "unknown", "raw": water_raw}

        name_cn, _, name_en = label.partition("/")
        baits = []
        for name in _split(row[2]):
            name = BAIT_ALIASES.get(name, name)
            ids = baits_by_name.get(name)
            if not ids:
                warnings.append({"fish": sid, "kind": "bait", "value": name})
                continue
            baits.append({"name": name, "system_ids": ids})

        groups = []
        raw_groups = _split(row[3])
        sea_row = any(part.startswith(SEA_PREFIX) for part in raw_groups) or water["kind"] == "sea"
        for part in raw_groups:
            match = GROUP_RE.match(part)
            if not match:
                warnings.append({"fish": sid, "kind": "group", "value": part})
                continue
            name = match.group(2).strip()
            count = int(match.group(3))
            groups.append({"name": name, "count": count,
                           "sea": sea_row or bool(match.group(1))})

        flavours = []
        for name in _split(row[4]):
            name = FLAVOUR_ALIASES.get(name, name)
            entry = flavour_index.get(name)
            if not entry:
                warnings.append({"fish": sid, "kind": "flavour", "value": name})
                continue
            flavours.append({"name": name, "system_ids": entry["system_ids"]})

        fish[sid] = {
            "name_cn": name_cn.strip(),
            "name_en": name_en.strip(),
            "water": water,
            "water_raw": water_raw,
            "baits": baits,
            "lure_groups": groups,
            "flavours": flavours,
            "sea": water["kind"] == "sea",
        }
    return {"fish": fish, "warnings": warnings}


def build_probabilities(wb, fish_index: dict) -> tuple[dict, dict]:
    """鱼类概率表：地图中文名 → {鱼种: 权重}。

    权重 = 目标占比 × 总咬口倍率（用户口径 2026-11-14）。
    """
    by_name = {entry["name_cn"]: sid for sid, entry in fish_index.items()
               if entry.get("name_cn")}
    out: dict[str, dict] = {}
    warnings: list[dict] = []
    for sheet in wb.sheetnames:
        place_rows = _sheet_rows(wb, sheet)
        table: dict[str, dict] = {}
        for row in place_rows[1:]:
            if not row or not row[0]:
                continue
            label = _norm_name(row[0])
            name_cn = label.split("/")[0].strip()
            sid = by_name.get(name_cn)
            if not sid:
                warnings.append({"sheet": sheet, "kind": "species", "value": label})
                continue
            try:
                ratio = float(row[1] or 0)
            except (TypeError, ValueError):
                ratio = 0.0
            try:
                multi = float(row[2] or 1)
            except (TypeError, ValueError):
                multi = 1.0
            table[sid] = {"ratio": ratio, "mult": multi,
                          "weight": ratio * multi, "name_cn": name_cn}
        out[sheet] = table
    return out, {"warnings": warnings, "by_name": by_name}


def build_maps(server_root: str, probability: dict,
               plate: dict) -> dict:
    """地图 key → 中文名 / 概率表 / 鱼种池。"""
    path = os.path.join(F_DATA, "map_fish_manual.json")
    try:
        with open(path, encoding="utf-8") as fh:
            manual = json.load(fh)
    except (OSError, ValueError):
        manual = {}
    out = {}
    for place, info in manual.items():
        name_cn = _norm_name(info.get("name_cn"))
        ids = [str(f.get("id")) for f in (info.get("fish") or []) if f.get("id")]
        table = probability.get(name_cn) or {}
        missing = [sid for sid in ids if sid not in table]
        # 海图判定不能只看「有没有一条海图鱼」：森林湖的鱼种表混进了竹刀鱼
        # （s_saurus）、惩戒池塘混进皱鳃鲨/姥鲨，按 any() 会把整张淡水图判成
        # 海图，普通手竿/底竿全部空口。这里要求海图鱼种占多数（挪威海 100%，
        # 森林湖 20%、惩戒池塘 50% 都不算）。
        sea_count = sum(1 for sid in ids if (plate.get(sid) or {}).get("sea"))
        is_sea = bool(ids) and sea_count * 2 > len(ids)
        out[place] = {
            "name_cn": name_cn,
            "name_en": _norm_name(info.get("name_en")),
            "fish": sorted(set(ids)),
            "probability": table,
            "probability_missing": sorted(missing),
            "sea_fish_count": sea_count,
            "is_sea": is_sea,
            "unrestricted": place in UNRESTRICTED_PLACES,
        }
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="编译鱼饵静态目录")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--server-root", default=SERVER_ROOT)
    args = parser.parse_args(argv)

    root = os.path.abspath(args.server_root)
    fdata = os.path.join(root, "data", "F_DATA")
    baits = build_baits_csv(root)
    lures = build_lures_csv(root)

    wb_lure = openpyxl.load_workbook(os.path.join(fdata, "拟饵系列表.xlsx"),
                                     read_only=True, data_only=True)
    lure_families, lure_family_index = build_lure_families(wb_lure)
    wb_lure.close()

    wb_sea = openpyxl.load_workbook(os.path.join(fdata, "海钓饵.xlsx"),
                                    read_only=True, data_only=True)
    sea_families, sea_family_index = build_sea_families(wb_sea)
    wb_sea.close()

    wb_floor = openpyxl.load_workbook(
        os.path.join(fdata, "底钓饵系列与小系列.xlsx"),
        read_only=True, data_only=True)
    flavours, flavour_by_item = build_flavours(wb_floor)
    wb_floor.close()

    wb_plate = openpyxl.load_workbook(os.path.join(fdata, "饵盘.xlsx"),
                                      read_only=True, data_only=True)
    plate = build_plate(wb_plate, baits["by_name"], flavours, sea_families)
    wb_plate.close()

    wb_prob = openpyxl.load_workbook(os.path.join(fdata, "鱼类概率.xlsx"),
                                     read_only=True, data_only=True)
    probability, probability_meta = build_probabilities(wb_prob, plate["fish"])
    wb_prob.close()

    maps = build_maps(root, probability, plate["fish"])

    # 玩家手持拟饵反查表：lures.csv 的 family_id 若无型号归属，再从海钓表补。
    lure_index = {}
    for sid, row in lures["index"].items():
        fid = row["family_id"]
        group = (lure_family_index.get(fid) or {}).get("group")
        form = (sea_family_index.get(fid) or {}).get("form")
        lure_index[sid] = {"name_zh": row["name_zh"], "family_id": fid,
                           "group": group, "form": form}
    # 拟饵系列表里的型号（自制拟饵等）也可能不在 lures.csv 里。
    for group, entries in lure_families.items():
        for entry in entries:
            for sid in entry["system_ids"]:
                lure_index.setdefault(sid, {"name_zh": "", "family_id": entry["family_id"],
                                            "group": group, "form": None})

    content = {
        "fish": plate["fish"],
        "lure_families": lure_families,
        "sea_families": sea_families,
        "flavours": flavours,
        "maps": maps,
    }
    content_hash = hashlib.sha1(
        json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    catalog = {
        "version": 1,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "content_hash": content_hash,
        "sources": {
            "plate": "data/F_DATA/饵盘.xlsx",
            "lures": "data/F_DATA/拟饵系列表.xlsx",
            "floor": "data/F_DATA/底钓饵系列与小系列.xlsx",
            "sea": "data/F_DATA/海钓饵.xlsx",
            "probability": "data/F_DATA/鱼类概率.xlsx",
        },
        "fish": plate["fish"],
        "warnings": plate["warnings"],
        "lure_families": lure_families,
        "sea_families": sea_families,
        "flavours": flavours,
        "flavour_by_item": flavour_by_item,
        "baits_by_name": baits["by_name"],
        "bait_items": baits["index"],
        "lure_items": lure_index,
        "maps": maps,
        "probability_warnings": probability_meta["warnings"],
    }
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(catalog, fh, ensure_ascii=False, indent=1)

    print("写出 %s（%.1f KB）" % (out, os.path.getsize(out) / 1024.0))
    print("鱼种 %d、拟饵大系列 %d、海钓形式 %d、味型 %d、地图 %d"
          % (len(catalog["fish"]), len(lure_families), len(sea_families),
             len(flavours), len(maps)))
    if catalog["warnings"]:
        kinds = collections.Counter(w["kind"] for w in catalog["warnings"])
        print("饵盘警告：", dict(kinds))
        for warn in catalog["warnings"][:15]:
            print("  ", warn)
    if catalog["probability_warnings"]:
        print("概率表未匹配 %d 条（前 10）：" % len(catalog["probability_warnings"]))
        for warn in catalog["probability_warnings"][:10]:
            print("  ", warn)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
