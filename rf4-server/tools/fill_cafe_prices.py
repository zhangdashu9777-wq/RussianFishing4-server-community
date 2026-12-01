"""铜壶咖啡车（cafestore_18）的价格。

咖啡车是 `cafe_ukleyka` 品牌店（level_018_moskitnoe），客户端显示招牌热狗、
小杯咖啡、大杯咖啡。服务端原先落到食品店总表，三样商品都缺货。

用户 2026-11-07 提供的价格（单位：分，客户端显示除以 100）：

* 招牌热狗 hd_box        1 份   银 4.90 / 金 0.01
* 小杯咖啡 small_coffee  1 份   银 18.90 / 金 0.04
* 大杯咖啡 big_coffee    2 份   银 33.90 / 金 0.06

用法
----
    python tools/fill_cafe_prices.py --dry-run
    python tools/fill_cafe_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")

STORE_ID = "cafestore_18"
STOCK = 9999

# systemId -> (银币分, 金币分)
PRICES = {
    "hd_box": (490, 1),         # 招牌热狗 4.90 / 0.01
    "small_coffee": (1890, 4),  # 小杯咖啡 18.90 / 0.04
    "big_coffee": (3390, 6),    # 大杯咖啡 33.90 / 0.06（2 份）
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stock", type=int, default=STOCK)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = json.load(open(STORE_PATH, encoding="utf-8"))
    rows = [[sid, silver, gold, a.stock] for sid, (silver, gold) in PRICES.items()]
    old = data["stores"].get(STORE_ID)
    data["stores"][STORE_ID] = rows
    print(f"{STORE_ID}: {len(old) if old else 0} -> {len(rows)} 条（热狗 4.90、小杯咖啡 18.90、大杯咖啡 33.90）")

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
