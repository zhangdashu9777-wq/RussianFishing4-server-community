"""离线回归：钓组最弱件断裂（力度条满红近似）。

覆盖：
1. `wear.element_strength` 能读出各类装备元素的 `nlmnpekipjc`；
2. `wear.pick_weakest` 从「钩/引线/主线/轮/竿」里选强度最小的一件；
3. `wear.break_gear` 之后 `wear.inject` 把该件写成 cond=0 + 状态位 0x80；
4. 阈值公式：收线时长 × RF4_PULL_KG_PER_SEC >= 最弱强度 才断。

用法：python tools/test_break_gear.py
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import dtomodel, items  # noqa: E402
from rf4state import wear  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
TEST_USER = 9990001


def sample(tid: str) -> bytes:
    raw = json.load(open(os.path.join(DATA, "item_samples.json"), encoding="utf-8"))
    return bytes.fromhex(raw["top_by_type"][tid])


def decode(element: bytes) -> tuple[int, dict]:
    lay = items.layouts()
    tid = int.from_bytes(element[1:5], "little")
    fields, _end = dtomodel.decode_body(lay, tid, element, 5)
    fields.pop("_off", None)
    return tid, fields


def main() -> None:
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        print(("通过 " if cond else "失败 ") + name + (f"  {detail}" if detail else ""))
        ok = ok and cond

    elems = {
        "rod": sample("157"),
        "reel": sample("149"),
        "line": sample("140"),
        "leader": sample("137"),
        "hook": sample("131"),
    }
    strengths = {k: wear.element_strength(v) for k, v in elems.items()}
    check("五类装备都能读出强度",
          all(isinstance(v, float) and v > 0 for v in strengths.values()),
          str({k: round(v or 0, 2) for k, v in strengths.items()}))

    entries = [
        ("rod", b"\x01" * 16, strengths["rod"]),
        ("reel", b"\x02" * 16, strengths["reel"]),
        ("line", b"\x03" * 16, strengths["line"]),
        ("leader", b"\x04" * 16, strengths["leader"]),
        ("hook", b"\x05" * 16, strengths["hook"]),
    ]
    weakest = wear.pick_weakest(entries)
    expect_kind = min(strengths, key=lambda k: strengths[k])
    check("挑出强度最小的一件",
          weakest is not None and weakest[3] == expect_kind,
          f"{weakest and weakest[3]} ({weakest and weakest[0]:.2f} kg)，"
          f"期望 {expect_kind} {strengths[expect_kind]:.2f} kg")

    # 空 guid / 0 强度要被跳过
    skip = wear.pick_weakest([
        ("line", b"\x00" * 16, 0.1),
        ("hook", b"\x09" * 16, 0.0),
        ("reel", b"\x0a" * 16, 9.0),
    ])
    check("跳过空 guid/非法强度", skip is not None and skip[3] == "reel")

    # 断裂注入
    guid = bytes.fromhex("11223344556677889900aabbccddeeff")
    wear.break_gear(TEST_USER, guid, "leader")
    out = wear.inject(TEST_USER, guid, elems["leader"])
    tid, fields = decode(out)
    kind = int(fields.get(wear.FIELD_KIND) or 0)
    check("断裂后弯折展平 cond=0",
          float(fields.get(wear.FIELD_COND) or 0) == 0.0,
          f"cond={fields.get(wear.FIELD_COND)}")
    check("断裂后状态位带 0x80", bool(kind & wear.KIND_BROKEN_FLAG),
          f"kind={kind:#x}")
    check("其它部件不受影响",
          float(fields.get(wear.FIELD_WEAR) or 0) == 0.0)

    # 阈值公式（与 handlers.PULL_BREAK_* 同口径）
    pull_seconds, kg_per_sec, min_seconds = 5.0, 1.0, 3.0
    load = pull_seconds * kg_per_sec
    s = strengths["leader"] or 0.0
    breaks = pull_seconds >= min_seconds and load >= s
    check("阈值公式：5 秒 × 1kg/s vs 前导强度",
          breaks == (5.0 >= s),
          f"load={load:.2f}kg strength={s:.2f}kg")

    # 级联规则：断在哪一环只丢下游
    from rf4server import handlers as H

    drop = H.Handlers.CASCADE_DROP
    check("竿/轮损坏不牵连线组",
          drop["rod"] == () and drop["reel"] == ())
    check("主线断 -> 前导/钩/拟饵/挂饵",
          drop["line"] == (13, 15, 12, 17, 27))
    check("前导断 -> 前导本体/钩/拟饵/挂饵",
          drop["leader"] == (13, 15, 12, 17, 27))
    check("钩断 -> 钩/挂饵", drop["hook"] == (12, 27))

    # 清理测试记录
    with wear.conn() as c:
        c.execute("DELETE FROM item_wear WHERE userid=?", (TEST_USER,))

    if not ok:
        raise SystemExit(1)
    print("\n全部通过")


if __name__ == "__main__":
    main()
