"""把 `data/reel_oils.json` 里的轮油银币价写进商店货架。

用户 2026-11-15 给了 21 种轮油的名称/银币价/耐久加成/抛投加成；属性表
存在 `data/reel_oils.json`，本工具只负责把 `silver_cents` 同步到
`data/store_items.json` 的每一行轮油（三个钓鱼站货架都有）。

价格单位与 22/1 一致：**分**（客户端显示 = 分 ÷ 100），所以 4.9 银币
写成 490。金币价清零，库存保留原值（缺失时补 9999）。

用法::

    python tools/set_reel_oil_prices.py --dry-run
    python tools/set_reel_oil_prices.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OILS_PATH = os.path.join(ROOT, "data", "reel_oils.json")
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")
DEFAULT_STOCK = 9999


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stock", type=int, default=DEFAULT_STOCK)
    args = ap.parse_args()

    oils = json.load(open(OILS_PATH, encoding="utf-8"))["oils"]
    prices = {sid: int(row.get("silver_cents") or 0) for sid, row in oils.items()}
    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data.get("stores") or {}

    changed = 0
    for store_id, rows in stores.items():
        for index, row in enumerate(rows):
            if not isinstance(row, list) or not row:
                continue
            sid = row[0]
            if sid not in prices:
                continue
            silver = prices[sid]
            if silver <= 0:
                print(f"跳过 {store_id} {sid}：属性表里没有正银币价")
                continue
            stock = int(row[3]) if len(row) > 3 and int(row[3] or 0) > 0 \
                else args.stock
            new = [sid, silver, 0, stock]
            if new != list(row):
                rows[index] = new
                changed += 1
                print(f"{store_id:20s} {sid:16s} -> {silver/100:.2f} 银币，库存 {stock}")

    print(f"共 {len(stores)} 家店，{changed} 行需要更新")
    if args.dry_run or not changed:
        return
    backup = STORE_PATH + time.strftime(".bak-reeloil-%Y%m%d-%H%M%S")
    shutil.copy2(STORE_PATH, backup)
    # 先写临时文件再原子替换：服务端按 mtime 热重载，不能让它读到半截 JSON。
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=None, separators=(",", ":"))
    os.replace(tmp, STORE_PATH)
    print(f"已写入 {STORE_PATH}（备份 {os.path.basename(backup)}）")


if __name__ == "__main__":
    main()
