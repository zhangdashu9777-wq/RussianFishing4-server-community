"""把转环/别针（类别 14）的强度补进 data/item_strength.json。

类别 14 的强度 nlmnpekipjc 在物品定义对象 +0x6c（float，kg）。这个偏移
已经用运行中的客户端双向核对过：

* 定义对象 +0x6c 的值与商店目录伪实例（容器 17，网络类型 139 的
  nlmnpekipjc = 对象 +0x80）逐件一致，例如
  `snap_n_swivel_40057` 都是 60.0、`snap_n_swivel_40845` 都是 72.25、
  `swlock_40049` 都是 2.4；
* 同一系列从低到高单调递增（SwLocks 2.4→16.0，Mega Swivel 59.5→250.8）。

数据源用离线导出的 `data/item_defs_full.json`（tools/dump_item_defs_full.py），
不需要游戏在运行。已存在的条目一律保留（转环之前不在表里，正常不会冲突）。

用法：
    python tools/fill_swivel_strength.py
"""

from __future__ import annotations

import json
import os
import struct

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
DEFS = os.path.join(DATA_DIR, "item_defs_full.json")
OUT = os.path.join(DATA_DIR, "item_strength.json")

SWIVEL_CLASS = 14
# 定义对象 +0x6c -> item_defs_full.json 的 ext 下标 1 的高 4 字节。
EXT_OFFSET = 0x6C
EXT_BASE = 0x60


def field_float(ext: list[str], off: int) -> float | None:
    idx = (off - EXT_BASE) // 8
    shift = (off - EXT_BASE) % 8
    if idx < 0 or idx >= len(ext):
        return None
    raw = int(ext[idx], 16).to_bytes(8, "little")
    return struct.unpack_from("<f", raw, shift)[0]


def main() -> None:
    defs = json.load(open(DEFS, encoding="utf-8"))["items"]
    payload = json.load(open(OUT, encoding="utf-8"))
    items: dict[str, float] = payload["items"]

    added = 0
    for row in defs:
        if not row or row.get("iclass") != SWIVEL_CLASS:
            continue
        sid = row.get("s50")
        if not sid or sid in items:
            continue
        value = field_float(row.get("ext") or [], EXT_OFFSET)
        if value is None or not (0 < value < 5000):
            continue
        items[sid] = round(float(value), 4)
        added += 1

    payload["source"] = (
        "dump_def_strength.py（定义对象强度字段 + 前导名 LB 换算 + "
        "line_defs.json 覆盖）+ fill_swivel_strength.py（类别 14 转环 +0x6c）"
    )
    payload["items"] = dict(sorted(items.items()))
    payload["count"] = len(payload["items"])
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"补充转环强度 {added} 件，item_strength.json 现共 {payload['count']} 件")


if __name__ == "__main__":
    main()
