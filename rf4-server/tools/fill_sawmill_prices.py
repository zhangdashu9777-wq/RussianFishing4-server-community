"""小型锯木厂（sawmill_02）的木材银币价。

锯木厂在客户端是 kind 6（工业品/材料），服务端复用 `tool_store_012` 货架。
官服那次抓包（北海水域工业品店）没有木材条目，客户端因此显示
「在库房没有」。按用户 2026-11-07 的定价补回银币价：

* 桦木   material_birch_bar   20 银币  -> 2000 分
* 樱桃木 material_cherry_wood 80 银币  -> 8000 分
* 轻木   material_balsa_bar   90 银币  -> 9000 分
* 树瘤   material_kap        110 银币  -> 11000 分
* 打包规格 box_material_<木>_10/20/50 = 单价 × 10/20/50

银币价字段单位是「分」，客户端显示时除以 100。

用法
----
    python tools/fill_sawmill_prices.py --dry-run
    python tools/fill_sawmill_prices.py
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

# 单件价格（分）。打包规格按数量相乘。
WOOD_PRICES = {
    "material_birch_bar": 2000,    # 桦木 20 银币
    "material_cherry_wood": 8000,  # 樱桃木 80 银币
    "material_balsa_bar": 9000,    # 轻木 90 银币
    "material_kap": 11000,         # 树瘤 110 银币
}
PACKS = (10, 20, 50)
DEFAULT_STORES = "tool_store_012,tool_store_01"
STOCK = 9999


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stores", default=DEFAULT_STORES)
    ap.add_argument("--stock", type=int, default=STOCK)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    defs = json.load(open(DEFS_PATH, encoding="utf-8"))
    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data["stores"]

    wanted: dict[str, int] = {}
    for wood, price in WOOD_PRICES.items():
        wanted[wood] = price
        for n in PACKS:
            box = f"box_{wood}_{n}"
            if box in defs:  # 只补客户端定义里真实存在的打包商品
                wanted[box] = price * n

    for store_id in [s.strip() for s in a.stores.split(",") if s.strip()]:
        rows = stores.get(store_id)
        if rows is None:
            print(f"跳过 {store_id}: 数据文件里没有这家店")
            continue
        index = {row[0]: row for row in rows}
        added = updated = 0
        for sid, price in sorted(wanted.items()):
            row = index.get(sid)
            if row is None:
                rows.append([sid, price, 0, a.stock])
                added += 1
            elif list(row[1:3]) != [price, 0]:
                row[1], row[2] = price, 0
                updated += 1
        print(f"{store_id}: {len(rows) - added} -> {len(rows)} 条"
              f"（新增 {added}，改价 {updated}，木料银币价 × 打包数量）")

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
