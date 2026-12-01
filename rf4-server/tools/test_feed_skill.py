"""配置诱饵（大类 7）技能树的离线回归。

覆盖（全部走服务端真实代码路径，使用临时测试账号并清理）：

* 5/1 响应的 312/313 字段：401 显示已加点数、未解锁子技能显示 0；
* 5/2 加点：401 从 0 加到 1，闲余点数同步扣减；
* 未解锁子技能（进度低于阈值）拒绝加点；
* 闲余点数用尽时拒绝加点；
* 5/4 返还后 401 归零、闲余点数恢复；
* 9/1 制作配置诱饵配方：扣材料、产出、进度 +5%；
* 9/1 子技能未解锁时拒绝制作。
"""
from __future__ import annotations

import json
import os
import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import craft, dtomodel, items, skills
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, inventory, skillpoints
from rf4state import skills as skill_state

TEST_USER = 9999990
DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data")


def cleanup() -> None:
    with skill_state.conn() as c:
        c.execute("DELETE FROM skill_state WHERE userid=?", (TEST_USER,))
        c.execute("DELETE FROM skill_points WHERE userid=?", (TEST_USER,))
    inventory.clear(TEST_USER)
    with accounts.conn() as c:
        c.execute("DELETE FROM accounts WHERE userid=?", (TEST_USER,))


def decode_tree(h: Handlers) -> dict:
    """调用 5/1 构造，返回 {子技能 id: (点数, dlmaaeecbci, 解锁)} + 闲余点数。"""
    src = h.tpl.get("5/1")
    out = skills.build_world_state(src, items.layouts(), TEST_USER,
                                   reset_cost=500)
    assert out is not None and out[:5] == b"\x01\x37\x01\x00\x00", out[:8].hex()
    lay = items.layouts()
    tid = int.from_bytes(out[1:5], "little")
    fields, _end = dtomodel.decode_body(lay, tid, out, 5)
    tree: dict = {"spare": fields.get("ifieemgdomp")}
    for category in fields["fmnfmoeopif"]["items"]:
        cf = category["fields"]
        cat = int(cf.get("ndnngghaelp") or 0)
        if cat != skill_state.FEED_CATEGORY:
            continue
        tree["progress"] = float(cf.get("ggflehiachl") or 0.0)
        for sub in cf["hfahneklkcp"]["items"]:
            sf = sub["fields"]
            tree[int(sf.get("iiijkdapekg") or 0)] = (
                int(sf.get("dfmeofjoiio") or 0),
                float(sf.get("dlmaaeecbci") or 0.0),
                bool(sf.get("amfiahegdje")),
            )
    return tree


def feed_args(category: int, skill: int) -> bytes:
    """构造 5/2 请求 args：02 00 10 <i32 大类> 10 <i32 子技能> 00。"""
    import struct
    return (b"\x02\x00\x10" + struct.pack("<i", category)
            + b"\x10" + struct.pack("<i", skill) + b"\x00")


def cook_args(recipe_id: str, materials: list[tuple[str, bytes, str]]) -> bytes:
    """构造 9/1 请求 args（与客户端 omnkladbina 布局一致，见 craft.py）。"""
    return cook_with_tools(recipe_id, [], materials)


def cook_with_tools(recipe_id: str,
                    tools: list[tuple[str, bytes, str]],
                    materials: list[tuple[str, bytes, str]]) -> bytes:
    """构造带工具数组的 9/1 请求 args。"""
    import struct
    out = bytearray(b"\x01\x00")
    out += b"\x01\x08\x00\x00\x00"
    out += bytes([len(recipe_id)]) + recipe_id.encode()
    for entries in (tools, materials):
        out += b"\x03\x02" + b"11" + struct.pack("<H", len(entries))
        for slot, guid, item in entries:
            out += b"\x01\x09\x00\x00\x00"
            out += bytes([len(slot)]) + slot.encode()
            out += guid
            out += bytes([len(item)]) + item.encode()
    out += b"\x00"        # cclnmbcfmnc
    out += b"\xff\xff"    # phoglfnffah（str16 null）
    out += struct.pack("<i", 0)
    return bytes(out)


def main() -> None:
    cleanup()
    # 5/2 正式路径需要真实账号及按等级取得的点数；固定 10 级有 9 点。
    with accounts.conn() as c:
        c.execute("INSERT INTO accounts(userid,name,level,created_at) VALUES(?,?,?,?)",
                  (TEST_USER, "feed-skill-fixture", 10, 0))
    total_points = skillpoints.total_for_level(10) + skillpoints.EXTRA_INITIAL_POINTS
    h = Handlers(Templates())
    sess = PlayerSession("test-token-feed", TEST_USER, "Tester", 10)

    # 1. 初始树：进度 100%，401 为 0 点，闲余点数 = 总点数。
    skill_state.set_progress(TEST_USER, 100.0, skill_state.FEED_CATEGORY)
    tree = decode_tree(h)
    assert tree["progress"] == 100.0, tree["progress"]
    assert tree[401][0] == 0, tree[401]
    assert tree[401][2] is True, tree[401]
    assert tree[415][2] is True, tree[415]  # 阈值 100，进度 100 已解锁
    assert tree["spare"] == total_points, tree["spare"]

    # 2. 5/2 给 401 加点：响应仍是整棵树，401 显示 1，闲余点数 -1。
    resp = h._learn_skill(sess, feed_args(skill_state.FEED_CATEGORY, 401))
    assert resp[:5] == b"\x01\x37\x01\x00\x00", resp[:8].hex()
    assert skill_state.get_points(TEST_USER, skill_state.FEED_CATEGORY)[401] == 1
    tree = decode_tree(h)
    # 官服抓包真值：dlmaaeecbci 恒为解锁阈值（401 阈值 0），不随加点变点数。
    assert tree[401][0] == 1 and tree[401][1] == 0.0, tree[401]
    assert tree["spare"] == total_points - 1, tree["spare"]

    # 3. 未解锁子技能拒绝：进度降到 50 后，415（阈值 100）不能加点。
    skill_state.set_progress(TEST_USER, 50.0, skill_state.FEED_CATEGORY)
    h._learn_skill(sess, feed_args(skill_state.FEED_CATEGORY, 415))
    assert 415 not in skill_state.get_points(TEST_USER,
                                             skill_state.FEED_CATEGORY), "415 未解锁却被加点"
    tree = decode_tree(h)
    assert tree[415][0] == 0 and tree[415][2] is False, tree[415]
    assert tree[405][2] is True, tree[405]  # 阈值 15，50% 已解锁

    # 4. 闲余点数用尽时拒绝：直接把总点数写满。
    skill_state.set_progress(TEST_USER, 100.0, skill_state.FEED_CATEGORY)
    with skill_state.conn() as c:
        c.execute(
            "INSERT INTO skill_points(userid, category, skill, points) "
            "VALUES(?,?,?,?) ON CONFLICT(userid, category, skill) "
            "DO UPDATE SET points=excluded.points",
            (TEST_USER, skill_state.FEED_CATEGORY, 404,
             total_points - 1),
        )
    h._learn_skill(sess, feed_args(skill_state.FEED_CATEGORY, 404))
    points = skill_state.get_points(TEST_USER, skill_state.FEED_CATEGORY)
    # 401=1，其余点数全记到404；已赚的点数全部用完，不得超支。
    assert points[404] == total_points - 1, points[404]
    # 已经用满，再加 401 同样必须被拒绝（仍保持 1）
    h._learn_skill(sess, feed_args(skill_state.FEED_CATEGORY, 401))
    assert skill_state.get_points(TEST_USER,
                                  skill_state.FEED_CATEGORY)[401] == 1, "点数超发"

    # 5. 5/4 免费返还全部加点：401/404 清零，闲余点数回到总点数。
    #    （5/3 单大类返点要扣 5 金币，这里的临时账号金币为零。）
    resp = h._reset_skill(sess, "5/4", b"")
    assert resp[:5] == b"\x01\x37\x01\x00\x00", resp[:8].hex()
    tree = decode_tree(h)
    assert tree[401][0] == 0 and tree[404][0] == 0, (tree[401], tree[404])
    assert tree["spare"] == total_points, tree["spare"]

    # 6. 制作配置诱饵：进度 +5%；成品混合饵料一次 60 份（一组）。
    before = skill_state.get_progress(TEST_USER, skill_state.FEED_CATEGORY)
    after = skill_state.feed_progress(TEST_USER)
    assert after == before + skill_state.GAIN_PER_FEED, (before, after)
    assert craft.FEED_OUTPUT == 60, craft.FEED_OUTPUT
    assert items.FEED_CLASS == 46 and items.FEED_TYPE == 120
    assert items.FEED_STACK == 60

    # 7. 配方表里 401/403 子技能与阈值一致。
    recipes = json.load(open(os.path.join(DATA, "craft_defs.json"),
                             encoding="utf-8"))["recipes"]
    sub401 = [r for r in recipes.values() if r.get("skill") == 7
              and r.get("subskill") == 401]
    sub403 = [r for r in recipes.values() if r.get("skill") == 7
              and r.get("subskill") == 403]
    assert sub401 and sub403, (len(sub401), len(sub403))
    table = skills.thresholds(h.tpl.get("5/1"), items.layouts(), 7)
    assert table[401] == 0.0 and table[403] == 100.0, table

    # 8. 走 9/1 真实制作路径：craft_feed_dry（6 个材料槽，允许列表为空）。
    #    同一 guid 填基础料槽、另一个 guid 填添加剂槽；产物 feed_dry=60 份，
    #    成分数组按实际材料写入，进度 +5%。
    base_guid, _ = inventory.add_purchase(TEST_USER, "mix_combi", 0,
                                          stackable=True, qty=10)
    add_guid, _ = inventory.add_purchase(TEST_USER, "ff_wheat_flour", 0,
                                         stackable=True, qty=10)
    mats = [("craft_feed_generic_mix_1", base_guid, "mix_combi"),
            ("craft_feed_generic_add_1", add_guid, "ff_wheat_flour")]

    def qty(g: bytes) -> int:
        row = inventory.find_by_guid(TEST_USER, g)
        return int(row["count"]) if row is not None else 0

    p0 = skill_state.get_progress(TEST_USER, skill_state.FEED_CATEGORY)
    before_base = qty(base_guid)
    resp = h._cook(sess, cook_args("craft_feed_dry", mats))
    assert resp[:5] == b"\x01\x23\x03\x00\x00", resp[:8].hex()  # 803
    assert resp[5] == 0x01, "制作应当成功"
    assert qty(base_guid) == before_base - 1, (before_base, qty(base_guid))
    p1 = skill_state.get_progress(TEST_USER, skill_state.FEED_CATEGORY)
    assert p1 == p0 + skill_state.GAIN_PER_FEED, (p0, p1)
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "feed_dry"]
    assert made and all(int(r["count"]) == 60 for r in made), [int(r["count"]) for r in made]
    parts = inventory.get_parts(TEST_USER, bytes(made[0]["guid"]))
    assert parts == {"base": ["mix_combi"],
                     "adds": [["ff_wheat_flour", None]], "aroma": [],
                     "qty": 0}, parts

    # 8b. 元素里的成分数组按 parts 写入（不是官服样例的油萘籽/螃蟹贻贝）。
    el = items.build_element("feed_dry", bytes(made[0]["guid"]), count=60,
                             keep_nested=False, container=0, feed=parts)
    lay = items.layouts()
    f, _end = dtomodel.decode_body(lay, items.FEED_TYPE, el, 5)
    assert [x["fields"]["cemjmlpafmc"] for x in f["ahmhnldnemm"]["items"]] == ["mix_combi"]
    adds = [(x["fields"].get("ciljlnhcknb"), x["fields"]["cemjmlpafmc"])
            for x in f["nlmfdpmklgd"]["items"]]
    assert adds == [(None, "ff_wheat_flour")], adds
    assert f["jafbhfcbeah"]["items"] == []
    assert f["ijbjficbhog"] == 600.0 and f["ljnnpokapig"] == 60
    assert f.get("coaedglnojk") == sess.nickname, f.get("coaedglnojk")

    # 8c. 再制作一次：第一组已满，新开一组，仍是 60 + 60。
    resp = h._cook(sess, cook_args("craft_feed_dry", mats))
    assert resp[5] == 0x01
    made = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "feed_dry"]
    assert sorted(int(r["count"]) for r in made) == [60, 60], \
        [int(r["count"]) for r in made]

    # 8d. PVA 棒（类别 30）：内嵌 type 120 饵料继承干混合的真实成分，
    #     外层质量 = 干混合份数 × 10（m = 2 份 → 20 克）。
    dry_guid = bytes(made[0]["guid"])
    net_guid, _ = inventory.add_purchase(TEST_USER, "hvz_pva_material", 0,
                                         stackable=True, qty=5)
    pva_mats = [("craft_mat_feed_dry", dry_guid, "feed_dry"),
                ("craft_feed_pva_material", net_guid, "hvz_pva_material")]
    resp = h._cook(sess, cook_args("craft_feed_pva_m", pva_mats))
    assert resp[5] == 0x01, "PVA 棒制作应当成功"
    sticks = [r for r in inventory.list_items(TEST_USER)
              if r["item_id"] == "pva_stick_m"]
    assert sticks, "PVA 棒没有入包"
    # PVA 棒一次一组 60 根，堆叠上限 60。
    assert int(sticks[0]["count"]) == 60, int(sticks[0]["count"])
    stick_guid = bytes(sticks[0]["guid"])
    stick_parts = inventory.get_parts(TEST_USER, stick_guid)
    assert stick_parts["base"] == ["mix_combi"], stick_parts
    assert stick_parts["adds"] == [["ff_wheat_flour", None]], stick_parts
    assert stick_parts["qty"] == 2, stick_parts
    assert items.class_type(items.PVA_NET_CLASS) == items.PVA_NET_TYPE
    el = items.build_element("pva_stick_m", stick_guid, count=60,
                             keep_nested=True, container=0,
                             feed=stick_parts)
    lay = items.layouts()
    f, _end = dtomodel.decode_body(lay, items.PVA_STICK_TYPE, el, 5)
    assert f["ijbjficbhog"] == 20.0, f["ijbjficbhog"]
    assert f.get("coaedglnojk") == sess.nickname and f.get("phoglfnffah") is None
    inner = f["mhkoidjngdb"]
    assert inner and inner["type"] == items.FEED_TYPE, inner
    inf = inner["fields"]
    assert inf["ljnnpokapig"] == 120 and inf["ijbjficbhog"] == 1200.0
    assert [x["fields"]["cemjmlpafmc"] for x in inf["ahmhnldnemm"]["items"]] \
        == ["mix_combi"]
    assert [(x["fields"].get("ciljlnhcknb"), x["fields"]["cemjmlpafmc"])
            for x in inf["nlmfdpmklgd"]["items"]] == [(None, "ff_wheat_flour")]
    # 干混合扣 2 份、水溶网扣 1 份
    assert inventory.find_by_guid(TEST_USER, dry_guid)["count"] == 58
    assert inventory.find_by_guid(TEST_USER, net_guid)["count"] == 4

    # 8d2. 再做一个 PVA 棒：第一组已满，新开一组 60 + 60。
    resp = h._cook(sess, cook_args("craft_feed_pva_m", pva_mats))
    assert resp[5] == 0x01
    sticks = [r for r in inventory.list_items(TEST_USER)
              if r["item_id"] == "pva_stick_m"]
    assert sorted(int(r["count"]) for r in sticks) == [60, 60], \
        [int(r["count"]) for r in sticks]

    # 8f. PVA 水溶网（类别 61）：3103 DTO 没有数量字段，客户端按独立
    #     实例处理；一次产出可配置（默认试 10，官服最多 5）。
    pellet_guid, _ = inventory.add_purchase(TEST_USER, "fplt_cb_stfp3", 0,
                                            stackable=True, qty=20)
    pstr_guid, _ = inventory.add_purchase(TEST_USER, "hvz_pva_string", 0,
                                          stackable=True, qty=20)
    stinger_mats = [
        ("craft_mat_pellets", pellet_guid, "fplt_cb_stfp3"),
        ("craft_feed_pva_material", pstr_guid, "hvz_pva_string"),
    ]
    resp = h._cook(sess, cook_args("craft_pva_stinger_pellets_5",
                                   stinger_mats))
    assert resp[5] == 0x01, "PVA 水溶网制作应当成功"
    nets = [r for r in inventory.list_items(TEST_USER)
            if r["item_id"] == "pvas_p5"]
    assert len(nets) == craft.PVA_NET_OUTPUT, len(nets)
    assert all(int(r["count"]) == 1 for r in nets),         {int(r["count"]) for r in nets}
    net_parts = inventory.get_parts(TEST_USER, bytes(nets[0]["guid"]))
    assert net_parts["base"] == ["fplt_cb_stfp3"], net_parts
    net_el = items.build_element("pvas_p5", bytes(nets[0]["guid"]),
                                 count=1, keep_nested=False, container=0,
                                 feed=net_parts)
    net_type = int.from_bytes(net_el[1:5], "little")
    assert net_type == items.PVA_NET_TYPE == 3103, net_type
    nf, _end = dtomodel.decode_body(lay, net_type, net_el, 5)
    assert nf["ejgaamlipgc"] == 5 and nf["ijbjficbhog"] == 7.5, \
        (nf.get("ejgaamlipgc"), nf.get("ijbjficbhog"))
    assert nf["ienkclmalof"] == "fplt_cb_stfp3", nf.get("ienkclmalof")
    assert nf["iofbjlaadfg"] == 10958 and nf["mfllbndghhe"] == 0

    # 8e. 打碎香煮饵：25 个 boilies → 25 份 crushed_boils（一换一）。
    boil_guid, _ = inventory.add_purchase(TEST_USER, "boils_hvz_van16", 0,
                                          stackable=True, qty=25)
    grinder_guid, _ = inventory.add_purchase(TEST_USER, "hvz_b_grinder", 0)
    crush_args = cook_with_tools(
        "craft_crushed_boils",
        [("craft_tool_crusher", grinder_guid, "hvz_b_grinder")],
        [("craft_mat_boil", boil_guid, "boils_hvz_van16")])
    resp = h._cook(sess, crush_args)
    assert resp[5] == 0x01, "打碎香煮饵应当成功"
    crushed = [r for r in inventory.list_items(TEST_USER)
               if r["item_id"] == "crushed_boils"]
    assert crushed and int(crushed[0]["count"]) == 25, \
        [int(r["count"]) for r in crushed]
    assert inventory.find_by_guid(TEST_USER, boil_guid) is None, "25 个 boilies 应全部消耗"

    # 9. 子技能未解锁时拒绝制作：进度 50 时 PVA 配方（403 阈值 100）失败。
    skill_state.set_progress(TEST_USER, 50.0, skill_state.FEED_CATEGORY)
    pva_guid, _ = inventory.add_purchase(TEST_USER, "hvz_pva_material", 0,
                                         stackable=True, qty=1)
    dry_guid, _ = inventory.add_purchase(TEST_USER, "feed_dry", 0,
                                         stackable=True, qty=1)
    before_pva, before_dry = qty(pva_guid), qty(dry_guid)
    pva_mats = [("craft_mat_feed_dry", dry_guid, "feed_dry"),
                ("craft_feed_pva_material", pva_guid, "hvz_pva_material")]
    resp = h._cook(sess, cook_args("craft_feed_pva_s", pva_mats))
    assert resp[:5] == b"\x01\x23\x03\x00\x00", resp[:8].hex()
    assert resp[5] == 0x00, "未解锁的 PVA 配方不应制作成功"
    assert qty(pva_guid) == before_pva, "失败时不该扣水溶网"
    assert qty(dry_guid) == before_dry, "失败时不该扣干混合"

    cleanup()
    print("配置诱饵（大类 7）回归通过：下发/加点/未解锁拒绝/点数上限/"
          "返还/制作进度与产出均正确")


if __name__ == "__main__":
    main()
