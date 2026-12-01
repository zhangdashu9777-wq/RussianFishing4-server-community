"""把客户端物品定义表里的鱼饵（类别 27）与拟饵（类别 17）整理成 CSV。

数据来源（全部来自逆向，不猜协议字段）：

* `data/item_defs_full.json` —— 客户端静态物品定义表 `jjpjbijlcgl`
  （`tools/dump_item_defs_full.py` 从运行中的客户端内存导出）：
  +0x18 定义下标、+0x1c short、+0x20 品牌、+0x28 int、+0x2c 物品类型枚举
  （`bapnijnooje`）、+0x30 int、+0x40 显示名 key、+0x48 物品类别、
  +0x50 systemId、+0x58 家族。
* `gj/loc/{zh_CN,en_US,ru_RU}.txt` —— 客户端本地化表（resources.assets 的
  TextAsset 导出版）：`items[systemId]` 给名称/描述，`brands[brandId]` 给
  品牌/家族名称与描述（家族描述里含目标鱼说明）。
* `data/store_items.json` —— 官服商店抓包，给真实售价。
* `data/lure_hooks.json` —— 拟饵出厂三本钩（定义 +0x88 默认组件数组）。

输出（写到 rf4-server 根目录，UTF-8 with BOM，Excel 直接打开）：
    baits.csv  鱼饵，类别 27
    lures.csv  拟饵，类别 17

用法：
    python tools/build_bait_lure_csv.py
"""

from __future__ import annotations

import csv
import json
import os
import re
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GAME_ROOT = os.path.dirname(ROOT)
DATA = os.path.join(ROOT, "data")
LOC = os.path.join(GAME_ROOT, "gj", "loc")

OUT_BAITS = os.path.join(ROOT, "baits.csv")
OUT_LURES = os.path.join(ROOT, "lures.csv")

COLUMNS = [
    "category",          # 拟饵 / 鱼饵
    "class_id",          # 客户端物品类别（17=拟饵，27=鱼饵，定义 +0x48）
    "def_index",         # 客户端定义表下标（定义 +0x18）
    "system_id",         # 客户端 systemId（定义 +0x50，本地化 items key）
    "name_key",          # 显示名 key（定义 +0x40，空则回退 systemId）
    "name_zh",
    "name_en",
    "name_ru",
    "hidden",            # 本地化表 hidden
    "brand_id",          # 品牌（定义 +0x20）
    "brand_zh",
    "family_id",         # 家族（定义 +0x58）
    "family_zh",
    "family_desc_zh",    # 家族描述（含适用鱼种）
    "system_prefix",     # systemId 分类前缀，例如 jerkbaits / spoon / bait
    "weight_g",          # 出厂重量（克）：拟饵 +0x90、鱼饵 +0x94
    "length_mm",         # 出厂长度（毫米）：拟饵 +0x94(厘米)×10、鱼饵 +0x74
    "price_kind",        # silver = 银币可买，gold_only = 银币占位 10000 只能金币买，none = 无报价
    "store_price_silver",
    "store_price_gold",
    "store_id",
    "in_store",
    "hooks",             # 拟饵出厂钩 systemId，用 | 分隔
    "type_enum_0x2c",    # bapnijnooje 枚举原值
    "def_i1c",           # 定义 +0x1c（short，同族变体序号；0 = 无）
    "def_i28",           # 定义 +0x28
    "def_i30",           # 定义 +0x30
    "description_zh",    # 物品描述
]


def load_loc() -> tuple[dict, dict]:
    items: dict[str, dict] = {}
    for lang, out in (("zh_CN", "zh"), ("en_US", "en"), ("ru_RU", "ru")):
        path = os.path.join(LOC, f"{lang}.txt")
        raw = json.loads(open(path, encoding="utf-8-sig").read())
        for sid, val in (raw.get("items") or {}).items():
            rec = items.setdefault(sid, {})
            rec[f"name_{out}"] = (val or {}).get("name") or ""
            rec[f"desc_{out}"] = (val or {}).get("description") or ""
            rec["hidden"] = bool((val or {}).get("hidden"))
    brands: dict[str, dict] = {}
    for lang in ("zh_CN", "en_US"):
        raw = json.loads(open(os.path.join(LOC, f"{lang}.txt"), encoding="utf-8-sig").read())
        for bid, val in (raw.get("brands") or {}).items():
            rec = brands.setdefault(bid, {})
            rec.setdefault("name", (val or {}).get("name") or "")
            for fam in (val or {}).get("itemFamilies") or []:
                fid = fam.get("systemId")
                if not fid:
                    continue
                frec = rec.setdefault("families", {}).setdefault(fid, {})
                frec.setdefault("name", fam.get("name") or "")
                frec.setdefault("desc", fam.get("description") or "")
    return items, brands


def load_store() -> dict[str, tuple[str, int, int, str]]:
    """systemId -> (price_kind, 银币价, 金币价, 店 id)。

    抓包表里大量商品在某一家的银币价是 10000（占位值，实际表示「这家店
    不按银币卖」：或者只能金币购买，或者该店没上架）。同一商品两家店
    12804/14074 价格一致，所以优先取非 10000 的银币报价。
    """
    raw = json.load(open(os.path.join(DATA, "store_items.json"), encoding="utf-8"))
    rows: dict[str, list[tuple[int, int, str]]] = {}
    for shop, items in (raw.get("stores") or {}).items():
        for row in items:
            rows.setdefault(row[0], []).append((int(row[1]), int(row[2]), shop))
    out: dict[str, tuple[str, int, int, str]] = {}
    for sid, quotes in rows.items():
        silver = [q for q in quotes if 0 < q[0] < 10000]
        if silver:
            s, g, shop = silver[0]
            out[sid] = ("silver", s, g, shop)
            continue
        gold = [q for q in quotes if q[1] > 0]
        if gold:
            s, g, shop = gold[0]
            out[sid] = ("gold_only", s, g, shop)
        else:
            s, g, shop = quotes[0]
            out[sid] = ("none", s, g, shop)
    return out


def prefix_of(sid: str) -> str:
    m = re.match(r"^([A-Za-z][A-Za-z_]*?)(?=[_\d])", sid or "")
    return m.group(1) if m else (sid or "")


# 类别专用字段（定义对象子类，`ext` 槽从 +0x60 开始）。
# 拟饵：+0x90 = 重量(g)，+0x94 = 长度(cm)。
# 鱼饵：+0x74 = 长度(mm)，+0x94 = 重量(g)。
# 依据：同系列不同规格交叉验证（Storfisk m25_300/m25_600 同长不同重、
# xl38-500/xl38-900 同长不同重、Pilker "1000" 名称对 992g 等）。
WEIGHT_OFF = {17: 0x90, 27: 0x94}
LENGTH_OFF = {17: 0x94, 27: 0x74}
LENGTH_SCALE = {17: 10.0, 27: 1.0}  # 拟饵字段是厘米，统一换算成毫米


def ext_float(ext: list[str], off: int) -> float | None:
    idx = (off - 0x60) // 8
    if not ext or idx >= len(ext):
        return None
    q = int(ext[idx], 16)
    bits = (q >> (32 * (((off - 0x60) % 8) // 4))) & 0xFFFFFFFF
    return struct.unpack("<f", struct.pack("<I", bits))[0]


def main() -> None:
    full = json.load(open(os.path.join(DATA, "item_defs_full.json"), encoding="utf-8"))["items"]
    items_loc, brands = load_loc()
    store = load_store()
    hooks = json.load(open(os.path.join(DATA, "lure_hooks.json"), encoding="utf-8"))["items"]

    rows: dict[int, list[dict]] = {17: [], 27: []}
    for defi, d in enumerate(full):
        if not d or d["iclass"] not in rows:
            continue
        sid = d["s50"]
        loc = items_loc.get(sid, {})
        brand = brands.get(d["brand20"] or "", {})
        fam = (brand.get("families") or {}).get(d["s58"] or "", {})
        price = store.get(sid)
        cls = d["iclass"]
        w = ext_float(d.get("ext") or [], WEIGHT_OFF[cls])
        ln = ext_float(d.get("ext") or [], LENGTH_OFF[cls])
        weight_g = f"{w:.2f}".rstrip("0").rstrip(".") if w and 0 < w < 100000 else ""
        length_mm = (f"{ln * LENGTH_SCALE[cls]:.1f}".rstrip("0").rstrip(".")
                     if ln and 0 < ln < 100000 else "")
        rows[d["iclass"]].append({
            "category": "拟饵" if d["iclass"] == 17 else "鱼饵",
            "class_id": d["iclass"],
            "def_index": defi,
            "system_id": sid,
            "name_key": d["s40"] or sid,
            "name_zh": loc.get("name_zh") or "",
            "name_en": loc.get("name_en") or "",
            "name_ru": loc.get("name_ru") or "",
            "hidden": "1" if loc.get("hidden") else "0",
            "brand_id": d["brand20"] or "",
            "brand_zh": brand.get("name") or "",
            "family_id": d["s58"] or "",
            "family_zh": fam.get("name") or "",
            "family_desc_zh": fam.get("desc") or "",
            "system_prefix": prefix_of(sid),
            "weight_g": weight_g,
            "length_mm": length_mm,
            "price_kind": price[0] if price else "none",
            "store_price_silver": price[1] if price else "",
            "store_price_gold": price[2] if price else "",
            "store_id": price[3] if price else "",
            "in_store": "1" if price else "0",
            "hooks": "|".join(hooks.get(sid, [])),
            "type_enum_0x2c": hex(d["i2c"]),
            "def_i1c": d["i1c"],
            "def_i28": d["i28"],
            "def_i30": d["i30"],
            "description_zh": loc.get("desc_zh") or "",
        })

    for cls, path in ((27, OUT_BAITS), (17, OUT_LURES)):
        data = sorted(rows[cls], key=lambda r: r["def_index"])
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            w.writerows(data)
        print(f"写入 {path}：{len(data)} 行")

    # 规律摘要（控制台输出，便于核对）
    for cls, name in ((27, "鱼饵"), (17, "拟饵")):
        data = rows[cls]
        prefixes = {}
        for r in data:
            prefixes[r["system_prefix"]] = prefixes.get(r["system_prefix"], 0) + 1
        top = sorted(prefixes.items(), key=lambda kv: -kv[1])
        print(f"{name}：{len(data)} 条，{len({r['family_id'] for r in data})} 个家族，"
              f"{len(prefixes)} 个 systemId 前缀；前 8 前缀 {top[:8]}")


if __name__ == "__main__":
    sys.exit(main())
