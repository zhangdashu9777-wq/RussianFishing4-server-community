"""给账号补一批烹调食材/厨具（默认只预览，不写库）。

只补“非鱼”材料：鱼类要自己钓（配方里每种鱼料理都接受多种鱼），商店能买到的
辅料和厨具由这里一次性补齐，方便把 43 个烹调配方逐个试一遍。

用法：
    python tools/give_food.py                 # 预览：列出会补的物品
    python tools/give_food.py --apply         # 真正写入
    python tools/give_food.py --userid 1000001 --qty 50 --apply
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import craft, items  # noqa: E402
from rf4state import accounts, inventory  # noqa: E402

# 鱼类 systemId 在商店物品表里没有定义；用这个判断“是不是鱼”。
# 鱼不能补（要靠钓），其余材料/厨具都可以补。
def is_fish(system_id: str) -> bool:
    return items.item_definition(system_id) is None


def collect() -> dict[str, int]:
    """所有烹调配方需要的非鱼物品 -> 需求量（每个配方按槽位数量累计）。"""
    need: dict[str, int] = {}
    for _rid, rec in craft.recipes().items():
        if rec.get("skill") != craft.COOK_CATEGORY:
            continue
        for slot in (rec.get("materials") or []) + (rec.get("tools") or []):
            ids = [i for i in (slot.get("items") or []) if not is_fish(i)]
            if not ids:
                continue
            # 允许多种替代物品时只补第一种，避免重复堆。
            qty = craft.required_quantity(slot)
            need[ids[0]] = need.get(ids[0], 0) + qty
    return need


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--userid", type=int, default=None,
                    help="目标账号；默认取最近登录的账号")
    ap.add_argument("--qty", type=int, default=50,
                    help="每种物品补多少份（默认 50）")
    ap.add_argument("--apply", action="store_true", help="真正写入数据库")
    a = ap.parse_args()

    if a.userid is not None:
        uid = a.userid
    else:
        rows = accounts.list_accounts()
        if not rows:
            raise SystemExit("没有账号")
        uid = int(max(rows, key=lambda r: r["last_login"] or 0)["userid"])

    need = collect()
    print(f"账号 {uid}：将补 {len(need)} 种烹调材料/厨具，每种 {a.qty} 份")
    for sid, qty in sorted(need.items()):
        have = sum(int(r["count"]) for r in inventory.list_items(uid)
                   if r["item_id"] == sid)
        print(f"  {sid:24s} 配方需求 {qty:<3} 现有 {have}")
    if not a.apply:
        print("\n这是预览。加 --apply 才会写入。")
        return
    for sid in sorted(need):
        inventory.add_purchase(uid, sid, 0, stackable=True, qty=a.qty)
    print(f"已补 {len(need)} 种 × {a.qty} 份。重登或等 4/22 推送后可见。")


if __name__ == "__main__":
    main()
