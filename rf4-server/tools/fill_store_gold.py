"""把渔具店里「客户端目录有、22/1 却没有价格」的商品补成金币商品。

背景
----
客户端商店列表由本地物品定义按类别过滤生成，22/1 只提供价格/库存。
抓包的官服价格表只含**在售**商品，下架商品（例如 Trident Admiral 系列、
类别 52 的卷线器）一条都没有，客户端因此显示 `kDlg_Shop_OutOfStock`
（在库房没有）。用户要求这些商品按 300 金币出售、库存给到 9999。
金币价字段的单位也是「分」（官服自制拟饵 5~99 = 0.05~0.99 金币、
铁锹 38 = 0.38 金币），300 金币要写 30000。

类别来源
--------
客户端 `bikcadfljfo.dobmnlcamjj` 的 kind -> 允许类别（反编译 0x7ffaeacb8080）：

* kind 0 钓鱼站/品牌钓具店：KIND0_CATS
* kind 2 修理店/工坊：KIND2_CATS（卷线器 52、摇把 34、线杯 8 都在这里，
  钓鱼站界面同样会显示这些商品，所以补全要并上）

用法
----
    python tools/fill_store_gold.py --dry-run
    python tools/fill_store_gold.py                 # 写入 300 金币 / 库存 9999
    python tools/fill_store_gold.py --silver 10000 --gold 50
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")
DEFS_PATH = os.path.join(ROOT, "data", "item_defs.json")

# 客户端 bikcadfljfo.dobmnlcamjj 的 kind -> 允许类别（反编译 0x7ffaeacb8080）
KIND0_CATS = {3, 6, 11, 12, 13, 14, 15, 17, 18, 19, 20, 21, 22, 23, 24, 25,
              27, 28, 29, 30, 31, 33, 35, 37, 38, 44, 45, 47, 57, 58, 59,
              60, 61, 79}
KIND2_CATS = {4, 5, 7, 8, 9, 10, 34, 36, 48, 49, 50, 51, 52, 53, 54, 81}
FISHING_CATS = KIND0_CATS | KIND2_CATS
# 非零售品：奖章、新年奖品、卡片、房屋、高级账号。
EXCLUDE_CATEGORIES = {71, 72, 73, 74, 75, 76, 78}

DEFAULT_STORES = "fishingstore_012,fishing_store_01,fishing_store_02"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stores", default=DEFAULT_STORES)
    ap.add_argument("--silver", type=int, default=0,
                    help="补全条目的银币价（分），默认 0 = 不设银币价")
    ap.add_argument("--gold", type=int, default=30000,
                    help="补全条目的金币价（分），默认 30000 = 300.00 金币")
    ap.add_argument("--stock", type=int, default=9999, help="库存（默认 9999）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    defs = json.load(open(DEFS_PATH, encoding="utf-8"))
    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data["stores"]
    targets = [s.strip() for s in a.stores.split(",") if s.strip()]

    # 补全目录 = 钓鱼站 + 工坊类别里的全部商品，去掉非零售类别。
    catalog = {sid for sid, row in defs.items()
               if isinstance(row, list) and len(row) >= 2
               and int(row[1]) in FISHING_CATS
               and int(row[1]) not in EXCLUDE_CATEGORIES}
    stopped = {sid for sid, row in defs.items()
               if isinstance(row, list) and len(row) >= 3 and int(row[2]) & 1}

    for store_id in targets:
        rows = stores.get(store_id)
        if rows is None:
            print(f"跳过 {store_id}: 数据文件里没有这家店")
            continue
        have = {row[0] for row in rows}
        missing = sorted((catalog | stopped) - have)
        for sid in missing:
            rows.append([sid, a.silver, a.gold, a.stock])
        # 已有条目的停产商品同样按用户要求定价（官服表里不会出现它们，
        # 这里兜底处理，防止旧数据残留 0 价格）。
        repriced = 0
        for row in rows:
            if row[0] in stopped and list(row[1:]) != [a.silver, a.gold, a.stock]:
                row[1:] = [a.silver, a.gold, a.stock]
                repriced += 1
        print(f"{store_id}: {len(rows) - len(missing)} -> {len(rows)} 条"
              f"（补 {len(missing)}，改价 {repriced}，"
              f"{a.silver} 分 = {a.silver / 100:.2f} 银币 / {a.gold} 金币 / 库存 {a.stock}）")

    if a.dry_run:
        print("[dry-run] 不写文件")
        return
    backup = STORE_PATH + f".bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(STORE_PATH, backup)
    json.dump(data, open(STORE_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, separators=(",", ":"))
    print(f"已写入 {STORE_PATH}（备份 {os.path.basename(backup)}）")


if __name__ == "__main__":
    main()
