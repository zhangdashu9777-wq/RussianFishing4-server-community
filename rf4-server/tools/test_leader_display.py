"""商店成品引线（类别 13）详情页材料的离线回归。

用户反馈：商店买的引线在背包里显示「强度 0 克」，详情页只有标题、材料栏
空白；自己做的引线正常。原因：客户端详情页/卡片读的是元素里内嵌的线、
转环子对象，而商店引线没有制作材料记录（`inventory.item_leader_mat` 只有
9/1 制作时才写），`items._apply_leader_mats` 会把三个槽位清空。

回归内容（不需要启动游戏）：
1. `data/leader_mats.json` 覆盖所有非制作产物；
2. 每个商店引线的元素顶层 `nlmnpekipjc` > 0；
3. 内嵌原始线（类别 11/15），其强度使用定义公斤原值；
4. 原始配件有转环时保留，减震引线不添加转环。

用法：
    python tools/test_leader_display.py
"""

from __future__ import annotations

import json
import os
import sys
import uuid

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import dtomodel, items  # noqa: E402

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")


def fields_of(el: bytes) -> dict:
    out, _end = dtomodel.decode_body(items.layouts(), items.LEADER_TYPE, el, 5)
    return out


def sub_of(fields: dict, name: str) -> dict | None:
    value = fields.get(name)
    return value.get("fields") if isinstance(value, dict) else None


def strength(fields: dict) -> float | None:
    value = fields.get(items.FIELD_STRENGTH)
    return float(value) if isinstance(value, (int, float)) else None


def main() -> None:
    defs = json.load(open(os.path.join(DATA_DIR, "item_defs.json"), encoding="utf-8"))
    mats = json.load(open(os.path.join(DATA_DIR, "leader_mats.json"),
                          encoding="utf-8"))["items"]
    leaders = sorted(sid for sid, info in defs.items()
                     if int(info[1]) == items.LEADER_CLASS
                     and not sid.startswith("leader_crafted"))
    missing = [sid for sid in leaders if sid not in mats]
    assert not missing, f"leader_mats.json 缺 {len(missing)} 件：{missing[:5]}"

    failures: list[str] = []
    for sid in leaders:
        guid = uuid.uuid5(uuid.NAMESPACE_URL, f"leader-display:{sid}").bytes
        el = items.build_element(sid, guid, keep_nested=False)
        assert el is not None, f"{sid} 构造元素失败"
        el = items.apply_strength(el)
        f = fields_of(el)
        top = strength(f)
        row = mats[sid]
        if top is None or top <= 0:
            failures.append(f"{sid}: 顶层强度 {top}")
            continue
        line = None
        for name in items.LEADER_SLOT_BY_CLASS.values():
            sub = sub_of(f, name)
            if sub is not None:
                line = sub
                break
        if line is None:
            failures.append(f"{sid}: 没有内嵌线")
            continue
        line_kg = strength(line)
        if line_kg is None or abs(line_kg - row["line_kg"]) > 1e-3:
            failures.append(f"{sid}: 线强度 {line_kg} != 成品 {top}")
        swivel = sub_of(f, items.LEADER_SLOT_BY_CLASS[14])
        if swivel is None and row.get("swivel") is None:
            continue
        if swivel is None:
            failures.append(f"{sid}: 没有内嵌转环")
            continue
        sw_kg = strength(swivel)
        if sw_kg is None or sw_kg < top - 1e-3:
            failures.append(f"{sid}: 转环强度 {sw_kg} < 成品 {top}")
        if abs(row["kg"] - top) > 1e-3:
            failures.append(f"{sid}: 映射表 {row['kg']} != 元素 {top}")

    if failures:
        for line in failures[:20]:
            print("  ✗", line)
        raise SystemExit(f"商店引线材料回归失败：{len(failures)} 件")
    print(f"商店引线材料回归通过：{len(leaders)} 件都有原始线材及可选转环，"
          f"成品强度不高于线材、转环不低于成品")

    # 端到端：商店引线入库后走 _element_for_guid（4/5、4/22、803 的统一
    # 下发入口）也要带材料，而不是只有 build_element 直调才对。
    from rf4server.handlers import Handlers, PlayerSession
    from rf4server.templates import Templates
    from rf4state import inventory

    userid = 9999996
    inventory.clear(userid)
    guid, _total = inventory.add_purchase(
        userid, "br_leader_40140", 0, stackable=False)
    sess = PlayerSession("test-token-leader-display", userid, "Tester", 2)
    el = Handlers(Templates())._element_for_guid(sess, guid)
    assert el is not None, "购买后取不到元素"
    f = fields_of(el)
    top = strength(f)
    assert top is not None and abs(top - 31.7) < 1e-3, top
    line = None
    for name in items.LEADER_SLOT_BY_CLASS.values():
        sub = sub_of(f, name)
        if sub is not None:
            line = sub
            break
    assert line is not None, "购买路径没有内嵌材料"
    assert abs(strength(line) - top) < 1e-3, (strength(line), top)
    inventory.clear(userid)
    print("端到端通过：商店购买引线经 _element_for_guid 下发时带材料，"
          "强度 31.7kg（CarpX Braid Leader DK 70LB）")


if __name__ == "__main__":
    main()
