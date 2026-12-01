"""把已经装在钓组上的「堆叠配件」拆成单件（一次性迁移）。

背景（2026-11-01 官服抓包确证）：装饵时官服是从堆叠里拆出 1 件、生成
**新 guid**、`ljnnpokapig`(count)=1、`odflendafcg`=竿；原堆叠留在背包里
减 1。旧版本服务端直接把堆叠 guid 塞进钓组，count 保持 749 之类的总数，
客户端按 count 渲染钓组——749 颗人造玉米被串成一条 749 米长的“线”。

新代码（`inventory.split_one`）只对**新装配**生效；这个脚本把历史数据
里已经挂着的堆叠件补拆一次，幂等：配件已经 count==1 就跳过。

用法（先停服务端）：
    python tools/fix_rig_stack_split.py [--dry-run]
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4state import inventory, rigs  # noqa: E402


def userids() -> list[int]:
    with inventory.conn() as c:
        rows = c.execute("SELECT DISTINCT userid FROM inventory").fetchall()
    return [int(r["userid"]) for r in rows]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印，不改库")
    a = ap.parse_args()
    total = 0
    for uid in userids():
        for rod, state in rigs.list_all(uid):
            comps = state.get("comps") or []
            changed = False
            out = []
            for comp in comps:
                cls, guid, pos = comp
                row = inventory.find_by_guid(uid, bytes(guid))
                if row is None or int(row["count"]) <= 1:
                    out.append(comp)
                    continue
                if a.dry_run:
                    print(f"[dry] user {uid} 竿 {rod.hex()} 类别 {cls} 堆叠 "
                          f"{bytes(guid).hex()} count={int(row['count'])} 槽位 {pos}")
                    out.append(comp)
                    continue
                new_guid = inventory.split_one(uid, bytes(guid))
                if new_guid is None:
                    out.append(comp)
                    continue
                print(f"user {uid} 竿 {rod.hex()} 类别 {cls} 拆出 "
                      f"{bytes(guid).hex()}(count={int(row['count'])}) -> "
                      f"{new_guid.hex()} 槽位 {pos}")
                out.append([int(cls), new_guid, int(pos)])
                changed = True
                total += 1
            if changed:
                state["comps"] = out
                rigs.save(uid, rod, state)
    print(f"完成，拆分 {total} 件" if not a.dry_run else "dry-run 结束")


if __name__ == "__main__":
    main()
