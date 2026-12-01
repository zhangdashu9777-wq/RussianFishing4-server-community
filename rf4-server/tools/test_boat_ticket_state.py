"""船票租用状态的离线回归。

覆盖五件事：
1. 3/7 查询（Guid.Empty）按是否有生效票分两种：有生效中的当前地图票就回
   **激活版本**（+0x7c=true，租期内重新登船直接上船，不弹选票界面），
   没有才回未使用版本（客户端此时弹选票界面）。3/7 响应不改写客户端
   背包物品对象，使用/选票后的 4/22 重推负责刷新“使用中”显示。
2. 票族严格按地图匹配：埃尔克湖（losinoe）的票不能在克马羚诺也湖
   （komar）用；只有客户端本地没有该品牌票的地图才退到“手上任意一张”。
2b. 同一地图的 A/B/fast 是**票种**不是不同地图：官服抓包
   （2026-11-01 21:14，level_012_north_sea）玩家买 `ticket_boat_norw_sea_a_120`
   后 3/7 选票正常上船，服务端不能把 `_a` 族拒绝。
3. 3/18 之后的船票补推（4/22）带的是使用中的状态。
4. 没票时的占位票必须 guid 固定 + 容器 -1，否则客户端每按一次 E 就往
   背包里塞一张假票（实测按 4 次多 4 张）。

跑法：python tools/test_boat_ticket_state.py
"""

from __future__ import annotations

import sys
import time

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import items
from rf4server.handlers import (PLACEHOLDER_TICKET_GUID, Handlers,
                                PlayerSession, RpcError)
from rf4server.templates import Templates
from rf4state import inventory, places

TEST_USER = 9999999
# 3/7 请求参数：02 00 | 0d <i32 票类型> | 17 00（Guid.Empty）
# 票类型 = 票定义 ext[1] 的高 32 位：1 = B 类普通船、2 = A 类船/快艇、
# 4 = 四轮摩托车；0 是未知值（服务端不做类型限制，仅按地图票族校验）。
ARGS_EMPTY = bytes.fromhex("02000d010000001700")   # kind=1（B 类船）
ARGS_A = bytes.fromhex("02000d020000001700")       # kind=2（A 类/快艇）
ARGS_QUAD = bytes.fromhex("02000d040000001700")    # kind=4（四轮摩托）
ARGS_ANY = bytes.fromhex("02000d000000001700")     # 未知类型，不限制


class FakeConn:
    def __init__(self) -> None:
        self.pushes: list[tuple[int, int, bytes]] = []

    def push(self, main: int, sub: int, payload: bytes) -> None:
        self.pushes.append((main, sub, payload))


def ticket_fields(element: bytes) -> dict:
    lay = items.layouts()
    tid = int.from_bytes(element[1:5], "little")
    assert tid == items.TICKET_NET_TYPE, (tid, items.TICKET_NET_TYPE)
    fields, _end = items.dtomodel.decode_body(lay, tid, element, 5)
    return fields


def rows_of(h: Handlers, sess: PlayerSession,
            kind: int | None = None) -> list[str]:
    return [str(r["item_id"]) for r in h._boat_ticket_rows(sess, kind)]


def main() -> None:
    h = Handlers(Templates())
    h._conn = FakeConn()
    sess = PlayerSession("test-token-ticket", TEST_USER, "Tester", 50)
    inventory.clear(TEST_USER)

    # ---- 1) 票族按地图匹配 ----
    losinoe, _ = inventory.add_purchase(TEST_USER, "ticket_boat_losinoe_24", 0,
                                        stackable=False)
    komar, _ = inventory.add_purchase(TEST_USER, "ticket_boat_komar_72", 0,
                                      stackable=False)

    places.save(TEST_USER, "level_019_american_pond")   # 埃尔克湖
    assert rows_of(h, sess) == ["ticket_boat_losinoe_24"], rows_of(h, sess)

    places.save(TEST_USER, "level_001_lake")            # 克马羚诺也湖（komar）
    assert rows_of(h, sess) == ["ticket_boat_komar_72"], rows_of(h, sess)

    places.save(TEST_USER, "level_002_kirzah_river")    # 惟有诺克河（无本地票）
    # 没有自己票定义的地图只接受通用 B 类船票；埃尔克湖的票不能跨地图用。
    assert rows_of(h, sess) == ["ticket_boat_komar_72"], rows_of(h, sess)

    # ---- 1b) 同一地图的 A/B/fast 是票种，不是不同地图 ----
    # 官服抓包（2026-11-01 21:14，level_012_north_sea）：玩家在
    # boatstation_012 买 ticket_boat_norw_sea_a_120，3/7 选票后正常上船。
    # 以前 _ticket_family 只去时长，_a / _b 被当成两个族 → A 类票被拒、
    # 回占位票，挪威海按 E 上不了船。
    a120, _ = inventory.add_purchase(TEST_USER, "ticket_boat_norw_sea_a_120", 0,
                                     stackable=False)
    b72, _ = inventory.add_purchase(TEST_USER, "ticket_boat_norw_sea_b_72", 0,
                                    stackable=False)
    places.save(TEST_USER, "level_012_north_sea")
    assert set(rows_of(h, sess)) == {"ticket_boat_norw_sea_a_120",
                                     "ticket_boat_norw_sea_b_72"}, rows_of(h, sess)
    # 选 A 类票：必须原样接受并回激活版
    args_a = b"\x02\x00\x0d\x02\x00\x00\x00\x0c" + a120 + b"\x00"
    fields = ticket_fields(h._boat_ticket_response(sess, args_a))
    assert fields["cahhdnicmbn"] == a120, fields["cahhdnicmbn"].hex()
    assert fields["knpoijanngk"] is True, "选中 A 类票后应回激活版"
    inventory.consume(TEST_USER, a120, 1)
    inventory.consume(TEST_USER, b72, 1)

    # ---- 2) 克马羚诺也湖不用埃尔克湖的票 ----
    inventory.set_used_at(TEST_USER, losinoe, int(time.time()) - 60)
    places.save(TEST_USER, "level_001_lake")
    resp = h._boat_ticket_response(sess, ARGS_EMPTY)
    guid = ticket_fields(resp)["cahhdnicmbn"]
    assert guid == komar, "克马羚诺也湖应返回 komar 票"
    assert ticket_fields(resp)["knpoijanngk"] is False, "新票应为未使用"

    # 只有埃尔克湖的票时，克马羚诺也湖必须回占位票（guid 不在背包里）
    inventory.consume(TEST_USER, komar, 1)
    resp = h._boat_ticket_response(sess, ARGS_EMPTY)
    fields = ticket_fields(resp)
    assert fields["cahhdnicmbn"] not in (losinoe, komar), \
        "没有对应票时应回占位票"
    assert fields["cahhdnicmbn"] == PLACEHOLDER_TICKET_GUID, \
        "占位票 guid 必须固定，否则每按一次 E 背包多一张假票"
    assert fields["mfllbndghhe"] == -1, fields["mfllbndghhe"]
    # 再来一次必须还是同一张（幂等）
    again = ticket_fields(h._boat_ticket_response(sess, ARGS_EMPTY))
    assert again["cahhdnicmbn"] == fields["cahhdnicmbn"], "占位票 guid 变了"

    # ---- 3) 3/7 查询：生效中的票回激活版本（租期内重新登船不弹选票） ----
    places.save(TEST_USER, "level_019_american_pond")
    resp = h._boat_ticket_response(sess, ARGS_EMPTY)
    fields = ticket_fields(resp)
    assert fields["cahhdnicmbn"] == losinoe, fields["cahhdnicmbn"].hex()
    assert fields["knpoijanngk"] is True, \
        "生效中的票应回 +0x7c=true，客户端才不会弹选票界面"
    assert fields["oieepfcgjgn"] != 0, "生效中的票必须带开始时刻"

    # 未使用的票回 false
    unused, _ = inventory.add_purchase(TEST_USER, "ticket_boat_losinoe_48", 0,
                                       stackable=False)
    # 只留这张新票，验证未使用状态
    inventory.consume(TEST_USER, losinoe, 1)
    resp = h._boat_ticket_response(sess, ARGS_EMPTY)
    fields = ticket_fields(resp)
    assert fields["cahhdnicmbn"] == unused, fields["cahhdnicmbn"].hex()
    assert fields["knpoijanngk"] is False, "未使用的票应回 +0x7c=false"
    assert fields["oieepfcgjgn"] == 0, fields["oieepfcgjgn"]

    # 选中票（带 guid）后开始计时并回激活版
    args_guid = b"\x02\x00\x0d\x01\x00\x00\x00\x0c" + unused + b"\x00"
    resp = h._boat_ticket_response(sess, args_guid)
    assert ticket_fields(resp)["knpoijanngk"] is True, "选中票后应回激活版"
    assert inventory.used_at(TEST_USER, unused) > 0, "used_at 未记录"

    # ---- 4) 3/18 补推的 4/22 带使用中状态 ----
    h._conn = FakeConn()
    h._schedule_ticket_sync(sess, delay=0.05)
    deadline = time.time() + 5
    while time.time() < deadline and not h._conn.pushes:
        time.sleep(0.05)
    assert h._conn.pushes, "没有补推船票"
    main_cmd, sub_cmd, payload = h._conn.pushes[0]
    assert (main_cmd, sub_cmd) == (4, 22), (main_cmd, sub_cmd)
    assert payload.startswith(items.PUSH_HEAD), payload[:8].hex()
    assert payload.endswith(items.PUSH_TAIL), payload[-4:].hex()
    n = int.from_bytes(payload[4:6], "little")
    assert n == 1, n
    pushed = payload[6:-1]
    assert ticket_fields(pushed)["knpoijanngk"] is True, "补推应为使用中"

    # ---- 5) 不同地图、不同载具的票不能串用（2026-11-12） ----
    # 客户端骑摩托车也发 3/7；挪威海船票不能回给琥珀湖的摩托车。
    norw, _ = inventory.add_purchase(TEST_USER, "ticket_boat_norw_sea_a_120", 0,
                                     stackable=False)
    quad, _ = inventory.add_purchase(TEST_USER, "ticket_quad_carp_120", 0,
                                     stackable=False)
    places.save(TEST_USER, "level_012_north_sea")
    assert rows_of(h, sess) == ["ticket_boat_norw_sea_a_120"], rows_of(h, sess)
    places.save(TEST_USER, "level_014_carp_lake")
    assert rows_of(h, sess) == ["ticket_quad_carp_120"], rows_of(h, sess)
    # 船票在琥珀湖：查询回占位票，4/8 使用被拒
    inventory.consume(TEST_USER, quad, 1)
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_EMPTY))
    assert fields["cahhdnicmbn"] == PLACEHOLDER_TICKET_GUID, \
        "琥珀湖不能拿船票当摩托车票用"
    try:
        h._use_item(sess, b"\x02\x00\x0d\x00\x00\x00\x00\x0c" + norw + b"\x00")
    except RpcError as exc:
        assert "不适用" in str(exc), exc
    else:
        raise AssertionError("琥珀湖使用船票必须被拒绝")
    # 摩托车票在船地图同样被拒
    quad2, _ = inventory.add_purchase(TEST_USER, "ticket_quad_carp_72", 0,
                                      stackable=False)
    places.save(TEST_USER, "level_012_north_sea")
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_EMPTY))
    assert fields["cahhdnicmbn"] != quad2, "船地图不能拿摩托车票上船"
    inventory.consume(TEST_USER, quad2, 1)
    inventory.consume(TEST_USER, norw, 1)

    # ---- 6) 3/7 载具类型：船票不能回给摩托车（kind=4） ----
    norw2, _ = inventory.add_purchase(TEST_USER, "ticket_boat_norw_sea_a_120", 0,
                                      stackable=False)
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_QUAD))
    assert fields["cahhdnicmbn"] == PLACEHOLDER_TICKET_GUID, \
        "kind=4（摩托）查询不能回船票"
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_A))
    assert fields["cahhdnicmbn"] == norw2, fields["cahhdnicmbn"].hex()
    # 琥珀湖（摩托）kind=4 能查到自己的摩托车票
    quad3, _ = inventory.add_purchase(TEST_USER, "ticket_quad_carp_48", 0,
                                      stackable=False)
    places.save(TEST_USER, "level_014_carp_lake")
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_QUAD))
    assert fields["cahhdnicmbn"] == quad3, fields["cahhdnicmbn"].hex()
    # 同一张摩托车票在 kind=2（船）查询里查不到
    fields = ticket_fields(h._boat_ticket_response(
        sess, b"\x02\x00\x0d\x02\x00\x00\x00\x17\x00"))
    assert fields["cahhdnicmbn"] == PLACEHOLDER_TICKET_GUID, \
        "kind=2（船）查询不能回摩托车票"
    inventory.consume(TEST_USER, quad3, 1)
    inventory.consume(TEST_USER, norw2, 1)

    # ---- 7) 同地图不同船型：A 票不能上 B 船（拉多加湖实测） ----
    # ticket_boat_ladoga_24 = B 类（type 1），ticket_boat_ladoga_fast_24
    # = A 类/快艇（type 2）。3/7 的 i32 就是票类型，必须精确匹配。
    places.save(TEST_USER, "level_006_ladoga")
    b24, _ = inventory.add_purchase(TEST_USER, "ticket_boat_ladoga_24", 0,
                                    stackable=False)
    a24, _ = inventory.add_purchase(TEST_USER, "ticket_boat_ladoga_fast_24", 0,
                                   stackable=False)
    assert items.ticket_type("ticket_boat_ladoga_24") == 1
    assert items.ticket_type("ticket_boat_ladoga_fast_24") == 2
    assert rows_of(h, sess, 1) == ["ticket_boat_ladoga_24"], rows_of(h, sess, 1)
    assert rows_of(h, sess, 2) == ["ticket_boat_ladoga_fast_24"], rows_of(h, sess, 2)
    # 激活 A 类（快艇）票后，B 类船的 3/7 查询不能回它
    args_a = b"\x02\x00\x0d\x02\x00\x00\x00\x0c" + a24 + b"\x00"
    fields = ticket_fields(h._boat_ticket_response(sess, args_a))
    assert fields["cahhdnicmbn"] == a24 and fields["knpoijanngk"] is True
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_EMPTY))
    assert fields["cahhdnicmbn"] != a24, "A 类票不能给 B 类船用"
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_A))
    assert fields["cahhdnicmbn"] == a24, fields["cahhdnicmbn"].hex()
    # 反方向：B 类票在 A 类船的查询里也不能出现
    inventory.consume(TEST_USER, a24, 1)
    fields = ticket_fields(h._boat_ticket_response(sess, ARGS_A))
    assert fields["cahhdnicmbn"] != b24, "B 类票不能给 A 类船用"
    inventory.consume(TEST_USER, b24, 1)

    inventory.clear(TEST_USER)
    with places.conn() as c:
        c.execute("DELETE FROM last_place WHERE userid=?", (TEST_USER,))
    print("船票状态回归通过：族匹配 / 3-7 状态 / 3-18 补推 / 载具与船型隔离")


if __name__ == "__main__":
    main()
