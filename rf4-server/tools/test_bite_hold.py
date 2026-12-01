"""咬钩保持超时（客户端吐饵不发包）的离线回归。

背景（2026-11-06）：三根底杆同时守钓时，客户端咬钩（14/12 状态 8）后
如果玩家一直不提竿，客户端在本地 300 秒后“吐饵”（反编译
`deghjmihlcf.mmjkcepicbo` RVA 0x18078f950：+0xf0 = Time.time+300，
超时置 +0xf4=1），整个过程**不发任何网络包**。服务端因 accepted_fish
未清，既不会重新调度新鱼，切竿补推也被 ack8_at 拦住，表现为
“前两根竿鱼吐饵后再也不出鱼”。

修复：14/14 被接受 / 收到状态 8 时记录 hold_deadline；之后靠客户端
每秒一条的 14/7 心跳检查，超过 BITE_HOLD_TIMEOUT（默认 12 秒）仍没有
提竿/搏鱼/收线，就清掉本轮鱼并补推一条新的 14/14。

覆盖：
1. 未到 deadline -> 不补；
2. 到点仍无操作 -> 清 accepted_fish 并补推；
3. 提竿（clicks>0）-> 不补，并清掉 deadline；
4. 搏鱼（fight_count>0）-> 不补；
5. 收线（in_water=False）-> 不补；
6. 没有客户端接受的鱼（accepted_fish=None）-> 不补；
7. BITE_HOLD_TIMEOUT=0 -> 关闭该功能；
8. _forget_lost_fish 会清掉 hold_deadline。

用法：
    python -X utf8 -I tools/test_bite_hold.py
"""
from __future__ import annotations

import os
import sys
import time
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import handlers as H  # noqa: E402
from rf4server.templates import Templates  # noqa: E402


ROD = bytes.fromhex("11" * 16)
FISH = b"F" * 16
UID = 9_999_991
# 客户端还咬在钩上的旧鱼（客户端自己的吐饵计时是 300 秒，服务端 10 秒
# 换鱼时它通常还拉着这条）。
OLD_FISH = {"species": "crucian", "weight_g": 1417, "physical_weight_g": 1417}
NEW_FISH = {"species": "s.bream", "weight_g": 367, "physical_weight_g": 367}


class Session:
    userid = UID
    nickname = "咬钩保持测试"
    level = 1
    token = "bite-hold-test"


def make(deadline_in: float = -1.0):
    """新建 Handlers，把该竿摆成“客户端已接受咬钩”的样子。

    deadline_in < 0 表示直接过期（time.time() - 1）。
    """
    h = H.Handlers(Templates())
    h._schedule_bite = Mock()  # type: ignore[method-assign]
    h._rig_hook = Mock(return_value=(b"H" * 16, 100.0))  # type: ignore[method-assign]
    st = h._rig_state(UID, ROD)
    st.update(
        in_water=True,
        gen=3,
        accepted_fish=OLD_FISH,
        fish=OLD_FISH,
        push_cfg=OLD_FISH,
        push_fish_guid=FISH,
        push_at=time.time(),
        cast_dist=12.0,
        pushed_fish=[OLD_FISH],
    )
    st["hold_deadline"] = (time.time() + deadline_in
                           if deadline_in >= 0 else time.time() - 1.0)
    return h, st


def main() -> None:
    sess = Session()
    old_timeout = H.BITE_HOLD_TIMEOUT
    try:
        # 1. 未到 deadline -> 不补
        h, st = make(deadline_in=10.0)
        h._maybe_hold_timeout(sess, st, ROD)
        assert not h._schedule_bite.called, "未到 deadline 不应补推"
        assert st["accepted_fish"] is not None
        print("1. 未到 deadline 不补：OK")

        # 2. 到点仍无操作 -> 清鱼并补推；旧鱼的推送历史必须保留
        h, st = make(deadline_in=-1.0)
        h._maybe_hold_timeout(sess, st, ROD)
        assert st["accepted_fish"] is None, "吐饵后 accepted_fish 应清空"
        assert st["fish"] is None, "吐饵后旧鱼应清空"
        assert st["hold_deadline"] == 0.0, "触发后 deadline 应清零"
        assert st["pushed_fish"] == [OLD_FISH], (
            "吐饵换鱼必须保留 pushed_fish，14/4 才能按 14/8 快照反查旧鱼")
        assert h._schedule_bite.called, "吐饵后应补推新 14/14"
        _args, kwargs = h._schedule_bite.call_args
        assert kwargs.get("in_water") is True
        assert H.BITE_REARM_MIN_S <= kwargs["delay"] <= H.BITE_REARM_MAX_S
        print("2. 到点无操作 -> 清鱼并补推（保留推送历史）：OK")

        # 3. 提过竿 -> 不补，deadline 清零（避免出鱼后补推覆盖正在搏的鱼）
        h, st = make(deadline_in=-1.0)
        st["clicks"] = 1
        h._maybe_hold_timeout(sess, st, ROD)
        assert not h._schedule_bite.called, "提竿后不应判吐饵"
        assert st["accepted_fish"] is not None
        assert st["hold_deadline"] == 0.0
        print("3. 提竿后不补：OK")

        # 4. 正在搏鱼（14/8）-> 不补
        h, st = make(deadline_in=-1.0)
        st["fight_count"] = 5
        st["fight_state"] = (1.2, 1.1, 2.5)
        h._maybe_hold_timeout(sess, st, ROD)
        assert not h._schedule_bite.called, "搏鱼中不应判吐饵"
        assert st["accepted_fish"] is not None
        print("4. 搏鱼中不补：OK")

        # 5. 已收线 -> 不补
        h, st = make(deadline_in=-1.0)
        st["in_water"] = False
        h._maybe_hold_timeout(sess, st, ROD)
        assert not h._schedule_bite.called, "收线后不应再补"
        print("5. 收线后不补：OK")

        # 6. 没有客户端接受的鱼 -> 不补
        h, st = make(deadline_in=-1.0)
        st["accepted_fish"] = None
        h._maybe_hold_timeout(sess, st, ROD)
        assert not h._schedule_bite.called, "没有接受的鱼不应补"
        print("6. 无已接受鱼不补：OK")

        # 7. 配置为 0 -> 功能关闭
        h, st = make(deadline_in=-1.0)
        H.BITE_HOLD_TIMEOUT = 0
        h._maybe_hold_timeout(sess, st, ROD)
        assert not h._schedule_bite.called, "关闭后不应补推"
        print("7. 超时配置为 0 时关闭：OK")

        # 8. _forget_lost_fish 默认仍然清掉 hold_deadline 与推送历史
        h, st = make(deadline_in=10.0)
        h._forget_lost_fish(st)
        assert st["hold_deadline"] == 0.0
        assert st["pushed_fish"] is None
        print("8. 清鱼时重置 deadline：OK")

        # 9. 吐饵换鱼后，14/4 仍按 14/8 快照重量反查客户端真正拉着的旧鱼
        h, st = make(deadline_in=-1.0)
        h._maybe_hold_timeout(sess, st, ROD)
        st["fish"] = NEW_FISH
        st["pushed_fish"] = list(st["pushed_fish"] or ()) + [NEW_FISH]
        picked = H.match_landed_fish(None, NEW_FISH, st["pushed_fish"], 1.417)
        assert picked is OLD_FISH, (
            "14/4 应按 14/8 快照 1.417kg 结算成旧鱼，而不是最新调度的新鱼")
        print("9. 吐饵后按 14/8 快照反查旧鱼：OK")
    finally:
        H.BITE_HOLD_TIMEOUT = old_timeout

    print("咬钩保持超时回归全部通过")


if __name__ == "__main__":
    main()
