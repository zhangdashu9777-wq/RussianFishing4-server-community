"""从「拟饵系列表.xlsx」删除商店中没有的 Texas Lures 维基虫系列。

2026-11-13 用户实测：以下 3 个系列在客户端商店里没有，要求从表中删除——
``txl_MegaWorm_10``、``txl_MegaWorm_7``、``txl_RibWorm``（共 32 条）。
它们仍保留在 ``lures.csv``（客户端物品定义全表）里，本脚本只清理表格。

删除后重算「大系列汇总」的条数、小系列数、官服在售数、自制拟饵条数、
其它渠道条数；「包含的 system_prefix」列保留原值。脚本幂等。

原表先备份为同目录 ``拟饵系列表.bak2-20261113.xlsx``（已存在则不覆盖）。

用法：
    python tools/drop_unlisted_lure_families.py
"""

from __future__ import annotations

import os
import shutil
from collections import defaultdict

from openpyxl import load_workbook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XLSX = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.xlsx")
BACKUP = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.bak2-20261113.xlsx")

# 商店没有的系列（用户 2026-11-13 实测点名）
DROP_FAMILIES = {"txl_MegaWorm_10", "txl_MegaWorm_7", "txl_RibWorm"}


def header_index(ws, wanted: str) -> int:
    for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
        for index, value in enumerate(row):
            if value == wanted:
                return index
    raise KeyError(f"表头缺少列：{wanted}")


def drop_rows(ws, family_index: int) -> int:
    """从下往上删除 family 命中的行，返回删除行数。"""
    removed = 0
    for row_index in range(ws.max_row, 1, -1):
        if ws.cell(row=row_index, column=family_index + 1).value in DROP_FAMILIES:
            ws.delete_rows(row_index)
            removed += 1
    return removed


def main():
    if not os.path.exists(BACKUP):
        shutil.copy2(XLSX, BACKUP)
        print(f"已备份 {BACKUP}")

    workbook = load_workbook(XLSX)

    # 1) 删除小系列 / 全部型号中的目标系列
    for sheet_name in ("小系列", "全部型号"):
        ws = workbook[sheet_name]
        family_index = header_index(ws, "family_id")
        removed = drop_rows(ws, family_index)
        print(f"{sheet_name}: 删除 {removed} 行")

    # 2) 按剩余明细重算大系列汇总
    detail = workbook["全部型号"]
    d_big = header_index(detail, "大系列")
    d_family = header_index(detail, "family_id")
    d_channel = header_index(detail, "销售渠道")
    d_onsale = header_index(detail, "官服在售(钓鱼站)")

    stats = defaultdict(lambda: {"count": 0, "families": set(), "onsale": 0,
                                 "selfmade": 0, "other": 0})
    total = {"count": 0, "families": set(), "onsale": 0, "selfmade": 0, "other": 0}
    for row in detail.iter_rows(min_row=2, max_row=detail.max_row, values_only=True):
        big = row[d_big]
        if not big:
            continue
        channel = str(row[d_channel] or "")
        for bucket in (stats[big], total):
            bucket["count"] += 1
            bucket["families"].add(row[d_family])
            bucket["onsale"] += 1 if row[d_onsale] == "是" else 0
            bucket["selfmade"] += 1 if "自制拟饵店" in channel else 0
            bucket["other"] += 1 if channel != "普通钓鱼站" else 0

    summary = workbook["大系列汇总"]
    s_big = header_index(summary, "大系列")
    for row_index in range(2, summary.max_row + 1):
        name = summary.cell(row=row_index, column=s_big + 1).value
        if name == "合计":
            bucket = total
            # 合计的小系列数按各大系列相加（hm 等家族会跨大系列重复，不能去重）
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

    workbook.save(XLSX)
    print(f"已保存 {XLSX}")
    for name in ("软饵", "维基虫", "合计"):
        if name == "合计":
            bucket = total
            family_count = sum(len(item["families"]) for item in stats.values())
        else:
            bucket = stats[name]
            family_count = len(bucket["families"])
        print(f"  {name}: {bucket['count']} 条 / {family_count} 小系列 / "
              f"官服在售 {bucket['onsale']}")


if __name__ == "__main__":
    main()
