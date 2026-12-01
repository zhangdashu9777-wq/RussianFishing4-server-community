"""收鱼界面的鱼种必须和拉鱼模型（14/14 推给客户端的那条）一致。

复现 2026-11-01 18:58 的真实事故：

* 18:58:32 14/14 推给客户端 `a.sleeper 0.078kg`，客户端建了鱼；
* 18:58:35 玩家提竿，客户端没有回报 14/12 状态 8；
* 18:58:42 **搏鱼途中又来一条 14/3**（抛竿动作完成），旧实现把它当
  “新一杆”：清空 `accepted_fish` / `fish` 并重抽 `n.pike 4.570kg`；
* 18:58:43 这条新鱼被客户端回 14/12 状态 6（没建鱼），钩上仍是
  `a.sleeper`；
* 18:58:44 14/4 收线上鱼（14/8 快照重量 0.08kg），旧实现按最新调度
  结算成 `n.pike`——收鱼界面和拉鱼模型成了两条不同的鱼。

修复后：

* 14/3 在本轮已咬钩/已搏鱼（`accepted_fish` / `fight_count` 非空）时
  不再重置状态、也不重抽鱼；
* 14/4 优先保留按鱼 GUID 确认的当前鱼；仅在 accepted 缺失时，才按
  14/8 快照物理重量在本轮真正推送过的鱼里反查（`match_landed_fish`）。

用法::

    python tools/test_land_species.py
"""

from __future__ import annotations

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 推送线程的延迟调大：本测试只验证状态与结算，不等真实 14/14 推送。
os.environ.setdefault("RF4_BITE_DELAY", "30")
os.environ.setdefault("RF4_BITE_CAST_DELAY", "30")
os.environ.setdefault("RF4_BITE_POLE_DELAY", "30")

from rf4server.fixtureids import fixture_id
from rf4proto import phoenix as px  # noqa: E402
from rf4server import handlers  # noqa: E402

USERID = 990004
PLACE = "level_001_lake"
RIG = fixture_id("LANDING_ROD")
RIG_NEW = fixture_id("NEW_LANDING_ROD")
FAILS: list[str] = []

# 18:58 那条被客户端真正建出来的鱼（葛氏鲈塘鳢 0.078kg）。
FISH_A = {
    "species": "a.sleeper", "weight_g": 78, "length_m": 0.14,
    "physical_weight_g": 78, "catch_fish_size": 2, "catch_rarity": 0,
    "replace_species": "c.carp", "sync_progress": False,
    "fish_size": 2, "distance_m": 8.0, "bait_offset_m": 0.0,
    "rig_factor": 0.6737, "strength_scale": False, "behaviour_scale": 1.0,
}
# 14/3 重抽、被客户端状态 6 拒绝的那条（常见狗鱼 4.570kg）。
FISH_B = {
    "species": "n.pike", "weight_g": 4570, "length_m": 0.55,
    "physical_weight_g": 4570, "catch_fish_size": 2, "catch_rarity": 0,
    "replace_species": "c.carp", "sync_progress": False,
    "fish_size": 2, "distance_m": 8.0, "bait_offset_m": 0.0,
    "rig_factor": 1.0, "strength_scale": False, "behaviour_scale": 1.0,
}


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [ok]   " if ok else "  [FAIL] ") + name
          + (("  " + detail) if detail else ""))
    if not ok:
        FAILS.append(name + (" " + detail if detail else ""))


class FakeConn:
    active = True
    def __init__(self) -> None:
        self.pushes: list[tuple[int, int, bytes]] = []

    def push(self, cat: int, cmd: int, payload: bytes) -> None:
        self.pushes.append((cat, cmd, payload))


def motion_payload(rig: bytes) -> bytes:
    """14/3：02 00 | 0c rig | 01 13 00 00 00（竿归位/抛竿动作完成）。"""
    return (px.REQUEST_PREFIX + b"\x02\x00" + b"\x0c" + rig
            + b"\x01\x13\x00\x00\x00" + b"\x00" * 8)


def pull_payload(rig: bytes) -> bytes:
    """14/4：03 00 | 0c rig | 01 d3 00 00 00（收线）。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x01\xd3\x00\x00\x00" + b"\x00" * 8)


def test_match_rules() -> None:
    print("== 结算鱼匹配规则 ==")
    match = handlers.match_landed_fish
    check("客户端接受的那条与快照重量相符 -> 用它",
          match(FISH_A, FISH_B, [FISH_A, FISH_B], 0.078) is FISH_A)
    check("accepted 缺失时按快照重量命中推送历史",
          match(None, FISH_B, [FISH_A, FISH_B], 0.078) is FISH_A)
    check("换鱼后玩家仍拉着旧鱼，按唯一匹配的重量快照结算",
          match(FISH_B, FISH_B, [FISH_A, FISH_B], 0.078) is FISH_A)
    check("快照对不上任何一条 -> 退回 accepted",
          match(FISH_B, FISH_A, [FISH_B], 0.078) is FISH_B)
    check("完全没记录 -> 返回 None", match(None, None, None, 0.078) is None)
    check("raw_sample（无重量）不参与匹配",
          not handlers.same_fish_weight({"raw_sample": True}, 0.078))
    check("快照重量为 0（空钩）不匹配",
          not handlers.same_fish_weight(FISH_A, 0.0))


def test_143_during_fight() -> None:
    print("== 14/3 在搏鱼途中到达：不重置、不重抽 ==")
    h = handlers.Handlers(handlers.Templates())
    # Synthetic intact hand-rod context for this lifecycle-only fixture.
    h._bait_context = lambda *_: {"rig_type": 1, "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": b"H"*16}], "arms": [], "main": {"id": "bloodworm", "hook_guid": b"H"*16}}
    h._skill_bonus = lambda *_: None
    h.bind(FakeConn())
    sess = handlers.PlayerSession("", USERID, "鱼种一致性测试", 2)
    st = h._rig_state(USERID, RIG)
    st["in_water"] = True
    fish_guid = bytes([41]) * 16
    st["fish_guid"] = fish_guid
    st["accepted_fish"] = FISH_A
    st["fish"] = FISH_A
    st["pushed_fish"] = [FISH_A]
    st["fight_count"] = 3
    st["fight_state"] = (2.0, 2.0, 0.078)
    gen0 = st["gen"]
    h.handle("14/3", motion_payload(RIG), sess)
    check("accepted_fish 保留", st["accepted_fish"] is FISH_A)
    check("fish 保留（没被重抽覆盖）", st["fish"] is FISH_A)
    check("没有新调度（gen 不变）", st["gen"] == gen0, str(st["gen"]))
    check("搏鱼计数保留", st["fight_count"] == 3, str(st["fight_count"]))
    check("饵仍在水里", st["in_water"] is True)

    xp_before = int(handlers.accounts.get_by_userid(USERID)["exp"])
    payload = h.handle("14/4", pull_payload(RIG), sess) or b""
    check("14/4 结算成客户端拉的那条 a.sleeper",
          b"a.sleeper" in payload and b"n.pike" not in payload,
          str(len(payload)) + "B")
    pending = handlers.corf.pending(USERID, fish_guid)
    check("结算鱼已登记待入护，鱼种与响应一致",
          bool(pending) and pending["system_id"] == "a.sleeper")
    check("上鱼经验成功记账",
          int(handlers.accounts.get_by_userid(USERID)["exp"]) > xp_before)


def test_landed_after_reset() -> None:
    print("== accepted_fish 已被 14/3 清空：按 14/8 快照重量纠正 ==")
    h = handlers.Handlers(handlers.Templates())
    # Synthetic intact hand-rod context for this lifecycle-only fixture.
    h._bait_context = lambda *_: {"rig_type": 1, "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": b"H"*16}], "arms": [], "main": {"id": "bloodworm", "hook_guid": b"H"*16}}
    h._skill_bonus = lambda *_: None
    h.bind(FakeConn())
    sess = handlers.PlayerSession("", USERID, "鱼种一致性测试", 2)
    handlers.places.load = lambda uid: PLACE
    st = h._rig_state(USERID, RIG)
    st["in_water"] = True
    fish_guid = bytes([42]) * 16
    newer_guid = bytes([43]) * 16
    st["fish_guid"] = newer_guid
    # 复现 18:58：14/3 已经把 accepted_fish 清掉，fish 是重抽的 n.pike。
    st["accepted_fish"] = None
    st["fish"] = dict(FISH_B, _bite_guid=newer_guid)
    st["pushed_fish"] = [dict(FISH_A, _bite_guid=fish_guid), st["fish"]]
    st["fight_count"] = 4
    st["fight_state"] = (1.426, 1.420, 0.078)
    xp_before = int(handlers.accounts.get_by_userid(USERID)["exp"])
    payload = h.handle("14/4", pull_payload(RIG), sess) or b""
    check("14/4 结算成推送历史里 0.078kg 的那条 a.sleeper",
          b"a.sleeper" in payload and b"n.pike" not in payload,
          str(len(payload)) + "B")
    check("本轮结束后推送历史已清空", st["pushed_fish"] is None)
    pending = handlers.corf.pending(USERID, fish_guid)
    check("按重量纠正后的鱼已登记待入护",
          bool(pending) and pending["system_id"] == "a.sleeper"
          and pending["weight_g"] == 78)
    check("最新鱼的 GUID 没有登记成旧鱼",
          handlers.corf.pending(USERID, newer_guid) is None)
    check("纠正鱼种后的上鱼经验成功记账",
          int(handlers.accounts.get_by_userid(USERID)["exp"]) > xp_before)


def test_new_cast_still_schedules() -> None:
    print("== 真正的新抛竿（14/3 时本轮没有鱼）照常调度 ==")
    h = handlers.Handlers(handlers.Templates())
    # Synthetic intact hand-rod context for this lifecycle-only fixture.
    h._bait_context = lambda *_: {"rig_type": 1, "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": b"H"*16}], "arms": [], "main": {"id": "bloodworm", "hook_guid": b"H"*16}}
    h._skill_bonus = lambda *_: None
    h.bind(FakeConn())
    sess = handlers.PlayerSession("", USERID, "鱼种一致性测试", 2)
    handlers.places.load = lambda uid: PLACE
    st = h._rig_state(USERID, RIG_NEW)
    # Simulate the live cast already opened by 14/2 before rod-ready 14/3.
    st["in_water"] = True
    gen0 = st["gen"]
    h.handle("14/3", motion_payload(RIG_NEW), sess)
    check("调度批次 +1（新一杆照常发鱼）", st["gen"] == gen0 + 1,
          str(st["gen"]))
    check("抽到了新鱼", st["fish"] is not None)
    check("饵标记为在水里", st["in_water"] is True)


def test_single_push_recorded() -> None:
    print("== 推送历史只记真正推送出去的鱼 ==")
    h = handlers.Handlers(handlers.Templates())
    # Synthetic intact hand-rod context for this lifecycle-only fixture.
    h._bait_context = lambda *_: {"rig_type": 1, "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": b"H"*16}], "arms": [], "main": {"id": "bloodworm", "hook_guid": b"H"*16}}
    h._skill_bonus = lambda *_: None
    conn = FakeConn()
    h.bind(conn)
    st = h._rig_state(USERID, RIG_NEW)
    h._schedule_bite(RIG_NEW, USERID, delay=0, cfg=FISH_A)
    import time as _t

    for _ in range(60):
        if conn.pushes:
            break
        _t.sleep(0.05)
    check("14/14 已推送", bool(conn.pushes), str(len(conn.pushes)))
    check("排队的鱼记进了推送历史",
          len(st["pushed_fish"]) == 1
          and st["pushed_fish"][0]["species"] == FISH_A["species"]
          and st["pushed_fish"][0]["_bite_guid"] == st["push_fish_guid"],
          str(st["pushed_fish"]))


def main() -> int:
    global USERID
    # run_tests.py 将所有状态库隔离到临时目录。账号必须真实存在，才能
    # 验证完整的落鱼/经验事务，不能把 LookupError 后的回退包当成功。
    USERID = handlers.accounts.create("land-species-test", level=2)
    orig_places = handlers.places.load
    handlers.places.load = lambda uid: (
        PLACE if int(uid) == USERID else orig_places(uid))
    try:
        test_match_rules()
        test_143_during_fight()
        test_landed_after_reset()
        test_new_cast_still_schedules()
        test_single_push_recorded()
    finally:
        handlers.places.load = orig_places
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for f in FAILS:
            print(" - " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
