# -*- coding: utf-8 -*-
"""按「饵盘」发鱼：7 天一批的鱼饵分配 + 运行时咬钩策略。

设计口径（用户 2026-11-14 确认）：

* 静态候选池来自 ``data/bait_catalog.json``（由
  ``tools/build_bait_catalog.py`` 从 ``data/F_DATA`` 的 Excel 编译）；
* 每 7 天（北京时间周一 00:00 换批）给每个鱼种随机分配
  「3 个鱼饵 + 2 个 zig/pop/颗粒/人造玉米味型/颜色 + 路亚小系列」，
  并从鱼饵/味型里挑 1 个具体物品作为**蹲星饵**；
* 批结果写 ``data/F_DATA/bait_plan.json``，同时导出查询表格；
* 路亚没有钓深限制；手竿看浮漂深度设置，水底看 14/7 的真实水深；
* 海图看水深区间与 14/7 的钓组作动位掩码（底层运动/抽停）。

运行时不依赖 Excel/openpyxl；只有导出 xlsx 时才会尝试导入。
"""
from __future__ import annotations

import collections
import datetime
import hashlib
import json
import logging
import math
import os
import random
import threading
import time

log = logging.getLogger("realtime")

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(SERVER_ROOT, "data")
F_DATA = os.path.join(DATA_DIR, "F_DATA")
CATALOG_PATH = os.path.join(DATA_DIR, "bait_catalog.json")
PLAN_PATH = os.path.join(F_DATA, "bait_plan.json")
TABLE_PATH = os.path.join(F_DATA, "鱼饵查询表.xlsx")

# 北京时间（无夏令时）。7 天批次按北京时间周一 00:00 切。
TZ = datetime.timezone(datetime.timedelta(hours=8))

# 每条鱼抽多少个。
BAITS_PER_FISH = 3
FLAVOURS_PER_FISH = 2

# 蹲星饵：目标「现实 1 小时约 30 口」＝ 每口约 120 秒。客户端收到
# 14/14 后还要 6~32 秒（均值约 19s）才发咬钩状态，提竿/搏鱼/再抛约
# 15 秒，所以服务端把「抛竿到推 14/14」拉到 30~90 秒随机（2026-11-16
# 用户口径：由固定 90 秒改为区间随机）。**只对「蹲星鱼」生效**：抽中的
# 鱼正好咬中它自己的蹲星饵时才延迟，其他鱼（含饵型兜底咬口）快速推。
STAR_BAIT_DELAY_MIN_S = 30.0
STAR_BAIT_DELAY_MAX_S = 90.0
# 2026-11-14 实机反馈：+1% 星/蓝太夸张，改为千分之一。
STAR_BAIT_STAR_BONUS = 0.001
STAR_BAIT_BLUE_BONUS = 0.001

# 兜底咬口（不是对口饵）的额外延迟已于 2026-11-16 取消（用户口径：
# 「蹲星饵只对蹲星的鱼生效延迟，其他鱼快速推」），这里保留常量名给
# 历史文档/工具引用，实际不再使用。
FALLBACK_BITE_DELAY_MIN_S = 0.0
FALLBACK_BITE_DELAY_MAX_S = 0.0

# 概率表里没有的鱼（概率外）给多少权重：表内中位数 × 该系数。
PROBABILITY_OUT_FACTOR = 0.5

# 对口鱼加成（用户 2026-11-16 口径）：本批真正对口这枚饵的鱼，概率表权重
# 再 **×70**；补池进来的鱼（同大系列/同鱼饵/同味型，不是本批对口）保持
# 原权重。效果是「对口饵明显占优」，但不会出现池里只有一条鱼时锁死 100%。
# 2026-11-16 追加口径：对口鱼 ≥2 条时同样补池并 ×70（不再只在单鱼池生效）。
DIRECT_BAIT_WEIGHT_BONUS = 70.0

# 水深/浮漂深度缺失时用的宽容默认值（不能因为没收到 17/12 / 14/7 就完全没鱼）。
UNKNOWN_BOBBER_DEPTH_M = 3.0
UNKNOWN_WATER_DEPTH_M = 10.0

# 14/7 的 lanebkckgpi 位（见 data/rig_animations.json）。
ANIM_LITTLE_JERK = 65536
ANIM_MEDIUM_JERK = 131072
ANIM_BOTTOM_MOTION = 4194304
# Jig梯阶（JigStep，0x80）：海图的阶梯式收线手法。用户口径
# （2026-11-14）：这个状态同样会发鱼，按“有作动”处理——和抽停一样，
# 满足非底层运动鱼「需要作动才咬钩」的条件，不能当无动作挂起。
ANIM_JIG_STEP = 128
# 「有作动」= 抽停类（轻微/强烈/Jig梯阶）。三个位客户端可以同时置位，
# 一律按位判断，不能用等于。
ANIM_ACTIONS = ANIM_LITTLE_JERK | ANIM_MEDIUM_JERK | ANIM_JIG_STEP

# 海图无有效作动时，85% 的杆次空口，其余 15% 可按饵和水层选鱼。
SEA_NO_ACTION_CHANCE = 0.15

# ---------------------------------------------------------------------------
# 淡水路亚作动（14/7 的 lanebkckgpi，与海图共用 fhiclnhgoge 位表）
# ---------------------------------------------------------------------------
# 2026-11-16 抓包实测（level_019_american_pond，1.5m 浅水，普通路亚）：
#   0x0 静止、0x400 收线、0x4400 拖钓+收线、0x420/0x520 收线+激溅、
#   0x20 激溅、0x100 犬步、0x200 悬挂、0x800 到底、0x80000 下沉。
# 用户口径：
#   * 所有路亚：饵位移（拖钓或轮子收线）就会上鱼；
#   * 旋转亮片 / 复合亮片：只要饵移动就上鱼（拖钓或轮子收线）；
#   * 其他路亚饵：打状态（抽/搐/犬步等）或饵移动都上鱼；
#   * 维基虫：任何主动状态都上鱼；
#   * 以上没有对应状态时，只有 20% 的杆次仍会出鱼（仅「其他路亚饵」）。
ANIM_RETRIEVAL = 1024 | 32768        # 轮子收线（UniformMotion）
ANIM_TROLLING = 16384                # 拖钓
ANIM_BOTTOM_MOVING = 8192            # 在水底动
ANIM_STREAM_MOVING = 64              # 顺水漂流
# 海图只认抽停、Jig 梯阶和底层运动。单纯拖钓沿用本杆无作动签。
ANIM_SEA_ACTION = ANIM_ACTIONS | ANIM_BOTTOM_MOTION
# 「饵在移动」：收线 / 拖钓 / Jig梯阶 / 水底移动 / 顺水漂流。
ANIM_LURE_MOVING = (ANIM_RETRIEVAL | ANIM_TROLLING | ANIM_BOTTOM_MOVING
                    | ANIM_STREAM_MOVING | ANIM_JIG_STEP)
# 「打状态」：抽/搐/犬步/StopAndGo/Hanging/激溅等玩家主动抽竿动作。
ANIM_LURE_ACTION = (1 | 4 | 16 | 32 | 256
                    | ANIM_JIG_STEP | ANIM_LITTLE_JERK | ANIM_MEDIUM_JERK)
# 被动状态：自然下沉/上升/贴底/悬挂/触底，不算玩家打出来的状态。
ANIM_LURE_PASSIVE = 8 | 512 | 2048 | 4096 | 262144 | 524288 | 2097152
# 「任何状态」= 移动 + 动作 + 加速收线（0x2 SpeedUp）。
ANIM_LURE_ANY = ANIM_LURE_MOVING | ANIM_LURE_ACTION | 2

# 路亚状态规则（``data/lure_state.json``，进程内按 mtime 热加载）：
#   groups：饵盘大系列 → 要求的状态；default_need 是未列出大系列的默认值。
#   no_state_chance：没有满足状态时，每杆允许直接出鱼的比例（用户口径 20%）。
#   min_delay_s：抛竿后最短等待（用户口径 1~3 秒内不会上鱼）。
#   distance_delay_s：路亚动作满足后按抛竿距离换算的等待（用户口径：
#     扔得越远等得越久，最近 3 秒、最远 15 秒；距离未知取中点）。
#   trolling_delay_s：拖钓（船钓）的固定随机区间，用户口径保持 10~25 秒。
#   sea_bite_delay_s：海钓动作满足后的随机等待（用户口径 5~15 秒）。
#   memory_s：14/7 每秒一包，抽竿动作可能只出现在一包，判定时向后记忆的秒数。
LURE_STATE_PATH = os.path.join(DATA_DIR, "lure_state.json")
# 海钓快发鱼种（用户 2026-11-17 口径）：大西洋鲱 / 大西洋鲭 / 沙丁鱼 /
# 竹刀鱼这四种小鱼，只要玩家做出状态就直接推 14/14，不吃
# ``sea_bite_delay_s`` 的 5~15 秒等待，蹲星饵的 30~90 秒延迟也一并跳过。
SEA_FAST_SPECIES = ("atl_herring", "makrel", "sardina_p", "s_saurus")
DEFAULT_LURE_STATE = {
    "enabled": True,
    "no_state_chance": 0.2,
    # 20% 无状态出鱼只适用于「其他路亚饵」（default_need=active）。
    # 旋转/复合亮片必须移动、维基虫必须有状态（用户口径只对其它饵给了 20%）。
    "no_state_needs": ("active",),
    "min_delay_s": (1.0, 3.0),
    # 路亚动作/移动状态满足后到真正推 14/14 的等待（用户 2026-11-16 口径）：
    # 按抛竿距离线性换算，10 米内 3 秒、100 米及以上 15 秒，中间等比。
    # 拖钓（船钓）不按距离，固定 10~25 秒；海钓固定随机 5~15 秒。
    # 以前状态一满足 0.3 秒就补发，表现为「玩家一收线/抽竿鱼就立刻出现」。
    "distance_delay_s": {
        "near_m": 10.0,
        "far_m": 100.0,
        "near_s": 3.0,
        "far_s": 15.0,
    },
    "trolling_delay_s": (10.0, 25.0),
    "sea_bite_delay_s": (5.0, 15.0),
    "sea_fast_species": SEA_FAST_SPECIES,
    "memory_s": 5.0,
    # active = 移动或打状态。所有路亚都能拖钓，饵位移就出鱼；其他饵
    # 额外认打状态。旋转/复合亮片仍必须移动，维基虫任何主动状态。
    "default_need": "active",
    "groups": {
        "旋转亮片": "moving",
        "复合亮片": "moving",
        "维基虫": "any",
    },
}
LURE_NEEDS = ("moving", "action", "active", "any")

# 海图最浅的鱼层是 5 米（鲱鱼/竹刀鱼 5-40）。饵还在 0~5 米下沉时
# 不做判定（空池会继续挂起），到 5 米以下才按当前饵深判。
SEA_MIN_FISH_DEPTH = 5.0

# 饵型兜底（2026-11-15 用户口径）：对口饵（鱼饵名 / 路亚小系列 / 底钓
# 味型/颜色）之外，再按更大的分类兜一次；兜底咬口只惩罚体重，权重仍按
# 「鱼类概率.xlsx」的目标占比×总咬口倍率，和对口鱼一起归一化抽取。
#   * 路亚：拟饵的大系列（复合亮片/硬饵/软饵/亮片…），体重 ×0.9；
#   * 底钓：zig/pop/颗粒/人造玉米的味型/颜色（只能从饵盘里有这些味型
#     数据的鱼里抽），体重 ×0.9；
#   * 海钓：海钓拟饵的形式（柳叶亮片/八爪鱼/软饵…），体重 ×0.8。
# 普通鱼饵（蚯蚓/红虫/玉米粒等）不参与兜底——用户明确「鱼饵不用」。
FALLBACK_PENALTY_LURE = 0.9
FALLBACK_PENALTY_FLOOR = 0.9
FALLBACK_PENALTY_SEA = 0.8

# 钓组类型 → 钓法。沿用旧 baitrules 的分组（客户端 rig 类型 1~58）。
_FLOAT_RIGS = frozenset({1, 2, 3, 4, 21, 30, 31, 33})
_BOTTOM_RIGS = frozenset({12, 13, 14, 15, 16, 17, 18, 24, 25, 26, 27, 28, 29,
                          32, 34})

_cache: dict[str, tuple] = {}
_lock = threading.RLock()


def style(rig_type: int) -> str:
    """钓组类型 → 手竿 / 水底 / 路亚 / 海图。"""
    rig = int(rig_type or 0)
    if rig >= 50:
        return "海图"
    if rig in _FLOAT_RIGS:
        return "手竿"
    if rig in _BOTTOM_RIGS:
        return "水底"
    return "路亚"


def _load_json(path: str):
    """按 mtime 缓存读取 JSON；缺失/损坏返回 None。"""
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return None
    hit = _cache.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        log.exception("读取 %s 失败", path)
        return None
    _cache[path] = (stamp, data)
    return data


def catalog() -> dict:
    return _load_json(CATALOG_PATH) or {}


def _range_pair(value, default) -> tuple[float, float]:
    """把 ``[lo, hi]`` 解析成 ``(lo, hi)``（自动排序、钳到非负）。

    配置文件写坏（缺元素/非数字）时整对回落 ``default``，不能让发鱼
    链路因为一个延迟配置断掉。
    """
    try:
        lo, hi = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return default
    return (max(0.0, min(lo, hi)), max(0.0, max(lo, hi)))


def _distance_spec(raw, default: dict) -> dict:
    """解析 ``distance_delay_s``（近/远距离与对应秒数），非法时整组回落。"""
    if not isinstance(raw, dict):
        return dict(default)
    out = dict(default)
    for key in ("near_m", "far_m", "near_s", "far_s"):
        try:
            out[key] = float(raw.get(key, default[key]))
        except (TypeError, ValueError):
            return dict(default)
    if (out["far_m"] <= out["near_m"] or out["near_s"] < 0.0
            or out["far_s"] < out["near_s"]):
        return dict(default)
    return out


def distance_delay(meters, conf: dict | None = None) -> float:
    """路亚抛竿距离 → 咬钩等待秒数（用户 2026-11-16 口径）。

    越远等得越久：``near_m`` 及以内 = ``near_s``，``far_m`` 及以上 =
    ``far_s``，中间线性插值。距离取不到（14/2 解析失败）时取两端的
    中点，保证仍有等待、不会退回「立刻出鱼」。
    """
    conf = conf if conf is not None else lure_config()
    spec = conf["distance_delay_s"]
    try:
        value = float(meters)
    except (TypeError, ValueError):
        value = None
    if value is None or not math.isfinite(value):
        return (spec["near_s"] + spec["far_s"]) / 2.0
    if value <= spec["near_m"]:
        return spec["near_s"]
    if value >= spec["far_m"]:
        return spec["far_s"]
    ratio = (value - spec["near_m"]) / (spec["far_m"] - spec["near_m"])
    return spec["near_s"] + (spec["far_s"] - spec["near_s"]) * ratio


def lure_config() -> dict:
    """路亚状态规则（``data/lure_state.json``，热加载；缺文件用内置默认）。

    文件只写要覆盖的键即可，未写的键沿用 :data:`DEFAULT_LURE_STATE`。
    写坏的组名/状态名逐项跳过，不能让发鱼链路因为配置错误断掉。
    """
    raw = _load_json(LURE_STATE_PATH)
    if not isinstance(raw, dict):
        raw = {}
    conf = {}
    conf["enabled"] = bool(raw.get("enabled", DEFAULT_LURE_STATE["enabled"]))
    try:
        conf["no_state_chance"] = max(
            0.0, min(1.0, float(raw.get("no_state_chance",
                                        DEFAULT_LURE_STATE["no_state_chance"]))))
    except (TypeError, ValueError):
        conf["no_state_chance"] = DEFAULT_LURE_STATE["no_state_chance"]
    try:
        conf["memory_s"] = max(
            0.0, float(raw.get("memory_s", DEFAULT_LURE_STATE["memory_s"])))
    except (TypeError, ValueError):
        conf["memory_s"] = DEFAULT_LURE_STATE["memory_s"]
    delay = raw.get("min_delay_s") or DEFAULT_LURE_STATE["min_delay_s"]
    conf["min_delay_s"] = _range_pair(delay, DEFAULT_LURE_STATE["min_delay_s"])
    # 路亚按抛距换算延迟；拖钓与海钓保持独立区间（用户口径）。
    conf["distance_delay_s"] = _distance_spec(
        raw.get("distance_delay_s"),
        DEFAULT_LURE_STATE["distance_delay_s"])
    conf["trolling_delay_s"] = _range_pair(
        raw.get("trolling_delay_s") or DEFAULT_LURE_STATE["trolling_delay_s"],
        DEFAULT_LURE_STATE["trolling_delay_s"])
    conf["sea_bite_delay_s"] = _range_pair(
        raw.get("sea_bite_delay_s") or DEFAULT_LURE_STATE["sea_bite_delay_s"],
        DEFAULT_LURE_STATE["sea_bite_delay_s"])
    # 海钓快发鱼种：写成空数组表示关闭快发（全部按 sea_bite_delay_s 等）。
    fast = raw.get("sea_fast_species")
    if fast is None:
        fast = DEFAULT_LURE_STATE["sea_fast_species"]
    elif isinstance(fast, str):
        fast = [fast]
    if not isinstance(fast, (list, tuple)):
        fast = DEFAULT_LURE_STATE["sea_fast_species"]
    conf["sea_fast_species"] = tuple(
        str(item).strip() for item in fast if str(item).strip())
    need = str(raw.get("default_need")
               or DEFAULT_LURE_STATE["default_need"]).lower()
    conf["default_need"] = need if need in LURE_NEEDS else "active"
    groups = dict(DEFAULT_LURE_STATE["groups"])
    for name, value in (raw.get("groups") or {}).items():
        value = str(value or "").lower()
        if value in LURE_NEEDS:
            groups[str(name)] = value
    conf["groups"] = groups
    needs = raw.get("no_state_needs")
    if not isinstance(needs, (list, tuple)):
        needs = DEFAULT_LURE_STATE["no_state_needs"]
    conf["no_state_needs"] = tuple(
        str(item).lower() for item in needs if str(item).lower() in LURE_NEEDS)
    return conf


def sea_fast_species(species, conf: dict | None = None) -> bool:
    """该鱼种是否「海钓快发」：有状态就直接推 14/14，不吃海钓延迟。"""
    name = str(species or "").strip()
    if not name:
        return False
    conf = conf if conf is not None else lure_config()
    return name in conf.get("sea_fast_species", SEA_FAST_SPECIES)


def lure_need(context, cat: dict | None = None) -> str | None:
    """这条路亚钓组要求什么状态：``moving`` / ``action`` / ``any``。

    返回 None 表示不做状态限制（非路亚钓组、路亚钓组挂的是真饵/鱼饵、
    规则关闭、或取不到主饵大系列时按配置的 default_need 处理）。只有
    ``cls == 17``（拟饵）参与判定——路亚钩上挂真饵时不套用拟饵规则。
    """
    conf = lure_config()
    if not conf["enabled"] or not context:
        return None
    try:
        rig = int(context.get("rig_type") or 0)
    except (TypeError, ValueError):
        return None
    if style(rig) != "路亚":
        return None
    food = context.get("main") or next(iter(context.get("foods") or []), None)
    if not food or int(food.get("cls") or 0) != 17:
        return None
    cat = cat if cat is not None else catalog()
    item = (cat.get("lure_items") or {}).get(food.get("id")) or {}
    group = item.get("group")
    return conf["groups"].get(group, conf["default_need"])


def lure_state_ok(need: str | None, mask) -> bool:
    """14/7 作动位是否满足某条状态要求。``need`` 为 None 时恒真。

    ``active`` 与 ``any`` 都认「移动 + 打状态」，区别只在 20% 无状态签由
    哪一类享受（配置层区分），判定本身相同。
    """
    if not need:
        return True
    try:
        value = int(mask or 0)
    except (TypeError, ValueError):
        value = 0
    if need == "moving":
        return bool(value & ANIM_LURE_MOVING)
    if need == "action":
        return bool(value & ANIM_LURE_ACTION)
    return bool(value & ANIM_LURE_ANY)


def period_for(now: float | None = None) -> dict:
    """取 ``now`` 所在批次的起止时间（北京时间周一 00:00 ~ 下周一 00:00）。"""
    moment = (datetime.datetime.fromtimestamp(now, TZ) if now is not None
              else datetime.datetime.now(TZ))
    start = (moment - datetime.timedelta(days=moment.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    end = start + datetime.timedelta(days=7)
    year, week, _ = start.isocalendar()
    return {"start": start.isoformat(), "end": end.isoformat(),
            "key": "%04d-W%02d" % (year, week)}


def _seed_for(period: dict, catalog_hash: str) -> int:
    """批次随机种子：只跟「周期 + 目录内容」有关，重新编译目录不会换批。"""
    payload = ("%s|%s|bait-plan-v1" % (period["start"], catalog_hash or ""))
    return int(hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12], 16)


# --------------------------------------------------------------------------
# 批次抽样
# --------------------------------------------------------------------------

def _weighted_pick(rng, entries, used, key):
    """在候选里抽一个，尽量避开已被别的鱼用过的项。

    权重 = 1 / (1 + 使用次数)^2：同一项被抽到两次就会明显变贵，从而让
    3 个鱼饵 / 2 个味型在鱼种之间自然分散（不可能完全唯一，因为候选池
    本身是共享的）。
    """
    if not entries:
        return None
    weights = []
    for entry in entries:
        name = key(entry)
        weights.append(1.0 / ((1 + used.get(name, 0)) ** 2))
    total = sum(weights)
    if total <= 0:
        return rng.choice(entries)
    roll = rng.random() * total
    acc = 0.0
    for entry, weight in zip(entries, weights):
        acc += weight
        if roll <= acc:
            return entry
    return entries[-1]


def _sample_names(rng, entries, count, used, key):
    """不重复地抽 ``count`` 个候选（池子不足时全取）。"""
    pool = list(entries)
    out = []
    while pool and len(out) < count:
        entry = _weighted_pick(rng, pool, used, key)
        pool.remove(entry)
        out.append(entry)
        name = key(entry)
        used[name] = used.get(name, 0) + 1
    return out


def _prefer_sellable(entries, floor=1):
    """优先「商店能买到」的系列；可买项太少时才回退全部。"""
    sellable = [e for e in entries if (e.get("in_store") or e.get("sellable"))]
    if len(sellable) >= floor:
        return sellable
    return entries


def build_plan(cat: dict, period: dict, seed: int | None = None) -> dict:
    """按静态目录抽一批 7 天分配。纯函数，便于测试与重现。"""
    if seed is None:
        seed = _seed_for(period, str(cat.get("content_hash") or ""))
    rng = random.Random(seed)
    fish_out: dict[str, dict] = {}
    used_bait: dict[str, int] = collections.Counter()
    used_flavour: dict[str, int] = collections.Counter()
    used_lure: dict[str, int] = collections.Counter()
    used_sea: dict[str, int] = collections.Counter()

    families = cat.get("lure_families") or {}
    sea_families = cat.get("sea_families") or {}
    flavours = cat.get("flavours") or {}

    for species, info in sorted((cat.get("fish") or {}).items()):
        names = [b["name"] for b in info.get("baits") or []]
        bait_by_name = {b["name"]: b["system_ids"] for b in info.get("baits") or []}
        picked_baits = _sample_names(rng, names, BAITS_PER_FISH, used_bait,
                                     lambda name: name)
        baits = [{"name": name, "system_ids": bait_by_name[name]}
                 for name in picked_baits]

        flavour_names = [f["name"] for f in info.get("flavours") or []]
        flavour_ids = {f["name"]: f["system_ids"] for f in info.get("flavours") or []}
        picked_flavours = _sample_names(rng, flavour_names, FLAVOURS_PER_FISH,
                                        used_flavour, lambda name: name)
        flavour_out = [{"name": name, "system_ids": flavour_ids[name]}
                       for name in picked_flavours]

        lure_out = []
        if info.get("sea"):
            forms = {}
            # 海钓行：形式数量来自饵盘第 4 列（"海："整行标记）。
            for group in info.get("lure_groups") or []:
                forms[group["name"]] = int(group.get("count") or 1)
            for form, count in sorted(forms.items()):
                pool = _prefer_sellable(sea_families.get(form) or [])
                picked = _sample_names(rng, pool, count, used_sea,
                                       lambda e: e["family_id"])
                for entry in picked:
                    lure_out.append({"form": form,
                                     "group": form,
                                     "family_id": entry["family_id"],
                                     "name": entry["name"]})
        else:
            for group in info.get("lure_groups") or []:
                name = group["name"]
                count = int(group.get("count") or 1)
                pool = _prefer_sellable(families.get(name) or [])
                picked = _sample_names(rng, pool, count, used_lure,
                                       lambda e: e["family_id"])
                for entry in picked:
                    lure_out.append({"form": None,
                                     "group": name,
                                     "family_id": entry["family_id"],
                                     "name": entry["name"]})

        star_bait = None
        if not info.get("sea"):
            candidates = []
            for bait in baits:
                for sid in bait["system_ids"]:
                    candidates.append({"kind": "bait", "name": bait["name"],
                                       "system_id": sid})
            for flavour in flavour_out:
                for sid in flavour["system_ids"]:
                    candidates.append({"kind": "flavour", "name": flavour["name"],
                                       "system_id": sid})
            if candidates:
                star_bait = rng.choice(sorted(candidates,
                                              key=lambda c: (c["kind"], c["system_id"])))

        fish_out[species] = {
            "name_cn": info.get("name_cn") or "",
            "name_en": info.get("name_en") or "",
            "sea": bool(info.get("sea")),
            "water": info.get("water") or {},
            "water_raw": info.get("water_raw") or "",
            "baits": baits,
            "flavours": flavour_out,
            "lures": lure_out,
            "star_bait": star_bait,
        }

    return {
        "version": 1,
        "period": period,
        "generated_at": datetime.datetime.now(TZ).isoformat(timespec="seconds"),
        "seed": seed,
        "catalog_built_at": cat.get("built_at"),
        "catalog_content_hash": cat.get("content_hash"),
        "settings": {
            "baits_per_fish": BAITS_PER_FISH,
            "flavours_per_fish": FLAVOURS_PER_FISH,
            "star_bait_delay_min_s": STAR_BAIT_DELAY_MIN_S,
            "star_bait_delay_max_s": STAR_BAIT_DELAY_MAX_S,
            "star_bait_star_bonus": STAR_BAIT_STAR_BONUS,
            "star_bait_blue_bonus": STAR_BAIT_BLUE_BONUS,
            "probability_out_factor": PROBABILITY_OUT_FACTOR,
            "unknown_bobber_depth_m": UNKNOWN_BOBBER_DEPTH_M,
            "unknown_water_depth_m": UNKNOWN_WATER_DEPTH_M,
            "sea_no_action_chance": SEA_NO_ACTION_CHANCE,
            "fallback_penalty_lure": FALLBACK_PENALTY_LURE,
            "fallback_penalty_floor": FALLBACK_PENALTY_FLOOR,
            "fallback_penalty_sea": FALLBACK_PENALTY_SEA,
            "fallback_bite_delay_min_s": FALLBACK_BITE_DELAY_MIN_S,
            "fallback_bite_delay_max_s": FALLBACK_BITE_DELAY_MAX_S,

        },
        "fish": fish_out,
    }


# --------------------------------------------------------------------------
# 批次落盘与查询表格
# --------------------------------------------------------------------------

def write_plan(plan: dict, path: str | None = None) -> None:
    # 默认路径在调用时取模块常量，便于测试把 PLAN_PATH 指向临时文件。
    path = path or PLAN_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _fish_maps(cat: dict) -> dict[str, list[str]]:
    """鱼种 → 出现的地图中文名列表（查询表用）。"""
    out: dict[str, list[str]] = collections.defaultdict(list)
    for place, info in (cat.get("maps") or {}).items():
        for sid in info.get("fish") or []:
            out[sid].append(info.get("name_cn") or place)
    return out


def _water_text(info: dict) -> str:
    """鱼种的水层限制说明（查询表用）。"""
    water = info.get("water") or {}
    if water.get("kind") == "sea":
        text = "%g~%g 米" % (water.get("min_m", 0), water.get("max_m", 0))
        if water.get("bottom_motion"):
            text += "，需底层运动"
        return text
    if water.get("kind") == "fresh":
        return "浮钓≥%g 米 / 底钓≥%g 米" % (
            water.get("surface_m", 0), water.get("bottom_m", 0))
    return info.get("water_raw") or ""


def write_tables(plan: dict, cat: dict | None = None,
                 path: str | None = None) -> bool:
    """把批次导出成查询表格（5 个 sheet，带表头筛选与配色）。

    主入口是「查询表」：一条鱼一行，表头带筛选下拉，点下拉就能只看某个
    鱼种/类型/地图/路亚鱼/蹲星饵；最右侧的可用饵型与鱼种 ID 是辅助列，
    可用列顶部的 −/+ 按钮折叠。「按地图」按地图×鱼展开，筛选地图列即可
    分图查询；「路亚明细」「底钓味型」保留逐条明细视图。
    没有 openpyxl 时返回 False。

    默认路径在调用时取模块常量；每 7 天换批（``regenerate``）会自动重写。
    """
    path = path or TABLE_PATH
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return False
    cat = cat if cat is not None else catalog()
    maps = _fish_maps(cat)
    flavours = cat.get("flavours") or {}

    # 配色集中在这里，想换风格只改这段。
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    zebra_fill = PatternFill("solid", fgColor="EDF3FA")
    star_fill = PatternFill("solid", fgColor="FFF2CC")
    star_font = Font(bold=True, color="7F6000")
    sea_fill = PatternFill("solid", fgColor="DDEBF7")
    lure_fill = PatternFill("solid", fgColor="E2EFDA")
    band_fill = PatternFill("solid", fgColor="F7FAFD")
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    wrap = Alignment(wrap_text=True, vertical="top")

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    def add_sheet(title, header, rows, widths, freeze="A2",
                  center_cols=(), zebra=True):
        ws = wb.create_sheet(title)
        ws.append(header)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center
            cell.border = border
        ws.row_dimensions[1].height = 26
        for row in rows:
            ws.append(row)
        for index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(index)].width = width
        for row_index, row in enumerate(ws.iter_rows(min_row=2), start=2):
            for cell in row:
                cell.border = border
                cell.alignment = (
                    center if cell.column in center_cols else wrap)
                if zebra and row_index % 2 == 0:
                    cell.fill = zebra_fill
        ws.freeze_panes = freeze
        if rows:
            ws.auto_filter.ref = "A1:%s%d" % (
                get_column_letter(len(header)), ws.max_row)
        ws.sheet_view.showGridLines = False
        return ws

    fish_items = sorted((plan.get("fish") or {}).items(),
                        key=lambda kv: kv[1].get("name_cn") or kv[0])

    def bait_names(info, count=3):
        names = [b.get("name") or "" for b in info.get("baits") or []][:count]
        return names + [""] * (count - len(names))

    def lure_names(info):
        lures = info.get("lures") or []
        groups = list(dict.fromkeys(l.get("group") or "" for l in lures))
        families = list(dict.fromkeys(l.get("name") or "" for l in lures))
        return ("、".join(g for g in groups if g),
                "、".join(f for f in families if f))

    def flavour_names(info):
        entries = []
        for flavour in info.get("flavours") or []:
            name = flavour.get("name") or ""
            series = "、".join(
                (flavours.get(name) or {}).get("series") or [])
            entries.append((name, series))
        entries += [("", "")] * (2 - len(entries))
        return entries[0][0], entries[1][0], entries[0][1], entries[1][1]

    def star_names(info):
        star = info.get("star_bait") or {}
        name = star.get("name") or ""
        return (name if star.get("kind") == "bait" else "",
                name if star.get("kind") == "flavour" else "")

    # 1. 查询表：一条鱼一行，表头筛选，辅助列分组可折叠。
    rows = []
    for species, info in fish_items:
        baits = bait_names(info)
        fl1, fl2, kinds1, kinds2 = flavour_names(info)
        star_bait, star_flavour = star_names(info)
        groups_text, families_text = lure_names(info)
        rows.append([
            info.get("name_cn") or species,
            info.get("name_en") or "",
            "海图" if info.get("sea") else "淡水",
            _water_text(info),
            "是" if info.get("lures") else "否",
            "、".join(dict.fromkeys(maps.get(species) or [])),
            baits[0], baits[1], baits[2], star_bait,
            groups_text, families_text,
            fl1, fl2, star_flavour, kinds1, kinds2,
            species,
        ])
    ws = add_sheet(
        "查询表",
        ["鱼种", "英文名", "类型", "水层限制", "路亚鱼", "出现地图",
         "鱼饵1", "鱼饵2", "鱼饵3", "蹲星饵",
         "路亚大系列", "路亚小系列",
         "味型/颜色1", "味型/颜色2", "蹲星味型/颜色",
         "味型1可用饵型", "味型2可用饵型", "鱼种ID"],
        rows,
        [22, 26, 8, 22, 8, 30, 14, 14, 14, 14,
         18, 34, 13, 13, 16, 30, 30, 18],
        freeze="B2", center_cols=(3, 5))
    for row in ws.iter_rows(min_row=2):
        if row[2].value == "海图":
            row[2].fill = sea_fill
        if row[4].value == "是":
            row[4].fill = lure_fill
        for index in (9, 14):
            if row[index].value:
                row[index].fill = star_fill
                row[index].font = star_font
    # 辅助列（味型1/2可用饵型）可用列顶部的 −/+ 折叠；鱼种 ID 独立一列。
    ws.column_dimensions.group("P", "Q", outline_level=1)

    # 2. 按地图：地图×鱼展开，筛地图列即可分图查询；同图同色块。
    rows = []
    for place, map_info in (cat.get("maps") or {}).items():
        wanted = set(map_info.get("fish") or [])
        for species, info in fish_items:
            if species not in wanted:
                continue
            baits = bait_names(info)
            fl1, fl2, _, _ = flavour_names(info)
            star_bait, star_flavour = star_names(info)
            _, families_text = lure_names(info)
            rows.append([
                map_info.get("name_cn") or place,
                info.get("name_cn") or species,
                info.get("name_en") or "",
                "海图" if info.get("sea") else "淡水",
                _water_text(info),
                "是" if info.get("lures") else "否",
                baits[0], baits[1], baits[2], star_bait,
                families_text, fl1, fl2, star_flavour,
            ])
    ws = add_sheet(
        "按地图",
        ["地图", "鱼种", "英文名", "类型", "水层限制", "路亚鱼",
         "鱼饵1", "鱼饵2", "鱼饵3", "蹲星饵", "路亚小系列",
         "味型/颜色1", "味型/颜色2", "蹲星味型/颜色"],
        rows,
        [18, 22, 24, 8, 22, 8, 14, 14, 14, 14, 34, 13, 13, 16],
        freeze="B2", center_cols=(4, 6), zebra=False)
    band = 0
    last_map = None
    for row in ws.iter_rows(min_row=2):
        if row[0].value != last_map:
            last_map = row[0].value
            band += 1
        if band % 2 == 0:
            for cell in row:
                cell.fill = band_fill
        if row[3].value == "海图":
            row[3].fill = sea_fill
        if row[5].value == "是":
            row[5].fill = lure_fill
        for index in (9, 13):
            if row[index].value:
                row[index].fill = star_fill
                row[index].font = star_font

    # 3. 路亚明细：一条拟饵小系列一行，便于按系列反查。
    rows = []
    for species, info in fish_items:
        for lure in info.get("lures") or []:
            rows.append([info.get("name_cn") or species,
                         lure.get("group") or "", lure.get("name") or "",
                         lure.get("family_id") or "",
                         "海图" if info.get("sea") else "淡水"])
    add_sheet("路亚明细", ["鱼种", "大系列", "小系列", "family_id", "类型"],
              rows, [22, 18, 30, 28, 8], center_cols=(5,))

    # 4. 底钓味型明细：2 个味型/颜色 + 各自可用饵型 + 蹲星味型。
    rows = []
    for species, info in fish_items:
        if not info.get("flavours"):
            continue
        fl1, fl2, kinds1, kinds2 = flavour_names(info)
        _, star_flavour = star_names(info)
        rows.append([info.get("name_cn") or species,
                     fl1, fl2, kinds1, kinds2, star_flavour])
    ws = add_sheet(
        "底钓味型",
        ["鱼种", "味型/颜色1", "味型/颜色2", "味型1可用饵型",
         "味型2可用饵型", "蹲星味型/颜色"],
        rows, [22, 16, 16, 40, 40, 18])
    for row in ws.iter_rows(min_row=2):
        if row[5].value:
            row[5].fill = star_fill
            row[5].font = star_font

    # 5. 说明：批次信息 + 用法 + 配色图例。
    ws = wb.create_sheet("说明")
    ws.column_dimensions["A"].width = 118
    ws.sheet_view.showGridLines = False
    ws["A1"] = "RF4 鱼饵查询表（每 7 天更新）"
    ws["A1"].font = Font(bold=True, size=15, color="1F4E79")
    notes = [
        "批次：%s ～ %s（北京时间，每周一 00:00 换）" % (
            plan["period"]["start"], plan["period"]["end"]),
        "生成时间：%s" % plan.get("generated_at", ""),
        "用法：「查询表」一条鱼一行；点表头下拉箭头可筛选鱼种/类型/"
        "水层/路亚鱼/鱼饵/蹲星等。",
        "按地图查询：切到「按地图」表，在地图列筛选想去的图，"
        "即可看到该图全部鱼（同图同色块）。",
        "辅助列：查询表最右侧的「味型1/2可用饵型」两列可点列顶部的 "
        "−/+ 按钮折叠或展开。",
        "配色：蓝色=海图，绿色=路亚鱼，黄色=本批蹲星饵/蹲星味型"
        "（咬口更慢 30~90 秒，星鱼/蓝冠概率各 +0.1%）。",
        "每条鱼随机 3 个鱼饵、2 个底钓味型/颜色；路亚按大系列抽小系列，"
        "属于该小系列的拟饵都吃。",
        "空白的味型列表示该鱼没有对应的 zig/pop/颗粒/人造玉米数据。",
        "蹲星饵从鱼饵或底钓味型里二选一，查询表会在对应的两列中标出。",
        "海图鱼按水深区间与钓组作动（底层运动/抽停）判定，"
        "详见「查询表」水层限制列。",
        "森林湖（教程）与惩戒池塘（惩罚图）不限制：不看饵、水层与"
        "作动方式，按该图概率表出鱼。",
    ]
    for index, note in enumerate(notes, start=3):
        ws["A%d" % index] = note
        ws["A%d" % index].alignment = wrap

    tmp = path + ".tmp"
    wb.save(tmp)
    try:
        os.replace(tmp, path)
    except OSError:
        # 目标被 Excel/WPS 打开时 Windows 不允许替换。写一份 pending 表，
        # 不阻塞发鱼；关闭表格后跑 ?bait_plan=regen 会替换成正式文件。
        pending = path + ".pending.xlsx"
        try:
            os.replace(tmp, pending)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        log.warning("查询表被占用（Excel 打开着？），本批表格未替换：%s",
                    path)
        return False
    return True


def regenerate(now: float | None = None, write_xlsx: bool = True) -> dict | None:
    """重抽当前批次并落盘。失败返回 None（保留旧批次）。"""
    cat = catalog()
    if not cat.get("fish"):
        log.warning("鱼饵目录缺失，无法重抽：%s", CATALOG_PATH)
        return None
    period = period_for(now)
    plan = build_plan(cat, period)
    try:
        write_plan(plan)
    except OSError:
        log.exception("写入鱼饵批次失败：%s", PLAN_PATH)
        return None
    if write_xlsx:
        try:
            write_tables(plan, cat)
        except Exception:  # noqa: BLE001 - 表格失败不影响发鱼
            log.exception("导出鱼饵查询表失败")
    log.info("鱼饵批次已生成：%s（%s ~ %s，seed=%s，%d 鱼种）",
             period["key"], period["start"], period["end"], plan["seed"],
             len(plan["fish"]))
    return plan


def load_plan(now: float | None = None) -> dict | None:
    """读当前批次；文件缺失/过期/目录变更时自动重抽一次。

    换批会同时重写「鱼饵查询表.xlsx」。若换批时 Excel 正开着表格，正式
    文件会留在旧批次、内容写到 ``.pending.xlsx``；这里在每次读取时重试
    替换，表格被删掉时也补写，保证玩家看到的查询表与当前批次一致。
    """
    period = period_for(now)
    cat = catalog()
    with _lock:
        plan = _load_json(PLAN_PATH)
        stale = (
            not isinstance(plan, dict)
            or not plan.get("fish")
            or (plan.get("period") or {}).get("start") != period["start"]
            or (plan.get("catalog_content_hash")
                != (cat.get("content_hash")))
        )
        if stale:
            plan = regenerate(now)
        elif plan:
            _restore_query_table(plan, cat)
        return plan


def _restore_query_table(plan: dict, cat: dict) -> None:
    """同一批次内补齐查询表：先替换被占用时留下的 pending，再补缺失文件。"""
    pending = TABLE_PATH + ".pending.xlsx"
    if os.path.exists(pending):
        try:
            os.replace(pending, TABLE_PATH)
            log.info("鱼饵查询表已替换为等待中的新批次：%s", TABLE_PATH)
            return
        except OSError:
            return  # 仍被占用，下次读取再试
    if not os.path.exists(TABLE_PATH):
        try:
            write_tables(plan, cat)
        except Exception:  # noqa: BLE001 - 表格失败不影响发鱼
            log.exception("补写鱼饵查询表失败：%s", TABLE_PATH)


def fingerprint(context) -> tuple:
    """钓组指纹：换饵/换钩后作废旧鱼口（14/14 推送前复核用）。"""
    return (int(context.get("rig_type") or 0), context.get("mount"),
            tuple(sorted((food["id"], int(food.get("slot", 0)),
                          (food.get("hook_guid") or b"").hex())
                         for food in context.get("foods", []))))


# --------------------------------------------------------------------------
# 运行时匹配
# --------------------------------------------------------------------------

def _animation_bits(context) -> int:
    value = context.get("animation")
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def _water_pass(info: dict, context: dict, mode: str) -> bool:
    """正常图水层：**浮钓看饵深，底钓看水域水深**，路亚不限。

    用户口径（2026-11-14）：不只是海图，淡水手竿/浮漂也按饵所在深度判；
    只有底钓（饵到底）才用水域总深度（14/7 的 halihhfpmih）。
    """
    water = info.get("water") or {}
    if water.get("kind") != "fresh":
        return True
    if mode == "路亚":
        return True
    if mode == "手竿":
        need = float(water.get("surface_m") or 0)
        # 浮钓的「饵深」就是玩家在 17/12 调好的浮漂深度（饵被放在那里）。
        # 它优先于 14/7 的钓组 y——浮漂钓组的 transform y 可能接近水面，
        # 不能直接当饵深。17/12 没收到时才退回 14/7，再退回 3m。
        depth = context.get("bobber_depth_m")
        if depth is None:
            depth = context.get("bait_depth_m")
        if depth is None:
            depth = UNKNOWN_BOBBER_DEPTH_M
        return float(depth) + 1e-6 >= need
    if mode == "水底":
        need = float(water.get("bottom_m") or 0)
        depth = context.get("depth_m")
        if depth is None:
            depth = UNKNOWN_WATER_DEPTH_M
        return float(depth) + 1e-6 >= need
    return True


def _sea_depth_ok(info: dict, context: dict) -> bool:
    """海图：**饵所在深度**必须落在该鱼的水层区间里。

    用户口径（2026-11-14 实测）：「我卡的 15 米」指的是饵的泳层，不是
    水域总深度。86 米水域里把饵停在 15 米，只该出 15 米水层的鱼，
    不该出 30~200 米的蓝鳕。饵深 = 水面Y − 14/7 的 bjgjacahgkn。
    """
    water = info.get("water") or {}
    if water.get("kind") != "sea":
        return True
    low = float(water.get("min_m") or 0)
    high = float(water.get("max_m") or 0)
    depth = context.get("bait_depth_m")
    if depth is None:
        return False
    depth = float(depth)
    return low - 1e-6 <= depth <= high + 1e-6


def _match_food(species_info: dict, food: dict, cat: dict, mode: str) -> bool:
    """这个饵（物品）是否在该鱼的可吃清单里。"""
    sid = food.get("id")
    if not sid:
        return False
    sea = bool(species_info.get("sea"))
    if sea:
        # 海钓：拟饵按形式→系列；鱼饵按中文名。
        if int(food.get("cls") or 0) == 17:
            item = (cat.get("lure_items") or {}).get(sid) or {}
            family = item.get("family_id")
            return bool(family) and any(
                lure.get("family_id") == family
                for lure in species_info.get("lures") or [])
        name = ((cat.get("bait_items") or {}).get(sid) or {}).get("name_zh")
        return bool(name) and any(
            bait.get("name") == name for bait in species_info.get("baits") or [])
    # 淡水。
    if mode == "路亚" or int(food.get("cls") or 0) == 17:
        item = (cat.get("lure_items") or {}).get(sid) or {}
        family = item.get("family_id")
        return bool(family) and any(
            lure.get("family_id") == family
            for lure in species_info.get("lures") or [])
    # 手竿/水底：鱼饵名 或 底钓味型/颜色。
    name = ((cat.get("bait_items") or {}).get(sid) or {}).get("name_zh")
    if name and any(bait.get("name") == name
                    for bait in species_info.get("baits") or []):
        return True
    flavour = (cat.get("flavour_by_item") or {}).get(sid) or {}
    fname = flavour.get("name")
    return bool(fname) and any(
        entry.get("name") == fname
        for entry in species_info.get("flavours") or [])


def _place_info(place: str | None, cat: dict) -> dict:
    return ((cat.get("maps") or {}).get(place or "") or {})


def _plate_lure_groups(cat: dict) -> set:
    """饵盘.xlsx 里出现过的全部大类/形式名（鱼种第 4 列）。"""
    return {group.get("name")
            for info in (cat.get("fish") or {}).values()
            for group in info.get("lure_groups") or []
            if group.get("name")}


def _fallback_entries(food: dict, cat: dict, mode: str):
    """玩家这个饵的兜底维度列表：``[(kind, value, weight_penalty), ...]``。

    * 拟饵：淡水看「大系列」、海图看「海钓大类」——两者都以饵盘.xlsx
      第 4 列为准（复合亮片/硬饵/软饵…、柳叶亮片/八爪鱼/巨大软饵…）；
    * 底钓饵（zig/pop/颗粒/人造玉米）：看「味型/颜色」；
    * 普通鱼饵没有兜底（用户口径「鱼饵不用」）。

    空列表表示这个饵不参与兜底（没有可用的更大分类）。
    """
    sid = food.get("id")
    if not sid:
        return []
    if int(food.get("cls") or 0) == 17:
        item = (cat.get("lure_items") or {}).get(sid) or {}
        plate = _plate_lure_groups(cat)
        if mode == "海图":
            # 只认饵盘里真实存在的名字：海钓饵表的「死鱼铅头钩」是 jhead_
            # 铅头钩（不算吃口饵）、「吸引成分」是颜色珠，都不在饵盘大类里。
            form = item.get("form")
            return [("group", form, FALLBACK_PENALTY_SEA)] \
                if form and form in plate else []
        group = item.get("group")
        return [("group", group, FALLBACK_PENALTY_LURE)] \
            if group and group in plate else []
    flavour = (cat.get("flavour_by_item") or {}).get(sid) or {}
    name = flavour.get("name")
    return [("flavour", name, FALLBACK_PENALTY_FLOOR)] if name else []


def _supplement_entries(food: dict, cat: dict, mode: str):
    """补池维度列表：``[(kind, value), ...]``。

    与 :func:`_fallback_entries`（整张图都不对口才启用的兜底）不同，这里是
    对口池补池时用来扩池的更大分类，**普通鱼饵也参与**：

    * 拟饵：淡水看「大系列」（复合亮片/硬饵/软饵…），海图看「海钓形式」
      （柳叶亮片/八爪鱼…）；
    * 鱼饵：按饵盘.xlsx 里「其他鱼也吃这枚鱼饵」补，用中文名匹配；
    * zig/pop/颗粒/人造玉米：按味型/颜色补。

    空列表表示这枚饵没有更大的分类可用（补不了池）。
    """
    sid = food.get("id")
    if not sid:
        return []
    if int(food.get("cls") or 0) == 17:
        item = (cat.get("lure_items") or {}).get(sid) or {}
        if mode == "海图":
            form = item.get("form")
            return [("group", form)] if form else []
        group = item.get("group")
        return [("group", group)] if group else []
    flavour = (cat.get("flavour_by_item") or {}).get(sid) or {}
    name = flavour.get("name")
    if name:
        return [("flavour", name)]
    bait = ((cat.get("bait_items") or {}).get(sid) or {}).get("name_zh")
    return [("bait", bait)] if bait else []


def _supplement_pool(plan: dict, place_info: dict, map_fish: list, foods,
                     cat: dict, context: dict, mode: str, has_action: bool,
                     has_bottom: bool):
    """对口池补池：按更大分类把本图其他鱼补进同一个池。

    用户口径（2026-11-16）：对口鱼的占比必须按「鱼类概率.xlsx」的目标
    占比算；一枚饵只对口一条鱼时归一化后恒为 100%，概率表就失效了。这时
    用这枚饵的更大分类（路亚大系列 / 海钓形式 / 同鱼饵 / 同味型颜色）
    把本图其他鱼补进池子，权重仍取概率表：

    * 路亚**不看水层**（沿用「路亚无水深限制」）；
    * 手竿/水底补进来的鱼继续守水层门槛；
    * 海图补进来的鱼继续守饵深与作动位（抽停 / 底层运动 / 接口签）。

    2026-11-16 追加口径：对口鱼 ≥2 条时同样调用本函数补池（否则池里
    只有对口鱼，×70 归一化后无效果）。

    返回 ``({species: [food, ...]}, {species: {"kind":…, "value":…}})``。
    补池鱼不按兜底处理：体重不打折、咬口节奏不变（用户只要求扩池）。
    """
    sea_map = bool(place_info.get("is_sea"))
    added: dict[str, list] = {}
    reasons: dict[str, dict] = {}
    for food in foods:
        for kind, value in _supplement_entries(food, cat, mode):
            for species in map_fish:
                info = plan["fish"][species]
                if bool(info.get("sea")) != sea_map:
                    continue
                if not _fallback_match(species, kind, value, cat):
                    continue
                if mode == "海图":
                    if not _sea_depth_ok(info, context):
                        continue
                    if (info.get("water") or {}).get("bottom_motion"):
                        if not has_bottom:
                            continue
                    elif (not has_action and not has_bottom
                          and not context.get("sea_interface_ok")):
                        continue
                elif mode != "路亚" and not _water_pass(info, context, mode):
                    continue
                bucket = added.setdefault(species, [])
                if food not in bucket:
                    bucket.append(food)
                reasons.setdefault(species, {"kind": kind, "value": value})
    return added, reasons


def _match_plate_any(info: dict, food: dict, cat: dict) -> bool:
    """森林湖/惩戒池塘：按饵盘.xlsx 的**全量**数据判断，不看批次与钓法。

    这两张图是教程图/惩罚图，新手手里的初始饵（蚯蚓、面包）不能因为
    7 天批次没抽到就完全没鱼。口径（2026-11-15 用户确认）：只看饵、
    不看水层。所以：

    * 鱼饵：鱼的鱼饵全量名单里有同名；
    * 底钓饵：鱼的味型/颜色全量名单里有同味型；
    * 拟饵：鱼的饵盘大类（第 4 列）里有这个大系列/海钓大类。
    """
    sid = food.get("id")
    if not sid:
        return False
    if int(food.get("cls") or 0) == 17:
        item = (cat.get("lure_items") or {}).get(sid) or {}
        plate = {group.get("name") for group in info.get("lure_groups") or []}
        return any(name and name in plate
                   for name in (item.get("group"), item.get("form")))
    name = ((cat.get("bait_items") or {}).get(sid) or {}).get("name_zh")
    if name and any(bait.get("name") == name
                    for bait in info.get("baits") or []):
        return True
    flavour = (cat.get("flavour_by_item") or {}).get(sid) or {}
    fname = flavour.get("name")
    return bool(fname) and any(entry.get("name") == fname
                               for entry in info.get("flavours") or [])


def _fallback_match(species: str, kind: str, value: str, cat: dict) -> bool:
    """兜底匹配：这个鱼种（按饵盘.xlsx 的**全量**数据）是否吃这一大类。

    * ``group``：鱼的 ``lure_groups`` 里有没有同名大系列/海钓大类；
    * ``flavour``：鱼的味型/颜色全量列表里有没有同名项。只有饵盘里标了
      zig/pop/颗粒/人造玉米味型/颜色的鱼才会命中，路亚鱼和海图鱼天然
      不参与这一维；
    * ``bait``：鱼的鱼饵全量列表里有没有同名鱼饵（补池用）。
    """
    info = (cat.get("fish") or {}).get(species) or {}
    if kind == "flavour":
        return any(entry.get("name") == value
                   for entry in info.get("flavours") or [])
    if kind == "bait":
        return any(entry.get("name") == value
                   for entry in info.get("baits") or [])
    return any(entry.get("name") == value
               for entry in info.get("lure_groups") or [])


def _probability_weights(place: str | None, species: list[str], cat: dict) -> dict:
    """鱼种权重：概率表目标占比×总咬口倍率；概率外的鱼共用一个小权重。"""
    table = (_place_info(place, cat).get("probability") or {})
    known = {sid: float((table.get(sid) or {}).get("weight") or 0)
             for sid in species}
    values = sorted(v for v in known.values() if v > 0)
    if values:
        median = values[len(values) // 2]
        fallback = max(1e-9, median * PROBABILITY_OUT_FACTOR)
    else:
        fallback = 1.0
    return {sid: (known[sid] if known[sid] > 0 else fallback)
            for sid in species}


def place_weights(place: str | None, cat: dict | None = None) -> dict[str, float]:
    """整张图的鱼种权重（不看饵/水层；离线模拟与无钓组上下文时用）。

    权重 = 概率表「目标占比 × 总咬口倍率」，概率表外的鱼给中位数的一半。
    """
    cat = cat if cat is not None else catalog()
    info = _place_info(place, cat)
    species = [sid for sid in info.get("fish") or []]
    return _probability_weights(place, species, cat)


def distribution(place: str | None, context: dict | None, userid=None,
                 now: float | None = None, rng=random) -> dict:
    """当前钓组在这张图能上哪些鱼（权重归一化前的原始字典）。

    返回结构与旧 ``baitrules.distribution`` 兼容，handler 只关心
    ``weights`` / ``caught_food`` / ``bite_delay_multiplier``。

    海图无有效作动时使用抛竿时抽定的 sea_interface_ok；未抽中的杆次
    挂起等动作，同一杆重复上报水深或状态时沿用原结果。
    """
    plan = load_plan(now)
    cat = catalog()
    empty = {"weights": {}, "fish": {}, "reason": "no bait plan"}
    if not plan or not context:
        return empty
    foods = list(context.get("foods") or [])
    if not foods:
        return {**empty, "reason": "no bait on rig"}
    place_info = _place_info(place, cat)
    if not place_info:
        return {**empty, "reason": "unknown place"}
    rig = int(context.get("rig_type") or 0)
    mode = style(rig)
    unrestricted = bool(place_info.get("unrestricted"))
    if unrestricted:
        # 森林湖（教程）/ 惩戒池塘（惩罚图）：不看饵、水层、海图状态，
        # 按该图概率表直接出鱼（它们的鱼种表混有海图鱼，不能按海图规则）。
        mode = "不限制"
    elif place_info.get("is_sea"):
        if mode != "海图":
            return {**empty, "reason": "sea requires a marine rig"}
        mode = "海图"
    elif mode == "海图":
        # 淡水图拿海钓钓组：海钓拟饵仍按普通路亚处理。
        mode = "路亚"

    if mode == "海图" and (
            context.get("bait_depth_m") is None
            or float(context.get("bait_depth_m") or 0) < SEA_MIN_FISH_DEPTH):
        # 14/7 比 14/2 晚约 1 秒才上报（重启/进图第一杆必现）。海图水层按
        # **饵所在深度**（-bjgjacahgkn）判定，不是水域总深度（halihhfpmih，
        # 86 米水域里饵停在 15 米时只该出 15 米水层的鱼）。饵深还没到时
        # 挂起，等 14/7 到达后自动重试。
        return {**empty, "wait_depth": True,
                "reason": "海图等待 14/7 饵深"}

    has_action = False
    has_bottom = False
    if mode == "海图":
        mask = _animation_bits(context)
        has_action = bool(mask & ANIM_ACTIONS)
        has_bottom = bool(mask & ANIM_BOTTOM_MOTION)
        if (not has_action and not has_bottom
                and not context.get("sea_interface_ok")):
            # 这一杆没抽中接口签，而且一点动作都没有：挂起等动作。
            # 玩家来回切换动作时，14/7 一出现抽停/Jig梯阶/底层运动
            # 就补发判定；不设超时，不会把还在钓鱼的杆次判死。
            return {**empty, "wait_action": True,
                    "reason": "海图等待抽停/Jig梯阶/底层运动"}

    map_fish = [sid for sid in place_info.get("fish") or []
                if sid in (plan.get("fish") or {})]
    # 概率表的中位数要按整张图算：概率外的鱼统一给「中位数 × 系数」，
    # 不能逐条算（那样每条鱼都成了自己的中位数）。
    base_weights = _probability_weights(place, map_fish, cat)
    # 饵型兜底：先算好每个饵的「大系列 / 味型颜色 / 海钓形式」，只有整张图
    # 的对口匹配**全部**为空时才启用（用户口径：「都不对口」才扩大范围；
    # 饵一旦对口，对口鱼的占比就是 100%）。
    fallback_foods = []
    if not unrestricted:
        for food in foods:
            for entry in _fallback_entries(food, cat, mode):
                fallback_foods.append((food,) + entry)
    fallbacks: dict[str, dict] = {}

    def collect(fallback_stage: bool):
        """遍历鱼种池；``fallback_stage`` 为真时按大分类兜底匹配。"""
        weights: dict[str, float] = {}
        hits: dict[str, list[dict]] = {}
        star_baits: dict[str, str] = {}
        for species in map_fish:
            info = plan["fish"][species]
            if not unrestricted and (
                    info.get("sea") != bool(place_info.get("is_sea"))):
                continue
            if unrestricted:
                # 森林湖/惩戒池塘：只看饵（饵盘全量数据），不看水层。
                full = (cat.get("fish") or {}).get(species) or {}
                matched = [food for food in foods
                           if _match_plate_any(full, food, cat)]
                fallback = None
            elif fallback_stage:
                matched = []
                fallback = None
                for food, kind, value, penalty in fallback_foods:
                    if _fallback_match(species, kind, value, cat):
                        matched.append(food)
                        if fallback is None:
                            fallback = {"kind": kind, "value": value,
                                        "penalty": penalty}
            else:
                matched = [food for food in foods
                           if _match_food(info, food, cat, mode)]
                fallback = None
            if not matched:
                continue
            if not unrestricted:
                # 森林湖/惩戒池塘（unrestricted）只看饵：不看水层、不看
                # 海图水深与作动。
                if mode == "海图":
                    # 水层限制对「接口」同样生效：饵深不在区间里的鱼直接排除。
                    if not _sea_depth_ok(info, context):
                        continue
                    if (info.get("water") or {}).get("bottom_motion"):
                        # 表中标「底层运动」的鱼：必须出现 0x400000。
                        if not has_bottom:
                            continue
                    elif (not has_action and not has_bottom
                          and not context.get("sea_interface_ok")):
                        # 其余鱼：抽停/Jig梯阶/底层运动都算有效作动（2026-11-18
                        # 用户口径：GummiMakk 在底层运动时也要发鱼，它的对口
                        # 鱼在表里 bottom_motion=false）；完全没有动作时只有
                        # 抽中接口签的杆次才出。
                        continue
                else:
                    if not _water_pass(info, context, mode):
                        continue
            hits[species] = matched
            weights[species] = base_weights.get(species, 1.0)
            if fallback is not None:
                fallbacks[species] = fallback
            star = (info.get("star_bait") or {}).get("system_id")
            if star:
                star_baits[species] = star
        return weights, hits, star_baits

    # 第一遍：对口（鱼饵名 / 路亚小系列 / 本批 2 个味型）。只要还有任何
    # 一条鱼对口，兜底就不参与，避免大系列把「对口」稀释成万能饵。
    weights, hits, star_baits = collect(fallback_stage=False)
    supplemented: dict[str, dict] = {}
    if not weights and not unrestricted:
        # 整张图都不对口：范围扩大到「同大系列 / 同味型颜色 / 同海钓大类」
        # 的所有鱼；权重仍按鱼类概率表归一化，只是咬钩鱼体重打折。
        # 森林湖/惩戒池塘不在这里处理——它们已经按饵盘全量数据匹配，
        # 不需要「对口/兜底」两段式（也不会吃到体重惩罚）。
        fallbacks.clear()
        weights, hits, star_baits = collect(fallback_stage=True)
    elif not unrestricted:
        # 对口池补池（用户 2026-11-16 口径）：对口鱼只有一条时池内归一化
        # 恒为 100%，「目标占比」就失效了（例如廓里湖红点鲑目标占比
        # 3.14%，挂只对它口的小系列却条条都是它）。按这枚饵的更大分类把
        # 本图其他鱼补进同一个池子，权重仍取概率表，占比就回到目标占比
        # 的比例；补池鱼不按兜底处理（体重与咬口节奏都不变）。
        # 2026-11-16 追加口径：对口鱼 ≥2 条时同样补池并对口鱼 ×70——
        # 池里只有对口鱼时乘同一个系数归一化后毫无变化，必须同时补池，
        # 加成才有意义。
        added, reasons = _supplement_pool(
            plan, place_info, map_fish, foods, cat, context, mode,
            has_action, has_bottom)
        # 对口鱼加成：这批鱼是真正「这枚饵本批对口」的鱼，概率表权重再
        # ×DIRECT_BAIT_WEIGHT_BONUS（用户 2026-11-16 口径）；补池鱼保持
        # 概率表原权重。
        for species in list(weights):
            weights[species] *= DIRECT_BAIT_WEIGHT_BONUS
        for species, matched in added.items():
            if species in weights:
                continue
            weights[species] = base_weights.get(species, 1.0)
            hits[species] = matched
            supplemented[species] = reasons[species]

    if not weights:
        # 海图是「随时判断」的：当前水层/作动下没有可咬钩的鱼，不能把这
        # 一杆判死——玩家收线换到别的水层、或者换作动方式以后还要能出鱼。
        # 这里只返回观察标记，由 handlers 在 14/7 的饵深/作动变化时重判。
        return {**empty, "observe": mode == "海图",
                "reason": "这些饵在这张图钓不到鱼"}

    # 淡水路亚状态门槛（用户 2026-11-16 口径）：
    #   * 旋转亮片/复合亮片：饵移动（收线/拖钓）就出鱼；
    #   * 其他路亚饵：打状态（抽/搐/犬步等）才出鱼；
    #   * 维基虫：任何状态都出鱼；
    #   * 没有对应状态时，只有抽中 no_state_chance（20%）的杆次仍出鱼，
    #     其余杆次挂起等玩家操作，不判死整杆（14/7 一有状态就补发）。
    # 先判鱼种池：饵在这张图根本不对口时保持原来的「这杆没鱼」，不需要
    # 玩家白白打状态。状态位取 handlers 记忆的最近 memory_s 秒掩码。
    if mode == "路亚":
        need = lure_need(context, cat)
        mask = context.get("lure_animation")
        if mask is None:
            mask = context.get("animation")
        if need and not lure_state_ok(need, mask):
            conf = lure_config()
            # 20% 无状态签只对「其他路亚饵」（action）开放：旋转/复合亮片
            # 必须移动、维基虫必须有状态，不动时完全不出鱼。
            lucky = (need in conf["no_state_needs"]
                     and conf["no_state_chance"] > 0.0
                     and bool(context.get("no_action_ok")))
            if not lucky:
                return {**empty, "wait_action": True, "lure_need": need,
                        "reason": {"moving": "路亚等待饵移动",
                                   "action": "路亚等待打状态",
                                   "active": "路亚等待饵移动或打状态",
                                   "any": "路亚等待状态"}.get(
                                       need, "路亚等待状态")}


    # 蹲星饵：钩上挂着任意鱼的蹲星饵只用于挑「这条鱼是不是蹲星鱼」，
    # 真正推 14/14 的延迟在 `_finish_pick` 里按鱼种判定（30~90 秒随机，
    # 只对蹲星鱼生效；其他鱼快速推）。
    star_ids = set(star_baits.values())
    on_star = any(food.get("id") in star_ids for food in foods)
    return {
        "weights": weights,
        "fish": plan["fish"],
        "hits": hits,
        "fallbacks": fallbacks,
        "supplemented": supplemented,
        "star_baits": star_baits,
        "star_bait_active": on_star,
        "bite_delay_multiplier": 1.0,
        # 仅表示「钩上有蹲星饵」；延迟由 _finish_pick 按蹲星鱼随机。
        "bite_delay_s": 0.0,
        "mode": mode,
        "plan": plan,
        "reason": "ok",
    }


def pick(place: str | None, context: dict | None, userid=None,
         rng=random, now: float | None = None, *, weight_transform=None) -> dict:
    """抽这条咬钩吃哪个饵、上什么鱼。

    返回的 policy 与旧 ``baitrules.pick`` 结构兼容：
    ``species`` / ``weights`` / ``caught_food`` / ``star_bait`` 等。
    """
    result = distribution(place, context, userid, now, rng)
    weights = result.get("weights") or {}
    if weights and weight_transform is not None:
        # 技能加成仅作用于本次入池的鱼种，保底筛选沿用同一组权重。
        weights = weight_transform(dict(weights))
        result = dict(result, weights=weights)
    if not weights:
        return {**result, "species": None}
    roll = rng.random() * sum(weights.values())
    species = next(reversed(weights))
    for sid, value in weights.items():
        roll -= value
        if roll <= 0:
            species = sid
            break
    return _finish_pick(result, species, rng)


def _finish_pick(result: dict, species: str, rng) -> dict:
    result["species"] = species
    info = result["fish"][species]
    matched = (result.get("hits") or {}).get(species) or []
    caught = rng.choice(matched) if matched else None
    star_id = (result.get("star_baits") or {}).get(species)
    on_star = bool(star_id and caught and caught.get("id") == star_id)
    # 兜底咬口：饵认的是大系列/味型颜色/海钓形式，不是该鱼本批的对口饵，
    # 体重按 9 折（海钓 8 折）结算；对口鱼 weight_penalty 恒为 1.0。
    fallback = (result.get("fallbacks") or {}).get(species) or {}
    result["fallback"] = bool(fallback)
    result["fallback_kind"] = fallback.get("kind")
    result["fallback_value"] = fallback.get("value")
    result["weight_penalty"] = float(fallback.get("penalty") or 1.0)
    # 咬钩延迟（用户 2026-11-16 口径）：
    #   * 蹲星鱼（抽中的鱼正好咬中它自己的蹲星饵）→ 30~90 秒随机；
    #   * 其他鱼（含饵型兜底咬口）→ 不再额外延迟，快速推 14/14。
    # 以前兜底咬口在底钓/海钓还有 60~120 秒的额外延迟，会和蹲星饵叠在
    # 一起让「前几杆都没鱼」，现已取消。
    if on_star:
        result["bite_delay_s"] = rng.uniform(STAR_BAIT_DELAY_MIN_S,
                                             STAR_BAIT_DELAY_MAX_S)
    else:
        result["bite_delay_s"] = 0.0
    result["caught_food"] = caught
    result["on_star_bait"] = on_star
    result["star_bonus"] = STAR_BAIT_STAR_BONUS if on_star else 0.0
    result["blue_bonus"] = STAR_BAIT_BLUE_BONUS if on_star else 0.0
    # 仅诊断：钩上是否有蹲星饵（不参与延迟；延迟只看 on_star 的蹲星鱼）。
    result["star_bait_active"] = bool(
        result.get("star_bait_active") or on_star)
    return result


def reroll(policy: dict, species: str, rng=random) -> dict:
    """发鱼保底强制换鱼种后，重新挑「这条鱼是哪一格饵咬的」。"""
    if not policy or not species or species == policy.get("species"):
        return policy
    result = dict(policy)
    return _finish_pick(result, species, rng)


def describe(policy: dict | None) -> str:
    """日志用一句话摘要。"""
    if not policy:
        return "无"
    species = policy.get("species")
    if not species:
        return policy.get("reason") or "无鱼"
    info = (policy.get("fish") or {}).get(species) or {}
    caught = policy.get("caught_food") or {}
    name = ((policy.get("plan") or {}).get("fish", {})
            .get(species) or {}).get("name_cn") or species
    star = "（蹲星饵）" if policy.get("on_star_bait") else ""
    fallback = ""
    if policy.get("fallback"):
        label = ("海钓大类" if policy.get("mode") == "海图" else "大系列") \
            if policy.get("fallback_kind") == "group" else "味型/颜色"
        fallback = "（兜底 %s=%s，体重×%g）" % (
            label, policy.get("fallback_value"),
            policy.get("weight_penalty") or 1.0)
    supplement = ""
    detail = (policy.get("supplemented") or {}).get(species) or {}
    if detail:
        supplement = "（补池 %s=%s）" % (
            "大系列" if detail.get("kind") == "group" else detail.get("kind"),
            detail.get("value"))
    return "%s %s 咬 %s%s%s%s" % (
        name, species, caught.get("id") or "?", star, fallback, supplement)


def status(place: str | None = None, now: float | None = None) -> dict:
    """调试端点：当前批次概要，带地图时列出该图鱼种的可吃饵。"""
    plan = load_plan(now)
    cat = catalog()
    if not plan:
        return {"ok": False, "error": "批次未生成"}
    out = {
        "ok": True,
        "period": plan.get("period"),
        "seed": plan.get("seed"),
        "generated_at": plan.get("generated_at"),
        "catalog_built_at": plan.get("catalog_built_at"),
        "catalog_content_hash": plan.get("catalog_content_hash"),
        "fish_count": len(plan.get("fish") or {}),
        "places": sorted((cat.get("maps") or {}).keys()),
    }
    if place:
        info = _place_info(place, cat)
        species = [sid for sid in info.get("fish") or []
                   if sid in (plan.get("fish") or {})]
        out["place"] = {
            "place": place,
            "name_cn": info.get("name_cn"),
            "sea": bool(info.get("is_sea")),
            "fish": [{"species": sid,
                      "name_cn": plan["fish"][sid].get("name_cn"),
                      "baits": [b["name"] for b in plan["fish"][sid].get("baits") or []],
                      "flavours": [f["name"] for f in plan["fish"][sid].get("flavours") or []],
                      "lures": [l["name"] for l in plan["fish"][sid].get("lures") or []],
                      # 兜底判定用的是饵盘.xlsx 的全量数据，不是本批抽中的
                      # 2 个味型/几个小系列；这里列出来便于对照实测。
                      "lure_groups": [g.get("name") for g in
                                      (cat.get("fish", {}).get(sid, {})
                                       .get("lure_groups") or [])],
                      "flavours_all": [f.get("name") for f in
                                       (cat.get("fish", {}).get(sid, {})
                                        .get("flavours") or [])],
                      "water": plan["fish"][sid].get("water_raw"),
                      "star_bait": (plan["fish"][sid].get("star_bait") or {}).get("name")}
                     for sid in species],
        }
    out["fallback"] = {
        "rule": "对口饵没有命中时按大系列/味型颜色/海钓形式兜底，"
                "权重仍取鱼类概率表并归一化，只按系数惩罚体重",
        "lure_penalty": FALLBACK_PENALTY_LURE,
        "flavour_penalty": FALLBACK_PENALTY_FLOOR,
        "sea_penalty": FALLBACK_PENALTY_SEA,
    }
    out["supplement"] = {
        "rule": "对口池（含对口鱼只有一条、归一化恒 100%% 的情况，也含对口鱼"
                "≥2 条的情况）都按大系列/海钓形式/同鱼饵/同味型颜色把本图"
                "其他鱼补进池子，权重仍取概率表；本批对口鱼权重 ×%g，"
                "补池鱼不加；路亚不看水层，手竿/水底与海图继续守水层与作动"
                % DIRECT_BAIT_WEIGHT_BONUS,
    }
    lure = lure_config()
    out["lure_state"] = {
        "enabled": lure["enabled"],
        "rule": "所有淡水路亚都能拖钓/收线（饵位移）出鱼；旋转亮片/复合亮片"
                "要饵移动，其他拟饵移动或打状态都行，维基虫任何状态；"
                "其他拟饵没有状态时只有 %g%% 的杆次直接出鱼，其余挂起等"
                "状态；抛竿后 %g~%g 秒内不会出鱼；动作满足后按抛距等 "
                "%g~%g 秒（%g 米内 %g 秒、%g 米以上 %g 秒），拖钓固定 "
                "%g~%g 秒，海钓随机 %g~%g 秒才推 14/14"
                % (lure["no_state_chance"] * 100.0,
                   lure["min_delay_s"][0], lure["min_delay_s"][1],
                   lure["distance_delay_s"]["near_s"],
                   lure["distance_delay_s"]["far_s"],
                   lure["distance_delay_s"]["near_m"],
                   lure["distance_delay_s"]["near_s"],
                   lure["distance_delay_s"]["far_m"],
                   lure["distance_delay_s"]["far_s"],
                   lure["trolling_delay_s"][0], lure["trolling_delay_s"][1],
                   lure["sea_bite_delay_s"][0], lure["sea_bite_delay_s"][1]),
        "groups": dict(lure["groups"]),
        "default_need": lure["default_need"],
        "no_state_chance": lure["no_state_chance"],
        "no_state_needs": list(lure["no_state_needs"]),
        "memory_s": lure["memory_s"],
        "distance_delay_s": dict(lure["distance_delay_s"]),
        "trolling_delay_s": list(lure["trolling_delay_s"]),
        "sea_bite_delay_s": list(lure["sea_bite_delay_s"]),
    }
    return out
