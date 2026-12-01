"""北顿涅茨河面包房（bakery_013）的食品价格。

面包房是 kind 1 食品店，服务端复用 `foodstore_volhov` 货架。用户 2026-11-07
提供的 6 个商品价格（单位：分，客户端显示除以 100）：

* 小麦粉 20 份   box_ff_wheat_flour_20   银 24.90 / 金 0.24
* 玉米面 20 份   box_ff_cornflour_20     银 74.90 / 金 0.74
* 当地面包 5 份  rye_bread_r             银 1.45
* 家里做的油脂 12 份 hm_lard（自制培根）  银 12.90
* 辣椒伏特加酒 2 份  gorilka             银 119.60 / 金 0.16
* 白干儿 10 份    pervach               银 299.60 / 金 0.39

写进食品店总表后，bakery_013 以及所有走 foodstore_volhov 的食品店都会
拿到这些价格。

用法
----
    python tools/fill_bakery_prices.py --dry-run
    python tools/fill_bakery_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")

STOCK = 9999
# systemId -> (银币分, 金币分)
PRICES = {
    "box_ff_wheat_flour_20": (2490, 24),   # 小麦粉 20 份
    "box_ff_cornflour_20": (7490, 74),     # 玉米面 20 份
    "rye_bread_r": (145, 0),               # 当地面包 5 份
    "hm_lard": (1290, 0),                  # 家里做的油脂 12 份
    "gorilka": (11960, 16),                # 辣椒伏特加酒 2 份
    "pervach": (29960, 39),                # 白干儿 10 份
}
TARGETS = "foodstore_volhov,food_store_02"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stores", default=TARGETS)
    ap.add_argument("--stock", type=int, default=STOCK)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data["stores"]
    for store_id in [s.strip() for s in a.stores.split(",") if s.strip()]:
        rows = stores.get(store_id)
        if rows is None:
            print(f"跳过 {store_id}: 数据文件里没有这家店")
            continue
        index = {row[0]: row for row in rows}
        added = updated = 0
        for sid, (silver, gold) in PRICES.items():
            row = index.get(sid)
            if row is None:
                rows.append([sid, silver, gold, a.stock])
                added += 1
            elif list(row[1:3]) != [silver, gold]:
                row[1], row[2] = silver, gold
                updated += 1
        print(f"{store_id}: {len(rows) - added} -> {len(rows)} 条"
              f"（新增 {added}，改价 {updated}）")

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
