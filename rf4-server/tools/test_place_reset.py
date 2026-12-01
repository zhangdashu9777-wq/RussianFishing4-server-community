"""离线验证切图会清空咬钩/补鱼状态（防止新地图刷出旧地图的鱼）。

不需要游戏，也不推送任何包。覆盖：

  * `_reset_bite_state` 清空**所有竿**的鱼 cfg / 饵在水里标记 / 补鱼冷却 /
    搏鱼快照，并把每根竿的 `gen` +1（旧 14/14 推送线程的 `alive()` 失效）；
  * 切图入口（1/14、1/17）与进图初始化（3/18）都接了这个清理；
  * 清空后旧的 14/14 推送线程不会再发（gen 不匹配）。

用法::

    python tools/test_place_reset.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import handlers  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USERID = 990003
RIG_A = bytes(range(16))
RIG_B = bytes(range(16, 32))
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [ok]   " if ok else "  [FAIL] ") + name
          + (("  " + detail) if detail else ""))
    if not ok:
        FAILS.append(name + (" " + detail if detail else ""))


def new_handlers() -> handlers.Handlers:
    """跳过模板加载，只建 `_reset_bite_state` 用到的状态表。"""
    h = handlers.Handlers.__new__(handlers.Handlers)
    h._rig_states = {}
    return h


def main() -> int:
    h = new_handlers()
    sess = handlers.PlayerSession("", USERID, "测试", 2)

    print("== 切图前铺垫两根竿的状态 ==")
    st_a = h._rig_state(USERID, RIG_A)
    st_a.update({
        "fish": {"species": "n.pike", "name_cn": "白斑狗鱼",
                 "randomized": True},
        "in_water": True,
        "rehook_until": 9999999999.0,
        "rehook_count": 3,
        "cast_dist": 42.5,
        "ack8_at": 123.0,
        "push_at": 124.0,
        "fight_state": (1.0, 1.0, 8.0),
        "fight_had_fish": True,
        "fight_count": 7,
        "gen": 5,
    })
    st_b = h._rig_state(USERID, RIG_B)
    st_b.update({"in_water": True, "gen": 2})
    # 别的账号的竿：切图清理不能碰
    other = h._rig_state(USERID + 1, RIG_A)
    other["gen"] = 9
    check("铺垫了一根未上鱼的竿", bool(st_a["fish"]))

    print("== 切图清理 ==")
    h._reset_bite_state(sess, "测试切图")
    check("本账号的竿全部移除",
          not any(k[0] == USERID for k in h._rig_states),
          str(len(h._rig_states)))
    check("A 竿旧推送线程作废（gen+1）", st_a["gen"] == 6, str(st_a["gen"]))
    check("B 竿旧推送线程作废（gen+1）", st_b["gen"] == 3, str(st_b["gen"]))
    check("别的账号不受影响", other["gen"] == 9, str(other["gen"]))

    print("== 接线检查 ==")
    src = open(os.path.join(ROOT, "rf4server", "handlers.py"),
               encoding="utf-8").read()
    check("切图入口（_enter_place）调用了清理",
          'self._reset_bite_state(sess, "切图 %s" % name)' in src)
    check("3/18 进图也调用了清理",
          'self._reset_bite_state(sess, "进图 3/18")' in src)

    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for item in FAILS:
            print(" - " + item)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
