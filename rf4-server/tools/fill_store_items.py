"""按客户端物品类别补全 22/1 价格表，让商店不再显示“在库房没有”。

客户端商店界面按本地物品定义表列商品，22/1 只提供价格和库存
（bkcgemhagon：str8 systemId、i64 银币价[分]、i64 金币价、i32 库存）。
价格 < 1 或库存 < 1 都会显示 `kDlg_Shop_OutOfStock`（在库房没有），
所以缺货有两种：条目不在 22/1 里，或条目价格/库存为 0。

客户端按物品定义里的**类别**（定义 +0x48）和商店配置过滤出本店目录，
因此补全的正确粒度是类别，而不是 systemId 前缀：
工业品商店只认类别 41（工具）和 42（材料），此前按前缀补只补进了
box_/syb_ 等客户端根本不显示的条目，真正的 `hvz_b_grinder` 反而漏掉。

用法:
    python tools/fill_store_items.py --dry-run  # 只看统计
    python tools/fill_store_items.py            # 写入 data/store_items.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(ROOT, "data", "store_items.json")
DEFS_PATH = os.path.join(ROOT, "data", "item_defs.json")

# 22/1 的价格字段单位是“分”：客户端 UI 显示价格时除以 100。
PRICE_SILVER = 10000   # 100.00 银币
PRICE_GOLD = 0
STOCK = 1000

# 各店的核心类别（客户端 ffnjofkofke 的商店类型 -> 允许类别）。
# 取自 GameAssembly 里 bikcadfljfo.dobmnlcamjj 的 switch：
#   类型 1 = 26 食品、类型 6 = 41 工具 + 42 材料、类型 3 = 40 地图 + 43 钱包 + 80 书、
#   类型 4/8 = 39 船票、类型 5 = 43 钱包。
# 钓鱼店/品牌店的配件类别在运行时用“该店已有条目的类别”自动补齐。
CORE_CATEGORIES = {
    "tool_store": {41, 42},
    "food_store": {26},
    "cafestore": {26},
    "farmstore": {18, 19, 26},
    "admin": {40, 80},
    "atm_": {43},
}

# 不参与自动补全的类别：奖章、新年奖品、卡片、房屋、高级账号等非零售品。
EXCLUDE_CATEGORIES = {71, 72, 73, 74, 75, 76, 78}


def load_defs() -> tuple[dict[str, list], dict[int, set[str]]]:
    data = json.load(open(DEFS_PATH, encoding="utf-8"))
    by_cat: dict[int, set[str]] = defaultdict(set)
    for sid, v in data.items():
        if isinstance(v, list) and len(v) >= 2:
            by_cat[int(v[1])].add(sid)
    return data, by_cat


def core_categories(store_id: str) -> set[int]:
    for prefix, cats in CORE_CATEGORIES.items():
        if store_id.startswith(prefix):
            return set(cats)
    return set()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    defs, by_cat = load_defs()
    data = json.load(open(STORE_PATH, encoding="utf-8"))
    stores = data["stores"]

    report = []
    for store_id, items in stores.items():
        have = {it[0] for it in items}
        core = core_categories(store_id)
        if core:
            # 有明确商店类型的店（工业品/食品/农场/ATM/管理）只按核心类别补：
            # 官方 22/1 里夹带的其它类别（盒子、线杯等）客户端不显示，
            # 按“已有类别并集”补只会把响应撑大。
            cats = set(core)
            if store_id.startswith(("food_store", "cafestore", "farmstore")):
                cats.add(55)  # 食品/饵料盒（打包商品）确实在这些店里卖
        else:
            # 钓鱼店/品牌店的目录横跨多个分类标签，用官方条目出现过的
            # 类别并集补全，避免漏掉长尾商品。
            cats = {int(defs[it[0]][1]) for it in items
                    if it[0] in defs and isinstance(defs[it[0]], list)
                    and len(defs[it[0]]) >= 2}
        cats -= EXCLUDE_CATEGORIES

        targets = set()
        for c in sorted(cats):
            targets |= by_cat.get(c, set())
        missing = sorted(targets - have)

        # 只标金币价的商品补一份 100 银币价，让银币购买按钮可用（ATM 钱包除外）。
        silver_filled = 0
        if not store_id.startswith("atm_"):
            for it in items:
                if it[1] < 1 and it[2] >= 1:
                    it[1] = PRICE_SILVER
                    silver_filled += 1

        report.append((store_id, len(items), len(missing), silver_filled,
                       sorted(cats)))
        for item_id in missing:
            items.append([item_id, PRICE_SILVER, PRICE_GOLD, STOCK])

    for store_id, before, added, filled, cats in report:
        print(f"{store_id}: {before} -> {before + added} (+{added})，"
              f"纯金币补银币价 {filled}，类别 {cats}")

    if a.dry_run:
        return

    backup = STORE_PATH + f".bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(STORE_PATH, backup)
    json.dump(data, open(STORE_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, separators=(",", ":"))
    print(f"已写入 {STORE_PATH}（备份 {os.path.basename(backup)}）")


if __name__ == "__main__":
    main()
