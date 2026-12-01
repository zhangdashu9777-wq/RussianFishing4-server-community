"""从「拟饵系列表.xlsx」删除海钓饵形式（与海钓饵.xlsx 对比后的七类）。

用户 2026-11-13 要求：拟饵系列表里属于海钓饵形式的七类删掉，避免与
``data/F_DATA/海钓饵.xlsx`` 重复：
* 柳叶亮片（``pilkerlures``，52 系列 191 条）
* 巨大软饵（``monojig``，9 系列 162 条）
* 八爪鱼（``okt``，11 系列 81 条）
* Gummi Makk（``gmh``，8 系列 68 条）
* 硅胶海虫（``sw``，4 系列 48 条）
* 虾（``shr``，4 系列 30 条）
* 吸引成分（``fire`` 2 系列 12 条 + ``color``/``p`` 各 1 系列 9 条）

合计 92 小系列 610 条。保留海钓饵表里的「死鱼铅头钩」（``jhead``）与
「手工鱼形饵」（``por_lure``），用户没有点名。

删除「小系列」「全部型号」中的对应行，整行删除「大系列汇总」里的
「海钓铁板」「配件」，其余大系列数值按剩余明细重算。脚本幂等。

原表先备份为同目录 ``拟饵系列表.bak3-20261113.xlsx``（已存在则不覆盖）。

用法：
    python tools/drop_marine_lure_forms.py
"""

from __future__ import annotations

import csv
import os
import shutil
from collections import defaultdict

from openpyxl import load_workbook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XLSX = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.xlsx")
BACKUP = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.bak3-20261113.xlsx")
LURES_CSV = os.path.join(ROOT, "lures.csv")

# 海钓饵形式对应的 system_prefix
DROP_PREFIXES = {"pilkerlures", "monojig", "okt", "gmh", "sw", "shr", "fire", "color", "p"}
# 整体删除的大系列
DROP_BIG = {"海钓铁板", "配件"}
# 软饵行保留的前缀（原列表去掉 fire/gmh/okt/shr/sw）
SOFT_PREFIXES = "hm、sf、shad、softplastic"


def header_index(ws, wanted: str) -> int:
    for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
        for index, value in enumerate(row):
            if value == wanted:
                return index
    raise KeyError(f"表头缺少列：{wanted}")


def main():
    if not os.path.exists(BACKUP):
        shutil.copy2(XLSX, BACKUP)
        print(f"已备份 {BACKUP}")

    workbook = load_workbook(XLSX)

    # 1) 删除「小系列」中 system_prefix 命中的行。
    #    不能按 family_id 删：部分条目 family_id 为空，会误删硬饵/旋转亮片/测试等其它大系列。
    series_ws = workbook["小系列"]
    s_prefix = header_index(series_ws, "system_prefix")
    removed = 0
    for row_index in range(series_ws.max_row, 1, -1):
        if series_ws.cell(row=row_index, column=s_prefix + 1).value in DROP_PREFIXES:
            series_ws.delete_rows(row_index)
            removed += 1
    print(f"小系列: 删除 {removed} 行")

    # 2) 建立 system_id -> system_prefix（来自 lures.csv），再删除「全部型号」中命中的行
    prefix_by_sid = {}
    with open(LURES_CSV, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            prefix_by_sid[row["system_id"]] = row["system_prefix"]
    detail = workbook["全部型号"]
    d_sid = header_index(detail, "system_id")
    removed = 0
    for row_index in range(detail.max_row, 1, -1):
        sid = detail.cell(row=row_index, column=d_sid + 1).value
        if prefix_by_sid.get(sid) in DROP_PREFIXES:
            detail.delete_rows(row_index)
            removed += 1
    print(f"全部型号: 删除 {removed} 行")

    # 4) 汇总：整行删除海钓铁板/配件，其余按剩余明细重算
    summary = workbook["大系列汇总"]
    s_big = header_index(summary, "大系列")
    for row_index in range(summary.max_row, 1, -1):
        name = summary.cell(row=row_index, column=s_big + 1).value
        if name in DROP_BIG:
            summary.delete_rows(row_index)
            print(f"汇总: 删除大系列行 {name}")

    d_big = header_index(detail, "大系列")
    d_family = header_index(detail, "family_id")
    d_channel = header_index(detail, "销售渠道")
    d_onsale = header_index(detail, "官服在售(钓鱼站)")
    stats = defaultdict(lambda: {"count": 0, "families": set(), "onsale": 0,
                                 "selfmade": 0, "other": 0})
    for row in detail.iter_rows(min_row=2, max_row=detail.max_row, values_only=True):
        big = row[d_big]
        if not big:
            continue
        channel = str(row[d_channel] or "")
        bucket = stats[big]
        bucket["count"] += 1
        bucket["families"].add(row[d_family])
        bucket["onsale"] += 1 if row[d_onsale] == "是" else 0
        bucket["selfmade"] += 1 if "自制拟饵店" in channel else 0
        bucket["other"] += 1 if channel != "普通钓鱼站" else 0

    for row_index in range(2, summary.max_row + 1):
        name = summary.cell(row=row_index, column=s_big + 1).value
        if name == "合计":
            bucket = {
                "count": sum(item["count"] for item in stats.values()),
                "onsale": sum(item["onsale"] for item in stats.values()),
                "selfmade": sum(item["selfmade"] for item in stats.values()),
                "other": sum(item["other"] for item in stats.values()),
            }
            family_count = sum(len(item["families"]) for item in stats.values())
        else:
            bucket = stats.get(name)
            family_count = len(bucket["families"]) if bucket else 0
        if not bucket:
            continue
        summary.cell(row=row_index, column=header_index(summary, "条数") + 1,
                     value=bucket["count"])
        summary.cell(row=row_index, column=header_index(summary, "小系列数") + 1,
                     value=family_count)
        summary.cell(row=row_index, column=header_index(summary, "官服在售数") + 1,
                     value=bucket["onsale"])
        summary.cell(row=row_index, column=header_index(summary, "自制拟饵条数") + 1,
                     value=bucket["selfmade"])
        summary.cell(row=row_index, column=header_index(summary, "其它渠道条数") + 1,
                     value=bucket["other"])

    # 软饵的 system_prefix 列表去掉已删前缀
    for row_index in range(2, summary.max_row + 1):
        if summary.cell(row=row_index, column=s_big + 1).value == "软饵":
            summary.cell(row=row_index, column=header_index(summary, "包含的 system_prefix") + 1,
                         value=SOFT_PREFIXES)

    workbook.save(XLSX)
    print(f"已保存 {XLSX}")
    for name in ("软饵", "维基虫", "合计"):
        if name == "合计":
            count = sum(item["count"] for item in stats.values())
            families = sum(len(item["families"]) for item in stats.values())
        else:
            count = stats[name]["count"]
            families = len(stats[name]["families"])
        print(f"  {name}: {count} 条 / {families} 小系列")


if __name__ == "__main__":
    main()
