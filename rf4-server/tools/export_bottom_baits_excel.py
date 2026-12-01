"""把底钓饵（颗粒/下沉香煮/Pop香煮/人造玉米/Zig泡沫 + 老虎坚果）导出成 Excel 表格。

数据来源：``baits.csv``（由客户端物品定义表 ``jjpjbijlcgl`` 导出的鱼饵全表，945 条）。

分类口径（与 ``docs/底钓饵味型与颜色分类.md`` 一致）：
* 系列 = 六类底钓饵型（含老虎坚果）；小系列 = **味型优先，无味型则走颜色**；
* 同一味型跨品牌合并，复合味型（大蒜与香料、贻贝和胡椒等）保留原名；
* ``Soluble`` 可溶香煮归入下沉；``Pop Ups/Pop-Ups/PopUps/PupUps/PopUp`` 归 Pop；
* 人造玉米「自然风味」按颜色，其余按味型（味型自带颜色记作颜色变体）；
* Zig 棒/球合并为 Zig 泡沫，全部按颜色；
* ``基础的绿色/橙色/白色`` 与 Nature 6 条天然色香煮按颜色；
* **老虎坚果**（``hvz_t_nuts``）在客户端是单独的形式「坚果」，不属香煮/颗粒，
  单独列为「老虎坚果」系列；小系列按味型「老虎坚果」。

输出（写到 data/F_DATA/，和商店数据.xlsx 同目录）：
    底钓饵系列与小系列.xlsx   说明 / 汇总 / 明细 / 合并说明
    底钓饵系列与小系列.csv    明细表，UTF-8 with BOM

用法：
    python tools/export_bottom_baits_excel.py
"""

from __future__ import annotations

import csv
import os
import re
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BAITS_CSV = os.path.join(ROOT, "baits.csv")
OUT_DIR = os.path.join(ROOT, "data", "F_DATA")
XLSX_OUT = os.path.join(OUT_DIR, "底钓饵系列与小系列.xlsx")
CSV_OUT = os.path.join(OUT_DIR, "底钓饵系列与小系列.csv")

POP_RE = re.compile(r"Pop\s*[-]?\s*Ups?|PopUp|Pop Up|PupUps", re.I)
COLOR_TAIL_RE = re.compile(
    r"(黑/绿色|黑/玫瑰色|黑/黄色|黑/荧光色|橙色/黑色|黄色/黑色|柠檬色/黑色|奶油色/黑色|"
    r"荧光色|奶油色|玫瑰色|柠檬色|紫色|黄色|红色|绿色|橙色|粉色|白色|棕色|黑色|萤光的|荧光)"
    r"\s*的?\s*$"
)
NATURE_COLORS = ["棕色", "绿色", "橙色", "红色", "粉色", "黄色", "黑色", "白色"]

# 原始味型 -> 规范味型（同义/修饰词归并；不在表内保留原名）
FLAVOR_MAP = {
    "中性": "原味", "奇特颗粒": "原味",
    "氨基": "氨基", "特超氨基": "氨基",
    "玉米": "玉米", "甜玉米": "玉米", "含糖丰富的玉米": "玉米",
    "葵花子": "葵花籽", "葵花籽酱": "葵花籽", "甜向日葵": "葵花籽",
    "茴香子": "茴香", "嫩茴香": "茴香",
    "双大麻": "大麻", "涩味大麻": "大麻",
    "焦糖": "焦糖", "焦糖布丁": "焦糖", "甜硬糖": "焦糖", "甜焦糖": "焦糖",
    "蜂蜜": "蜂蜜", "高山蜂蜜": "蜂蜜",
    "香子兰": "香子兰", "爆炸香子兰": "香子兰",
    "奶油": "奶油", "牛奶奶油": "奶油", "甜奶油": "奶油",
    "草莓": "草莓", "大草莓": "草莓", "野草莓": "草莓",
    "树莓": "树莓", "树莓果酱": "树莓", "新鲜树莓": "树莓",
    "蔓越莓": "蔓越莓", "新鲜蔓越莓": "蔓越莓",
    "桑椹": "桑椹", "水桑椹": "桑椹",
    "桃子": "桃子", "水蜜桃": "桃子", "芳香的桃子": "桃子", "萤光的桃子": "桃子",
    "芒果": "芒果", "娇嫩的芒果": "芒果",
    "樱桃": "樱桃", "诱人的樱桃": "樱桃", "带馨香味的樱桃": "樱桃",
    "西梅": "西梅", "甜西梅": "西梅", "野西梅": "西梅", "爆炸西梅": "西梅", "王西梅": "西梅",
    "梨": "梨", "蜜梨": "梨", "甜梨子": "梨",
    "鲜青柠": "柠檬", "多汁的柠檬": "柠檬",
    "菠萝": "菠萝", "涩嘴的菠萝": "菠萝", "热带的菠萝": "菠萝",
    "椰子": "椰子", "椰子和奶油": "椰子", "椰子奶油": "椰子",
    "鱼子": "鱼子", "俄罗斯鱼子酱": "鱼子",
    "鲑鱼": "鲑鱼", "大西洋鲑": "鲑鱼",
    "庸鲽": "庸鲽",
    "鱿鱼": "鱿鱼", "饱和鱿鱼": "鱿鱼",
    "贻贝": "贻贝", "大西洋贻贝": "贻贝",
    "磷虾": "磷虾", "红磷虾": "磷虾", "淡水磷虾": "磷虾", "海洋的磷虾": "磷虾",
    "红虫": "红虫", "鲜艳的红虫": "红虫",
    "大蒜": "大蒜", "辛香的大蒜": "大蒜", "饱和大蒜": "大蒜",
    "辣椒": "辣椒", "爆炸辣椒": "辣椒",
    "水果": "水果",
    "香料": "香料", "调味香料": "香料",
}

CORN_COLOR_MAP = {
    "FLR": "荧光色", "NEO": "荧光色·NEO", "ORG": "橙色",
    "RED": "红色", "YLW": "黄色", "YLW2": "黄色·YLW2",
    "萤光的": "荧光色", "荧光": "荧光色",
}


def series_of(row: dict) -> str | None:
    """按 system_prefix + family_zh 判定所属系列；不属于这些系列返回 None。"""
    prefix = row["system_prefix"]
    family = row["family_zh"] or ""
    if prefix == "plt":
        return "颗粒成饵"
    if prefix == "crn":
        return "人造玉米"
    if prefix in ("zbs", "zbb"):
        return "Zig泡沫"
    if prefix == "hvz":
        # 老虎坚果：客户端背包形式「坚果」，单独一件物品（hvz_t_nuts）
        return "老虎坚果"
    if prefix in ("boils", "boil"):
        return "Pop香煮成饵" if POP_RE.search(family) else "下沉香煮成饵"
    return None


def strip_form(family: str) -> str:
    """剥掉 family_zh 里的形态后缀，得到原始味型名。"""
    text = re.sub(r"Pop\s*[-]?\s*Ups?|PopUp|Pop Up|PupUps", "", family, flags=re.I)
    text = re.sub(r"Soluble", "", text)
    text = re.sub(r"颗粒成饵", "", text)
    return text.strip(" 的")


def norm_flavor(raw: str) -> str:
    """原始味型名 -> 规范味型名。"""
    key = re.sub(r"味$", "", raw).strip()
    return FLAVOR_MAP.get(key, key)


def norm_corn_color(color: str) -> str:
    return CORN_COLOR_MAP.get(color, color)


def classify(row: dict) -> tuple[str, str, str, str, str] | None:
    """返回 (系列, 小系列, 类型, 原始味型, 颜色)；不属于这些系列返回 None。"""
    series = series_of(row)
    if not series:
        return None
    name = row["name_zh"] or ""
    family = row["family_zh"] or ""

    if series == "Zig泡沫":
        color = family.replace("Zig棒", "").replace("Zig鱼饵", "").replace("Zig球", "").strip()
        color = color.replace("奶油色色/黑色", "奶油色/黑色")
        return series, color, "颜色", "", color

    if series == "老虎坚果":
        # 只有一个物品定义；味型就是老虎坚果本身，没有颜色变体
        return series, "老虎坚果", "味型", "老虎坚果", ""

    if series == "人造玉米":
        if "自然风味" in name:
            match = COLOR_TAIL_RE.search(name)
            color = match.group(1) if match else name.replace("自然风味", "").strip()
            color = norm_corn_color(color.replace("萤光的", "荧光"))
            return series, color, "颜色", "", color
        match = COLOR_TAIL_RE.search(name)
        color = ""
        raw = name
        if name.startswith(("萤光的", "荧光的")):
            color = "荧光色"
            raw = re.sub(r"^(萤光的|荧光的)", "", name).strip()
        elif match:
            color = norm_corn_color(match.group(1).replace("萤光的", "荧光"))
            raw = (name[: match.start()] + name[match.end():]).strip()
        raw = re.sub(r"\s+", " ", raw).strip(" 的")
        return series, norm_flavor(raw), "味型", raw, color

    raw = strip_form(family)
    if not raw:
        color = next((c for c in NATURE_COLORS if name.startswith(c)), name)
        return series, color, "颜色", "", color
    if raw in ("基础的绿色", "基础的橙色", "基础的白色"):
        color = raw.replace("基础的", "")
        return series, color, "颜色", "", color
    return series, norm_flavor(raw), "味型", raw, ""


DETAIL_HEADERS = [
    "系列", "小系列", "判定依据", "品牌", "family_id", "system_id",
    "中文名", "英文名", "俄文名", "原始味型", "颜色",
    "def_index", "重量(g)", "长度(mm)", "价格类型", "银币价", "金币价", "描述",
]


def num(value: str):
    """CSV 字符串转数字；空值保留空串。"""
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except ValueError:
        return value
    return int(number) if number.is_integer() else number


def load_rows():
    rows = []
    with open(BAITS_CSV, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            result = classify(row)
            if not result:
                continue
            series, sub, kind, raw_flavor, color = result
            rows.append({
                "系列": series, "小系列": sub, "判定依据": kind,
                "品牌": row["brand_zh"], "family_id": row["family_id"] or "-",
                "system_id": row["system_id"],
                "中文名": row["name_zh"], "英文名": row["name_en"], "俄文名": row["name_ru"],
                "原始味型": raw_flavor, "颜色": color,
                "def_index": num(row["def_index"]), "重量(g)": num(row["weight_g"]),
                "长度(mm)": num(row["length_mm"]), "价格类型": row["price_kind"],
                "银币价": num(row["store_price_silver"]), "金币价": num(row["store_price_gold"]),
                "描述": row["description_zh"],
            })
    return rows


SERIES_ORDER = ["颗粒成饵", "下沉香煮成饵", "Pop香煮成饵", "人造玉米", "Zig泡沫", "老虎坚果"]


def build_summary(rows):
    """系列 -> 小系列 聚合，按系列顺序、条数降序。"""
    groups = defaultdict(lambda: {"品牌": set(), "families": set(), "ids": []})
    for row in rows:
        key = (row["系列"], row["小系列"], row["判定依据"])
        group = groups[key]
        group["品牌"].add(row["品牌"])
        group["families"].add(row["family_id"])
        group["ids"].append(row["system_id"])
    summary = []
    for series in SERIES_ORDER:
        keys = [k for k in groups if k[0] == series]
        keys.sort(key=lambda k: (-len(groups[k]["ids"]), k[1]))
        for key in keys:
            group = groups[key]
            summary.append([
                series, key[1], key[2], len(group["ids"]),
                "、".join(sorted(group["品牌"])),
                "、".join(sorted(group["families"])),
                group["ids"][0],
            ])
    return summary


def write_sheet(ws, headers, rows, widths=None, freeze="A2"):
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(color="FFFFFF", bold=True)
    for col, title in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row_index, row in enumerate(rows, start=2):
        for col_index, value in enumerate(row, start=1):
            cell = ws.cell(row=row_index, column=col_index, value=value)
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    if widths:
        for col_index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(col_index)].width = width
    ws.freeze_panes = freeze
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    rows = load_rows()
    summary = build_summary(rows)

    # 明细 CSV（UTF-8 BOM，Excel 直接打开）
    with open(CSV_OUT, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(DETAIL_HEADERS)
        for row in rows:
            writer.writerow([row[h] for h in DETAIL_HEADERS])

    workbook = Workbook()

    # 说明
    ws = workbook.active
    ws.title = "说明"
    series_count = {s: sum(1 for r in rows if r["系列"] == s) for s in SERIES_ORDER}
    sub_count = {s: len({(r["小系列"], r["判定依据"]) for r in rows if r["系列"] == s}) for s in SERIES_ORDER}
    notes = [
        ["底钓饵系列与小系列"],
        ["数据源", "baits.csv（客户端物品定义表 jjpjbijlcgl 导出的鱼饵全表，945 条）"],
        ["口径", "系列=六类底钓饵型（含老虎坚果）；小系列=味型优先，无味型则走颜色；同一味型跨品牌合并"],
        ["Pop 识别", "family_zh 含 Pop Ups / Pop-Ups / PopUps / PupUps / PopUp"],
        ["下沉范围", "boils/boil 中非 Pop；含 22 条 Soluble 可溶香煮与 6 条 Nature 天然色"],
        ["人造玉米", "名字含「自然风味」按颜色；其余按味型，味型自带颜色记作颜色变体"],
        ["Zig 泡沫", "Zig棒(zbs) 67 条 + Zig球(zbb) 36 条，按颜色跨棒/球合并"],
        ["老虎坚果", "hvz_t_nuts 1 条；客户端背包形式「坚果」，负浮 2.2g，"
                     "商店基础包装 80 个（800/1600/4000 = 10/20/50 罐）"],
        ["排除项", "天然饵 73 条、海钓死饵 36 条不属于以上系列"],
        ["合计条数", len(rows)],
        [],
        ["系列", "条数", "小系列数"],
    ]
    for series in SERIES_ORDER:
        notes.append([series, series_count[series], sub_count[series]])
    notes.append(["合计", len(rows), len({(r["系列"], r["小系列"], r["判定依据"]) for r in rows})])
    for row_index, note in enumerate(notes, start=1):
        for col_index, value in enumerate(note, start=1):
            ws.cell(row=row_index, column=col_index, value=value)
    ws["A1"].font = Font(bold=True, size=14)
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 80
    ws.column_dimensions["C"].width = 12

    # 汇总
    ws = workbook.create_sheet("汇总")
    write_sheet(ws, ["系列", "小系列", "判定依据", "条数", "品牌", "family_id", "代表 system_id"],
                summary, widths=[16, 22, 10, 8, 40, 55, 26])

    # 明细
    ws = workbook.create_sheet("明细")
    write_sheet(ws, DETAIL_HEADERS, [[r[h] for h in DETAIL_HEADERS] for r in rows],
                widths=[16, 22, 10, 22, 30, 26, 30, 30, 34, 20, 12,
                        10, 10, 10, 10, 10, 10, 80])

    # 合并说明
    ws = workbook.create_sheet("合并说明")
    merged = defaultdict(list)
    for raw, final in FLAVOR_MAP.items():
        if raw != final:
            merged[final].append(raw)
    merged_rows = [[final, "、".join(sorted(items))] for final, items in sorted(merged.items())]
    write_sheet(ws, ["规范味型", "合并的原始味型"], merged_rows, widths=[20, 80])

    workbook.save(XLSX_OUT)
    print(f"已生成 {XLSX_OUT}")
    print(f"已生成 {CSV_OUT}")
    print(f"明细 {len(rows)} 行，小系列 {len(summary)} 个")
    for series in SERIES_ORDER:
        print(f"  {series}: {series_count[series]} 条 / {sub_count[series]} 个小系列")


if __name__ == "__main__":
    main()
