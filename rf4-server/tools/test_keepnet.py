"""鱼护（容器 5）的离线回归：母版字节、4/1/4/4/4/5 响应、14/5 入护。

不连客户端，直接用 Handler 的方法跑真实协议字节，验证：

1. 官服 14/5 模板那条鱼做**母版**时，参数原样重建必须逐字节一致
   （证明替换偏移没写错，后续所有鱼都基于它生成）。
2. 4/1 容器 5 = `01 85 000000 used cap premium`；
   4/4 容器 5 = `06 u16 count` + 16B guid × count；
   4/5 容器 5 = `03 02 "61" u16 count` + `01 19 000000` 裸鱼对象。
3. 14/4 登记 -> 14/5 入护：鱼的容器字段为 5、鱼护计数 +1、重复点不重复加；
   重启（pending 已消费）后 4/4/4/5 仍能列出这条鱼。
4. 未知 guid 的 14/5 不会凭空造鱼，也不会回官服模板里别人的鱼。

用法：
    python tools/test_keepnet.py
"""
from __future__ import annotations

import struct
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4proto import phoenix as px
from rf4server import keepnet
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import corf

TEST_USER = 9999991


def req(args: bytes) -> bytes:
    """把 typed args 包成客户端请求 payload（03 03 "524" + args）。"""
    return px.REQUEST_PREFIX + args


def check_master() -> None:
    m = keepnet.master()
    assert len(m) >= 120, len(m)
    assert m[:5] == b"\x01\x19\x00\x00\x00", m[:5].hex()
    assert m[keepnet.OFF_GUID:keepnet.OFF_GUID + 16] == keepnet.MASTER_GUID
    assert m[keepnet.OFF_CONTAINER] == 5, m[keepnet.OFF_CONTAINER]
    # 官服模板那条鱼：crucian / 191g / 0.1807m / 体型档 1
    n = m[keepnet.OFF_HEAD]
    assert m[keepnet.OFF_HEAD + 1:keepnet.OFF_HEAD + 1 + n] == b"crucian"
    weight = struct.unpack_from("<i", m, keepnet.OFF_HEAD + 1 + n)[0]
    assert weight == 191, weight
    # noop 重建（不传时间戳）必须与母版完全一致
    out = keepnet.build_element("crucian", 191, 0.18075235188007355, 1,
                                keepnet.MASTER_GUID)
    assert out == m, "母版 noop 重建不一致"
    print("1) 母版 noop 重建逐字节一致（%d 字节）" % len(m))


def check_build() -> None:
    guid = bytes(range(16))
    el = keepnet.build_element("s.orfe", 1234, 0.4567, 3, guid,
                               container=5, ticks=638000000000000000,
                               filetime=134000000000000000,
                               place="level_018_moskitnoe",
                               bait="lure_funky_deep_minnow_150_08")
    assert el[:5] == b"\x01\x19\x00\x00\x00"
    n = el[keepnet.OFF_HEAD]
    assert el[keepnet.OFF_HEAD + 1:keepnet.OFF_HEAD + 1 + n] == b"s.orfe"
    pos = keepnet.OFF_HEAD + 1 + n
    assert struct.unpack_from("<i", el, pos)[0] == 1234
    assert abs(struct.unpack_from("<f", el, pos + 4)[0] - 0.4567) < 1e-4
    assert el[pos + 8] == 3
    gi = el.find(guid)
    assert gi > 0, "新 guid 没写进元素"
    assert el[gi + 16] == 0x00, "odflendafcg 空标记丢了"
    assert el[gi + 17] == 5, "容器不是 5"
    assert struct.unpack_from("<q", el, gi + 17 + 13)[0] == 638000000000000000
    assert struct.unpack_from("<q", el, gi + 17 + 21)[0] == 134000000000000000
    # 地点换成玩家上鱼的地图（母版是 level_001_lake）
    assert b"\x13level_018_moskitnoe" in el, el.hex()
    assert keepnet.MASTER_PLACE.encode() not in el
    # 鱼饵换成玩家实际用的那只（母版是官服玩家的 worm_01 蚯蚓）
    bait_name = b"lure_funky_deep_minnow_150_08"
    bi = el.find(bait_name)
    assert bi > 0 and el[bi - 1] == len(bait_name), el.hex()
    assert keepnet.MASTER_BAIT.encode() not in el
    print("2) build_element 替换鱼种/重量/长度/体型档/guid/容器/时间戳/地点/鱼饵正确")


def check_container(args_seq) -> None:
    h = Handlers(Templates())
    sess = PlayerSession("test-token-keepnet", TEST_USER, "Tester", 2)
    corf.clear(TEST_USER)

    # 空鱼护
    resp = h.handle("4/1", req(b"\x01\x00\x0d\x05\x00\x00\x00\x00"), sess)
    used, cap, premium = struct.unpack_from("<III", resp, 5)
    assert resp[:5] == b"\x01\x85\x00\x00\x00", resp[:5].hex()
    assert used == 0 and cap == 1000 and premium == 1000, (used, cap, premium)
    resp = h.handle("4/4", req(b"\x03\x00\x0d\x05\x00\x00\x00\x10\x00\x00\x00"
                               b"\x00\x10\xf4\x01\x00\x00\x00"), sess)
    assert resp == b"\x06\x00\x00", resp.hex()
    resp = h.handle("4/5", req(b"\x02\x00\x0d\x05\x00\x00\x00\x06\x00\x00\x00"),
                    sess)
    assert resp == b"\x03\x02\x36\x31\x00\x00", resp.hex()
    print("3) 空鱼护：4/1 = 0/1000/1000（用户要求放宽），4/4 = 06 0000，"
          "4/5 = 03 02 \"61\" 0000")

    # 模拟 14/4 上鱼登记
    fish_guid = bytes.fromhex("112233445566778899aabbccddee0102")
    corf.remember_catch(TEST_USER, fish_guid, "s.orfe", 2345, 0.612, 2,
                        "level_001_lake", "lure_test_bait")
    assert corf.pending(TEST_USER, fish_guid) is not None

    # 14/5 入护（args: count=2, 0c 钓组, 0c 鱼, 00）
    rig = bytes.fromhex("01f00000000000000000000000000000")
    payload = req(b"\x02\x00\x0c" + rig + b"\x0c" + fish_guid + b"\x00")
    resp = h.handle("14/5", payload, sess)
    assert resp[:5] == b"\x01\x20\x03\x00\x00", resp[:5].hex()
    assert resp[5:13] == b"\x03\x02\x36\x31\x01\x00\x01\x19", resp[5:16].hex()
    el = resp[11:]
    assert bytes(fish_guid) in el, "14/5 响应里没有这条鱼的 guid"
    gi = el.find(fish_guid)
    assert el[gi + 17] == 5, "14/5 响应里鱼的容器不是 5"
    assert corf.count(TEST_USER) == 1
    assert corf.pending(TEST_USER, fish_guid) is None, "pending 没消费"
    print("4) 14/5 入护：容器写 5、鱼护 +1、pending 已消费")

    # 重复点入护：幂等，不重复加
    resp2 = h.handle("14/5", payload, sess)
    assert resp2[:5] == b"\x01\x20\x03\x00\x00"
    assert corf.count(TEST_USER) == 1, corf.count(TEST_USER)
    print("5) 重复 14/5 幂等（鱼护仍 1 条）")

    # 4/1 / 4/4 / 4/5 现在都能看到这条鱼
    resp = h.handle("4/1", req(b"\x01\x00\x0d\x05\x00\x00\x00\x00"), sess)
    assert struct.unpack_from("<I", resp, 5)[0] == 1
    resp = h.handle("4/4", req(b"\x03\x00\x0d\x05\x00\x00\x00\x10\x00\x00\x00"
                               b"\x00\x10\xf4\x01\x00\x00\x00"), sess)
    assert resp[:1] == b"\x06" and struct.unpack_from("<H", resp, 1)[0] == 1
    assert resp[3:19] == bytes(fish_guid), resp[3:19].hex()
    resp = h.handle("4/5", req(b"\x02\x00\x0d\x05\x00\x00\x00\x06\x01\x00"
                               + fish_guid + b"\x00"), sess)
    # 4/5 用 4/5 母版重建真实鱼对象（14/5 母版比它宽 1 字节，混用会让客户端
    # 报「count 不等于序列化数据大小」）。
    assert resp[:4] == b"\x03\x02\x36\x31", resp[:8].hex()
    assert struct.unpack_from("<H", resp, 4)[0] == 1, resp[:8].hex()
    el = resp[6:]
    gi = el.find(bytes(fish_guid))
    assert gi > 0, "4/5 里没有这条鱼的 guid"
    # 「达标/珍贵」标志（客户端 +0x98）在鱼饵 str8 长度字节前 1 字节：
    # 体型档 2 = 过达标线 = 1。
    bmark = bytes((len(b"lure_test_bait"),)) + b"lure_test_bait"
    bp = el.find(bmark)
    assert bp > 0, "4/5 元素里找不到鱼饵字段"
    assert el[bp - 1] == 1, "4/5 没写达标标志：%#x" % el[bp - 1]
    print("6) 4/1 used=1、4/4 返回该 guid、4/5 返回该鱼（达标标志=1）")

    # entry_element 仍然要能正确构造 11301 条目（留给以后能读的情况）
    row = corf.find(TEST_USER, bytes(fish_guid))
    el = keepnet.entry_element(row)
    assert el[:5] == keepnet.ENTRY_PREFIX and el[5:10] == keepnet.CATCH_TYPE
    suffix = el[-keepnet.ENTRY_SUFFIX_LEN:]
    assert suffix[:16] == bytes(fish_guid) and suffix[17] == 5
    n = el[10]
    assert el[11:11 + n] == b"s.orfe"
    assert struct.unpack_from("<i", el, 11 + n)[0] == 2345
    assert b"lure_test_bait" in el
    print("6b) 11301 条目构造正确（PREFIX+裸鱼+58 字节条目尾）")

    # 未知 guid：不能凭空造鱼，也不能回官服模板里别人的鱼
    ghost = bytes.fromhex("ff" * 16)
    resp = h.handle("14/5", req(b"\x02\x00\x0c" + rig + b"\x0c" + ghost + b"\x00"),
                    sess)
    assert resp == keepnet.KEEP_REPLY_HEAD + b"\x00\x00\x00", (
        resp.hex())
    assert corf.count(TEST_USER) == 1
    print("7) 未知 guid 的 14/5 回空数组，不造鱼")

    # 4/5 请求里混入不存在的 guid：一律回空数组（客户端读不了鱼对象）
    resp = h.handle("4/5", req(b"\x02\x00\x0d\x05\x00\x00\x00\x06\x02\x00"
                               + ghost + fish_guid + b"\x00"), sess)
    assert struct.unpack_from("<H", resp, 4)[0] == 1, resp[:12].hex()
    assert bytes(ghost) not in resp, "4/5 把不存在的 guid 也造出来了"
    print("8) 4/5 只回请求里真实存在的 guid，不造幽灵鱼")

    # 多鱼 + 顺序（最新在前）
    guids = []
    for i in range(3):
        g = bytes.fromhex("aa" * 15 + f"{i:02x}")
        corf.remember_catch(TEST_USER, g, "c.carp", 500 + i, 0.28, 1,
                            "level_001_lake")
        h.handle("14/5", req(b"\x02\x00\x0c" + rig + b"\x0c" + g + b"\x00"), sess)
        guids.append(g)
    assert corf.count(TEST_USER) == 4
    resp = h.handle("4/4", req(b"\x03\x00\x0d\x05\x00\x00\x00\x10\x00\x00\x00"
                               b"\x00\x10\xf4\x01\x00\x00\x00"), sess)
    n = struct.unpack_from("<H", resp, 1)[0]
    assert n == 4, n
    print("9) 连续入护 3 条：鱼护共 4 条，4/4 一次返回全部")

    # 4/7 从鱼护里丢弃/放生：corf 表要删掉，重登不复活
    victim = guids[0]
    resp = h.handle("4/7", req(b"\x03\x00\x0d\x05\x00\x00\x00\x06\x01\x00"
                               + victim + b"\x00"), sess)
    assert resp[:5] == b"\x01\x20\x03\x00\x00", resp[:8].hex()
    assert corf.count(TEST_USER) == 3, corf.count(TEST_USER)
    assert corf.find(TEST_USER, victim) is None
    print("10) 4/7 从鱼护移除：鱼护剩 3 条，记录已删")

    corf.clear(TEST_USER)
    print("全部通过")


def check_catch_guid() -> None:
    """14/4 上鱼：鱼种/重量/长度/体型档 + **新 guid** 一起替换。"""
    from rf4server import bitefish
    from rf4server.templates import Templates as T

    tpl = T().get("14/4")
    assert tpl is not None
    old = bitefish.TEMPLATE_CATCH_GUID       # 官服模板里那条鱼
    assert old in tpl, "14/4 模板里找不到官服鱼的 guid"
    cfg = {
        "replace_species": "c.carp",
        "species": "s.orfe",
        "weight_g": 2345,
        "length_m": 0.612,
        "catch_fish_size": 2,
        "sync_progress": False,
        "trophy_g": 0, "super_g": 0, "record_g": 0,
    }
    new = bytes.fromhex("cafebabecafebabecafebabecafebabe")
    out = bitefish.rewrite_catch(tpl, cfg, new)
    assert new in out, "新的鱼 guid 没写进 14/4"
    assert old not in out, "旧 guid 还在 14/4 里"
    i = out.find(b"\x01\x19\x00\x00\x00")
    assert i > 0
    n = out[i + 5]
    assert out[i + 6:i + 6 + n] == b"s.orfe", out[i + 5:i + 20]
    pos = i + 6 + n
    assert struct.unpack_from("<i", out, pos)[0] == 2345
    assert abs(struct.unpack_from("<f", out, pos + 4)[0] - 0.612) < 1e-4
    assert out[pos + 8] == 2
    # 不传 guid 时保持原样（未上鱼的收线响应走这条）
    out2 = bitefish.rewrite_catch(tpl, cfg)
    assert old in out2 and new not in out2
    print("10) 14/4 上鱼：新 guid + 鱼种/重量/长度/体型档一起替换")


def check_rig_bait() -> None:
    """14/4 上鱼时从钓组取饵：路亚钓组取拟饵（类别 17），手杆取鱼饵（27）。"""
    from rf4server import dtomodel, items
    from rf4state import rigs

    h = Handlers(Templates())
    sess = PlayerSession("test-token-keepnet", TEST_USER, "Tester", 2)
    rod = bytes.fromhex("0a" * 16)
    rigs.delete(TEST_USER, rod)

    # 从模板背包里各取一只拟饵和一只鱼饵
    want = {}
    for guid, el in h._backpack_template_map().items():
        tid = struct.unpack_from("<I", el, 1)[0]
        try:
            fields, _e = dtomodel.decode_body(items.layouts(), tid, el, 5)
        except Exception:  # noqa: BLE001
            continue
        sid = items.def_index_map().get(int(fields.get(dtomodel.FIELD_DEF) or 0))
        info = items.item_definition(sid or "")
        if info is None:
            continue
        cls = int(info[1])
        if cls in (17, 27) and cls not in want:
            want[cls] = (guid, sid)
        if len(want) == 2:
            break
    assert 17 in want and 27 in want, want

    # 路亚钓组：拟饵优先于同时挂在钩上的鱼饵
    rigs.save(TEST_USER, rod, {"rig_type": 5, "rig_name": "rig_Lure",
                               "comps": [[27, want[27][0], 200],
                                         [17, want[17][0], 300]]})
    got = h._rig_bait(sess, rod)
    assert got == want[17][1], (got, want[17][1])
    # 手杆钓组：只有鱼饵
    rigs.save(TEST_USER, rod, {"rig_type": 1, "rig_name": "rig_FloatSimple",
                               "comps": [[12, b"\x01" * 16, 250],
                                         [27, want[27][0], 300]]})
    got = h._rig_bait(sess, rod)
    assert got == want[27][1], (got, want[27][1])
    # 空钓组：没有饵
    rigs.save(TEST_USER, rod, {"rig_type": 1, "rig_name": "rig_FloatSimple",
                               "comps": []})
    assert h._rig_bait(sess, rod) is None
    rigs.delete(TEST_USER, rod)
    print("11) 钓组取饵：路亚→%s（拟饵优先）、手杆→%s、空钓组→None"
          % (want[17][1], want[27][1]))


if __name__ == "__main__":
    check_master()
    check_build()
    check_catch_guid()
    check_rig_bait()
    check_container(None)
