"""拟饵钩子构造回归：出厂钩、换钩、卸空槽、双钩槽位。"""
from __future__ import annotations

import sys
import uuid

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import dtomodel, items


def hook_items(lay, element):
    tid = int.from_bytes(element[1:5], "little")
    fields, _ = dtomodel.decode_body(lay, tid, element, 5)
    arr = fields.get("gpoaffnjbdo")
    if not isinstance(arr, dict):
        return None
    return arr["items"]


def main() -> None:
    lay = items.layouts()
    lure = uuid.uuid4().bytes

    # 1) 出厂钩 guid 必须确定性（客户端 15/2 靠它反查槽位）
    #    元素整体字节含创建时间戳，每次不同，只比较钩子 guid。
    a = items.build_element("plug_m_1630", lure, keep_nested=True)
    b = items.build_element("plug_m_1630", lure, keep_nested=True)
    kids_a = [x for x in hook_items(lay, a) if x]
    kids_b = [x for x in hook_items(lay, b) if x]
    assert len(kids_a) == len(kids_b) == 2, (len(kids_a), len(kids_b))
    for i, (ka, kb) in enumerate(zip(kids_a, kids_b)):
        assert ka["fields"]["cahhdnicmbn"] == kb["fields"]["cahhdnicmbn"]
        assert ka["fields"]["cahhdnicmbn"] == items._lure_hook_guid(lure, i)

    # 2) 卸空单个槽：数组保留 null 位置（客户端才保留槽位）
    one = items.build_element("spinnerbaits_1125", lure, keep_nested=True, hooks=[(0, b"", "")])
    assert len(one) == 74, len(one)
    assert hook_items(lay, one) == [None]

    # 3) 双钩卸一槽：剩下的钩子在，空槽是 null
    two = items.build_element("plug_m_1630", lure, keep_nested=True, hooks=[(0, b"", "")])
    slots = hook_items(lay, two)
    assert len(slots) == 2 and slots[0] is None and slots[1] is not None

    # 4) 换钩：目标槽换成玩家钩子（guid 与父引用正确），另一槽保留出厂
    hook = uuid.uuid4().bytes
    swapped = items.build_element("plug_m_1630", lure, keep_nested=True,
                                  hooks=[(1, hook, "triple_20698")])
    slots = hook_items(lay, swapped)
    assert slots[0]["fields"]["cahhdnicmbn"] == items._lure_hook_guid(lure, 0)
    assert slots[1]["fields"]["cahhdnicmbn"] == hook
    assert slots[1]["fields"]["odflendafcg"] == lure
    assert slots[1]["fields"][dtomodel.FIELD_DEF] != slots[0]["fields"][dtomodel.FIELD_DEF]

    # 5) 卸钩要把出厂钩作为物品放回背包，型号来自客户端定义表
    defaults = items.default_lure_hooks("spinnerbaits_1125")
    assert defaults, "lure_hooks.json 缺 spinnerbaits_1125"
    assert items.lure_default_hook_item("spinnerbaits_1125") == defaults[0]
    assert items.lure_default_hook_item("softplastic_m_1532") is None

    # 6) 出厂钩型号必须与商品定义一致，而不是骨架样本的型号
    #    （jerkbaits_1401 = Avenger 11S-005，定义表里是两个 TRPL-10 S1）
    for sid in ("jerkbaits_1401", "plug_m_1630", "spinnerbaits_1125"):
        expect = items.default_lure_hooks(sid)
        assert expect, sid
        element = items.build_element(sid, lure, keep_nested=True)
        got = [items.def_index_map().get(k["fields"][dtomodel.FIELD_DEF])
               for k in hook_items(lay, element) if k]
        assert got == expect, (sid, got, expect)

    print("拟饵钩子回归通过：确定性 guid / 空槽保留 / 换槽覆盖 / 出厂钩回收")


if __name__ == "__main__":
    main()
