"""从「拟饵系列表.xlsx」删除 Handmade 的 Balsa Shad 系列。

2026-11-13 用户实测：Balsa Shad 商店中没有、也做不了，要求删除。
该系列 54 条（18 色 × hq/mq/lq），family_id 为空（表里小系列显示「(无系列)」），
system_id 形如 ``hm_shad_140f_001_hq``，所以不能按 family_id 删，
按 system_id 前缀 ``hm_shad_`` / 名称「Balsa Shad」精确删除。

删除后重算「大系列汇总」的条数、小系列数、官服在售数、自制拟饵条数、
其它渠道条数。脚本幂等。

原表先备份为同目录 ``拟饵系列表.bak4-20261113.xlsx``（已存在则不覆盖）。

用法：
    python tools/drop_balsa_shad.py
"""

from __future__ import annotations

import os
import shutil
from collections import defaultdict

from openpyxl import load_workbook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XLSX = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.xlsx")
BACKUP = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.bak4-20261113.xlsx")

SID_PREFIX = "hm_shad_"
NAME_KEY = "Balsa Shad"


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

    # 1) 小系列：按「示例型号」列删除
    series_ws = workbook["小系列"]
    s_example = header_index(series_ws, "示例型号")
    removed = 0
    for row_index in range(series_ws.max_row, 1, -1):
        value = str(series_ws.cell(row=row_index, column=s_example + 1).value or "")
        if NAME_KEY in value:
            series_ws.delete_rows(row_index)
            removed += 1
    print(f"小系列: 删除 {removed} 行")

    # 2) 全部型号：system_id 前缀或名称命中
    detail = workbook["全部型号"]
    d_sid = header_index(detail, "system_id")
    d_name = header_index(detail, "名称")
    removed = 0
    for row_index in range(detail.max_row, 1, -1):
        sid = str(detail.cell(row=row_index, column=d_sid + 1).value or "")
        name = str(detail.cell(row=row_index, column=d_name + 1).value or "")
        if sid.startswith(SID_PREFIX) or NAME_KEY in name:
            detail.delete_rows(row_index)
            removed += 1
    print(f"全部型号: 删除 {removed} 行")

    # 3) 按剩余明细重算大系列汇总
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

    summary = workbook["大系列汇总"]
    s_big = header_index(summary, "大系列")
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

    workbook.save(XLSX)
    print(f"已保存 {XLSX}")
    for name in ("硬饵", "合计"):
        if name == "合计":
            count = sum(item["count"] for item in stats.values())
            families = sum(len(item["families"]) for item in stats.values())
        else:
            count = stats[name]["count"]
            families = len(stats[name]["families"])
        print(f"  {name}: {count} 条 / {families} 小系列")


if __name__ == "__main__":
    main()
