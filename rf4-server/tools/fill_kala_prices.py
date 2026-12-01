"""KALA 商店（kala_store_003）与「库里家」房屋的价格。

KALA 商店是品牌店（客户端 strings2 = kala），显示 KALA 品牌的蜜饮、伏特加
和熏鳟鱼。服务端原先没有独立货架，落到食品店总表，KALA 商品全部缺货。

用户 2026-11-07 提供的价格（单位：分，客户端显示除以 100）：

* KALA 香草蜜饮 kala_bot      银 169.70 / 金 0.26
* KALA 香草蜜饮礼盒 kala_12pack  单价 × 24
* 熏鳟鱼 sm_trout（5 份装）    银 17.90

「库里家」是 level_003_viiveri_lake_house（房屋，走 3/33 + housestore_003）：
银币 28500，金币 59。银币写 data/travel_rules.json 的 silver_cents（分），
金币写 gold（22/1 价格表用）；22/5 的折扣价 gold_sale 保持 5900 不变。

用法
----
    python tools/fill_kala_prices.py --dry-run
    python tools/fill_kala_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")
TRAVEL_PATH = os.path.join(ROOT, "data", "travel_rules.json")

STORE_ID = "kala_store_003"
STOCK = 9999
KALA_BOT_SILVER = 16970  # 169.70 银币
KALA_BOT_GOLD = 26       # 0.26 金币
PACK_MULTIPLIER = 24     # 礼盒按 24 倍单价
SM_TROUT_SILVER = 1790   # 5 份 17.90 银币

HOUSE_ID = "level_003_viiveri_lake_house"
HOUSE_SILVER_CENTS = 2850000  # 28500 银币
HOUSE_GOLD = 5900             # 59 金币


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stock", type=int, default=STOCK)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    rows = [
        ["kala_bot", KALA_BOT_SILVER, KALA_BOT_GOLD, a.stock],
        ["kala_12pack", KALA_BOT_SILVER * PACK_MULTIPLIER,
         KALA_BOT_GOLD * PACK_MULTIPLIER, a.stock],
        ["sm_trout", SM_TROUT_SILVER, 0, a.stock],
    ]
    data = json.load(open(STORE_PATH, encoding="utf-8"))
    old = data["stores"].get(STORE_ID)
    data["stores"][STORE_ID] = rows
    print(f"{STORE_ID}: {len(old) if old else 0} -> {len(rows)} 条"
          f"（蜜饮 {KALA_BOT_SILVER / 100:.2f} 银 / {KALA_BOT_GOLD / 100:.2f} 金，"
          f"礼盒 ×{PACK_MULTIPLIER}，熏鳟鱼 {SM_TROUT_SILVER / 100:.2f} 银）")

    rules = json.load(open(TRAVEL_PATH, encoding="utf-8"))
    house = rules["houses"].get(HOUSE_ID)
    if house is None:
        raise SystemExit(f"travel_rules.json 里没有 {HOUSE_ID}")
    before = (house.get("silver_cents"), house.get("gold"))
    house["silver_cents"] = HOUSE_SILVER_CENTS
    house["gold"] = HOUSE_GOLD
    print(f"{HOUSE_ID}: 银币 {before[0]} -> {HOUSE_SILVER_CENTS} 分"
          f"（{HOUSE_SILVER_CENTS / 100:.2f} 银币），"
          f"金币 {before[1]} -> {HOUSE_GOLD}（{HOUSE_GOLD / 100:.2f} 金币）")

    if a.dry_run:
        print("[dry-run] 不写文件")
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for path in (STORE_PATH, TRAVEL_PATH):
        shutil.copy2(path, f"{path}.bak-{stamp}")
    json.dump(data, open(STORE_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, separators=(",", ":"))
    json.dump(rules, open(TRAVEL_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"已写入 {STORE_PATH} 与 {TRAVEL_PATH}（备份后缀 .bak-{stamp}）")


if __name__ == "__main__":
    main()
