"""离线验证多杆钓鱼：每根竿的咬钩/搏鱼/补鱼/受力状态必须互相隔离。

不启动游戏，也不连接服务器；直接给 `Handlers.handle` 喂真实格式的
14/x 请求，检查两根竿（不同竿 guid）的状态是否各走各的。

覆盖：

  * 两根竿先后 14/2 抛竿：各自的 `in_water` / 推送批次 `gen` 独立，
    后抛的竿**不会**作废先抛竿的 14/14 推送线程（多杆多发）；
  * 14/12 回执按竿记账：A 竿的「状态 8」不会写成 B 竿的；
  * 14/8 搏鱼快照按竿存：A 竿的鱼不会出现在 B 竿的收线判定里；
  * 14/4 用**本竿**的快照与**本竿**咬钩抽到的鱼结算（模型与结算一致），
    A 收线清空自己的快照但不碰 B；
  * 14/9 提竿次数按竿累计。

用法::

    python tools/test_multi_rod.py
"""

from __future__ import annotations

import os
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 推送线程的延迟调大：本测试只验证调度后的状态归属，不真的等推送。
os.environ.setdefault("RF4_BITE_DELAY", "30")
os.environ.setdefault("RF4_BITE_CAST_DELAY", "30")
os.environ.setdefault("RF4_BITE_POLE_DELAY", "30")

from rf4server.fixtureids import fixture_id
from rf4proto import phoenix as px  # noqa: E402
from rf4server import handlers  # noqa: E402

USERID = 990003
PLACE = "level_001_lake"
RIG_A = fixture_id("RIG_A")
RIG_B = fixture_id("RIG_B")
FISH = bytes(range(16, 32))
FAILS: list[str] = []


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


def cast_payload(rig: bytes, distance: float = 11.8, rig_value: float = 8.3) -> bytes:
    """14/2 的 type19 首 float 已是水平距离，第二项为独立钓组值。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x01\x13\x00\x00\x00" + struct.pack("<ff", distance, rig_value) + b"\x00")


def event_payload(rig: bytes, state: int, fish: bytes) -> bytes:
    """14/12：03 00 | 0c rig | 0c 鱼 | 01 18 ... | 状态字节。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x0c" + fish + b"\x01\x18\x00\x00\x00"
            + bytes((state,)) + b"\x00" * 12)


def fight_payload(rig: bytes, d0: float, d1: float, kg: float) -> bytes:
    """14/8：03 00 | 0c rig | 01 15 ... | 三个 float（d0/d1/鱼重量）。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x01\x15\x00\x00\x00" + struct.pack("<fff", d0, d1, kg))


def pull_payload(rig: bytes) -> bytes:
    """14/4：03 00 | 0c rig | 01 d3 ...（服务端只读竿 guid）。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x01\xd3\x00\x00\x00" + b"\x00" * 8)


def click_payload(rig: bytes) -> bytes:
    """14/9：03 00 | 0c rig | 01 16 ...（提竿/抬杆）。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x01\x16\x00\x00\x00" + b"\x00" * 8)


def tension_payload(rig: bytes) -> bytes:
    """17/9：03 00 | 0c rig | 0c 配件 | 01 17 ...（力度条受力上报）。"""
    return (px.REQUEST_PREFIX + b"\x03\x00" + b"\x0c" + rig
            + b"\x0c" + b"\x55" * 16 + b"\x01\x17\x00\x00\x00" + b"\x00" * 8)


def main() -> int:
    global USERID
    # run_tests.py 会把账号库重定向到临时目录。真实存在的测试账号才能
    # 走完上鱼后的经验登记，避免把 LookupError 回退模板误算成测试成功。
    USERID = handlers.accounts.create("multi-rod-test", level=2)
    # 测试账号没有 last_place：固定成有随机发鱼配置的地图，
    # 这样每根竿都会抽到自己那条鱼。
    orig_places = handlers.places.load
    handlers.places.load = lambda uid: (
        PLACE if int(uid) == USERID else orig_places(uid))

    h = handlers.Handlers(handlers.Templates())
    # Synthetic intact hand-rod context for this lifecycle-only fixture.
    h._bait_context = lambda *_: {"rig_type": 1, "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": b"H"*16}], "arms": [], "main": {"id": "bloodworm", "hook_guid": b"H"*16}}
    h._skill_bonus = lambda *_: None
    h.bind(FakeConn())
    sess = handlers.PlayerSession("", USERID, "多杆测试", 2)

    st_a = h._rig_state(USERID, RIG_A)
    st_b = h._rig_state(USERID, RIG_B)

    print("== 14/2 两根竿先后抛竿 ==")
    h.handle("14/2", cast_payload(RIG_A), sess)
    check("A 竿饵已入水", st_a["in_water"] is True)
    check("A 竿有抛竿距离", abs((st_a["cast_dist"] or 0) - 11.8) < 0.1,
          str(st_a["cast_dist"]))
    gen_a_after_cast = st_a["gen"]
    h.handle("14/2", cast_payload(RIG_B, distance=3.0, rig_value=4.0), sess)
    check("B 竿饵已入水", st_b["in_water"] is True)
    check("B 竿距离独立", abs((st_b["cast_dist"] or 0) - 3.0) < 0.1,
          str(st_b["cast_dist"]))
    check("A 竿新抛投先作废旧线程再调度", gen_a_after_cast == 2,
          str(gen_a_after_cast))
    check("A 竿推送批次没被 B 竿作废", st_a["gen"] == gen_a_after_cast,
          str(st_a["gen"]))
    check("B 竿推送批次独立", st_b["gen"] == 2, str(st_b["gen"]))
    check("A / B 各抽到一条鱼", bool(st_a["fish"]) and bool(st_b["fish"]),
          "%s / %s" % ((st_a["fish"] or {}).get("species"),
                       (st_b["fish"] or {}).get("species")))

    print("== 14/12 回执按竿记账 ==")
    # 此测试把线程延迟设为 30 秒；明确模拟每根竿已经完成网络推送，
    # 回执必须引用实际下发的鱼 GUID，而不是无关的固定鱼 GUID。
    for st in (st_a, st_b):
        st["push_cfg"] = st["fish"]
        st["push_fish_guid"] = st["fish_guid"]
        st["push_at"] = time.time()
    h.handle("14/12", event_payload(RIG_A, 8, st_a["fish_guid"]), sess)
    check("A 竿记录状态 8", st_a["ack8_at"] is not None)
    check("B 竿没被写成状态 8", st_b["ack8_at"] is None)
    h.handle("14/12", event_payload(RIG_B, 3, st_b["fish_guid"]), sess)
    check("B 竿没建鱼计数 +1", st_b["acks"] == 1, str(st_b["acks"]))
    check("A 竿没建鱼计数不受影响", st_a["acks"] == 0, str(st_a["acks"]))

    print("== 14/8 搏鱼快照按竿存 ==")
    h.handle("14/8", fight_payload(RIG_A, 2.0, 2.0, 2.5), sess)
    h.handle("14/8", fight_payload(RIG_B, 2.0, 2.0, 0.0), sess)
    check("A 竿快照有鱼 2.5kg",
          st_a["fight_state"] is not None and st_a["fight_state"][2] == 2.5,
          str(st_a["fight_state"]))
    check("B 竿快照是空钩 0kg",
          st_b["fight_state"] is not None and st_b["fight_state"][2] == 0.0,
          str(st_b["fight_state"]))
    check("两条快照互不覆盖", st_a["fight_state"] is not st_b["fight_state"])

    print("== 14/9 提竿次数按竿累计 ==")
    h.handle("14/9", click_payload(RIG_A), sess)
    h.handle("14/9", click_payload(RIG_A), sess)
    check("A 竿提竿 2 次", st_a["clicks"] == 2, str(st_a["clicks"]))
    check("B 竿提竿 0 次", st_b["clicks"] == 0, str(st_b["clicks"]))

    print("== 17/9 受力上报按竿累计 ==")
    h.handle("17/9", tension_payload(RIG_A), sess)
    h.handle("17/9", tension_payload(RIG_A), sess)
    check("A 竿收到 2 条受力", st_a["tension_count"] == 2,
          str(st_a["tension_count"]))
    check("B 竿受力计数为 0", st_b["tension_count"] == 0,
          str(st_b["tension_count"]))

    print("== 14/4 用本竿快照 + 客户端接受过的那条鱼结算 ==")
    # 模拟“同一根竿后来又被调度了一次、fish 被覆盖”：客户端钩上仍是
    # 先被接受的那条（accepted_fish），结算必须用它而不是最新的 fish。
    accepted = dict(st_a["fish"])
    st_a["accepted_fish"] = accepted
    st_a["fish"] = dict(accepted)
    st_a["fish"]["species"] = "c.carp"
    st_a["fish"]["weight_g"] = 490
    payload = h.handle("14/4", pull_payload(RIG_A), sess)
    check("A 收线返回了鱼获响应", bool(payload))
    if payload:
        # 用「鱼种字符串 + 紧跟着的 i32 重量」定位：接受的那条如果恰好
        # 就是模板鱼 c.carp，单看 "c.carp" 在不在 payload 里会误判
        # （随机发鱼有概率抽到鲫鱼，这条断言以前会因此偶发失败）。
        want = (accepted["species"].encode()
                + struct.pack("<i", int(accepted["weight_g"])))
        check("响应里是客户端接受过的那条鱼（不是后来覆盖的）",
              want in payload
              and (accepted["species"] == "c.carp"
                   or b"c.carp" not in payload), accepted["species"])
    check("A 快照已消费", st_a["fight_state"] is None)
    check("A 饵已收回", st_a["in_water"] is False)
    check("A 的鱼 cfg 已消费",
          st_a["fish"] is None and st_a["accepted_fish"] is None)
    check("B 的快照仍然保留", st_b["fight_state"] is not None,
          str(st_b["fight_state"]))
    check("B 的饵仍在水里", st_b["in_water"] is True)

    print("== 14/12 状态 1 只给本竿补鱼 ==")
    gen_a, gen_b = st_a["gen"], st_b["gen"]
    st_a["in_water"] = True  # 模拟 A 重新抛竿后饵还在水里
    st_a["rehook_count"] = 0
    st_a["rehook_until"] = 0.0
    st_a.update(fish=accepted, fish_guid=FISH, push_cfg=accepted,
                push_fish_guid=FISH, push_at=time.time(), clicks=0)
    h.handle("14/12", event_payload(RIG_A, 1, FISH), sess)
    # 旧鱼先失效一次，新鱼调度再递增一次；仍必须只影响 A 竿。
    check("A 竿旧鱼失效并补鱼批次 +2", st_a["gen"] == gen_a + 2,
          str(st_a["gen"]))
    check("B 竿批次不受影响", st_b["gen"] == gen_b, str(st_b["gen"]))

    print("== 切竿补推：被状态 6 拒过的竿复用同一条鱼 ==")
    fish_b = st_b["fish"]
    gen_b = st_b["gen"]
    fish_guid_b = st_b["fish_guid"]
    check("B 竿记下了被拒绝的时间", st_b["rejected_at"] > 0,
          str(st_b["rejected_at"]))
    check("B 竿可以补推", h._maybe_repush_rod_bite(sess, RIG_B) is True)
    check("补推批次 +1", st_b["gen"] == gen_b + 1, str(st_b["gen"]))
    check("补推复用同一条鱼（不重新抽）", st_b["fish"] is fish_b,
          str(fish_b.get("species")))
    check("补推复用同一个 fish_guid", st_b["fish_guid"] == fish_guid_b,
          st_b["fish_guid"].hex() if st_b["fish_guid"] else "None")
    check("补推后 rejected_at 清零", st_b["rejected_at"] == 0.0)
    check("再次切竿不会重复补推",
          h._maybe_repush_rod_bite(sess, RIG_B) is False)
    st_b["ack8_at"] = 1.0
    st_b["rejected_at"] = 1.0
    check("已经建过鱼（状态 8）的竿不补推",
          h._maybe_repush_rod_bite(sess, RIG_B) is False)

    print("== 14/14 推送内容带各自的竿 guid ==")
    rig_c = bytes.fromhex("11111111111111111111111111111111")
    rig_d = bytes.fromhex("22222222222222222222222222222222")
    # This assertion checks routing; weekly fish eligibility is tested separately.
    cfg = dict(st_b["fish"])
    cfg.pop("bait_policy", None)
    cfg.pop("_bite_guid", None)
    for target in (rig_c, rig_d):
        h._schedule_bite(target, USERID, delay=0.0, hook_guid=b"\x44" * 16,
                         distance=10.0, cfg=dict(cfg))
    deadline = time.monotonic() + 5
    while True:
        pushed = [p for (cat, cmd, p) in h._conn.pushes if (cat, cmd) == (14, 14)]
        if (any(rig_c in p for p in pushed) and any(rig_d in p for p in pushed)
                or time.monotonic() >= deadline):
            break
        time.sleep(0.02)
    check("两根竿各推出 14/14",
          any(rig_c in p for p in pushed) and any(rig_d in p for p in pushed),
          "推送 %d 条" % len(pushed))

    handlers.places.load = orig_places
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
