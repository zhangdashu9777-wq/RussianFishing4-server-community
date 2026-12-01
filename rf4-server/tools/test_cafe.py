"""咖啡厅订单（20/3 列表 / 20/4 交付）离线回归。

用法::

    python tools/test_cafe.py

覆盖：

1. 订单生成规则（用户 2026-11-01 口径）：每图 10 条、1 蓝 + 2 星 +
   7 达标、每单 1~3 条、重量落在对应阈值区间；
2. 奖励 = 订单标注重量 × 公斤鱼价 × 15/25/35 × 条数（单位：分）；
3. 20/3 响应字节：容器 ``"110"`` + 10 个 301，字段能原样读回；
4. 20/4 交付：同地图 + 同鱼种 + 重量达标才收，扣鱼、加钱、**只刷新
   被提交的那一条**（档位不变）；
5. 拒绝分支：订单不存在 / 鱼种不符 / 重量不够 / 条数超限 / 重复 guid。

测试用临时账号（``test_cafe_<时间戳>``），跑完删掉，不动真实数据。
"""

from __future__ import annotations

import os
import sqlite3
import struct
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4server import handlers, market  # noqa: E402
from rf4state import accounts, cafe, corf  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  ok   " if ok else "  FAIL ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def _db() -> sqlite3.Connection:
    c = sqlite3.connect(accounts.DB if hasattr(accounts, "DB") else cafe.DB,
                        timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _make_stub():
    """只带 _cafe 用到的推送/去重方法的 Handlers 替身（没有游戏连接）。"""
    stub = types.SimpleNamespace(_conn=None, _cafe_sold={})
    stub._push_wallet = lambda sess: None
    stub.profile_updates = []
    stub._push_profile = lambda sess: stub.profile_updates.append(sess.userid)
    stub._push_removed_guids = lambda guids: None
    stub._cafe_listings = lambda place, offers: (
        handlers.Handlers._cafe_listings(stub, place, offers))
    stub._cafe_recently_sold = lambda guid: (
        handlers.Handlers._cafe_recently_sold(stub, guid))
    return stub


def _parse_301_list(raw: bytes) -> list[dict]:
    assert raw[0] == 3
    n = raw[1]
    name = raw[2:2 + n]
    assert name == b"110", name
    pos = 2 + n
    count = struct.unpack_from("<H", raw, pos)[0]
    pos += 2
    out = []
    for _ in range(count):
        assert raw[pos] == 1
        pos += 1
        typ = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        assert typ == 301, typ
        guid = raw[pos:pos + 16]
        pos += 16
        ln = raw[pos]
        pos += 1
        place = raw[pos:pos + ln].decode()
        pos += ln
        filetime = struct.unpack_from("<q", raw, pos)[0]
        pos += 8
        flag = raw[pos]
        pos += 1
        ln = raw[pos]
        pos += 1
        species = raw[pos:pos + ln].decode()
        pos += ln
        grade = raw[pos]
        pos += 1
        weight = struct.unpack_from("<f", raw, pos)[0]
        pos += 4
        n_fish = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        total = struct.unpack_from("<q", raw, pos)[0]
        pos += 8
        out.append({"guid": guid, "place": place, "filetime": filetime,
                    "flag": flag, "species": species, "grade": grade,
                    "weight": weight, "count": n_fish, "total": total})
    assert pos == len(raw), f"{pos}/{len(raw)}"
    return out


def test_market_map() -> None:
    print("[1] marketId → 地图")
    cases = {
        "fmarket_01": "level_001_lake",
        "fmarket_02": "level_002_kirzah_river",
        "fmarket_03": "level_003_viiveri_lake",
        "level_004_fishmarket": "level_004_torfyanoe_ozero",
        "fishmarket_012": "level_012_north_sea",
        "fishmarket_019": "level_019_american_pond",
    }
    for mid, want in cases.items():
        got = cafe.market_place(mid)
        check(f"{mid} → {want}", got == want, str(got))
    check("未知 marketId → None", cafe.market_place("nope") is None)
    check("无 marketId 回退当前地图",
          cafe.place_for(None, "level_001_lake") == "level_001_lake")
    # 所有映射的目标地图都必须在两张数据表里存在
    import json
    markets = json.load(open(cafe.MARKETS_PATH, encoding="utf-8"))["markets"]
    pools = cafe.fish_pools()
    prices = cafe.prices()
    missing = [p for p in markets.values() if p not in pools or p not in prices]
    check("映射的每张地图都有鱼种/价格数据", not missing, str(missing))


def test_generation(uid: int) -> None:
    print("[2] 订单生成规则")
    for place in ("level_001_lake", "level_012_north_sea",
                  "level_019_american_pond"):
        cafe.reset(uid, place)
        offers = cafe.ensure_offers(uid, place)
        grades = [o["grade"] for o in offers]
        check(f"{place} 正好 10 条", len(offers) == 10, str(len(offers)))
        check(f"{place} 1 蓝 / 2 星 / 7 达标",
              grades.count(cafe.GRADE_SUPER) == 1
              and grades.count(cafe.GRADE_TROPHY) == 2
              and grades.count(cafe.GRADE_VALUABLE) == 7,
              str(grades))
        counts_ok = all(1 <= o["count"] <= 3 for o in offers)
        check(f"{place} 条数都在 1~3", counts_ok,
              str([o["count"] for o in offers]))
        blue = [o for o in offers if o["grade"] == cafe.GRADE_SUPER]
        check(f"{place} 蓝冠单只交 1 条",
              all(o["count"] == 1 for o in blue),
              str([o["count"] for o in blue]))
        weights_ok = True
        rewards_ok = True
        for o in offers:
            row = cafe._thresholds(place, o["species"])
            kg = o["weight_g"] / 1000.0
            lo = {cafe.GRADE_VALUABLE: row["valuable_kg"],
                  cafe.GRADE_TROPHY: row["trophy_kg"],
                  cafe.GRADE_SUPER: row["super_kg"]}[o["grade"]]
            if not (lo <= kg <= row["max_kg"]):
                weights_ok = False
            want = round(kg * row["price_per_kg"]
                         * cafe.GRADE_MULT[o["grade"]] * 100) * o["count"]
            if o["grade"] == cafe.GRADE_SUPER:
                want = 500
            if abs(want - o["reward_cents"]) > 100 * o["count"]:
                rewards_ok = False
        check(f"{place} 重量都在阈值 ~ 最大记录之间", weights_ok)
        check(f"{place} 奖励 = 标注重量×公斤价×倍数×条数", rewards_ok)
        # 幂等：再拉一次不新增
        again = cafe.ensure_offers(uid, place)
        check(f"{place} ensure 幂等", len(again) == 10, str(len(again)))
    cafe.reset(uid)


def test_blue_pool() -> None:
    print("[2b] 蓝冠单取消体型上限")
    place = "level_001_lake"
    pool = cafe._grade_pool(place, cafe.GRADE_SUPER)
    big = [sp for sp in pool
           if float((cafe._thresholds(place, sp) or {}).get("super_kg") or 0) > 8]
    check("蓝冠池包含 super > 8kg 的大鱼", bool(big), str(big))
    check("蓝冠池不排除稀有/罕见鱼",
          any((cafe._thresholds(place, sp) or {}).get("rarity")
              in cafe.DROP_RARITY for sp in pool),
          str([sp for sp in pool
               if (cafe._thresholds(place, sp) or {}).get("rarity")]))
    # 达标/星鱼仍受限
    for grade, name in ((cafe.GRADE_VALUABLE, "达标"), (cafe.GRADE_TROPHY, "星鱼")):
        rows = [cafe._thresholds(place, sp) or {}
                for sp in cafe._grade_pool(place, grade)]
        check(f"{name}池仍有体型/稀有度过滤",
              all(not r.get("rarity") for r in rows), "")


def test_listing_bytes(uid: int) -> None:
    print("[3] 20/3 响应字节")
    place = "level_001_lake"
    cafe.reset(uid, place)
    stub = _make_stub()
    sess = handlers.PlayerSession("test", uid, "test_cafe", 2)
    raw = handlers.Handlers._cafe(stub, sess, "20/3", "fmarket_01", [], place)
    items = _parse_301_list(raw)
    check("20/3 返回 10 条 301", len(items) == 10, str(len(items)))
    db = cafe.list_offers(uid, place)
    by_guid = {o["guid"]: o for o in db}
    ok = True
    for it in items:
        o = by_guid.get(it["guid"])
        if o is None:
            ok = False
            continue
        if (it["place"] != o["place"] or it["species"] != o["species"]
                or it["grade"] != o["grade"] or it["count"] != o["count"]
                or it["total"] != (0 if o["grade"] == cafe.GRADE_SUPER else o["reward_cents"])):
            ok = False
        # 过期时间必须是 FILETIME（2026 年量级），约 7 天后
        want_ft = cafe.filetime(o["expires_at"])
        if it["filetime"] != want_ft:
            ok = False
    check("301 与库内订单逐字段一致", ok)
    check("FILETIME 是 7 天后",
          abs(items[0]["filetime"] - cafe.filetime(time.time() + cafe.OFFER_TTL))
          < 60 * 10_000_000)


def _add_fish(uid: int, place: str, species: str, weight_g: int) -> bytes:
    guid = os.urandom(16)
    corf.add(uid, guid, species, weight_g, 0.3, place=place)
    return guid


def test_deliver(uid: int) -> None:
    print("[4] 20/4 交付")
    place = "level_001_lake"
    cafe.reset(uid, place)
    offers = cafe.ensure_offers(uid, place)
    blue = next(o for o in offers if o["grade"] == cafe.GRADE_SUPER)
    weight = int(blue["weight_g"])
    fish = _add_fish(uid, place, blue["species"], weight + 5)
    gold_before = accounts.get_by_userid(uid)["gold"]
    money_before = accounts.get_money(uid)
    stub = _make_stub()
    sess = handlers.PlayerSession("test", uid, "test_cafe", 2)
    raw = handlers.Handlers._cafe(stub, sess, "20/4", "fmarket_01",
                                  [blue["guid"], fish], place)
    pos = 0
    head = b"\x01" + struct.pack("<I", 300)
    check("20/4 = 裸 300 对象（无容器头）", raw.startswith(head),
          raw[:12].hex())
    pos = len(head)
    cents = struct.unpack_from("<q", raw, pos)[0]
    pos += 8
    code = raw[pos]
    check("结果码 = 0（成功）", code == market.CAFE_OK, str(code))
    check("蓝冠订单固定5金币，原生银币回执为0",
          cents == 0 and accounts.get_by_userid(uid)["gold"] == gold_before + 500, f"silver={cents}, gold delta={accounts.get_by_userid(uid)['gold'] - gold_before}")
    check("鱼已从鱼护扣除", corf.find(uid, fish) is None)
    check("成功交付刷新个人统计缓存", stub.profile_updates == [uid])
    check("余额增加", accounts.get_money(uid) == money_before + cents,
          f"{money_before} → {accounts.get_money(uid)}")
    after = cafe.ensure_offers(uid, place)
    check("提交后仍是 10 条", len(after) == 10, str(len(after)))
    check("被提交的订单 guid 已换掉",
          all(o["guid"] != blue["guid"] for o in after))
    check("刷新后档位结构不变",
          sum(1 for o in after if o["grade"] == cafe.GRADE_SUPER) == 1
          and sum(1 for o in after if o["grade"] == cafe.GRADE_TROPHY) == 2
          and sum(1 for o in after if o["grade"] == cafe.GRADE_VALUABLE) == 7)
    # 其余 9 条 guid 不变
    old_guids = {o["guid"] for o in offers if o["guid"] != blue["guid"]}
    check("其余 9 条没被刷新",
          old_guids <= {o["guid"] for o in after},
          f"{len(old_guids & {o['guid'] for o in after})}/9")
    # 重复提交（旧界面还会带着已交付的 guid 再发一次）：静默成功，
    # 不再给钱，也不弹“订单不存在”。
    gold_after = accounts.get_by_userid(uid)["gold"]
    money_after = accounts.get_money(uid)
    raw = handlers.Handlers._cafe(stub, sess, "20/4", "fmarket_01",
                                  [blue["guid"], fish], place)
    check("重复提交旧订单 → 静默成功",
          raw[-1] == market.CAFE_OK and struct.unpack_from("<q", raw, len(head))[0] == 0,
          raw[-1:].hex())
    check("重复提交不再加钱", accounts.get_money(uid) == money_after and accounts.get_by_userid(uid)["gold"] == gold_after)


def test_rejects(uid: int) -> None:
    print("[5] 拒绝分支")
    place = "level_002_kirzah_river"
    cafe.reset(uid, place)
    offers = cafe.ensure_offers(uid, place)
    offer = next(o for o in offers if o["grade"] == cafe.GRADE_VALUABLE)
    stub = _make_stub()
    sess = handlers.PlayerSession("test", uid, "test_cafe", 2)

    def call(guids, current=place, market_id="fmarket_02"):
        return handlers.Handlers._cafe(stub, sess, "20/4", market_id, guids,
                                       current)

    # 1) 订单不存在
    raw = call([os.urandom(16)])
    code = raw[-1]
    check("订单不存在 → code 1", code == market.CAFE_NO_OFFER, str(code))
    # 2) 错鱼种
    other = next(s for s in cafe._grade_pool(place, cafe.GRADE_VALUABLE)
                 if s != offer["species"])
    fish = _add_fish(uid, place, other, int(offer["weight_g"]) + 100)
    raw = call([offer["guid"], fish])
    check("鱼种不符 → code 3", raw[-1] == market.CAFE_BAD_FISH, str(raw[-1]))
    corf.release(uid, fish)
    # 3) 重量不够
    fish = _add_fish(uid, place, offer["species"], int(offer["weight_g"]) - 1)
    raw = call([offer["guid"], fish])
    check("重量不够 → code 3", raw[-1] == market.CAFE_BAD_FISH, str(raw[-1]))
    corf.release(uid, fish)
    # 4) 条数超限
    fish = _add_fish(uid, place, offer["species"], int(offer["weight_g"]))
    guids = [offer["guid"]] + [fish] * (offer["count"] + 1)
    raw = call(guids)
    check("条数超过订单数量 → code 3",
          raw[-1] == market.CAFE_BAD_FISH, str(raw[-1]))
    corf.release(uid, fish)
    # 5) 重复 guid
    fish = _add_fish(uid, place, offer["species"], int(offer["weight_g"]))
    raw = call([offer["guid"], fish, fish])
    check("重复 guid → code 3", raw[-1] == market.CAFE_BAD_FISH, str(raw[-1]))
    corf.release(uid, fish)
    # 6) 鱼在地图不符
    fish = _add_fish(uid, "level_003_viiveri_lake", offer["species"],
                     int(offer["weight_g"]) + 100)
    raw = call([offer["guid"], fish])
    check("鱼的地图不符 → code 3", raw[-1] == market.CAFE_BAD_FISH, str(raw[-1]))
    corf.release(uid, fish)
    # 7) 未知 marketId 用 current 地图仍能工作
    fish = _add_fish(uid, place, offer["species"], int(offer["weight_g"]))
    raw = call([offer["guid"], fish], market_id="unknown_market")
    check("未知 marketId 回退当前地图 → 成功",
          raw[-1] == market.CAFE_OK, str(raw[-1]))
    corf.release(uid, fish)
    cafe.reset(uid)


def main() -> int:
    test_market_map()
    stamp = int(time.time())
    name = f"test_cafe_{stamp}"
    uid = accounts.create(name, steam_id=f"test-cafe-{stamp}", level=2)
    try:
        test_generation(uid)
        test_blue_pool()
        test_listing_bytes(uid)
        test_deliver(uid)
        test_rejects(uid)
    finally:
        cafe.reset(uid)
        corf.clear(uid)
        c = _db()
        try:
            c.execute("DELETE FROM accounts WHERE userid=?", (uid,))
            c.commit()
        finally:
            c.close()
    print()
    if FAILS:
        print(f"{len(FAILS)} 项失败：")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
