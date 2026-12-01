"""清理 rod_rigs 里「同一件配件挂在多根竿上」的存量冲突。

老版本 17/2 装到新竿时不会把旧竿上的同一 guid 摘掉，客户端 4/22 推送
只能写出一个父物品，另一根竿的配件就会消失（重登后 4/5 重建又恢复）。
17/2 现在运行时已经保证不新增冲突，这个脚本处理历史数据。

用法：
    python tools/fix_duplicate_rigs.py           # 实际清理
    python tools/fix_duplicate_rigs.py --dry-run # 只报告
"""
from __future__ import annotations

import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4state import rigs  # noqa: E402


def user_ids() -> list[int]:
    with rigs.conn() as c:
        rows = c.execute("SELECT DISTINCT userid FROM rod_rigs").fetchall()
    return [int(r[0]) for r in rows]


def main() -> None:
    dry = "--dry-run" in sys.argv
    total = 0
    for userid in user_ids():
        conflicts: dict[bytes, list[bytes]] = {}
        for rod, state in rigs.list_all(userid):
            from rf4server import items

            for guid in items.rig_guids(state):
                conflicts.setdefault(guid, []).append(rod)
        dup = {g: r for g, r in conflicts.items() if len(r) > 1}
        if not dup:
            continue
        print(f"账号 {userid}: {len(dup)} 件配件重复")
        for guid, rods in dup.items():
            print(f"  {guid.hex()} -> {[r.hex()[:8] for r in rods]}")
        if dry:
            continue
        for rod, removed in rigs.dedupe(userid):
            total += len(removed)
            print(f"  已从竿 {rod.hex()[:8]} 摘掉 {[g.hex() for g in removed]}")
    print(f"完成：{'将清理' if dry else '已清理'} {total} 处冲突")


if __name__ == "__main__":
    main()
