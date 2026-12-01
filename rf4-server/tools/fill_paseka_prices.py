"""苏拉河养蜂场（paseka_sura）的蜂蜜与蜂蜜酒价格。

养蜂场是 `nepravilniy_med` 品牌店（kind 1 食品），客户端显示椴树蜂蜜和
蜂蜜酒。服务端原先没有独立货架，落到食品店总表，两样商品都缺货。

用户 2026-11-07 提供的价格（单位：分，客户端显示除以 100）：

* 椴树蜂蜜 pm_honey_l（一包 5 份）          银 4.90
  box_10 = 50 份 48.51 / box_20 = 100 份 96.04 / box_50 = 250 份 232.75
* 蜂蜜酒 pm_medovuha（一包 2 份）           银 54.80 / 金 0.08
  box_10 = 20 份 542.52 / 0.79；box_20 = 40 份 1074.08 / 1.57；
  box_50 = 100 份 2603.00 / 3.80

打包价规律与客户端一致：单价 × 盒数 × 0.99 / 0.98 / 0.95
（10/20/50 盒三档），已用 store_packs.json 的每包数量核对过。

用法
----
    python tools/fill_paseka_prices.py --dry-run
    python tools/fill_paseka_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")

STORE_ID = "paseka_sura"
STOCK = 9999

# systemId -> (银币分, 金币分)
PRICES = {
    # 椴树蜂蜜：一包 5 份，单价 4.90 银
    "pm_honey_l": (490, 0),
    "box_pm_honey_l_10": (4851, 0),    # 50 份
    "box_pm_honey_l_20": (9604, 0),    # 100 份
    "box_pm_honey_l_50": (23275, 0),   # 250 份
    # 蜂蜜酒：一包 2 份，单价 54.80 银 / 0.08 金
    "pm_medovuha": (5480, 8),
    "box_pm_medovuha_10": (54252, 79),    # 20 份
    "box_pm_medovuha_20": (107408, 157),  # 40 份
    "box_pm_medovuha_50": (260300, 380),  # 100 份
    # 纪念版变体（客户端同品牌目录里也有，未给官方价时按主商品同价占位，
    # 否则商店里这几行会显示「在库房没有」）。
    "pm_medovuha_g": (5480, 8),        # 7周年纪念蜂蜜酒
    "pm_medovuha_g_8": (5480, 8),      # 蜂蜜酒 周年纪念版
    "pm_medovuha_alcfree": (5480, 8),  # ‘真蜜’蜂蜜酒（无酒精）
    "pm_medovuha_alcfree_g": (5480, 8),# 蜂蜜酒-九周年纪念版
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
    print(f"{STORE_ID}: {len(old) if old else 0} -> {len(rows)} 条"
          f"（椴树蜂蜜 4.90 银/5 份；蜂蜜酒 54.80 银 + 0.08 金/2 份）")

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
