"""挂底脱困回归：17/9 之后保持挂底状态 + 14/9 提竿达到阈值摘拟饵。

用户实测：挂底时 17/9 只在线绷紧时连续上报，玩家停下准备提竿时它就停了；
原来“最近 3 秒有 17/9”才认挂底，导致 9 次右键都被当成“拉鱼”，脱困
永远触发不了。现在 17/9 之后 ``SNAG_HOLD_SECONDS``（90 秒）内都算挂底。

离线验证（不需要启动游戏）：
    python tools/test_snag_release.py
"""

from __future__ import annotations

import sys
import time

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import inventory, rigs

TEST_USER = 9999990
ROD = "spin_10157_M82M"
LINE = "braid_40907"
LURE = "spinnerbaits_1002"


def buy(item_id: str) -> bytes:
    amount = None
    if items.length_based(item_id):
        amount = int((items.line_spec(item_id) or {}).get("m") or 100)
    guid, _n = inventory.add_purchase(TEST_USER, item_id, 0,
                                      stackable=items.stackable(item_id),
                                      amount=amount)
    return guid


def main() -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-snag", TEST_USER, "Tester", 2)
    inventory.clear(TEST_USER)

    rod = buy(ROD)
    line = buy(LINE)
    lure = buy(LURE)
    state = {
        "type": 1, "name": "test", "comps": [[17, lure, 100]],
        "line": line, "reel": None, "tip": None,
    }
    rigs.save(TEST_USER, rod, state)

    h._last_rig = rod
    st = h._rig_state(TEST_USER, rod)
    request = b"\x01\x00\x0c" + rod

    # 咬钩瞬间只有一条 17/9：不能把挂底状态保持住（否则正常提竿会被
    # 当成挂底提竿，上鱼时的受力时长也会清零）
    st["tension_last"] = 0.0
    st["snag_until"] = 0.0
    h.handle("17/9", request, sess)
    assert st["snag_until"] == 0.0, "单条 17/9 不应进入挂底保持"

    # 连续第二条（<1.5 秒）才算挂底
    h.handle("17/9", request, sess)
    assert st["snag_until"] > 0, "连续 17/9 应进入挂底保持"

    # 咬钩（单条 17/9）后立刻提竿应算“拉鱼提竿”，不能算挂底
    st["tension_last"] = 0.0
    st["snag_until"] = 0.0
    st["clicks"] = 0
    st["snag_clicks"] = 0
    h.handle("17/9", request, sess)          # 咬钩那一条
    h.handle("14/9", request, sess)          # 玩家立刻提竿
    assert st["clicks"] == 1, st["clicks"]
    assert not st["snag_clicks"], "咬钩提竿不应计入挂底次数"

    # 模拟一条 17/9（线绷紧）：挂底状态应保持住，而不是 3 秒后失效
    now = time.time()
    st["tension_last"] = now
    st["snag_until"] = now + 90
    assert h._is_snagged(sess, rod) is True

    # 时间过去很久（17/9 已经停了），仍然算挂底
    st["tension_last"] = now - 30
    assert h._is_snagged(sess, rod) is True

    # 连续右键提竿，最多 4 次（阈值 2~4）应该脱困
    released = False
    for i in range(1, 5):
        h.handle("14/9", request, sess)
        saved = rigs.load(TEST_USER, rod) or {}
        has_lure = any(int(c[0]) == 17 for c in saved.get("comps") or [])
        if not has_lure:
            released = True
            print(f"第 {i} 次提竿脱困")
            break
    assert released, "4 次提竿之内应该触发挂底脱困"
    assert inventory.find_by_guid(TEST_USER, lure) is not None, "拟饵应保留在背包"
    assert st["snag_until"] == 0.0, "脱困后应清挂底保持状态"

    # 提竿（14/11）也会清掉挂底状态
    st["snag_until"] = time.time() + 90
    h.handle("14/11", request, sess)
    assert st["snag_until"] == 0.0
    assert h._is_snagged(sess, rod) is False

    inventory.clear(TEST_USER)
    print("挂底脱困回归通过：17/9 保持状态、14/9 提竿脱困、拟饵保留")


if __name__ == "__main__":
    main()
