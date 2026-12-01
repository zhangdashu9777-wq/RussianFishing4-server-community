"""离线验证随机发鱼（data/bite_random.json）的分布与参数区间。

不需要游戏，也不推送任何包。覆盖：

  * 稀有度档分布落在配置的概率带内（不达标 5~7%、星鱼由当前配置决定、
    蓝冠 = 星鱼率 × 1~3%、其余达标）；
  * 每档重量落在体重表的四条线之间，蓝冠上界 = 表里的最大重量；
  * 物理重量（刚体质量）= 显示重量（官服口径，不再封顶）；
  * 长度 = 系数 × 重量(kg) 的立方根，且同一鱼种重量越大长度越大；
  * 鱼种出现比例符合 species_weights；
  * 产出的 cfg 带齐 bitefish.rewrite_bite / rewrite_catch 需要的键；
  * `_schedule_bite` 会把本次抽到的鱼记进 `_bite_fish`，供 14/4 复用。

用法::

    python tools/test_random_bite.py
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("RF4_BITE_DELAY", "0")
os.environ.setdefault("RF4_BITE_ATTEMPTS", "1")
os.environ.setdefault("RF4_BITE_ACK_WINDOW", "0.05")

from rf4server import biterandom, bitefish, fishstamina, handlers  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLACE = "level_001_lake"
SAMPLES = 20000

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [ok]   " if ok else "  [FAIL] ") + name
          + (("  " + detail) if detail else ""))
    if not ok:
        FAILS.append(name + (" " + detail if detail else ""))


def test_config() -> dict:
    print("== 配置 ==")
    check("总开关启用", biterandom.enabled())
    check("一图已配置", PLACE in biterandom.config_places())
    conf = biterandom.load_config(PLACE)
    check("参数模板可加载", conf is not None)
    if conf is None:
        return {}
    # 2026-11-14 起鱼种池由饵盘目录决定，不再写 bite_random.json 的
    # species_weights；一图仍然是 20 种（用于离线模拟的固定池）。
    from rf4server import baitplan
    pool = baitplan.catalog()["maps"][PLACE]["fish"]
    check("鱼种池 20 种", len(pool) == 20, str(len(pool)))
    return conf


def test_distribution(conf: dict) -> None:
    print("== 稀有度分布（%d 次） ==" % SAMPLES)
    rarity = conf["rarity"]
    tiers = {tier: 0 for tier in biterandom.TIER_NAMES}
    for _ in range(SAMPLES):
        cfg = biterandom.pick(PLACE)
        if cfg is None:
            check("pick 返回 None", False)
            return
        tiers[cfg["tier"]] += 1
    total = sum(tiers.values())
    ratio = {tier: value * 100.0 / total for tier, value in tiers.items()}
    under_lo, under_hi = rarity["under"]
    star_lo, star_hi = rarity["star"]
    check("不达标 %.2f%% 在 %.1f~%.1f%%" % (ratio[1], under_lo * 100,
                                             under_hi * 100),
          under_lo * 100 - 0.4 <= ratio[1] <= under_hi * 100 + 0.4)
    check("星鱼 %.2f%% 在 %.1f~%.1f%%" % (ratio[3], star_lo * 100,
                                           star_hi * 100),
          star_lo * 100 - 0.4 <= ratio[3] <= star_hi * 100 + 0.4)
    # 蓝冠 = 星鱼率 × 1~3%，抽样误差允许 ±0.05 个百分点
    super_lo = ratio[3] * rarity["super_of_star"][0]
    super_hi = ratio[3] * rarity["super_of_star"][1]
    check("蓝冠 %.3f%% 在星鱼率的 1~3%% 内（%.3f~%.3f）"
          % (ratio[4], super_lo, super_hi),
          super_lo - 0.05 <= ratio[4] <= super_hi + 0.05)
    check("达标 %.2f%% 占剩余（四档合计 100%%）" % ratio[2],
          ratio[2] > 80.0
          and abs(sum(ratio.values()) - 100.0) < 1e-6)


def test_ranges(conf: dict) -> None:
    print("== 重量 / 物理重量 / 长度 ==")
    prices = json.load(open(os.path.join(ROOT, "data", "fish_prices.json"),
                            encoding="utf-8"))["places"][PLACE]
    bad_range = 0
    bad_physical = 0
    bad_length = 0
    order_bad = 0
    worst = 0.0
    by_species: dict[str, list[tuple[int, float]]] = {}
    for _ in range(SAMPLES):
        cfg = biterandom.pick(PLACE)
        row = prices[cfg["species"]]
        lines = [int(round(float(row[key] or 0) * 1000))
                 for key in ("valuable_kg", "trophy_kg", "super_kg", "max_kg")]
        valuable, trophy, super_g, record = lines
        tier = cfg["tier"]
        weight = cfg["weight_g"]
        if tier == 1:
            lo = int(trophy * conf["under_min_ratio"])
            ok = lo <= weight <= valuable
        elif tier == 2:
            ok = valuable <= weight <= trophy
        elif tier == 3:
            ok = trophy <= weight <= super_g
        else:
            ok = super_g <= weight <= record
        if not ok:
            bad_range += 1
            if bad_range == 1:
                print("    首个越界：%s 档%d %dg（表 %s）"
                      % (cfg["species"], tier, weight, lines))
        if cfg["physical_weight_g"] != weight:
            bad_physical += 1
        expect = conf["length_coef"] * ((weight / 1000.0) ** (1.0 / 3.0))
        expect = max(conf["length_min_m"], min(conf["length_max_m"], expect))
        if abs(expect - cfg["length_m"]) > 1e-6:
            bad_length += 1
        worst = max(worst, cfg["physical_weight_g"] / 1000.0)
        by_species.setdefault(cfg["species"], []).append(
            (weight, cfg["length_m"]))
    check("重量都落在档位区间内", bad_range == 0, "越界 %d 条" % bad_range)
    check("物理重量 = 显示重量",
          bad_physical == 0, "最大 %.2fkg" % worst)
    check("长度 = 系数 × 重量^(1/3)", bad_length == 0,
          "不符 %d 条" % bad_length)
    for species, rows in by_species.items():
        rows.sort()
        for (w1, l1), (w2, l2) in zip(rows, rows[1:]):
            if round(w1 / 1000.0, 3) == round(w2 / 1000.0, 3):
                continue
            if l2 < l1:
                order_bad += 1
                break
    check("同鱼种重量越大长度越长", order_bad == 0,
          "反例 %d 种" % order_bad)


def test_species(conf: dict) -> None:
    print("== 鱼种权重 ==")
    weights = conf["species_weights"]
    total = sum(float(v) for v in weights.values())
    counts = {key: 0 for key in weights}
    for _ in range(SAMPLES):
        cfg = biterandom.pick(PLACE)
        counts[cfg["species"]] += 1
    worst = ("", 0.0)
    for key, weight in weights.items():
        expect = float(weight) * 100.0 / total
        got = counts[key] * 100.0 / SAMPLES
        if abs(got - expect) > worst[1]:
            worst = (key, abs(got - expect))
    check("各鱼种偏差 < 1.5 个百分点", worst[1] < 1.5,
          "最大偏差 %s %.2f" % worst)
    for key in ("midori_g", "g_tench"):
        check("%s 稀有鱼 < 1%%" % key,
              counts[key] * 100.0 / SAMPLES < 1.0,
              "%.2f%%" % (counts[key] * 100.0 / SAMPLES))
    check("鲶鱼 w_catfish 1~6%%",
          1.0 <= counts["w_catfish"] * 100.0 / SAMPLES <= 6.0,
          "%.2f%%" % (counts["w_catfish"] * 100.0 / SAMPLES))


def test_cfg_keys() -> None:
    print("== cfg 字段完整性 ==")
    cfg = biterandom.pick(PLACE)
    required = (
        "species", "weight_g", "length_m", "fish_size", "catch_fish_size",
        "catch_rarity", "replace_species", "sync_progress", "distance_m",
        "bait_offset_m", "rig_factor", "strength_scale", "raw_sample",
        "guid_probe", "hook_strength_kg", "behaviour_scale", "behaviour",
        "valuable_g", "trophy_g", "super_g", "record_g", "physical_weight_g",
    )
    missing = [key for key in required if key not in cfg]
    check("rewrite_bite / rewrite_catch 需要的键齐全", not missing,
          "缺 %s" % missing if missing else "")
    check("strength_scale 关闭（力量走 behaviour）",
          cfg["strength_scale"] is False)
    check("behaviour 带力量与体力",
          "odbiihjlfop" in cfg["behaviour"]
          and "lcejaaenejf" in cfg["behaviour"])
    if cfg.get("fight_plan"):
        fight = cfg["fight_plan"]
        check("鱼峰值不是瞬时张力",
              fight["native_calibration"] == "design_target_not_measured_tension")
    # 2026-11-14 后 f5/f6 由独立鱼种体力模型管理，即使 fight_balance=False
    # 也不再回到旧 strength_ratio 或设计峰值预算。
    expected_pool = fishstamina.stamina_pool(
        cfg["species"], cfg["weight_g"], fishstamina.max_weight_kg(cfg["species"]))
    check("原生体力池符合当前鱼种与真实重量",
          abs(cfg["behaviour"]["odbiihjlfop"] - expected_pool) < 1e-6)
    check("原生抗疲劳系数符合当前鱼种与重量台阶",
          cfg["behaviour"]["oeflihacoij"] == fishstamina.initial_stamina_ratio(
              cfg["species"], cfg["weight_g"]))
    check("14/4 模板鱼种是 c.carp（替换点）", cfg["replace_species"] == "c.carp")


def test_schedule_bite_records() -> None:
    print("== _schedule_bite 记录本次抽到的鱼 ==")
    tpl_path = os.path.join(ROOT, "data", "templates", "push.json")
    payload = json.load(open(tpl_path, encoding="utf-8"))["14/14"]["payload"]

    class FakeConn:
        def __init__(self) -> None:
            self.pushes: list[bytes] = []

        def push(self, cat: int, cmd: int, body: bytes) -> None:
            self.pushes.append(body)

    h = handlers.Handlers.__new__(handlers.Handlers)
    # Synthetic intact hand-rod context for this lifecycle-only fixture.
    h._bait_context = lambda *_: {"rig_type": 1, "foods": [{"id": "bloodworm", "slot": 300, "hook_guid": b"H"*16}], "arms": [], "main": {"id": "bloodworm", "hook_guid": b"H"*16}}
    h._skill_bonus = lambda *_: None
    h.tpl = None
    h._push_tpl = bytes.fromhex(payload)
    h._conn = FakeConn()
    h._bite_cfg = bitefish.load_config()
    # 每根竿一份咬钩状态（多杆改造后）：鱼 cfg 存在该竿的状态里。
    h._rig_states = {}
    h._fish_enabled = True
    orig_load = handlers.places.load
    handlers.places.load = lambda uid: PLACE
    rig = b"\x11" * 16
    try:
        h._schedule_bite(rig, userid=7, delay=0.0,
                         hook_guid=b"\x22" * 16, distance=12.0)
    finally:
        handlers.places.load = orig_load
    cfg = h._rig_state(7, rig)["fish"]
    check("咬钩后该竿状态里有这条鱼", cfg is not None)
    if cfg is None:
        return
    check("鱼是随机抽的", bool(cfg.get("randomized")))
    check("鱼种在体重表里", cfg["species"] in
          json.load(open(os.path.join(ROOT, "data", "fish_prices.json"),
                         encoding="utf-8"))["places"][PLACE])
    check("有档位与区间", cfg["tier"] in biterandom.TIER_NAMES
          and len(cfg["weight_range_g"]) == 2,
          "%s %s" % (cfg["tier_name"], cfg["weight_range_g"]))


def test_rewrite_bytes() -> None:
    """把随机 cfg 真的写进 14/14 / 14/4 字节，再解回来核对。"""
    print("== 14/14 / 14/4 字节级往返 ==")
    from rf4server import dtomodel, items
    from rf4server.templates import Templates

    push = bytes.fromhex(
        json.load(open(os.path.join(ROOT, "data", "templates", "push.json"),
                       encoding="utf-8"))["14/14"]["payload"])
    catch_tpl = Templates().get("14/4")
    check("14/14 模板可用", len(push) > 29)
    check("14/4 模板可用", bool(catch_tpl))
    if not catch_tpl:
        return
    rig = b"\x11" * 16
    bad = 0
    for _ in range(200):
        cfg = biterandom.pick(PLACE)
        fish_guid = os.urandom(16)
        out = bitefish.rewrite_bite(
            push, rig, cfg, fish_guid, b"\x22" * 16, None,
            distance=12.0, rig_factor=1.0)
        try:
            body, _end = dtomodel.decode_body(items.layouts(), 27, out, 29)
        except dtomodel.DecodeError:
            bad += 1
            continue
        if (body.get("nhjofmmmngl") != cfg["species"]
                or int(body.get("daknlhmlpbj") or 0)
                != cfg["physical_weight_g"]
                or abs(float(body.get("hkgndoipdlc") or 0)
                       - cfg["length_m"]) > 1e-4
                or int(body.get("hpjeeckiokf") or 0) != cfg["fish_size"]):
            bad += 1
    check("14/14 写入的鱼种/物理重量/长度/体型档可解回", bad == 0,
          "不符 %d 条" % bad)

    cfg = biterandom.pick(PLACE)
    fish_guid = os.urandom(16)
    out4 = bitefish.rewrite_catch(catch_tpl, cfg, fish_guid)
    want = cfg["species"].encode("utf-8")
    marker = b"\x01\x19\x00\x00\x00" + bytes([len(want)]) + want
    pos = out4.find(marker)
    check("14/4 换成了这条鱼的鱼种", pos >= 0)
    if pos >= 0:
        q = pos + len(marker)
        weight = int.from_bytes(out4[q:q + 4], "little", signed=True)
        import struct as _struct
        length = _struct.unpack_from("<f", out4, q + 4)[0]
        check("14/4 显示重量 = 抽到的重量", weight == cfg["weight_g"],
              "%d vs %d" % (weight, cfg["weight_g"]))
        check("14/4 显示长度 = 抽到的长度",
              abs(length - cfg["length_m"]) < 1e-4)
    check("14/4 鱼 guid 已替换",
          bytes(fish_guid) in out4
          and bitefish.TEMPLATE_CATCH_GUID not in out4)


def test_all_places() -> None:
    """全部 20 张图（含森林湖/惩戒池塘）都能抽出合法的鱼。"""
    print("== 全部地图抽样（每张 %d 次） ==" % 200)
    from rf4server import baitplan
    places = biterandom.config_places()
    maps = baitplan.catalog()["maps"]
    check("饵盘覆盖 20 张地图", len(places) == 20, "实际 %d" % len(places))
    failed: list[str] = []
    bad_phys: list[str] = []
    for place in places:
        for _ in range(200):
            cfg = biterandom.pick(place)
            if cfg is None:
                failed.append(place)
                break
            if cfg["species"] not in maps[place]["fish"]:
                failed.append(place + "(鱼种不在池里)")
                break
            if cfg["physical_weight_g"] != cfg["weight_g"]:
                bad_phys.append(place)
                break
            if cfg["tier"] == 4 and cfg["weight_g"] > cfg["record_g"]:
                failed.append(place + "(超过最大重量)")
                break
    check("每张图都能抽到鱼", not failed, "失败：%s" % failed[:5])
    check("物理重量都等于显示重量", not bad_phys, "超限：%s" % bad_phys[:5])
    check("森林湖/惩戒池塘也有自己鱼种池",
          maps.get("level_tutorial", {}).get("fish")
          and maps.get("level_ban", {}).get("fish"))


def main() -> int:
    conf = test_config()
    if conf:
        test_distribution(conf)
        test_ranges(conf)
        test_species(conf)
        test_cfg_keys()
        test_schedule_bite_records()
        test_rewrite_bytes()
        test_all_places()
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for item in FAILS:
            print("  - " + item)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
