"""把游戏内所有商店的货架导出成 Excel（每类商店一张工作表）。

数据来源
--------
* ``data/store_configs_all.json``：客户端内存里 205 个商店配置实例
  （id、类型 kind、品牌组），决定“游戏里有哪些店、叫什么名字”。
* ``data/store_items.json``：服务端当前 22/1 价格表（8 家抓包货架 + 按类别补全）。
* ``data/store_items.json.bak-20261027``：官服 live 抓包原值（补全前），
  用来区分“官方价”与“服务端补全价（10000 分占位）”。
* ``data/item_defs_full.json``：物品定义（类别 +0x48、品牌 +0x20）。
* ``data/store_packs.json``：可堆叠商品的一包数量（红虫 30、蚯蚓 30 …）。
* ``data/item_boxes.json``：盒装商品（box_bloodworm_50 = 50 盒 × 30 = 1500）。
* ``data/line_defs.json``：鱼线/前导线按米卖的长度。
* ``gj/loc/zh_CN.txt``：中文名。

数量列的语义
------------
商店界面上“数量 N 个”就是一次购买实际到手数量：

* 散装鱼饵/饵料/材料：一包数量（bloodworm = 30）；
* 盒装：盒数 × 内容物一包数量（box_bloodworm_50 = 1500）；
* 鱼线/前导线：长度米数；
* 其它（竿、轮、钩等）：1。

用法::

    python tools/export_stores_excel.py [输出路径]

默认输出 ``data/商店数据.xlsx``。
"""

from __future__ import annotations

import csv
import json
import os
import sys
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
GAME = os.path.dirname(ROOT)
OUT_DEFAULT = os.path.join(DATA, "商店数据.xlsx")

OFFICIAL_BAK = os.path.join(DATA, "store_items.json.bak-20261027")

# 客户端 bikcadfljfo.dobmnlcamjj 的 kind -> 允许类别（反编译 0x7ffaeacb8080）
KIND0_CATS = {3, 6, 11, 12, 13, 14, 15, 17, 18, 19, 20, 21, 22, 23, 24, 25,
              27, 28, 29, 30, 31, 33, 35, 37, 38, 44, 45, 47, 57, 58, 59,
              60, 61, 79}
KIND2_CATS = {4, 5, 7, 8, 9, 10, 34, 36, 48, 49, 50, 51, 52, 53, 54, 81}
KIND_CATS = {
    0: KIND0_CATS,
    1: {26},
    2: KIND2_CATS,
    3: {40, 43, 80},
    4: {39},
    5: {43},
    6: {41, 42},
    7: None,  # 不限类别，由品牌组过滤（家庭食品、KALA、通古斯卡合作社）
    8: {39},
}

# 没有官服抓包的店铺：按品牌组推断目录时使用的品牌（商店配置里的 strings）
BRAND_HINTS = {
    "belugastore_006": {"beluga"},
    "belugaworkshop_006": {"beluga"},
    "zeiman_store_014": {"zeiman"},
    "zeiman_workshop_014": {"zeiman"},
    "kala_store_003": {"kala"},
    "cafestore_18": {"cafe_ukleyka"},
    "arbuz_store_009": {"bakhcha_st"},
    "paseka_sura": {"nepravilniy_med"},
    "tungus_015": {"brand_tunguska"},
    "varyag_012": {"brand_varyag"},
    "monkeycola": {"monkey_cola"},
    "angara": {"brand_angara"},
    "milkstore_viiveri": {"farm_food"},
    "craft_lures": {"Handmade", "craft_baits"},
    "craft_baits": {"craft_baits", "Handmade"},
    "vakula_013": {"ataman"},
    "sawmill_02": {"lumberjacks"},
}

# 22/1 没有抓包、但服务端按前缀复用的货架（说明页展示）
SERVER_FALLBACK_HINT = {
    "cafestore": "food_store_02", "arbuz_store": "food_store_02",
    "kala_store": "food_store_02", "monkeycola": "food_store_02",
    "belugastore": "fishing_store_01", "zeiman_store": "fishing_store_01",
    "admin": "admin_01", "atm": "atm_01", "tool_store": "tool_store_01",
    "food_store": "food_store_02", "farmstore": "farmstore_002",
    "fishing_store": "fishing_store_01", "fishingstore": "fishing_store_01",
}

# 店名归并（本地化表里同义但写法不同）
NAME_MERGE = {
    "Monkey-Cola饮料自动售货机": "Monkey-Cola 自动贩卖机",
    "安加拉饮料自动售货机": "安加拉自动贩卖机",
}


def load_json(path: str):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def load_localization() -> dict[str, dict]:
    loc = load_json(os.path.join(GAME, "gj", "loc", "zh_CN.txt"))
    return loc.get("items") or {}


def load_csv_names() -> dict[str, str]:
    names: dict[str, str] = {}
    for fn in ("baits.csv", "lures.csv"):
        path = os.path.join(ROOT, fn)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                sid = row.get("system_id")
                zh = row.get("name_zh")
                if sid and zh and sid not in names:
                    names[sid] = zh
    return names


def norm_name(s: str) -> str:
    return " ".join(s.replace("\xa0", " ").replace("　", " ").split())


def store_display_name(sid: str, loc: dict) -> str:
    rec = loc.get(sid) or {}
    name = norm_name((rec.get("name") or "").strip())
    if name:
        return NAME_MERGE.get(name, name)
    # 本地化表缺名字的实例按 id 前缀归类
    s = sid.lower()
    if s.startswith("adm") or s.startswith("level_004_admin"):
        return "地图商店"
    if s.startswith(("atm", "arm_")) or s.endswith("_atm"):
        return "ATM 提款机"
    if s.startswith("boatstation"):
        return "船坞售票处"
    if s.startswith(("foodstore", "food_store", "level_004_foodshop")):
        return "食品店"
    if s.startswith("milkstore"):
        return "牛奶店"
    if s.startswith("housestore"):
        return "房屋商店"
    if s.startswith(("nybaazar", "nybazaar", "ny_bazaar")):
        return "新年博览会"
    if s.startswith(("rentbike", "tours")):
        return "旅游/租船处"
    if s.startswith("angara"):
        return "安加拉自动贩卖机"
    if s.startswith("family_store"):
        return "家庭食品"
    return sid


def price_index(official: dict[str, list], current: dict[str, list]):
    """systemId -> 官方价 / 当前价（多店出现时取第一条非占位价）。"""
    off: dict[str, tuple] = {}
    cur: dict[str, tuple] = {}
    for tables, dst in ((official, off), (current, cur)):
        for items in tables.values():
            for sid, silver, gold, stock in items:
                if sid not in dst or (dst[sid][0] in (0, 10000) and silver not in (0, 10000)):
                    dst[sid] = (silver, gold, stock)
    return off, cur


def build_qty(packs: dict[str, int], boxes: dict[str, dict],
              lines: dict[str, dict]) -> dict[str, tuple[int, str]]:
    """systemId -> (一次购买数量, 单位)。"""
    out: dict[str, tuple[int, str]] = {}
    for sid, n in packs.items():
        out[sid] = (int(n), "个")
    for sid, spec in boxes.items():
        content = spec.get("content")
        alt = spec.get("alt")
        per = packs.get(content) or packs.get(alt) or 1
        n = int(spec.get("qty") or 1) * int(per)
        if n > 1:
            out[sid] = (n, "个")
    for sid, spec in lines.items():
        m = spec.get("m")
        if m:
            out[sid] = (int(m), "米")
    return out


def qty_of(sid: str, qty_map: dict[str, tuple[int, str]], iclass: int | None) -> tuple[int, str]:
    if sid in qty_map:
        return qty_map[sid]
    if iclass in (11, 15):
        return (100, "米")  # 目录里查不到长度的线材按常见 100 米轴
    return (1, "件")


def main() -> None:
    out_path = sys.argv[1] if len(sys.argv) > 1 else OUT_DEFAULT

    cfgs = load_json(os.path.join(DATA, "store_configs_all.json"))["stores"]
    current = load_json(os.path.join(DATA, "store_items.json"))["stores"]
    official = load_json(OFFICIAL_BAK)["stores"] if os.path.exists(OFFICIAL_BAK) else {}
    sale = load_json(os.path.join(DATA, "store_items.json")).get("sale") or []
    defs_full = load_json(os.path.join(DATA, "item_defs_full.json"))["items"]
    packs = load_json(os.path.join(DATA, "store_packs.json"))["packs"]
    boxes = load_json(os.path.join(DATA, "item_boxes.json")).get("boxes") or {}
    lines = load_json(os.path.join(DATA, "line_defs.json"))["items"]
    loc = load_localization()
    csv_names = load_csv_names()

    def_by_sid: dict[str, dict] = {}
    for rec in defs_full:
        if rec and rec.get("s50"):
            def_by_sid[rec["s50"]] = rec

    qty_map = build_qty(packs, boxes, lines)
    off_price, cur_price = price_index(official, current)

    official_ids: dict[str, set[str]] = {
        store: {it[0] for it in items} for store, items in official.items()
    }

    def name_of(sid: str) -> str:
        rec = loc.get(sid)
        if rec and (rec.get("name") or "").strip():
            return norm_name(rec["name"])
        if sid in csv_names:
            return norm_name(csv_names[sid])
        d = def_by_sid.get(sid) or {}
        for key in ("s40", "s50"):
            v = d.get(key)
            if v:
                return norm_name(v)
        return sid

    def iclass_of(sid: str) -> int | None:
        d = def_by_sid.get(sid)
        return d.get("iclass") if d else None

    def effective_class(sid: str) -> int | None:
        """客户端过滤盒子（类别 55）时用的是内容物类别。"""
        ic = iclass_of(sid)
        if ic == 55 and sid in boxes:
            content = boxes[sid].get("content") or boxes[sid].get("alt")
            cd = def_by_sid.get(content or "")
            if cd:
                return cd.get("iclass")
        return ic

    def brand_of(sid: str) -> str:
        d = def_by_sid.get(sid)
        return (d or {}).get("brand20") or ""

    def row(sid: str, silver: int, gold: int, stock: int,
            source: str, note: str = "") -> list:
        n, unit = qty_of(sid, qty_map, iclass_of(sid))
        disp = name_of(sid)
        if sid in boxes:
            spec = boxes[sid]
            content = spec.get("content") or spec.get("alt")
            if content:
                disp = f"{name_of(content)}（{int(spec.get('qty') or 1)}盒装）"
        return [
            disp, sid, n, unit,
            round(silver / 100, 2), round(gold / 100, 2), stock,
            silver, gold,
            effective_class(sid) if effective_class(sid) is not None else "",
            brand_of(sid), source, note,
        ]

    # 按显示名归组实例
    groups: dict[str, list[dict]] = defaultdict(list)
    for cfg in cfgs:
        groups[store_display_name(cfg["store_id"], loc)].append(cfg)

    header = ["商品名称", "商品ID", "数量", "单位", "银币价", "金币价", "库存",
              "银币价(分)", "金币价(分)", "类别", "品牌", "数据来源", "备注"]

    wb = Workbook()
    wb.remove(wb.active)

    overview = []

    # 1) 有官服抓包的综合店
    official_groups = {
        "钓鱼站": ["fishing_store_01", "fishing_store_02"],
        "工业品商店": ["tool_store_01"],
        "食品店": ["food_store_02"],
        "家庭食品": ["farmstore_002"],
        "地图商店": ["admin_01", "admin_02"],
        "ATM 提款机": ["atm_01"],
    }

    sheet_names: dict[str, str] = {}

    def safe_sheet(name: str) -> str:
        base = name.replace("/", "／").replace("\\", "＼").replace("*", "＊")
        base = base.replace("?", "？").replace("[", "［").replace("]", "］")
        base = base.replace(":", "：")
        return base[:31]

    for gname, shelves in official_groups.items():
        rows: list[list] = []
        seen: set[str] = set()
        off_counts = 0
        for shelf in shelves:
            for it in official.get(shelf, []):
                sid, silver, gold, stock = it
                if sid in seen:
                    continue
                seen.add(sid)
                rows.append(row(sid, silver, gold, stock, "官方抓包"))
                off_counts += 1
        # 服务端补全条目（官方没抓到的长尾），保留当前价并标注
        cur_counts = 0
        for shelf in shelves:
            for it in current.get(shelf, []):
                sid, silver, gold, stock = it
                if sid in seen:
                    continue
                seen.add(sid)
                rows.append(row(sid, silver, gold, stock, "服务端补全",
                                "官方 22/1 无此条，价格为统一占位"))
                cur_counts += 1
        rows.sort(key=lambda r: (r[11] != "官方抓包", r[9] if isinstance(r[9], int) else 999,
                                 r[0]))
        ws = wb.create_sheet(safe_sheet(gname))
        ws.append(header)
        for r in rows:
            ws.append(r)
        overview.append((gname, len(groups.get(gname, [])), len(rows), off_counts,
                         cur_counts, "官服 22/1 抓包（+服务端补全）"))
        sheet_names[gname] = ws.title

    # 2) 无抓包：按品牌/类别推断
    for gname, cfgs_in_group in sorted(groups.items(), key=lambda kv: kv[0]):
        if gname in official_groups:
            continue
        if gname in ("船坞售票处", "旅游/租船处", "房屋商店"):
            continue  # 这些是船票/房屋，走 22/5
        kinds = {c["kind"] for c in cfgs_in_group}
        brands: set[str] = set()
        for c in cfgs_in_group:
            brands |= set(c["strings1"]) | set(c["strings2"])
            for key, hint in BRAND_HINTS.items():
                if c["store_id"].startswith(key):
                    brands |= hint

        # 同一店名下的实例按并集处理；任一实例不限类别则整组不限
        cat_set: set[int] | None = set()
        for k in kinds:
            cats = KIND_CATS.get(k)
            if cats is None:
                cat_set = None
                break
            cat_set |= set(cats)

        rows: list[list] = []
        is_repair_shop = gname == "工作坊"  # 工作坊是维修/制作点，没有零售货架
        if not is_repair_shop and (brands or cat_set is not None):
            candidates = []
            for sid, d in def_by_sid.items():
                ic = effective_class(sid)
                if cat_set is not None and ic not in cat_set:
                    continue
                if brands and (d.get("brand20") or "") not in brands:
                    continue
                candidates.append(sid)
            for sid in sorted(set(candidates)):
                off = off_price.get(sid)
                cur = cur_price.get(sid)
                if off:
                    rows.append(row(sid, off[0], off[1], off[2], "参考价（同商品抓包）",
                                    "本店无抓包，价格取自其他商店同商品"))
                elif cur and cur[0] != 10000:
                    rows.append(row(sid, cur[0], cur[1], cur[2], "参考价（同商品抓包）"))
                else:
                    rows.append(row(sid, 0, 0, 0, "待设置",
                                    "按品牌/类别推断的本店目录，价格库存需自定"))
            rows.sort(key=lambda r: (0 if r[11].startswith("参考价") else 1,
                                     r[9] if isinstance(r[9], int) else 999, r[0]))
        ws = wb.create_sheet(safe_sheet(gname))
        ws.append(header)
        for r in rows:
            ws.append(r)
        hint = ("维修/制作点，无零售货架" if is_repair_shop
                else "按品牌组/类别推断（无官服抓包）")
        overview.append((gname, len(cfgs_in_group), len(rows),
                         sum(1 for r in rows if r[11].startswith("参考价")),
                         sum(1 for r in rows if r[11] == "待设置"), hint))
        sheet_names[gname] = ws.title

    # 3) 22/5：船票 / 房屋销售（船坞售票处、旅游/租船处、房屋商店共用这张表）
    sale_header = ["商品名称", "商品ID", "数量", "单位", "银币价", "金币价", "库存",
                   "银币价(分)", "金币价(分)", "类别", "品牌", "数据来源", "备注"]
    ws = wb.create_sheet("船票与房屋销售")
    ws.append(sale_header)
    for it in sale:
        sid, f1, i1, f2, i2 = it
        ws.append([name_of(sid), sid, 1, "件", round(float(f1), 2), round(float(f2), 2),
                   i2, round(float(f1) * 100), round(float(f2) * 100),
                   iclass_of(sid), brand_of(sid), "官方抓包 22/5",
                   "船票/房屋：f32 价格 + i64 数量"])
    overview.append(("船票与房屋销售", 0, len(sale), len(sale), 0, "22/5 官方抓包"))

    for gname, prefix, note in (
        ("船坞售票处", "ticket_boat_", "船坞售票处（22/5 船票表）"),
        ("旅游/租船处", "ticket_boat_", "旅游/租船处与船坞共用 22/5 船票表"),
        ("房屋商店", "level_", "房屋购买走 22/5 销售表（key 为 level_*_house）"),
    ):
        ws = wb.create_sheet(safe_sheet(gname))
        ws.append(sale_header)
        n = 0
        for it in sale:
            sid, f1, i1, f2, i2 = it
            if not sid.startswith(prefix):
                continue
            if gname == "房屋商店" and "_house" not in sid:
                continue
            ws.append([name_of(sid), sid, 1, "件", round(float(f1), 2),
                       round(float(f2), 2), i2, round(float(f1) * 100),
                       round(float(f2) * 100), iclass_of(sid), brand_of(sid),
                       "官方抓包 22/5", note])
            n += 1
        overview.append((gname, len(groups.get(gname, [])), n, n, 0, note))

    # 4) 商店实例清单
    ws = wb.create_sheet("商店实例清单")
    ws.append(["商店ID", "显示名称", "类型kind", "品牌组", "地图", "服务端兜底货架"])
    for c in sorted(cfgs, key=lambda x: x["store_id"]):
        name = store_display_name(c["store_id"], loc)
        brands = ",".join(list(c["strings1"]) + list(c["strings2"]))
        fallback = ""
        for pre, shelf in SERVER_FALLBACK_HINT.items():
            if c["store_id"].startswith(pre):
                fallback = shelf
                break
        ws.append([c["store_id"], name, c["kind"], brands, c.get("extra") or "", fallback])

    # 5) 说明
    ws = wb.create_sheet("说明", 0)
    notes = [
        ("RF4 游戏内商店数据导出", ""),
        ("", ""),
        ("数据来源", "官服 live 抓包（同版本 4.0.25034）+ 客户端运行时商店配置 + 物品定义表"),
        ("价格单位", "银币价/金币价按游戏显示值（元）；(分) 列是服务端 22/1 的原始整数，客户端显示时 ÷100"),
        ("库存", "22/1 的库存字段；服务端每次购买扣 1，每 10 分钟恢复满库存"),
        ("", ""),
        ("数量列", "商店界面显示的“数量 N 个”，即一次购买实际到手数量"),
        ("  散装鱼饵/饵料/材料", "一包数量，例如红虫 bloodworm = 30"),
        ("  盒装", "盒数 × 内容物一包数量，例如 box_bloodworm_50 = 50 × 30 = 1500"),
        ("  红虫示例", "红虫 30 个 = 1.80；红虫 10 盒装 300 个 = 17.82；"
                       "20 盒装 600 个 = 35.28；50 盒装 1500 个 = 85.50"),
        ("  鱼线/前导线", "按长度（米）出售"),
        ("  竿/轮/钩等", "1 件"),
        ("", ""),
        ("数据来源列", ""),
        ("  官方抓包", "官服 22/1 原值，价格库存可信"),
        ("  服务端补全", "官服没抓到该条，本地服务端按类别补的统一价 100.00 / 库存 1000，可自行修改"),
        ("  参考价（同商品抓包）", "本店没有官服抓包，价格取自其他商店同商品，仅作参考"),
        ("  待设置", "本店目录按品牌/类别推断，价格库存需要自行填写"),
        ("", ""),
        ("无抓包店铺", "BELUGA / Zeiman / KALA / 咖啡馆 / 自动贩卖机等按商店配置里的品牌组推断目录；"),
        ("", "当前本地服务端对这些店是复用同类货架（见“商店实例清单”最后一列）"),
    ]
    for a, b in notes:
        ws.append([a, b])
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 100

    # 样式
    head_fill = PatternFill("solid", fgColor="305496")
    head_font = Font(bold=True, color="FFFFFF")
    src_fill = {
        "服务端补全": PatternFill("solid", fgColor="FFF2CC"),
        "参考价（同商品抓包）": PatternFill("solid", fgColor="DDEBF7"),
        "待设置": PatternFill("solid", fgColor="FCE4D6"),
    }
    plain_sheets = {"说明", "总览", "商店实例清单"}
    for ws in wb.worksheets:
        if ws.title == "说明":
            ws["A1"].font = Font(bold=True, size=14)
            continue
        for cell in ws[1]:
            cell.fill = head_fill
            cell.font = head_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.freeze_panes = "A2"
        widths = {"A": 32, "B": 26, "C": 8, "D": 6, "E": 10, "F": 10, "G": 10,
                  "H": 14, "I": 14, "J": 8, "K": 18, "L": 20, "M": 44}
        for col, w in widths.items():
            ws.column_dimensions[col].width = w
        if ws.title in plain_sheets:
            continue
        for row in ws.iter_rows(min_row=2):
            fill = src_fill.get(row[11].value)
            if fill:
                for cell in row:
                    cell.fill = fill
        ws.auto_filter.ref = ws.dimensions

    # 总览 sheet 放到第二位
    ov = wb.create_sheet("总览", 1)
    ov.append(["商店名称", "实例数", "商品行数", "官方/参考价行", "补全/待设置行", "数据说明"])
    for rec in overview:
        ov.append(list(rec))
    for cell in ov[1]:
        cell.fill = head_fill
        cell.font = head_font
    ov.freeze_panes = "A2"
    for col, w in {"A": 26, "B": 10, "C": 12, "D": 16, "E": 18, "F": 46}.items():
        ov.column_dimensions[col].width = w

    wb.save(out_path)
    total = sum(r[2] for r in overview)
    print(f"已写入 {out_path}")
    print(f"工作表 {len(wb.worksheets)} 个，商品行合计 {total}")
    for rec in overview:
        print(f"  {rec[0]:<16} 实例{rec[1]:>3}  行{rec[2]:>6}  "
              f"官方/参考{rec[3]:>6}  补全/待设置{rec[4]:>6}  {rec[5]}")


if __name__ == "__main__":
    main()
