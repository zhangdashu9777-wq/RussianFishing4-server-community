"""牛奶店（milkstore_viiveri）的奶制品价格。

牛奶店是 `farm_food` 品牌店，客户端显示 4 类奶制品（刚挤出的牛奶、奶渣、
酸奶油、奶酪），每类各有单件和 10/20/50 打包规格。服务端原先没有独立
货架，落到食品店总表，奶制品全部缺货。

用户 2026-11-07 提供的价格（单位：分，客户端显示除以 100）：

* 刚挤出的牛奶  1 份 0.95 / 10 份 9.41 / 20 份 18.62 / 50 份 45.13
* 奶渣         1 份 1.25 / 10 份 12.38 / 20 份 24.50 / 50 份 59.38
* 酸奶油       1 份 1.35 / 10 份 13.37 / 20 份 26.46 / 50 份 64.13
* 奶酪         10 份 5.80（客户端的 100/200/500 档是批量价：
                0.58 × 数量 × 0.99/0.98/0.95 = 57.42/113.68/275.50，
                所以单份价按 0.58 下发即可）

用法
----
    python tools/fill_milkstore_prices.py --dry-run
    python tools/fill_milkstore_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")

STORE_ID = "milkstore_viiveri"
STOCK = 9999

# systemId -> 银币价（分）
PRICES = {
    # 刚挤出的牛奶：1 / 10 / 20 / 50 份
    "farm_milk": 95,
    "box_farm_milk_10": 941,
    "box_farm_milk_20": 1862,
    "box_farm_milk_50": 4513,
    # 奶渣：1 / 10 / 20 / 50 份
    "farm_c_cheese": 125,
    "box_farm_c_cheese_10": 1238,
    "box_farm_c_cheese_20": 2450,
    "box_farm_c_cheese_50": 5938,
    # 酸奶油：1 / 10 / 20 / 50 份
    "farm_s_cream": 135,
    "box_farm_s_cream_10": 1337,
    "box_farm_s_cream_20": 2646,
    "box_farm_s_cream_50": 6413,
    # 奶酪：单份 0.58；10 份 5.80；20/50 份按 98%/95% 批量折扣
    "farm_cheese": 58,
    "box_farm_cheese_10": 580,
    "box_farm_cheese_20": 1137,
    "box_farm_cheese_50": 2755,
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stock", type=int, default=STOCK)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = json.load(open(STORE_PATH, encoding="utf-8"))
    rows = [[sid, price, 0, a.stock] for sid, price in PRICES.items()]
    old = data["stores"].get(STORE_ID)
    data["stores"][STORE_ID] = rows
    print(f"{STORE_ID}: {len(old) if old else 0} -> {len(rows)} 条"
          f"（牛奶 95 分、奶渣 125 分、酸奶油 135 分、奶酪 58 分；库存 {a.stock}）")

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
