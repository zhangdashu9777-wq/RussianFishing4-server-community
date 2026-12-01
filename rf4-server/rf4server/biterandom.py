"""随机发鱼：按当前钓组上的饵决定能上什么鱼，再随机重量/稀有度/手感。

与 ``bitefish`` 的分工：

* ``bitefish`` 负责「怎么把一条指定的鱼写进 14/14 / 14/4 的 DTO」；
* ``baitplan`` 负责「这个饵能上哪些鱼」——按 7 天批次的鱼饵/味型/路亚
  小系列、水层与海图作动方式给出鱼种池与权重；
* 本模块负责「这条鱼是什么」——抽鱼种、抽稀有度档、算重量与长度、
  算物理重量（刚体质量）与行为参数，产出一份和 ``bitefish.load_config``
  结构兼容的 cfg。调用方把它直接交给 ``bitefish.rewrite_bite`` /
  ``rewrite_catch`` 即可。

配置 ``data/bite_random.json``（进程内按 mtime 热加载，改完即生效）
只保留重量/稀有度/手感参数与保底段；鱼种池不再写在这里::

    {
      "enabled": true,
      "rarity": {"under": [0.05, 0.07],
                 "star": [0.02, 0.08],
                 "super_of_star": [0.01, 0.03]},
      "pity": {"enabled": true, "cycle": 800}
    }

``places`` 里显式写 ``species_weights`` 只用于离线模拟/测试（固定池）；
正常发鱼由 ``data/bait_catalog.json`` + ``data/F_DATA/bait_plan.json``
决定，覆盖全部 20 张图。

重量区间用 ``data/fish_prices.json``（源自 ``鱼种体重表.xlsx``）的四条线：

=================================  ==========================================
档位（``hcgnofefffh``）             重量区间
=================================  ==========================================
1 未达标                            ``星鱼 × under_min_ratio`` ~ ``达标``
2 达标                              ``达标`` ~ ``星鱼``
3 稀有（星鱼）                       ``星鱼`` ~ ``蓝冠``
4 超级稀有（蓝冠）                   ``蓝冠`` ~ ``最大重量``
=================================  ==========================================

``最大重量`` 就是体重表里那一列，所以蓝冠鱼的上界永远不会超过表值。
"""

from __future__ import annotations

import json
import logging
import math
import os
import random

from rf4state import pity as pity_state
from rf4server import fishfight, fishstamina, market, baitplan

log = logging.getLogger("realtime")

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
CONFIG_PATH = os.path.join(DATA_DIR, "bite_random.json")
PRICES_PATH = os.path.join(DATA_DIR, "fish_prices.json")
THRESHOLDS_PATH = os.path.join(DATA_DIR, "fish_thresholds.json")

# 稀有度档 = 客户端 `lmeocpochih.hcgnofefffh`(+0xd0) 的 1~4。
TIER_UNDER = 1
TIER_VALUE = 2
TIER_STAR = 3
TIER_SUPER = 4
TIER_NAMES = {
    TIER_UNDER: "未达标",
    TIER_VALUE: "达标",
    TIER_STAR: "星鱼",
    TIER_SUPER: "蓝冠",
}

# 默认概率带（每条咬钩各自抽一次，不是固定值）：
#   不达标 5%~7%、星鱼 1%~3%、蓝冠 = 星鱼率 × 1%~3%，剩下的全是达标。
# 2026-11-14 实机反馈星/蓝过高：星鱼带从 2%~8% 下调到 1%~3%
# （技能再按 +0.0003/1% 进度叠加）。
DEFAULT_RARITY = {
    "under": (0.05, 0.07),
    "star": (0.01, 0.03),
    "super_of_star": (0.01, 0.03),
}

# 未达标的下界：星鱼体重 × 该比例（经验值，防止出现「几克的成鱼」）。
DEFAULT_UNDER_MIN_RATIO = 0.05

# 发鱼保底（按账号累计**已上鱼条数**，见 rf4state/pity.py）：
#   每 cycle 条一轮，第 star 条必星鱼、super 条必蓝冠、
#   rare_star 条必「稀有鱼种的星鱼」、rare_super 条必「稀有鱼种的蓝冠」。
# 中途随机抽到的星/蓝不重置计数（用户口径：不用重新计算）。
# 稀有鱼种 = `fish_prices.json` 的 rarity 落在 rare_rarities 里的鱼种。
DEFAULT_PITY = {
    "enabled": False,
    "cycle": 800,
    "star": 200,
    "super": 600,
    "rare_star": 700,
    "rare_super": 800,
    "rare_rarities": ["稀有", "罕见"],
}

# 保底节点：(pity 字段, 强制档位, 是否只从稀有鱼种池抽)。
PITY_NODES = (
    ("star", TIER_STAR, False),
    ("super", TIER_SUPER, False),
    ("rare_star", TIER_STAR, True),
    ("rare_super", TIER_SUPER, True),
)

# 长度 = 系数 × 重量(kg) 的立方根。0.33 对官服几只样本误差 < 15%。
DEFAULT_LENGTH_COEF = 0.33
DEFAULT_LENGTH_MIN_M = 0.04
DEFAULT_LENGTH_MAX_M = 3.0

# 物理重量（客户端 Rigidbody 质量）= 真实重量，与官服一致：
# 14/14 的 `daknlhmlpbj` 就是鱼获重量（2026-11-01 官服抓包 21 条 122~13627g
# 与鱼护逐条吻合）。以前这里封顶到 2kg/1kg 是为了绕开"大质量推不动"，
# 但那样刚体质量和下发的力量不是一个量纲，反而更难调；用户要求去掉封顶。
# 鱼的力量（`odbiihjlfop`，克）≈ 物理重量 × 该系数，官服样本 2.2~3.1 倍。
DEFAULT_STRENGTH_RATIO = 5.0

# 游动幅度 = 体长 × 该系数（官服实测 6.3），上限防止超大鱼飞出水面。
DEFAULT_SWIM_PER_M = 6.3
DEFAULT_SWIM_MAX = 20.0
DEFAULT_FREQ = 1.04

# 行为基线：官服最猛的鲈鱼（冲刺 40 / 触发 1.0 / 活跃 0.9 / 转向 1.4）。
DEFAULT_BEHAVIOUR = {
    "oeflihacoij": 0.90,
    "hdbmdboaecp": 40.0,
    "mgcgpgcjmil": 1.0,
    "obephhmklbi": 0.50,
    "gjebjkpbigo": 1.40,
}

# 体力随显示重量对数增长（鱼越大越耐跑）。
DEFAULT_STAMINA = {"base": 1.5, "ref_g": 500.0, "gain": 0.25}

# 按体重的行为分档（2026-10-31 用户指定档位）。
#
# 客户端这 6 个字段没有“体型”概念，官服是按鱼种性格配的（同是档 2：
# 拟鲤冲刺 15、鲤鱼 4、狗鱼 8）。这里按鱼的大小分五档，每档在一个区间内
# **随机**取一条参数——小鱼安静、巨物狂暴，同档的每条鱼也略有差异。
#
#   频率 hlmajchojod  官服 0.45~1.06，超过 1.06 客户端游动会抽搐
#   冲刺 hdbmdboaecp  官服 4（鲤鱼）~ 40（鲈鱼）
#   幅度 ehankclajep  游动幅度（米，绝对区间）；客户端上限 20 防飞水面
#   转向 gjebjkpbigo  官服 0.80~1.39
#   触发 mgcgpgcjmil  0.001 = 静止鱼，1.0 = 全程冲刺
#   活跃 oeflihacoij  客户端 getter clamp 到 0~1，官服实际 0.4~0.8
#
# `max_g` 是档位上界（克，左闭右开），None = 最后一档。
# 配置 `data/bite_random.json` 里写同名 `size_tiers` 可整表替换（顶层
# 或单地图都能写）；档里 `behaviour` 的值可以是 `[min, max]` 区间（随机
# 取值）或单个数字（固定值）。
DEFAULT_SIZE_TIERS = (
    {"name": "小鱼", "max_g": 3000, "behaviour": {
        "hlmajchojod": [0.45, 0.55],
        "hdbmdboaecp": [4.0, 8.0],
        "ehankclajep": [1.0, 1.5],
        "gjebjkpbigo": [0.80, 0.95],
        "mgcgpgcjmil": [0.05, 0.15],
        "oeflihacoij": [0.40, 0.50],
    }},
    {"name": "中体型鱼", "max_g": 10000, "behaviour": {
        "hlmajchojod": [0.60, 0.70],
        "hdbmdboaecp": [10.0, 20.0],
        "ehankclajep": [2.0, 2.5],
        "gjebjkpbigo": [1.00, 1.15],
        "mgcgpgcjmil": [0.25, 0.40],
        "oeflihacoij": [0.50, 0.65],
    }},
    {"name": "大体型鱼", "max_g": 60000, "behaviour": {
        "hlmajchojod": [0.75, 0.85],
        "hdbmdboaecp": [25.0, 40.0],
        "ehankclajep": [3.5, 5.0],
        "gjebjkpbigo": [1.15, 1.25],
        "mgcgpgcjmil": [0.50, 0.70],
        "oeflihacoij": [0.65, 0.75],
    }},
    {"name": "巨物", "max_g": 300000, "behaviour": {
        "hlmajchojod": [0.90, 0.98],
        "hdbmdboaecp": [50.0, 80.0],
        "ehankclajep": [6.0, 10.0],
        "gjebjkpbigo": [1.25, 1.35],
        "mgcgpgcjmil": [0.80, 0.90],
        "oeflihacoij": [0.75, 0.85],
    }},
    {"name": "超级巨物", "max_g": None, "behaviour": {
        "hlmajchojod": [1.00, 1.04],
        "hdbmdboaecp": [100.0, 150.0],
        "ehankclajep": [10.0, 20.0],
        "gjebjkpbigo": [1.35, 1.40],
        "mgcgpgcjmil": [0.95, 1.00],
        "oeflihacoij": [0.85, 0.90],
    }},
)


def size_tier_for(weight_g: int | float, tiers) -> dict | None:
    """按重量找档位（``max_g`` 左闭右开，None 是最后一档）。"""
    for tier in tiers or ():
        if not isinstance(tier, dict):
            continue
        max_g = tier.get("max_g")
        if max_g is None or float(weight_g) < float(max_g):
            return tier
    return None


def _normalize_size_tiers(raw) -> list[dict]:
    """配置里的 ``size_tiers`` 规范化：只留 name / max_g / behaviour。

    配置写错（缺 behaviour、max_g 不是数字）的档直接跳过；``max_g`` 为
    None 的档之后的档永远匹配不到，这里只在解析时保留原顺序。
    """
    out: list[dict] = []
    for tier in raw or ():
        if not isinstance(tier, dict):
            continue
        behaviour = {str(k): v for k, v in (tier.get("behaviour") or {}).items()}
        if not behaviour:
            continue
        try:
            max_g = (None if tier.get("max_g") is None
                     else int(tier["max_g"]))
        except (TypeError, ValueError):
            log.warning("size_tiers.max_g 不是数字：%r，按最后一档处理",
                        tier.get("max_g"))
            max_g = None
        out.append({
            "name": str(tier.get("name") or f"档{len(out) + 1}"),
            "max_g": max_g,
            "behaviour": behaviour,
        })
    return out


def _ratio_spec(raw) -> float | tuple[float, float]:
    """力量系数配置：数字 = 固定倍数；``[min, max]`` = 每条鱼随机。"""
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        lo, hi = float(raw[0]), float(raw[1])
        return (min(lo, hi), max(lo, hi))
    return float(raw)


def roll_tier_behaviour(tier: dict, rng=random) -> dict:
    """档位 ``behaviour`` 里的 ``[min, max]`` 区间各抽一个值。"""
    out: dict[str, float] = {}
    for name, value in (tier.get("behaviour") or {}).items():
        try:
            if isinstance(value, (list, tuple)) and len(value) >= 2:
                lo, hi = float(value[0]), float(value[1])
                out[str(name)] = rng.uniform(min(lo, hi), max(lo, hi))
            else:
                out[str(name)] = float(value)
        except (TypeError, ValueError):
            log.warning("size_tiers.%s 不是数字区间：%r", name, value)
    return out

# 14/14 的体型档：1 = small 模型（实测 large 模型搏鱼时一动不动）。
# 14/4 结算的档位由 handlers 用 fish_market.grade_code() 按重量另算。
# 14/14 建鱼用的体型档（客户端 hpjeeckiokf：1=small、2=medium、3/4=large）。
# **0 = 跟随这条鱼的结算档**（未达标 1 / 达标 2 / 星鱼 3 / 蓝冠 4），
# 这样水里看到的模型和上鱼界面的鱼大小一致；配置里写死数字则固定。
DEFAULT_BITE_FISH_SIZE = 0

# 14/4 模板里的鱼种（决定替换点，不能改）。
TEMPLATE_SPECIES = "c.carp"

# 文件内容缓存：{(路径): (mtime, 解析结果)}
_CACHE: dict[str, tuple[float, object]] = {}


def _load_json(path: str):
    """按 mtime 缓存读取 JSON；文件缺失/损坏返回 None。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _CACHE.get(path)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        log.exception("读取 %s 失败", path)
        return None
    _CACHE[path] = (mtime, data)
    return data


def enabled() -> bool:
    """总开关：``enabled`` 为真且鱼饵目录已生成（``data/bait_catalog.json``）。"""
    raw = _load_json(CONFIG_PATH)
    return bool(isinstance(raw, dict) and raw.get("enabled")
                and baitplan.catalog().get("fish"))


def config_places() -> list[str]:
    """可发鱼的地图名（饵盘覆盖的 20 张图，启动日志用）。"""
    return sorted((baitplan.catalog().get("maps") or {}).keys())


def load_config(place: str | None = None) -> dict | None:
    """取某张地图的发鱼参数（含默认值）。

    鱼种池已改由 ``baitplan`` 按「鱼饵/味型/路亚小系列 + 水层」决定，
    这里只提供重量、稀有度概率带、手感参数。**地图不在 ``places`` 里也
    返回全局参数**——饵盘覆盖全部 20 张图，不再要求逐图配置。
    """
    raw = _load_json(CONFIG_PATH)
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None
    if not place:
        return None
    conf = (raw.get("places") or {}).get(place)
    if not isinstance(conf, dict):
        conf = {}
    if conf.get("enabled") is False:
        return None

    def value(key, default):
        """参数优先级：地图配置 > 顶层默认 > 内置默认。

        顶层写 `behaviour` / `strength_ratio` 这类键就是全局调参（调手感
        时不用 18 张图各改一遍），地图里的同名键仍然优先。
        """
        if conf.get(key) is not None:
            return conf[key]
        if raw.get(key) is not None:
            return raw[key]
        return default

    rarity = dict(DEFAULT_RARITY)
    rarity.update(raw.get("rarity") or {})
    rarity.update(conf.get("rarity") or {})
    stamina = dict(DEFAULT_STAMINA)
    stamina.update(raw.get("stamina") or {})
    stamina.update(conf.get("stamina") or {})
    behaviour = dict(DEFAULT_BEHAVIOUR)
    # `behaviour_override` 只放配置里**显式写出来**的值（顶层 + 地图），
    # 用来在 `pick` 里盖过档位随机结果；`behaviour` 是含内置基线的完整表。
    behaviour_override: dict = {}
    behaviour_override.update(raw.get("behaviour") or {})
    behaviour_override.update(conf.get("behaviour") or {})
    behaviour.update(behaviour_override)
    return {
        "place": place,
        # 只有配置里显式写了才用固定池（离线模拟/测试）；正常发鱼由
        # baitplan 按鱼饵与水层决定，不能回落到「整图等权」。
        "species_weights": dict(conf.get("species_weights") or {}),
        "rarity": rarity,
        # Explicit opt-in keeps old/custom configurations on the legacy path.
        "fight_balance": value("fight_balance", False) is True,
        "size_tiers": _normalize_size_tiers(
            value("size_tiers", DEFAULT_SIZE_TIERS)),
        "under_min_ratio": float(value("under_min_ratio",
                                       DEFAULT_UNDER_MIN_RATIO)),
        "length_coef": float(value("length_coef", DEFAULT_LENGTH_COEF)),
        "length_min_m": float(value("length_min_m",
                                    DEFAULT_LENGTH_MIN_M)),
        "length_max_m": float(value("length_max_m",
                                    DEFAULT_LENGTH_MAX_M)),
        # 力量系数：写数字就是固定倍数，写 [min, max] 则每条鱼随机
        # （用户口径：力量在重量的 2~4 倍之间随机，官服实测 2.2~3.1）。
        "strength_ratio": _ratio_spec(value("strength_ratio",
                                            DEFAULT_STRENGTH_RATIO)),
        # 旧版客户端体力预算按哪个重量算：display = 显示重量、
        # physical = 物理重量。两者现在相等（不再封顶），保留开关兼容旧配置。
        "strength_from": str(value("strength_from", "physical")).lower(),
        "swim_per_m": float(value("swim_per_m", DEFAULT_SWIM_PER_M)),
        "swim_max": float(value("swim_max", DEFAULT_SWIM_MAX)),
        "freq": float(value("freq", DEFAULT_FREQ)),
        "stamina": stamina,
        "behaviour": behaviour,
        "behaviour_override": behaviour_override,
        "bite_fish_size": int(value("bite_fish_size",
                                    DEFAULT_BITE_FISH_SIZE)),
        "distance_m": float(value("distance_m", 35.0)),
        "bait_offset_m": float(value("bait_offset_m", 0.4)),
        "rig_factor": float(value("rig_factor", 0.6737)),
    }


def pity_config() -> dict:
    """发鱼保底配置（``bite_random.json`` 顶层 ``pity`` 段，热加载）。

    保底是**账号级**的，不按地图区分；地图配置里写 ``pity`` 不生效。
    """
    raw = _load_json(CONFIG_PATH) or {}
    conf = dict(DEFAULT_PITY)
    if isinstance(raw.get("pity"), dict):
        conf.update(raw["pity"])
    conf["enabled"] = bool(conf.get("enabled"))
    for key in ("cycle", "star", "super", "rare_star", "rare_super"):
        try:
            conf[key] = int(conf.get(key) or 0)
        except (TypeError, ValueError):
            conf[key] = int(DEFAULT_PITY[key])
    rare = conf.get("rare_rarities")
    if not isinstance(rare, (list, tuple)) or not rare:
        rare = list(DEFAULT_PITY["rare_rarities"])
    conf["rare_rarities"] = [str(item) for item in rare]
    # cycle 必须能覆盖所有节点，否则最大的节点永远轮不到。
    max_node = max([int(conf[key]) for key, _, _ in PITY_NODES] or [0])
    if conf["cycle"] < max_node:
        conf["cycle"] = max_node
    if conf["cycle"] <= 0:
        conf["cycle"] = 800
    return conf


def pity_number(conf: dict, count: int) -> int:
    """第 ``count+1`` 条鱼在本轮里的序号（1 ~ cycle）。"""
    cycle = max(1, int(conf.get("cycle") or 800))
    return int(count) % cycle + 1


def pity_plan(userid: int | None) -> dict | None:
    """咬钩抽鱼前读一次保底：命中节点返回强制目标，否则 None。

    ``count`` 是**已经上鱼的条数**，本次咬钩抽的是第 ``count+1`` 条；
    这里只读不写——上鱼后由 :func:`pity_bump` 记账，脱钩不推进。
    """
    conf = pity_config()
    if not conf.get("enabled") or userid is None:
        return None
    try:
        count = int(pity_state.load(userid).get("count") or 0)
    except Exception:  # noqa: BLE001
        log.exception("读取发鱼保底计数失败（本次按无保底处理）")
        return None
    number = pity_number(conf, count)
    for field, tier, rare_only in PITY_NODES:
        at = int(conf.get(field) or 0)
        if at and number == at:
            log.info("发鱼保底：第 %d/%d 条强制%s（%s）", number,
                     conf["cycle"], TIER_NAMES[tier],
                     "稀有鱼种" if rare_only else "普通鱼种")
            return {"number": number, "field": field, "tier": tier,
                    "rare_only": rare_only, "count": count,
                    "cycle": int(conf["cycle"])}
    return None


def pity_bump(userid: int) -> dict:
    """14/4 上鱼成功：保底计数 +1；这条鱼是保底鱼就记一次命中。"""
    conf = pity_config()
    if not conf.get("enabled"):
        # 保底关着的时候不记账（重新打开后不会凭空吃进一段进度）。
        return {"count": 0}
    try:
        info = pity_state.load(userid)
    except Exception:  # noqa: BLE001
        log.exception("读取发鱼保底计数失败")
        info = {"count": 0}
    number = pity_number(conf, int(info.get("count") or 0))
    field = None
    for node, _tier, _rare in PITY_NODES:
        at = int(conf.get(node) or 0)
        if at and number == at:
            field = node
            break
    try:
        out = pity_state.bump(userid, field)
    except Exception:  # noqa: BLE001
        log.exception("写入发鱼保底计数失败")
        return info
    if field:
        log.info("发鱼保底命中：第 %d/%d 条上了%s（账号累计 %d 条）",
                 number, conf["cycle"],
                 {"star": "普通星鱼", "super": "普通蓝冠",
                  "rare_star": "稀有星鱼", "rare_super": "稀有蓝冠"}[field],
                 out.get("count", 0))
    return out


def pity_status(userid: int | None) -> dict:
    """调试端点用：当前计数、下一条序号、下一档保底还差多少条。"""
    conf = pity_config()
    info = {"count": 0, "star": 0, "super": 0, "rare_star": 0,
            "rare_super": 0}
    if userid is not None:
        try:
            info.update(pity_state.load(userid))
        except Exception:  # noqa: BLE001
            log.exception("读取发鱼保底计数失败")
    number = pity_number(conf, int(info.get("count") or 0))
    next_node = None
    best = None
    for field, _tier, _rare in PITY_NODES:
        at = int(conf.get(field) or 0)
        if not at:
            continue
        # 0 = 本次咬钩就是保底，N = 还要再上 N 条才到（跨轮自动回绕）。
        gap = (at - number) % int(conf["cycle"] or 800)
        if best is None or gap < best[1]:
            best = (field, gap)
    if best is not None:
        next_node = {"field": best[0], "in": best[1],
                     "at": int(conf.get(best[0]) or 0)}
    return {"enabled": bool(conf.get("enabled")), "cycle": int(conf["cycle"]),
            "number": number, "next": next_node, "stats": info,
            "nodes": {key: int(conf.get(key) or 0)
                      for key in ("star", "super", "rare_star",
                                  "rare_super")}}


def _filter_pool(pool: dict, place: str | None, rare_rarities: list[str],
                 rare_only: bool) -> dict:
    """按稀有度筛鱼种池；筛空时返回空字典（由调用方决定是否取消保底）。"""
    out = {}
    for species, weight in (pool or {}).items():
        row = _threshold_row(place, species) or {}
        is_rare = str(row.get("rarity") or "") in rare_rarities
        if is_rare == rare_only:
            out[species] = weight
    return out


def _boost_rare_pool(pool: dict, place: str | None, mult: float,
                     rare_rarities: list[str] = ("稀有", "罕见")) -> dict:
    """按倍率提高稀有鱼种的抽中权重（浮子钓鱼 120% 之后的规则）。

    只改权重，不改变鱼种池成员；``mult <= 1`` 时原样返回。
    """
    if mult is None or float(mult) <= 1.0:
        return pool
    out = {}
    for species, weight in (pool or {}).items():
        row = _threshold_row(place, species) or {}
        try:
            value = float(weight)
        except (TypeError, ValueError):
            continue
        if str(row.get("rarity") or "") in rare_rarities:
            value *= float(mult)
        out[species] = value
    return out


def _weighted_choice(weights: dict, rng=random) -> str | None:
    items = []
    for key, value in (weights or {}).items():
        try:
            weight = float(value)
        except (TypeError, ValueError):
            continue
        if weight > 0:
            items.append((str(key), weight))
    if not items:
        return None
    pick = rng.random() * sum(w for _, w in items)
    acc = 0.0
    for key, weight in items:
        acc += weight
        if pick <= acc:
            return key
    return items[-1][0]


def _threshold_row(place: str | None, species: str) -> dict | None:
    """取某鱼种的四条体重线（单位 **克**）；先查鱼市价目表再查阈值表。"""
    prices = _load_json(PRICES_PATH) or {}
    rows = prices.get("places") or {}
    row = None
    if place:
        row = (rows.get(place) or {}).get(species)
    if row is None:
        for table in rows.values():
            if species in table:
                row = table[species]
                break
    out = {"name_cn": "", "valuable_g": 0, "trophy_g": 0,
           "super_g": 0, "record_g": 0, "rarity": ""}
    if row is not None:
        out["name_cn"] = str(row.get("name_cn") or "")
        # 稀有度（null/稀有/罕见）用于保底挑鱼种；价目表与阈值表都带这一列。
        out["rarity"] = str(row.get("rarity") or "")
        for key, field in (("valuable_kg", "valuable_g"),
                           ("trophy_kg", "trophy_g"),
                           ("super_kg", "super_g"),
                           ("max_kg", "record_g")):
            value = row.get(key)
            if value:
                out[field] = int(round(float(value) * 1000))
        return out
    table = _load_json(THRESHOLDS_PATH) or {}
    row = (table.get("fish") or {}).get(species)
    if row is None:
        return None
    out["name_cn"] = str(row.get("name_cn") or "")
    out["rarity"] = str(row.get("rarity") or "")
    out["trophy_g"] = int(row.get("trophy_g") or 0)
    out["super_g"] = int(row.get("super_trophy_g") or 0)
    out["record_g"] = int(row.get("max_record_g") or 0)
    return out


def _pick_tier(rarity: dict, rng=random, star_bonus: float = 0.0,
               blue_bonus: float = 0.0) -> int:
    """按配置的概率带抽稀有度档。蓝冠率 = 星鱼率 × `super_of_star` + 蹲星加成。

    ``star_bonus`` 是浮子钓鱼带来的星鱼概率绝对增量（120% 之后每 1%
    进度 +0.001，以及 502/504 的“技术”子技能）。``blue_bonus`` 是蹲星饵
    带来的蓝冠概率绝对增量（+0.010）。两者都是绝对值，直接加在对应档上。

    ``rarity.force_tier`` 是临时调试用的强制档位（1~4，见 TIER_NAMES）：
    写了就跳过概率带，直接返回该档。100% 蓝冠用 ``force_tier: 4``；
    概率带本身做不到——星率被 clamp 在 0.95，且 `super_of_star` 只是
    星率的乘数。
    """
    force = rarity.get("force_tier")
    if force is not None:
        try:
            return max(TIER_UNDER, min(TIER_SUPER, int(force)))
        except (TypeError, ValueError):
            pass

    def band(name, default):
        value = rarity.get(name, default)
        try:
            lo, hi = float(value[0]), float(value[1])
        except (TypeError, ValueError, IndexError):
            lo, hi = default
        if lo > hi:
            lo, hi = hi, lo
        return lo, hi

    p_under = rng.uniform(*band("under", DEFAULT_RARITY["under"]))
    p_star = rng.uniform(*band("star", DEFAULT_RARITY["star"]))
    p_star = max(0.0, min(0.95, p_star + max(0.0, float(star_bonus))))
    p_super = (p_star * rng.uniform(
        *band("super_of_star", DEFAULT_RARITY["super_of_star"]))
        + max(0.0, float(blue_bonus)))
    p_value = 1.0 - p_under - p_star - p_super
    if p_value < 0:                      # 配置越界时归一化，保证四档合计 1
        total = p_under + p_star + p_super
        if total <= 0:
            return TIER_VALUE
        p_under, p_star, p_super = (p_under / total, p_star / total,
                                    p_super / total)
        p_value = 0.0
    roll = rng.random()
    if roll < p_under:
        return TIER_UNDER
    if roll < p_under + p_value:
        return TIER_VALUE
    if roll < p_under + p_value + p_star:
        return TIER_STAR
    return TIER_SUPER


def _weight_range(tier: int, row: dict, under_min_ratio: float
                  ) -> tuple[float, float]:
    """某一档的重量区间（克）。上界即体重表里的对应那条线。"""
    trophy = int(row.get("trophy_g") or 0)
    valuable = int(row.get("valuable_g") or 0)
    super_g = int(row.get("super_g") or 0)
    record = int(row.get("record_g") or 0)
    if not valuable:                     # 价目表缺达标列时用星鱼 × 25%
        valuable = int(trophy * 0.25)
    if not super_g:
        super_g = int(trophy * 1.3) if trophy else 0
    if not record:
        record = int(super_g * 1.1) if super_g else 0
    if tier == TIER_UNDER:
        low = max(1, int(trophy * under_min_ratio))
        high = valuable or max(low + 1, int(trophy * 0.25))
        if high <= low:                  # 数据里达标线比经验下界还低
            low = max(1, int(high * 0.3))
    elif tier == TIER_VALUE:
        low, high = valuable, max(valuable + 1, trophy)
    elif tier == TIER_STAR:
        low, high = trophy, max(trophy + 1, super_g)
    else:
        low, high = super_g, max(super_g + 1, record)
    if high <= low:
        high = low + 1
    return low, high


def _length_for(weight_kg: float, conf: dict) -> float:
    length = conf["length_coef"] * (max(1e-6, weight_kg) ** (1.0 / 3.0))
    return max(conf["length_min_m"], min(conf["length_max_m"], length))


def _stamina_for(weight_g: int, conf: dict) -> float:
    """体力（`lcejaaenejf`）：显示重量每大 10 倍加一档，越大越耐跑。"""
    spec = conf["stamina"]
    ref = max(1.0, float(spec.get("ref_g") or 500.0))
    gain = float(spec.get("gain") or 0.0)
    base = float(spec.get("base") or 1.5)
    return base * (1.0 + gain * math.log10(max(1.0, weight_g / ref)))


def pick(place: str | None, rng=random,
         userid: int | None = None,
         bonus: dict | None = None, context: dict | None = None) -> dict | None:
    """抽一条鱼，返回与 ``bitefish.load_config`` 兼容的 cfg。

    未配置/已禁用返回 None，调用方保持原有逻辑（``bite_fish.json``）。
    ``userid`` 非空且开了发鱼保底时，命中的节点会强制档位与鱼种池
    （保底计数本身不在这里推进，见 :func:`pity_bump`）。

    ``bonus`` 是 ``rf4state.skills.fishing_skill_bonus`` 的返回值（浮钓/
    路亚/水底/海洋四个钓法大类，只在对应竿型上有值）：星鱼率、稀有鱼种
    权重、体型、渔获量、鱼力量与抛投距离都按它缩放。不沾任何钓法大类的
    钓组传 None，行为和以前完全一致。
    """
    conf = load_config(place)
    if conf is None:
        return None
    # 鱼种池由 baitplan 决定：当前钩上的饵（鱼饵 / 底钓味型 / 拟饵小系列）
    # 加上水层、海图水深与作动方式 → 该图能咬钩的鱼种；权重来自
    # 「鱼类概率.xlsx」的目标占比×总咬口倍率。
    rare_mult = float(bonus.get("rare_weight_mult") or 1.0) if bonus else 1.0
    if context is not None and rare_mult > 1.0:
        policy = baitplan.pick(
            place, context, userid, rng,
            weight_transform=lambda weights: _boost_rare_pool(weights, place, rare_mult))
    else:
        # 无加成时保留原来的抽样次数和随机种子序列。
        policy = (baitplan.pick(place, context, userid, rng)
                  if context is not None else None)
    if policy is not None and not policy.get("species"):
        return {"bait_blocked": True,
                "wait_depth": bool(policy.get("wait_depth")),
                "wait_action": bool(policy.get("wait_action")),
                # 路亚等待的状态类型（moving/action/any）：handlers 挂起后
                # 按它判断 14/7 的新状态是否满足，满足就补发 14/14。
                "lure_need": policy.get("lure_need"),
                # 海图空池不是「这一杆没鱼」：玩家换水层/换作动后要重判。
                "observe": bool(policy.get("observe")),
                "reason": policy.get("reason", "empty bite")}
    plan = pity_plan(userid)
    if policy is not None:
        pool = {sid: float(w) for sid, w in (policy.get("weights") or {}).items()
                if float(w) > 0}
    else:
        # 离线模拟 / 没有钓组上下文：配置里显式写了 species_weights 就按它
        # 抽（测试和调试需要固定鱼种），否则整张图按概率表抽。
        pool = (dict(conf.get("species_weights") or {})
                or baitplan.place_weights(place))
    if bonus and policy is None:
        # 有钓组的路径已在 baitplan 抽鱼之前加权，不能重复乘一次。
        pool = _boost_rare_pool(pool, place, rare_mult)
    if plan is not None:
        # 发鱼保底只会在「当前这张图的鱼种池」里挑稀有/非稀有，绝不扩池；
        # 池里没有对应稀有度的鱼时退化为普通随机，保底计数照常推进。
        filtered = _filter_pool(pool, place, pity_config()["rare_rarities"],
                                plan["rare_only"])
        if filtered:
            if set(filtered) != set(pool):
                pool = filtered
                if policy is not None:
                    species = _weighted_choice(pool, rng) or policy["species"]
                    if species != policy["species"]:
                        policy = baitplan.reroll(policy, species, rng)
        else:
            # 该图（或当前饵池）没有稀有鱼种：不能扩池，但保底节点仍然
            # 有效——按原池抽一条普通鱼种，强制成星鱼/蓝冠档。
            log.info("发鱼保底：池里没有%s鱼种，仍按保底档位出鱼",
                     "稀有" if plan["rare_only"] else "非稀有")
    species = policy["species"] if policy is not None else _weighted_choice(pool, rng)
    if not species:
        log.warning("随机发鱼：%s 的鱼种池为空", place)
        return None
    row = _threshold_row(place, species)
    if row is None:
        log.warning("随机发鱼：%s/%s 没有体重阈值，跳过", place, species)
        return None
    if not row.get("trophy_g"):
        log.warning("随机发鱼：%s/%s 星鱼体重为 0，跳过", place, species)
        return None

    star_bonus = float(bonus.get("star_bonus") or 0.0) if bonus else 0.0
    blue_bonus = 0.0
    if policy is not None:
        # 蹲星饵：只对「确实是蹲星饵咬中的那条鱼」加星/蓝概率。
        star_bonus += float(policy.get("star_bonus") or 0.0)
        blue_bonus = float(policy.get("blue_bonus") or 0.0)
    tier = (plan["tier"] if plan is not None
            else _pick_tier(conf["rarity"], rng, star_bonus, blue_bonus))
    # 调试模式（data/namedfish_rules.json 的 mode）：
    #   all_super = 全蓝模式，每次咬钩都出蓝冠；
    #   named     = 明星模式，先保证蓝冠，再由 handlers 强制替换成明星居民。
    # 只读规则文件、不访问数据库，所以纯战斗/离线模拟用例也能安全调用。
    try:
        from rf4server import namedfish as _named_state
        forced = _named_state.debug_tier()
    except Exception:  # noqa: BLE001 - 调试开关坏了不能影响发鱼
        forced = None
    if forced is not None:
        tier = forced
    low, high = _weight_range(tier, row, conf["under_min_ratio"])
    weight_g = max(1, int(round(rng.uniform(low, high))))
    if bonus:
        # 「鱼的体型 +0.001 / 0.1% 进度」与渔获量子技能都放大体重；
        # 长度仍然按重量公式算（立方根，涨幅约为体重的 1/3）。
        weight_g = max(1, int(round(
            weight_g * float(bonus.get("size_mult") or 1.0)
            * float(bonus.get("catch_mult") or 1.0))))
    # 饵型兜底（2026-11-15 用户口径）：不是对口饵咬的，只惩罚体重——
    # 路亚大系列/底钓味型 ×0.9，海钓形式 ×0.8。显示体重、物理重量、体力
    # 与力量都按惩罚后的体重算，鱼确实更小。
    penalty = (float(policy.get("weight_penalty") or 1.0)
               if policy is not None else 1.0)
    if penalty != 1.0:
        weight_g = max(1, int(round(weight_g * penalty)))
    length_m = _length_for(weight_g / 1000.0, conf)

    physical_g = weight_g
    # Legacy client strength/stamina budget, not instantaneous line tension.
    # Display and physical mass remain equal; neither is capped here.
    strength_base = (weight_g if conf["strength_from"] == "display"
                     else physical_g)
    ratio = conf["strength_ratio"]
    if isinstance(ratio, tuple):
        ratio = rng.uniform(ratio[0], ratio[1])
    behaviour = {
        "odbiihjlfop": float(strength_base) * float(ratio),
        "ehankclajep": max(0.5, min(float(conf["swim_max"]),
                                    length_m * float(conf["swim_per_m"]))),
        "hlmajchojod": float(conf["freq"]),
        "lcejaaenejf": _stamina_for(weight_g, conf),
    }
    # 合并顺序：自动值 → 内置基线（obephhmklbi 等）→ 档位随机 → 显式配置。
    behaviour.update({k: float(v) for k, v in conf["behaviour"].items()})
    # 按体重档位随机行为参数：小鱼安静、巨物狂暴，同档每条鱼也略有差异。
    # 只覆盖 6 个行为字段；力量（odbiihjlfop）和体力（lcejaaenejf）仍按
    # 重量算。显式 `behaviour` 配置最后合并，仍然最优先（想全局锁定某个
    # 值时写在那里，比如调试时固定冲刺强度）。
    size_tier = size_tier_for(weight_g, conf["size_tiers"])
    if size_tier is not None:
        behaviour.update(roll_tier_behaviour(size_tier, rng))
        if "ehankclajep" in behaviour:
            # 档位里写的是绝对值（米），同样要受 swim_max 钳位，防止
            # 超大鱼的游动幅度把鱼拉出水面。
            behaviour["ehankclajep"] = max(
                0.5, min(float(conf["swim_max"]),
                         float(behaviour["ehankclajep"])))
    behaviour.update({k: float(v)
                      for k, v in conf["behaviour_override"].items()})
    if bonus:
        # Legacy controllability skill reduces the native stamina budget.
        control = float(bonus.get("strength_mult") or 1.0)
        behaviour["odbiihjlfop"] = float(
            behaviour.get("odbiihjlfop") or 0.0) * control

    fight_plan = None
    if conf.get("fight_balance"):
        fight_plan = fishfight.plan(
            species, weight_g,
            strength_mult=float(bonus.get("strength_mult") or 1.0) if bonus else 1.0)
        if fight_plan is not None:
            # Authoritative for managed fields when enabled. Build from the
            # actual fish, not the already skill-adjusted legacy budget above.
            behaviour.update(fight_plan["native_behaviour"])

    # 2026-11-14 用户要求全部鱼统一官服口径（对齐开源项目
    # rf4_server_simulator，MIT）：f5 体力池与 f6 抗疲劳系数以官服
    # 14/14 样本为准，`fish_fight.json` 的设计目标峰值不再压低体力池。
    # 旧实现里 103kg 剑鱼只有 0.69×体重，官服实测每克约 2.4（海钓鱼
    # 更高），鱼很快“没劲”，表现为不怎么出线。
    # 控制力技能（strength_mult）仍作用在体力池上一次：技能是私服特性，
    # 官服口径只决定基础值。
    control = (float(bonus.get("strength_mult") or 1.0) if bonus else 1.0)
    behaviour["odbiihjlfop"] = (fishstamina.stamina_pool(
        species, weight_g, fishstamina.max_weight_kg(species)) * control)
    behaviour["oeflihacoij"] = fishstamina.initial_stamina_ratio(
        species, weight_g)

    cfg = {
        "species": species,
        "weight_g": weight_g,
        "length_m": length_m,
        # 模型档跟随结算档：以前固定 1（small），所有鱼在水里都是幼鱼
        # 外形，上鱼界面却是按重量算的大鱼——用户反馈「模型和结算对不上」。
        "fish_size": int(conf["bite_fish_size"] or tier),
        "catch_fish_size": tier,
        # Species labels come only from the original fish catalog, never bait tiers.
        "catch_rarity": market.rarity_code(place, species),
        "replace_species": TEMPLATE_SPECIES,
        "sync_progress": True,
        "distance_m": conf["distance_m"],
        "bait_offset_m": conf["bait_offset_m"],
        "rig_factor": conf["rig_factor"],
        "strength_scale": False,         # native budget is already in behaviour
        "raw_sample": False,
        "guid_probe": False,
        "hook_strength_kg": None,
        "behaviour_scale": 0.0,   # preserve native stage table; scalars follow behaviour
        "behaviour": behaviour,
        "fight_plan": fight_plan,       # server metadata; never serialized as a DTO field
        "size_tier": (size_tier or {}).get("name"),
        "physical_weight_g": physical_g,
        "valuable_g": int(row.get("valuable_g") or 0),
        "trophy_g": int(row.get("trophy_g") or 0),
        "super_g": int(row.get("super_g") or 0),
        "record_g": int(row.get("record_g") or 0),
        # 以下只用于日志/调试，不进 DTO
        "randomized": True,
        "tier": tier,
        "tier_name": TIER_NAMES[tier],
        "name_cn": row.get("name_cn") or "",
        "weight_range_g": (low, high),
        "pity": plan,                    # 命中的保底节点（None = 普通随机）
        "pity_forced": plan is not None,
        "bait_policy": ({"place": place,
                         "mode": policy.get("mode"),
                         "caught_bait": (policy.get("caught_food") or {}).get("id"),
                         "hook_guid": (policy.get("caught_food") or {}).get("hook_guid"),
                         # 咬钩点（海钓多饵钓组）：鱼咬中的那枚饵的 guid/槽位
                         # 与所属辅助钩串（arm）。上鱼磨损只用这一组里的
                         # 软饵与配件扣耐久，其它挂饵位置不磨损。
                         "food_guid": (policy.get("caught_food") or {}).get("guid"),
                         "food_slot": (policy.get("caught_food") or {}).get("slot"),
                         "food_arm": (policy.get("caught_food") or {}).get("arm"),
                         "hook_slot": (policy.get("caught_food") or {}).get("hook_slot"),
                         "equipment": baitplan.fingerprint(context),
                         "star_bait": bool(policy.get("on_star_bait")),
                         "star_bait_active": bool(policy.get("star_bait_active")),
                         "star_bonus": float(policy.get("star_bonus") or 0.0),
                         "blue_bonus": float(policy.get("blue_bonus") or 0.0),
                         # 饵型兜底：咬钩的不是该鱼本批对口饵，而是同大系列
                         # / 同味型颜色 / 同海钓形式；体重已按 penalty 打折。
                         "fallback": bool(policy.get("fallback")),
                         "fallback_kind": policy.get("fallback_kind"),
                         "fallback_value": policy.get("fallback_value"),
                         "weight_penalty": float(policy.get("weight_penalty") or 1.0),
                         # 对口池补池：这条鱼是按大系列 / 同鱼饵 / 同味型补进
                         # 池子的（不是这枚饵本批的对口鱼），权重仍取概率表；
                         # 不吃兜底惩罚。
                         "supplement": (policy.get("supplemented") or {}).get(species),
                         # 蹲星饵：handlers 用绝对秒数把 14/14 推后到约 30 口/小时。
                         "bite_delay_s": float(policy.get("bite_delay_s") or 0.0),
                         "bite_delay_multiplier": 1.0,
                         "bait_ids": [food["id"] for food in context.get("foods", [])]}
                        if policy is not None else None),
        # 浮子钓鱼加成（非浮钓钓组为 None）：体重/长度已按它放大，这里
        # 保留明细给 14/14 的抛投距离（cast_mult）与日志用。
        "float_bonus": bonus,
        "cast_mult": float(bonus.get("cast_mult") or 1.0) if bonus else 1.0,
    }
    return cfg


def describe(cfg: dict | None) -> str:
    """日志用的一句话摘要（含档位与物理重量）。"""
    if not cfg:
        return "未启用"
    if not cfg.get("randomized"):
        return "%s %.3fkg(物理%.3fkg) %.2fm" % (
            cfg.get("species"), cfg.get("weight_g", 0) / 1000.0,
            cfg.get("physical_weight_g", 0) / 1000.0,
            cfg.get("length_m", 0.0))
    low, high = cfg.get("weight_range_g") or (0, 0)
    pity = cfg.get("pity") or {}
    pity_note = ("（保底第%d条%s）" % (
        pity.get("number", 0),
        "稀有鱼种" if pity.get("rare_only") else "")) if pity else ""
    size_note = f" [{cfg['size_tier']}]" if cfg.get("size_tier") else ""
    fight = cfg.get("fight_plan")
    fight_note = (" 搏鱼%s/%s 目标峰值%.2fkgf 常态%.2fkgf 体力%.1f 原生预算%.0f"
                  % (fight["mode"], fight["profile"], fight["peak_kgf"],
                     fight["steady_kgf"], fight["stamina_points"],
                     fight["client_strength_budget"])) if fight else ""
    bonus = cfg.get("float_bonus") or {}
    float_note = ""
    if bonus:
        float_note = (" 浮钓进度%.1f%%(体型×%.2f 星率+%.1f%% 稀有鱼种×%.2f)"
                      % (float(bonus.get("progress") or 0.0),
                         float(bonus.get("size_mult") or 1.0),
                         float(bonus.get("star_bonus") or 0.0) * 100.0,
                         float(bonus.get("rare_weight_mult") or 1.0)))
    bait = cfg.get("bait_policy") or {}
    bait_note = ""
    if bait.get("caught_bait"):
        bait_note = " 饵=%s" % bait["caught_bait"]
        if bait.get("star_bait"):
            bait_note += "(蹲星饵)"
    return ("%s%s %.3fkg(档%d-%s%s 模型%s档 区间%.2f~%.2fkg 物理%.3fkg) "
            "%.2fm 冲刺%.1f 体力系数%.2f%s%s%s"
            % (cfg.get("name_cn") or "", cfg["species"],
               cfg["weight_g"] / 1000.0, cfg["tier"], cfg["tier_name"],
               size_note, cfg.get("fish_size", 0), low / 1000.0, high / 1000.0,
               cfg["physical_weight_g"] / 1000.0, cfg["length_m"],
               cfg["behaviour"].get("hdbmdboaecp", 0.0),
               cfg["behaviour"].get("lcejaaenejf", 0.0), pity_note,
               float_note, bait_note)) + fight_note


def simulate(place: str | None, count: int = 1000,
             rng=random) -> dict:
    """离线抽 ``count`` 条，返回统计（给 ``?bite_sim=`` 与单测用）。"""
    conf = load_config(place)
    if conf is None:
        return {"ok": False, "error": "地图未配置或未启用"}
    tiers = {tier: 0 for tier in TIER_NAMES}
    species: dict[str, int] = {}
    samples: list[dict] = []
    for _ in range(max(1, int(count))):
        cfg = pick(place, rng)
        if cfg is None:
            return {"ok": False, "error": "抽鱼失败"}
        tiers[cfg["tier"]] += 1
        species[cfg["species"]] = species.get(cfg["species"], 0) + 1
        if len(samples) < 12:
            samples.append({
                "species": cfg["species"],
                "name_cn": cfg["name_cn"],
                "tier": cfg["tier"],
                "tier_name": cfg["tier_name"],
                "weight_g": cfg["weight_g"],
                "length_m": round(cfg["length_m"], 3),
                "physical_g": cfg["physical_weight_g"],
                "size_tier": cfg.get("size_tier"),
                "stamina": round(cfg["behaviour"]["lcejaaenejf"], 2),
                "fight_plan": cfg.get("fight_plan"),
            })
    total = sum(tiers.values()) or 1
    return {
        "ok": True,
        "place": place,
        "count": total,
        "tiers": {TIER_NAMES[k]: round(v * 100.0 / total, 2)
                  for k, v in tiers.items()},
        "species": dict(sorted(species.items(),
                               key=lambda kv: -kv[1])),
        "samples": samples,
    }
