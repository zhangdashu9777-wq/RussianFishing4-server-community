"""设置房屋价格（data/travel_rules.json 的 houses 表）。

房屋走 `housestore_*` + 3/33 购买路径，价格从 travel_rules.json 读取：

* `silver_cents` 银币（分），界面显示除以 100
* `gold` 金币（分），22/1 价格表下发；`gold_sale` 是 22/5 的折扣价

用法
----
    python tools/set_house_price.py --house level_012_north_sea_house --silver 44998
    python tools/set_house_price.py --house level_003_viiveri_lake_house --silver 28500 --gold 59
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRAVEL_PATH = os.path.join(ROOT, "data", "travel_rules.json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--house", required=True, help="houses 表的 key，例如 level_012_north_sea_house")
    ap.add_argument("--silver", type=float, default=None, help="银币价，例如 44998")
    ap.add_argument("--gold", type=float, default=None, help="金币价，例如 59")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    rules = json.load(open(TRAVEL_PATH, encoding="utf-8"))
    house = rules["houses"].get(a.house)
    if house is None:
        raise SystemExit(f"travel_rules.json 里没有 {a.house}；可选：{sorted(rules['houses'])}")

    before = (house.get("silver_cents"), house.get("gold"),
              house.get("gold_sale"), house.get("gold_premium_sale"))
    if a.silver is not None:
        house["silver_cents"] = round(a.silver * 100)
    if a.gold is not None:
        # 金币字段单位同样是「分」；gold_sale 按原折扣比例同步，
        # 保证 22/1 与 22/5 显示的数值一致。
        old_gold = house.get("gold") or 0
        old_sale = house.get("gold_sale") or 0
        new_gold = round(a.gold * 100)
        house["gold"] = new_gold
        if old_gold > 0 and old_sale > 0:
            house["gold_sale"] = round(new_gold * old_sale / old_gold)
    after = (house.get("silver_cents"), house.get("gold"),
             house.get("gold_sale"), house.get("gold_premium_sale"))
    print(f"{a.house}: (silver_cents, gold, gold_sale, gold_premium_sale)")
    print(f"  {before} -> {after}")
    if after[0] is not None:
        print(f"  银币 {after[0] / 100:.2f}")
    if after[1] is not None:
        print(f"  金币 {after[1] / 100:.2f}（折扣价 {after[2] / 100 if after[2] else 0:.2f}）")

    if a.dry_run:
        print("[dry-run] 不写文件")
        return
    backup = TRAVEL_PATH + f".bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(TRAVEL_PATH, backup)
    json.dump(rules, open(TRAVEL_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"已写入 {TRAVEL_PATH}（备份 {os.path.basename(backup)}）")


if __name__ == "__main__":
    main()
