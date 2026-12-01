"""阿赫图巴河西瓜铺（arbuz_store_009）的西瓜与甜瓜价格。

西瓜铺是 `bakhcha_st` 品牌店（kind 1 食品），客户端显示西瓜和甜瓜。
服务端原先没有独立货架，落到食品店总表，两样商品都缺货。

用户 2026-11-07 提供的价格（单位：分，客户端显示除以 100）：

* 西瓜 wmelon_ast（一包 5 份）  银 0.78
  box_10 = 50 份 7.72 / box_20 = 100 份 15.29 / box_50 = 250 份 37.05
* 甜瓜 melon（一包 5 份）       银 0.98
  box_10 = 50 份 9.70 / box_20 = 100 份 19.21 / box_50 = 250 份 46.55

打包价规律：单价 × 盒数 × 0.99 / 0.98 / 0.95（10/20/50 盒三档），
已用 store_packs.json 的每包数量（5）核对过。

用法
----
    python tools/fill_ahtuba_prices.py --dry-run
    python tools/fill_ahtuba_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")

STORE_ID = "arbuz_store_009"  # level_009_ahtuba 的西瓜铺
STOCK = 9999

# systemId -> 银币价（分）
PRICES = {
    # 西瓜：一包 5 份，单价 0.78 银
    "wmelon_ast": 78,
    "box_wmelon_ast_10": 772,    # 50 份
    "box_wmelon_ast_20": 1529,   # 100 份
    "box_wmelon_ast_50": 3705,   # 250 份
    # 甜瓜：一包 5 份，单价 0.98 银
    "melon": 98,
    "box_melon_10": 970,         # 50 份
    "box_melon_20": 1921,        # 100 份
    "box_melon_50": 4655,        # 250 份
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
          f"（西瓜 0.78 银/5 份，甜瓜 0.98 银/5 份）")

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
