"""修正「拟饵系列表.xlsx」：把维基虫从软饵大系列中拆出来。

判定口径（与客户端商店「拟饵」页的「维基虫」分组一致，2026-11-13 用户截图核对）：
* ``wacky`` 前缀全部 6 个系列（Nasty Worm 2.5/4.5/7、Stinky Stick 2.5/4.5/6.5）；
* ``softplastic`` 前缀中家族 systemId 含 worm / stick 的 12 个系列
  （Active W-Stick、King Stick、Super Worm、RibWorm、MegaWorm），
  但 ``syb_realworm``（Real Worm）是盘旋软饵，客户端显示「软饵」，不拆。
合计 18 个系列 131 条。

不拆的相邻项：
* ``sw`` 的 Flyingworm / Jelly Worm → 形式是「硅胶海虫」；
* ``fire`` 的 Fire stick / Fire Tubes → 形式是「吸引成分」；
* ``softplastic`` 的 tube 系列 → 形式是「管状软饵」。

脚本只改三个工作表的「大系列」列，并重算汇总里的软饵行、插入维基虫行；
原文件先备份为同目录 ``拟饵系列表.bak-20261113.xlsx``（已存在则不覆盖）。
脚本幂等：重复运行不会重复插行。

用法：
    python tools/fix_lure_family_vikiworm.py
"""

from __future__ import annotations

import os
import shutil
from copy import copy

from openpyxl import load_workbook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XLSX = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.xlsx")
BACKUP = os.path.join(ROOT, "data", "F_DATA", "拟饵系列表.bak-20261113.xlsx")

VIKI = "维基虫"
SOFT = "软饵"

# 18 个维基虫系列（客户端商店「维基虫」页）
VIKI_FAMILIES = {
    # wacky 前缀：Red Man Tackles 的 Nasty Worm / Stinky Stick
    "rmt_nasty_worm_25", "rmt_nasty_worm_45", "rmt_nasty_worm_70",
    "rmt_stinky_stick_25", "rmt_stinky_stick_45", "rmt_stinky_stick_65",
    # softplastic 前缀：Lynns 的 W-Stick / King Stick / Super Worm
    "Active_W-Stick_2.5", "Active_W-Stick_5.0", "Active_W-Stick_7.0",
    "King_Stick_2.5", "King_Stick_4.0", "King_Stick_5.5",
    "Super_Worm_2.0", "Super_Worm_4.0", "Super_Worm_5.5",
    # softplastic 前缀：Texas Lures 的 RibWorm / MegaWorm
    "txl_RibWorm", "txl_MegaWorm_7", "txl_MegaWorm_10",
}


def header_index(ws, wanted: str) -> int:
    """返回表头中某列的下标（0 起）。"""
    for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
        for index, value in enumerate(row):
            if value == wanted:
                return index
    raise KeyError(f"表头缺少列：{wanted}")


def mark_rows(ws, count: int, big_index: int, family_index: int) -> int:
    """把指定 family 的大系列由「软饵」改为「维基虫」，返回改动行数。"""
    changed = 0
    for row in ws.iter_rows(min_row=2, max_row=count):
        big = row[big_index].value
        family = row[family_index].value
        if big == SOFT and family in VIKI_FAMILIES:
            row[big_index].value = VIKI
            changed += 1
    return changed


def copy_style(source, target):
    """复制单元格样式。"""
    if source.has_style:
        target.font = copy(source.font)
        target.fill = copy(source.fill)
        target.border = copy(source.border)
        target.alignment = copy(source.alignment)
        target.number_format = source.number_format


def main():
    if not os.path.exists(BACKUP):
        shutil.copy2(XLSX, BACKUP)
        print(f"已备份 {BACKUP}")

    workbook = load_workbook(XLSX)

    # 1) 小系列 / 全部型号：改大系列列
    for sheet_name in ("小系列", "全部型号"):
        ws = workbook[sheet_name]
        big_index = header_index(ws, "大系列")
        family_index = header_index(ws, "family_id")
        changed = mark_rows(ws, ws.max_row, big_index, family_index)
        print(f"{sheet_name}: 改动 {changed} 行")

    # 2) 大系列汇总：重算软饵行，插入维基虫行
    ws = workbook["大系列汇总"]
    big_index = header_index(ws, "大系列")
    rows = list(ws.iter_rows(min_row=2, max_row=ws.max_row))
    soft_row = next(row for row in rows if row[big_index].value == SOFT)

    # 从「全部型号」重算条数、官服在售、自制、其它渠道（其它=非普通钓鱼站）
    detail = workbook["全部型号"]
    d_big = header_index(detail, "大系列")
    d_family = header_index(detail, "family_id")
    d_channel = header_index(detail, "销售渠道")
    d_onsale = header_index(detail, "官服在售(钓鱼站)")
    stats = {VIKI: [0, 0, 0, 0], SOFT: [0, 0, 0, 0]}
    families = {VIKI: set(), SOFT: set()}
    for row in detail.iter_rows(min_row=2, max_row=detail.max_row, values_only=True):
        big = row[d_big]
        if big not in stats:
            continue
        channel = str(row[d_channel] or "")
        stats[big][0] += 1
        stats[big][1] += 1 if row[d_onsale] == "是" else 0
        stats[big][2] += 1 if "自制拟饵店" in channel else 0
        stats[big][3] += 1 if channel != "普通钓鱼站" else 0
        families[big].add(row[d_family])

    # 软饵行：条数、小系列数、prefix、官服、自制、其它
    soft_values = [
        SOFT, stats[SOFT][0], len(families[SOFT]),
        "fire、gmh、hm、okt、sf、shad、shr、softplastic、sw",
        stats[SOFT][1], stats[SOFT][2], stats[SOFT][3],
    ]
    for index, value in enumerate(soft_values):
        soft_row[index].value = value

    # 已有维基虫行则更新，否则在软饵行后插入
    existing = next((row for row in rows if row[big_index].value == VIKI), None)
    if existing is None:
        insert_at = soft_row[0].row + 1
        ws.insert_rows(insert_at)
        target = [ws.cell(row=insert_at, column=col) for col in range(1, len(soft_values) + 1)]
        for source, cell in zip(soft_row, target):
            copy_style(source, cell)
        existing = target
    viki_values = [
        VIKI, stats[VIKI][0], len(families[VIKI]),
        "softplastic、wacky",
        stats[VIKI][1], stats[VIKI][2], stats[VIKI][3],
    ]
    for index, value in enumerate(viki_values):
        existing[index].value = value

    workbook.save(XLSX)
    print(f"已保存 {XLSX}")
    print(f"软饵：{stats[SOFT][0]} 条 / {len(families[SOFT])} 小系列")
    print(f"维基虫：{stats[VIKI][0]} 条 / {len(families[VIKI])} 小系列")


if __name__ == "__main__":
    main()
