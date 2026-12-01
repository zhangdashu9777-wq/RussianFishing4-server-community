"""拟饵装钩槽位落位回归（15/1）。

背景（2026-10-31）：客户端装钩请求 `15/1` 的槽位字段**恒为 0**
（packets.log 里 10 次请求全是 `10 00000000`，卸钩 `15/2` 的同一位置
是类别 12），它没有告诉服务端「装到第几个槽」。以前服务端直接按 0 写，
双钩拟饵（`gpoaffnjbdo` 两个槽）第二个钩子永远覆盖第一个，表现为
「买来有双钩，卸下/更换后就只能装一个」。

覆盖：
1. 双钩拟饵卸掉后钩（槽 1）后装钩 -> 落到空槽 1；
2. 卸掉前钩（槽 0）-> 落回槽 0；
3. 两个槽都卸空后连续装两钩 -> 0、1 各一；
4. 槽全满（出厂钩未卸）-> 替换客户端给的槽 0；
5. 单钩拟饵 -> 永远是槽 0；
6. 越界槽位 -> 落第一个空槽，否则 0；
7. 未知 systemId -> 按经验规则取槽数。

用法:
    python tools/test_lure_hook_slots.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import items  # noqa: E402
from rf4server.handlers import lure_hook_target_slot  # noqa: E402


def slot(item_id, want, records):
    return lure_hook_target_slot(item_id, want, records)


def main() -> None:
    two = "jerkbaits_1401"
    one = "spinnerbaits_1125"
    assert len(items.default_lure_hooks(two) or []) == 2, items.default_lure_hooks(two)
    assert len(items.default_lure_hooks(one) or []) == 1, items.default_lure_hooks(one)

    # 1) 出厂双钩，卸掉后钩 -> 新钩必须落到空出来的槽 1
    assert slot(two, 0, {1: ""}) == 1, "卸后钩后装钩应落到槽 1"

    # 2) 卸掉前钩 -> 落回槽 0（客户端的 0 恰好就是空槽）
    assert slot(two, 0, {0: ""}) == 0

    # 3) 两槽都卸空，连续装两钩：第一个进 0，第二个进 1
    assert slot(two, 0, {0: "", 1: ""}) == 0
    after_first = {0: "triple_20370", 1: ""}
    assert slot(two, 0, after_first) == 1, "第二个钩子必须进另一个空槽"

    # 4) 两槽都是出厂钩（没有记录），装钩 = 替换客户端给的槽位
    assert slot(two, 0, {}) == 0

    # 5) 单钩拟饵：无论记录如何都只有槽 0
    assert slot(one, 0, {}) == 0
    assert slot(one, 0, {0: ""}) == 0

    # 6) 越界槽位（客户端理论上不会发，历史脏数据可能）：落第一个空槽
    assert slot(two, 7, {0: "triple_20370", 1: ""}) == 1
    assert slot(two, 7, {}) == 0
    assert slot(two, -1, {0: "", 1: ""}) == 0

    # 7) 未知商品：按前缀规则（plug_* = 双钩），没记录时替换槽 0
    assert slot("plug_unknown_9999", 0, {}) == 0
    assert slot("plug_unknown_9999", 0, {1: ""}) == 1
    # 软饵没有钩子槽，但客户端的装钩请求仍要落个槽，不能崩
    assert slot("softplastic_m_1532", 0, {}) == 0

    print("装钩槽位回归通过：空槽优先 / 卸后装回原槽 / 双钩可同时装两个")


if __name__ == "__main__":
    main()
