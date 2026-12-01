"""海竿钓组（Marine rig）装配回归：同一类别允许多个槽位。

用户实测（2026-11-01 23:09 realtime.log）：Poseidon Ultra 80-100
（`boatr_10222_80_100`，rig 50 `rig_MarinePilker`）上装辅助钩时，
装第 2 个会把第 1 个删掉——服务端 17/2 对除鱼饵外的类别按
「同类别只留一个」清理，而官服 4/5 的 rig_MarinePilker 样例里
钩（12）同时占 250/1001/1005/1009，拟饵（17）同时占
300/325/326/1002…1012。

覆盖：
1. 客户端给了槽位时，同类别的其它槽位组件保留（能挂满 4 个辅助钩）；
2. 同一槽位再装一次是替换，不是追加；
3. 请求里没有槽位（兜底 rig_slot）时仍按类别清理，淡水钓组行为不变；
4. 船竿（boatr）出厂钓组是 55 rig_MarineBottomClassic，不再是 12。

用法：python tools/test_marine_rig.py
"""

from __future__ import annotations

import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server.fixtureids import fixture_id
from rf4server import items  # noqa: E402
from rf4server.handlers import Handlers, PlayerSession  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import inventory, rigs  # noqa: E402

USERID = 9_999_993
ROD = fixture_id("ROD", 10)
LEADER = fixture_id("MARINE_LEADER")
LURE = fixture_id("MARINE_LURE")
# 四把辅助钩（类别 12）：从商店买，保证 `_item_class_of` 能按 guid 查到类别。
HOOK_IDS = ["c_hook_20712", "c_hook_20713", "c_hook_20714", "c_hook_20715"]
HOOK_SLOTS = [250, 1001, 1005, 1009]

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  OK   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def args_17(*params) -> bytes:
    """按客户端参数编码拼 17/x 请求：count, flag, 类型化参数…, tail。"""
    out = bytearray((len(params), 0))
    for value in params:
        if isinstance(value, int):
            out.append(0x10)
            out += struct.pack("<I", value)
        else:
            out.append(0x0C)
            out += bytes(value)
    out.append(0)
    return bytes(out)


def cleanup() -> None:
    inventory.clear(USERID)
    with rigs.conn() as c:
        c.execute("DELETE FROM rod_rigs WHERE userid=?", (USERID,))


def marine_state() -> dict:
    """官服 rig_MarinePilker 的最小状态：一根前导 + 一个主拟饵。"""
    return {
        "type": 50,
        "name": "rig_MarinePilker",
        "comps": [[13, LEADER, 175], [17, LURE, 300]],
        "line": None,
        "reel": None,
    }


def comps_of(rod: bytes) -> list[list]:
    state = rigs.load(USERID, rod) or {}
    return [[int(c), bytes(g), int(p)] for c, g, p in state.get("comps") or []]


def main() -> None:
    cleanup()
    sess = PlayerSession("marine-test", USERID, "marine", 1)
    h = Handlers(Templates())
    rigs.save(USERID, ROD, marine_state())
    hooks = [bytes(inventory.add_purchase(USERID, sid)[0]) for sid in HOOK_IDS]
    check("买到四把辅助钩", len({g for g in hooks}) == 4, str([g.hex()[:8] for g in hooks]))

    # --- 1. 四个辅助钩装在不同槽位，必须全部保留 -------------------------
    for guid, slot in zip(hooks, HOOK_SLOTS):
        h._rig_action(sess, "17/2", args_17(0, ROD, 0, guid, slot))
    comps = comps_of(ROD)
    on_rod = [c for c in comps if c[0] == 12]
    check("四个辅助钩都挂在竿上", len(on_rod) == 4,
          str([(c[0], c[2]) for c in comps]))
    check("辅助钩槽位与请求一致", sorted(c[2] for c in on_rod) == sorted(HOOK_SLOTS),
          str(sorted(c[2] for c in on_rod)))
    check("原有前导与主拟饵未被清掉",
          any(c[0] == 13 and c[2] == 175 for c in comps)
          and any(c[0] == 17 and c[2] == 300 for c in comps),
          str([(c[0], c[2]) for c in comps]))

    # --- 2. 同一槽位再装一次 = 替换 ---------------------------------------
    new_hook = bytes(inventory.add_purchase(USERID, "c_hook_20716")[0])
    h._rig_action(sess, "17/2", args_17(0, ROD, 0, new_hook, HOOK_SLOTS[0]))
    on_rod = [c for c in comps_of(ROD) if c[0] == 12]
    check("同槽位重复装只替换不追加", len(on_rod) == 4
          and sum(1 for c in on_rod if c[2] == HOOK_SLOTS[0]) == 1,
          str([(c[1].hex()[:8], c[2]) for c in on_rod]))
    check("同槽位装的是新 guid",
          any(c[1] == new_hook and c[2] == HOOK_SLOTS[0] for c in on_rod))

    # --- 3. 槽位缺失时保持旧行为（同类别清理） ---------------------------
    rigs.save(USERID, ROD, marine_state())
    # 第 5 参不是整数（拿不到槽位）时，handler 走 items.rig_slot(12)=250，
    # 并且按类别清理——淡水钓组不会因此多出重复配件。
    no_slot = args_17(0, ROD, 0, hooks[0], bytes(16))
    h._rig_action(sess, "17/2", no_slot)
    h._rig_action(sess, "17/2", args_17(0, ROD, 0, hooks[1], bytes(16)))
    on_rod = [c for c in comps_of(ROD) if c[0] == 12]
    check("无槽位请求仍按类别替换", len(on_rod) == 1,
          str([(c[1].hex()[:8], c[2]) for c in on_rod]))

    # --- 4. 船竿出厂钓组改成 MarineBottomClassic -------------------------
    default = items.rig_default_for("boatr_10222_80_100", 689)
    check("Poseidon 出厂钓组是 55", default is not None and default["type"] == 55,
          str(default))
    check("55 的名字是 rig_MarineBottomClassic",
          default is not None and default["name"] == "rig_MarineBottomClassic",
          str((default or {}).get("name")))
    pilkr = items.rig_default_for("pilkr_10208_f88", 10408)
    check("亮片竿仍是 50 rig_MarinePilker",
          pilkr is not None and pilkr["type"] == 50, str(pilkr))

    cleanup()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：" + "；".join(FAILS))
        raise SystemExit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
