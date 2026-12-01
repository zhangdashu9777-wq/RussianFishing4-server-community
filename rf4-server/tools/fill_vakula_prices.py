"""挖苦啦商店（vakula_013）的官服价格。

vakula_013 是 ataman（阿塔曼）品牌店，客户端按品牌组 `ataman` 过滤货架，
显示该品牌的浮漂（类别 28）、钩（类别 12）和手竿（类别 3）。服务端原先
没有这家店的独立货架，会落到渔具店总表，价格与官服不一致。这里按用户
2026-11-07 提供的官服价格建立独立货架。

价格单位：字段都是「分」，客户端显示时除以 100。
银 13.90 = 1390；金 0.28 = 28。

用法
----
    python tools/fill_vakula_prices.py --dry-run
    python tools/fill_vakula_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")

STORE_ID = "vakula_013"
STOCK = 9999

# systemId -> (银币分, 金币分)
PRICES = {
    # 浮漂（类别 28）
    "bob_25195": (1390, 0),    # Leader -2.0        银 13.90
    "bob_25196": (1490, 0),    # Leader -3.5        银 14.90
    "bob_25197": (2890, 28),   # Leader -2.0 LED    银 28.90 / 金 0.28
    "bob_25198": (3190, 31),   # Leader -3.5 LED    银 31.90 / 金 0.31
    "bob_25199": (5890, 55),   # Match -10 LED      银 58.90 / 金 0.55
    "bob_25200": (6290, 56),   # Match -13 LED      银 62.90 / 金 0.56
    "bob_25201": (4980, 49),   # 执伟刺 -90 LED     银 49.80 / 金 0.49
    # 钩（类别 12）
    "hook_20869": (1980, 0),   # 钓饵的鱼钩 S4/0    银 19.80
    "hook_20862": (890, 0),    # standard S16       银 8.90
    "hook_20863": (890, 0),    # standard S12       银 8.90
    "hook_20864": (930, 0),    # standard S8        银 9.30
    "hook_20865": (950, 0),    # standard S4        银 9.50
    "hook_20866": (990, 0),    # standard S1        银 9.90
    "hook_20867": (1040, 0),   # standard S2/0      银 10.40
    "hook_20868": (1090, 0),   # standard S4/0      银 10.90
    # 手竿（类别 3）
    "tele_10180_4": (84860, 0),   # Атаман L4   银 848.60
    "tele_10180_5": (89860, 0),   # Атаман L5   银 898.60
    "tele_10180_6": (94860, 0),   # Атаман L6   银 948.60
    "tele_10180_7": (99860, 0),   # Атаман L7   银 998.60
    "tele_10180_8": (110336, 0),  # Атаман L8   银 1103.36
    "tele_10179_4": (84860, 0),   # Атаман UL4  银 848.60
    "tele_10179_5": (89860, 0),   # Атаман UL5  银 898.60
    "tele_10179_6": (94860, 0),   # Атаман UL6  银 948.60
    "tele_10179_7": (99860, 0),   # Атаман UL7  银 998.60
    "tele_10179_8": (110336, 0),  # Атаман UL8  银 1103.36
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
          f"（浮漂 7、钩 8、手竿 10，库存 {a.stock}）")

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
