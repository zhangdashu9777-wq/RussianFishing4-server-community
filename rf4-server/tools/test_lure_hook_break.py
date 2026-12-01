"""拟饵三本钩参与“炸装备”判定的离线回归。

规则（用户要求）：钓组里拟饵自带/玩家换上去的三本钩也要参与“最弱件”
比较；钩断只摘掉那一根钩，拟饵保留。

验证：
1. 拟饵元素里的钩子强度按标称值下发（不是官服骨架里别人那根钩的值）；
2. force=True（满红）时最弱件是钩子 -> kind=lure_hook，槽位被清空；
3. 拟饵本身仍在库存，其它部件不受影响；
4. 空槽后同一个钩子不再参与。
"""

from __future__ import annotations

import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory, rigs

TEST_USER = 9999991
ROD = "spin_10157_M82M"   # 竿强度远高于钩
REEL = "spin_5274"        # 摩擦制动力 36kg
LINE = "braid_40907"      # 205kg
LURE = "spinnerbaits_1002"  # 出厂钩 triple_20138 = 4.9kg


def buy(item_id: str) -> bytes:
    amount = None
    if items.length_based(item_id):
        amount = int((items.line_spec(item_id) or {}).get("m") or 100)
    guid, _n = inventory.add_purchase(TEST_USER, item_id, 0,
                                      stackable=items.stackable(item_id),
                                      amount=amount)
    return guid


def lure_element(guid: bytes) -> dict:
    from rf4server import dtomodel

    el = items.build_element(LURE, guid,
                             hooks=inventory.lure_hooks(TEST_USER, guid))
    assert el is not None
    fields, _end = dtomodel.decode_body(items.layouts(), 141, el, 5)
    return fields


def hook_slots(guid: bytes) -> list:
    fields = lure_element(guid)
    arr = fields.get("gpoaffnjbdo") or {}
    return list(arr.get("items") or [])


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-lurehook", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)

    rod = buy(ROD)
    reel = buy(REEL)
    line = buy(LINE)
    lure = buy(LURE)

    # 出厂钩强度 = 标称值 4.9kg（不是骨架样例里原主人的值）
    slots = hook_slots(lure)
    assert len(slots) == 1 and isinstance(slots[0], dict), slots
    kg = slots[0]["fields"].get(items.FIELD_STRENGTH)
    assert abs(float(kg) - 4.9) < 1e-3, kg
    hook_guid = bytes(slots[0]["fields"]["cahhdnicmbn"])

    state = {
        "type": 1, "name": "test", "comps": [[17, lure, 100]],
        "line": line, "reel": reel, "tip": None,
    }
    rigs.save(TEST_USER, rod, state)
    result = h._break_weakest_piece(sess, rod, state, pull=100, force=True)
    assert result is not None
    assert result["kind"] == "lure_hook", result
    assert result["guid"] == hook_guid.hex(), result
    assert result["broken"] is True

    # 槽位清空 + 拟饵保留
    hooks = inventory.lure_hooks(TEST_USER, lure)
    assert any(slot == 0 and item == "" for slot, _g, item in hooks), hooks
    assert inventory.find_by_guid(TEST_USER, lure) is not None, "拟饵不应被删除"
    slots = hook_slots(lure)
    assert slots and slots[0] is None, slots

    # 钩断 = 鱼跑/脱困：拟饵从钓组摘掉（回背包），客户端重建钓组解除挂底
    saved = rigs.load(TEST_USER, rod)
    assert not any(int(c[0]) == 17 for c in (saved or {}).get("comps") or []), saved

    # 钩子已摘掉：再炸一次不会重复选中这根钩
    state2 = dict(saved or state)
    state2["comps"] = list((saved or {}).get("comps") or [])
    result2 = h._break_weakest_piece(sess, rod, state2, pull=100, force=True)
    assert result2 is None or result2["kind"] != "lure_hook", result2

    inventory.clear(TEST_USER)
    print("拟饵钩断裂回归通过：标称强度、满红炸钩、摘钩并解除挂底")


if __name__ == "__main__":
    main()
