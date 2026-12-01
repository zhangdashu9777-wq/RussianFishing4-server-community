"""离线验证上鱼扣饵（钓组上的鱼饵类别 27，路亚拟饵 17 不消耗）。

不需要游戏，也不推送任何包（`Handlers._conn` 为空，推送函数直接返回）。
覆盖：

  * 模板背包鱼饵（官服初始套装的红虫 30 / 蚯蚓 1）扣 1 后剩余数量被记住；
  * 下发的物品元素（4/5 / 4/22 共用 `_element_for_guid`）数量同步改写；
  * 模板鱼饵扣到 0：记入 discarded（4/4 不再下发）、从钓组摘掉；
  * 已购鱼饵走 `inventory.count`，扣到 0 时整条删除并摘掉钓组引用；
  * 拟饵（类别 17）不消耗；
  * 钓组上没有鱼饵时安静跳过。

用法::

    python tools/test_bait_consume.py
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rf4server import handlers, items  # noqa: E402
from rf4server.templates import Templates  # noqa: E402
from rf4state import inventory, rigs  # noqa: E402

USERID = 990002
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [ok]   " if ok else "  [FAIL] ") + name
          + (("  " + detail) if detail else ""))
    if not ok:
        FAILS.append(name + (" " + detail if detail else ""))


def rig_with(h, rod: bytes, comps: list) -> None:
    """给测试账号写一根带着指定组件的竿，并设为“当前手持”。"""
    rigs.save(USERID, rod, {"type": 1, "name": "测试钓组", "comps": comps})
    h._last_rig = rod


def comps_of(rod: bytes) -> list:
    state = rigs.load(USERID, rod) or {}
    return state.get("comps") or []


def bait_total(h, sess, sid):
    """Count stock and mounted pieces across the legacy-to-inventory migration."""
    total = sum(int(row["count"]) for row in inventory.list_items(USERID)
                if row["item_id"] == sid)
    for guid in h._backpack_template_map():
        if (inventory.template_bait_materialized(USERID, guid)
                or guid in inventory.discarded_guids(USERID)):
            continue
        if h._system_id_of(sess, guid) == sid:
            total += int(h._item_count_of(sess, guid) or 0)
    return total


def main() -> int:
    # 临时库：不要动真实账号的背包/钓组。
    tmpdir = tempfile.mkdtemp(prefix="rf4_bait_")
    db = os.path.join(tmpdir, "accounts.db")
    inventory.DB = db
    rigs.DB = db

    tpl = Templates()
    h = handlers.Handlers(tpl)
    sess = handlers.PlayerSession("", USERID, "测试", 2)
    tpl_map = h._backpack_template_map()

    # 收集模板背包里的鱼饵（类别 27）与拟饵（类别 17）
    template_baits: dict[str, tuple[bytes, int | None]] = {}
    template_lures: list[bytes] = []
    for guid, el in tpl_map.items():
        sid = h._system_id_of(sess, guid)
        if not sid:
            continue
        info = items.item_definition(sid)
        if info is None:
            continue
        if int(info[1]) == handlers.BAIT_CLASS:
            # 模板里同一鱼种可能出现多条（蚯蚓有一条 count=1、一条 118），
            # 取解析顺序上的第一条，测试用它的具体数量。
            template_baits.setdefault(sid, (guid, items.element_count(el)))
        elif int(info[1]) == items.LURE_CLASS:
            template_lures.append(guid)

    print("== 模板背包里的鱼饵 ==")
    check("有模板鱼饵", bool(template_baits), str(sorted(template_baits)))
    check("有模板拟饵（用来验证不消耗）", bool(template_lures))
    print("  " + ", ".join("%s×%s" % (sid, cnt)
                           for sid, (_g, cnt) in sorted(template_baits.items())))

    # 1) 模板蚯蚓（1 个）用掉 → 0，进 discarded，从钓组摘掉
    worm = template_baits.get("worm_01")
    print("== 模板蚯蚓（count=1）用完 ==")
    check("模板蚯蚓初始 1 个", worm is not None and worm[1] == 1, str(worm))
    if worm is not None:
        gid = worm[0]
        rod = b"\x01" * 16
        rig_with(h, rod, [[handlers.BAIT_CLASS, gid, 350]])
        h._consume_bait(sess)
        check("剩余数量记 0", inventory.template_count(USERID, gid) == 0,
              str(inventory.template_count(USERID, gid)))
        check("记入 discarded", gid in inventory.discarded_guids(USERID))
        el = h._element_for_guid(sess, gid)
        check("下发元素数量变 0", el is not None
              and items.element_count(el) == 0,
              str(items.element_count(el)))
        check("饵已从钓组摘掉",
              all(bytes(c[1]) != gid for c in comps_of(rod)))

    # 2) 模板红虫（30 个）扣 1 → 29，元素数量同步
    blood = template_baits.get("bloodworm")
    print("== 模板红虫（count=30）扣 1 ==")
    check("模板红虫初始 30 个", blood is not None and blood[1] == 30, str(blood))
    if blood is not None:
        gid = blood[0]
        rod = b"\x02" * 16
        rig_with(h, rod, [[handlers.BAIT_CLASS, gid, 350]])
        h._consume_bait(sess)
        check("剩余 29", inventory.template_count(USERID, gid) == 29,
              str(inventory.template_count(USERID, gid)))
        el = h._element_for_guid(sess, gid)
        check("下发元素数量 29", el is not None
              and items.element_count(el) == 29,
              str(items.element_count(el)))
        check("饵还在钓组上",
              any(bytes(c[1]) == gid for c in comps_of(rod)))
        h._consume_bait(sess)
        check("再扣一次变 28", inventory.template_count(USERID, gid) == 28,
              str(inventory.template_count(USERID, gid)))

    # 3) 已购鱼饵：count 走 inventory，扣到 0 整条删除
    #    用模板背包里没有的饵（crn_op_ccw），否则自动上饵会去扣模板备货，
    #    永远扣不到 0。
    print("== 已购鱼饵 ==")
    gid, cnt = inventory.add_purchase(USERID, "crn_op_ccw", stackable=True,
                                      qty=5)
    check("购买记录 5 个", cnt == 5, str(cnt))
    rod = b"\x03" * 16
    rig_with(h, rod, [[handlers.BAIT_CLASS, gid, 350]])
    h._consume_bait(sess)
    row = inventory.find_by_guid(USERID, gid)
    check("已购扣 1 剩 4", row is not None and int(row["count"]) == 4,
          str(None if row is None else int(row["count"])))
    for _ in range(4):
        h._consume_bait(sess)
    check("用完删除记录", inventory.find_by_guid(USERID, gid) is None)
    check("已购饵也从钓组摘掉",
          all(bytes(c[1]) != gid for c in comps_of(rod)))

    # 3b) 自动上饵：钓组上是拆分出来的单件（count=1），备货在背包堆叠里。
    #     官服口径是扣备货、钩上那颗保留，直到备货用完。
    print("== 自动上饵（拆分实例）==")
    stack_guid, stack_cnt = inventory.add_purchase(
        USERID, "boils_sb_sm_pu16", stackable=True, qty=10)
    one = inventory.split_one(USERID, stack_guid)
    check("从堆叠拆出单件", one is not None and int(
        inventory.find_by_guid(USERID, one)["count"]) == 1)
    if one is not None:
        rod = b"\x07" * 16
        rig_with(h, rod, [[handlers.BAIT_CLASS, one, 350]])
        h._consume_bait(sess)
        stack_row = inventory.find_by_guid(USERID, stack_guid)
        # 10 件买入 → 拆 1 件到竿上剩 9 → 上鱼扣备货 1 件剩 8
        check("备货扣 1（10->8）",
              stack_row is not None and int(stack_row["count"]) == 8,
              str(None if stack_row is None else int(stack_row["count"])))
        check("钓组上的那颗保留",
              any(bytes(c[1]) == one for c in comps_of(rod)))
        check("单件数量仍是 1",
              int(inventory.find_by_guid(USERID, one)["count"]) == 1)

    # 4) 拟饵不消耗
    print("== 拟饵不消耗 ==")
    if template_lures:
        lure = template_lures[0]
        rod = b"\x04" * 16
        rig_with(h, rod, [[items.LURE_CLASS, lure, 200]])
        before = (inventory.template_count(USERID, lure),
                  lure in inventory.discarded_guids(USERID))
        h._consume_bait(sess)
        after = (inventory.template_count(USERID, lure),
                 lure in inventory.discarded_guids(USERID))
        check("拟饵数量/丢弃状态不变", before == after, "%s -> %s"
              % (before, after))
        check("拟饵仍在钓组上",
              any(bytes(c[1]) == lure for c in comps_of(rod)))

    # 5) 空钓组：不抛异常
    print("== 空钓组 ==")
    rod = b"\x05" * 16
    rig_with(h, rod, [])
    try:
        h._consume_bait(sess)
        check("空钓组安静跳过", True)
    except Exception as exc:  # noqa: BLE001
        check("空钓组安静跳过", False, repr(exc))

    # 6) 两个鱼饵槽（350/351）：上鱼后两个饵都各扣 1
    print("== 多个鱼饵槽都扣 ==")
    red = template_baits.get("bloodworm")
    bread = template_baits.get("bread")
    check("模板里有红虫和面包", red is not None and bread is not None)
    if red is not None and bread is not None:
        rod = b"\x06" * 16
        rig_with(h, rod, [[handlers.BAIT_CLASS, red[0], 350],
                          [handlers.BAIT_CLASS, bread[0], 351]])
        before_red = bait_total(h, sess, "bloodworm")
        before_bread = bait_total(h, sess, "bread")
        h._consume_bait(sess)
        after_red = bait_total(h, sess, "bloodworm")
        after_bread = bait_total(h, sess, "bread")
        check("红虫扣 1", after_red == before_red - 1,
              "%s -> %s" % (before_red, after_red))
        check("面包也扣 1", after_bread == before_bread - 1,
              "%s -> %s" % (before_bread, after_bread))

    # 7) 同一个 guid 挂在两个槽上只扣一次
    print("== 同一 guid 双槽只扣一次 ==")
    if red is not None:
        rod = b"\x07" * 16
        rig_with(h, rod, [[handlers.BAIT_CLASS, red[0], 350],
                          [handlers.BAIT_CLASS, red[0], 351]])
        before = bait_total(h, sess, "bloodworm")
        h._consume_bait(sess)
        after = bait_total(h, sess, "bloodworm")
        check("只扣 1 个", after == before - 1, "%s -> %s" % (before, after))

    # 8) 模板饵装配：同一个 guid 不能既留在背包又挂在竿上，
    #    装的时候从模板剩余里扣 1、另建一个 count=1 的已购实例。
    print("== 模板饵装配拆分 ==")
    bread = template_baits.get("bread")
    if bread is not None:
        attached = rigs.attached_guids(USERID)
        stock = next(row for row in inventory.list_items(USERID)
                     if row["item_id"] == "bread" and bytes(row["guid"]) not in attached
                     and row["count"] > 1)
        gid = bytes(stock["guid"])
        before = int(stock["count"])
        total_before = bait_total(h, sess, "bread")
        new_guid = h._split_template_bait(sess, gid)
        check("拆出新实例", new_guid is not None)
        left = inventory.find_by_guid(USERID, gid)["count"]
        check("物化后的初始饵库存减 1", left == before - 1,
              "%s -> %s" % (before, left))
        row = (inventory.find_by_guid(USERID, new_guid)
               if new_guid is not None else None)
        check("新实例 count=1",
              row is not None and int(row["count"]) == 1,
              str(None if row is None else int(row["count"])))
        check("新实例是同一款饵", row is not None and row["item_id"] == "bread",
              str(None if row is None else row["item_id"]))
        check("拆分前后饵总数不变", bait_total(h, sess, "bread") == total_before)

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
