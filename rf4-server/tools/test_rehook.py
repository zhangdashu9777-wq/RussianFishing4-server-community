"""脱钩后自动补鱼的离线回归。

背景（2026-10-31 用户要求）：鱼在水中脱钩、玩家没动杆时，服务端应重新
生成一条鱼让它再吃钩。

实测（2026-10-31 02:06~02:12 五轮日志）：
* 这台客户端**从不发 w=0 的 14/8**（98 条 14/8 重量恒为 1.0），鱼从钩上
  消失后干脆不再发 14/8；
* 脱钩那一轮玩家全程没有 14/11/14/9/14/8，客户端自己回了一条
  **14/12 状态 1**（“收线时没有有效咬钩对象”）。

2026-11-03：已确认当前鱼脱钩时，提竿不再阻止补鱼，冷却期间延迟发送。
本文件保留直接 helper 调用的无证据守卫；真实 14/12 后的完整补鱼流程
由 tests/test_rehook_lifecycle.py 验证。

多杆改造后这些状态都在 `_rig_states[(userid, 竿 guid)]` 里，补鱼也只
补到发来脱钩信号的那根竿上（本测试固定用 ROD）。

覆盖：
1. 饵已收回（14/4 之后）不补；
2. 饵在水中、没提竿没搏鱼 -> 补一次，并设 2~5 秒冷却；
3. 冷却期内不重复补；
4. 玩家提过竿（clicks>0）但没有确认脱钩时不补，避免替换仍在钩上的鱼；
5. 玩家搏过鱼但没提竿（clicks=0）仍补（拉跑了就重新给一条）；
6. 本杆补鱼次数上限；
7. 14/8 的 w 从有鱼变 0 时按同样规则走（有该信号的客户端）。

用法：
    python tools/test_rehook.py
"""
from __future__ import annotations

import os
import sys
import time
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server.fixtureids import fixture_id
from rf4server import handlers as H  # noqa: E402
from rf4server.templates import Templates  # noqa: E402


class Session:
    userid = 9_999_992
    nickname = "脱钩测试"
    level = 1
    token = "rehook-test"


ROD = fixture_id("REHOOK_ROD")


def clear(h: H.Handlers, uid: int) -> None:
    """清掉该账号所有竿的钓鱼状态，回到“刚抛竿前”的样子。"""
    for key in list(h._rig_states):
        if key[0] == uid:
            del h._rig_states[key]


def case(h: H.Handlers, sess, uid: int, **kw):
    """重置该竿状态后跑一次 _maybe_rehook，返回 (是否补推, 竿状态)。"""
    clear(h, uid)
    st = h._rig_state(uid, ROD)
    snap = kw.pop("snap", None)
    st.update(kw)
    return h._maybe_rehook(sess, snap=snap, rig=ROD), st


def main() -> None:
    sess = Session()
    uid = sess.userid
    h = H.Handlers(Templates())
    # This synthetic rod has no saved rig. Supply intact gear so the test of
    # a confirmed 14/8 loss reaches scheduling, rather than the missing-hook
    # guard. Real equipment validation is covered by handler lifecycle tests.
    h._rig_hook = Mock(return_value=(b"H" * 16, 100))
    h._assert_rig_usable = Mock()

    # 1) 饵已收回 -> 不补
    ok, st = case(h, sess, uid, in_water=False)
    assert ok is False and st["rehook_count"] == 0
    print("[ok] 饵已收回（14/4 之后）不补鱼")

    # 2) 饵在水中 + 没提竿没搏鱼 -> 补一次，冷却 2~5 秒
    ok, st = case(h, sess, uid, in_water=True)
    assert ok is True and st["rehook_count"] == 1
    left = st["rehook_until"] - time.time()
    assert 1.0 < left <= H.REHOOK_COOLDOWN_MAX, left
    print(f"[ok] 饵在水中且未动杆 -> 补推一次（冷却 {left:.1f}s）")

    # 3) 冷却期内不重复补
    st["in_water"] = True
    ok = h._maybe_rehook(sess, rig=ROD)
    assert ok is False and st["rehook_count"] == 1
    print("[ok] 冷却期内不重复补鱼")

    # 4) 玩家提过竿但未提供确认脱钩证据 -> 不替换仍在钩上的鱼。
    ok, st = case(h, sess, uid, in_water=True, clicks=8)
    assert ok is False and st["rehook_count"] == 0
    print("[ok] 玩家提过竿但未确认脱钩，不补鱼")

    # 5) 玩家搏过鱼但没提竿（clicks=0）-> 仍补（拉跑了就重新给一条）
    ok, st = case(h, sess, uid, in_water=True, fight_count=9)
    assert ok is True and st["rehook_count"] == 1
    print("[ok] 玩家搏过鱼但未提竿，脱钩后照样补鱼")

    # 6) 本杆补鱼上限
    ok, st = case(h, sess, uid, in_water=True,
                  rehook_count=H.REHOOK_MAX_PER_CAST)
    assert ok is False
    print("[ok] 达到本杆补鱼上限后停止")

    # 7) 14/8 信号：w>0 只记录，随后 w=0 才补
    clear(h, uid)
    st = h._rig_state(uid, ROD)
    st["in_water"] = True
    assert h._maybe_rehook(sess, snap=(2.0, 2.0, 1.0), rig=ROD) is False
    assert st["fight_had_fish"] is True
    assert st["rehook_count"] == 0
    assert h._maybe_rehook(sess, snap=(2.0, 2.0, 0.0), rig=ROD) is True
    print("[ok] 14/8：w>0 只记录，w 归零后补推（有该信号的客户端）")

    print("\n全部通过")


if __name__ == "__main__":
    main()
