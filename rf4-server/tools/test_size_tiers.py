"""按体重分档的鱼行为参数回归。

2026-10-31 用户指定的档位（左闭右开）：
    0~3kg 小鱼 / 3~10kg 中体型鱼 / 10~60kg 大体型鱼 / 60~300kg 巨物 /
    300kg 以上 超级巨物

档位随机器保留 6 个行为参数的区间配置；最终发鱼时，f6 抗疲劳系数
由鱼种和重量模型覆盖，其余行为字段保留档位随机值。

覆盖：
1. 边界映射（3kg 属于中体型、10kg 属于大体型……）；
2. 抽样检查非体力行为字段落在档位区间且有随机性，f6 符合鱼种模型；
3. 显式 `behaviour` 覆盖非体力字段，f6 仍使用鱼种模型；
4. 地图级 `size_tiers` 能整表覆盖顶层配置；
5. 没配 `size_tiers` 时退回内置表（向后兼容）。

用法（离线，不需要启动游戏）：
    python tools/test_size_tiers.py
"""

from __future__ import annotations

import json
import os
import random
import sys
import tempfile
from unittest.mock import patch

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rf4server import biterandom, fishstamina  # noqa: E402

PLACE = "level_001_lake"
FIELDS = ("hlmajchojod", "hdbmdboaecp", "ehankclajep",
          "gjebjkpbigo", "mgcgpgcjmil", "oeflihacoij")


def check_boundaries() -> None:
    tiers = biterandom._normalize_size_tiers(biterandom.DEFAULT_SIZE_TIERS)
    cases = [
        (0, "小鱼"), (2999, "小鱼"), (3000, "中体型鱼"), (9999, "中体型鱼"),
        (10000, "大体型鱼"), (59999, "大体型鱼"), (60000, "巨物"),
        (299999, "巨物"), (300000, "超级巨物"), (10_000_000, "超级巨物"),
    ]
    for weight_g, want in cases:
        hit = biterandom.size_tier_for(weight_g, tiers)
        assert hit is not None and hit["name"] == want, (
            weight_g, hit and hit["name"], want)
    print(f"1) 档位边界正确：{len(cases)} 个临界值")


def check_ranges() -> None:
    conf = biterandom.load_config(PLACE)
    assert conf is not None, f"{PLACE} 未启用随机发鱼"
    # The shipped configuration can intentionally disable size tiers. Test the
    # feature with its explicit defaults, independently of live tuning.
    conf = dict(conf, fight_balance=False, size_tiers=biterandom._normalize_size_tiers(
        biterandom.DEFAULT_SIZE_TIERS), behaviour_override={})
    rng = random.Random(20261031)
    seen: dict[str, list[dict]] = {}
    with patch.object(biterandom, "load_config", return_value=conf):
        for _ in range(600):
            cfg = biterandom.pick(PLACE, rng)
            assert cfg is not None
            seen.setdefault(cfg["size_tier"], []).append(cfg)
    assert seen, "一条鱼都没抽到"
    for name, cfgs in seen.items():
        tier = next(t for t in conf["size_tiers"] if t["name"] == name)
        for cfg in cfgs:
            for field, span in tier["behaviour"].items():
                value = cfg["behaviour"][field]
                if field == "oeflihacoij":
                    # 新模型的 f6 按鱼种和重量取值，其它行为字段仍随机。
                    assert value == fishstamina.initial_stamina_ratio(
                        cfg["species"], cfg["weight_g"]), (cfg["species"], value)
                    continue
                lo, hi = min(span), max(span)
                assert lo - 1e-9 <= value <= hi + 1e-9, (
                    f"{name} {field}={value} 不在 {lo}~{hi}")
        # 同档至少有一个字段抽出了两个不同的值（确认是随机不是固定）
        varied = any(
            len({round(c["behaviour"][f], 6) for c in cfgs}) > 1
            for f in FIELDS if f != "oeflihacoij" and f in cfgs[0]["behaviour"])
        assert varied, f"{name} 的行为参数没有随机"
        weights = [c["weight_g"] for c in cfgs]
        top = tier["max_g"] if tier["max_g"] is not None else 10 ** 12
        base = 0
        for prev in conf["size_tiers"]:
            if prev is tier:
                break
            base = prev["max_g"]
        assert all(base <= w < top for w in weights), (name, min(weights), max(weights))
    print(f"2) 区间随机正确：{sum(len(v) for v in seen.values())} 条 / "
          f"{len(seen)} 档（{', '.join(f'{k} {len(v)}' for k, v in seen.items())}）")


def check_override() -> None:
    """临时配置：显式 behaviour 覆盖档位；地图级 size_tiers 覆盖顶层。"""
    old_path = biterandom.CONFIG_PATH
    payload = {
        "enabled": True,
        "behaviour": {"hdbmdboaecp": 999},
        "size_tiers": [
            {"name": "统一档", "max_g": None,
             "behaviour": {"hdbmdboaecp": [1, 2], "oeflihacoij": [0.1, 0.2]}},
        ],
        "places": {PLACE: {"enabled": True, "species_weights": {"carp": 1}}},
    }
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                         encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            tmp = fh.name
        biterandom.CONFIG_PATH = tmp
        biterandom._CACHE.clear()
        rng = random.Random(1)
        for _ in range(30):
            cfg = biterandom.pick(PLACE, rng)
            assert cfg is not None
            assert cfg["size_tier"] == "统一档", cfg["size_tier"]
            # 显式 behaviour 最优先
            assert abs(cfg["behaviour"]["hdbmdboaecp"] - 999) < 1e-9, (
                cfg["behaviour"]["hdbmdboaecp"])
            assert cfg["behaviour"]["oeflihacoij"] == fishstamina.initial_stamina_ratio(
                cfg["species"], cfg["weight_g"])
        print("3) 非体力字段显式覆盖与地图配置生效；f6 保持鱼种模型")

        # 顶层不写 size_tiers：退回内置五档
        payload.pop("behaviour")
        payload.pop("size_tiers")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        biterandom._CACHE.clear()
        conf = biterandom.load_config(PLACE)
        names = [t["name"] for t in conf["size_tiers"]]
        assert names == ["小鱼", "中体型鱼", "大体型鱼", "巨物", "超级巨物"], names
        print("4) 没配 size_tiers 时退回内置五档（向后兼容）")
    finally:
        biterandom.CONFIG_PATH = old_path
        biterandom._CACHE.clear()
        try:
            os.unlink(tmp)
        except OSError:
            pass


def check_gian_tier() -> None:
    """超级巨物档（>300kg）单独验证：一图抽不到这么重的鱼。"""
    tiers = biterandom._normalize_size_tiers(biterandom.DEFAULT_SIZE_TIERS)
    tier = biterandom.size_tier_for(500_000, tiers)
    assert tier["name"] == "超级巨物"
    rng = random.Random(9)
    rolls = [biterandom.roll_tier_behaviour(tier, rng) for _ in range(200)]
    for field, span in tier["behaviour"].items():
        lo, hi = min(span), max(span)
        values = [r[field] for r in rolls]
        assert all(lo <= v <= hi for v in values), field
        assert len({round(v, 6) for v in values}) > 1, f"{field} 没随机"
    print("5) 超级巨物档区间随机正确（500kg 样本）")


def main() -> None:
    check_boundaries()
    check_ranges()
    check_override()
    check_gian_tier()
    print("按体重分档的行为参数回归全部通过")


if __name__ == "__main__":
    main()
