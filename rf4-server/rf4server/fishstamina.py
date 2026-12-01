"""鱼的搏鱼参数（27.f5 体力池 / f6 抗疲劳 / f21 曲线池）的官服口径。

算法与常量对齐开源项目 ``rf4_server_simulator``（MIT License，
Copyright (c) 2026 fish-localserver-simulate contributors）：

- ``verifiedStaminaPerGram`` / ``verifiedInitialStaminaRatio``：2026-11-11
  官服 29 条 14/14 A 级样本的每克体力池均值与初始体力比；
- ``fishStaminaRatePerGram``：已实测鱼种的每克体力池（fanpgngohlp 之外的
  f5 实测值），海钓鱼种显著高于旧版常数；
- ``fishF6Table`` / ``fishF6Step``：官服 f6 抗疲劳系数（0.05 量化，含体重台阶）；
- ``fishFightArchetypes``：未实测鱼种的体力倍率与搏鱼曲线池。

客户端模型（同项目 docs/analysis-fish-fight-physics-fish-stamina-2026-11-07.md）：
容量 ≈ rand(0.7~1.0)×f5，疲劳 += (1−f6)×5×rate×dt，
力量比 = clamp(1 − (疲劳/容量)², 0.1, 1)。f5 太小会让鱼很快“没劲”，
表现为不怎么出线；f6=1 等价于永不疲劳的测试鱼。
"""
import json
import math
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
CURVES_PATH = os.path.join(DATA_DIR, "fight_curves_sets.json")
THRESHOLD_PATH = os.path.join(DATA_DIR, "fish_thresholds.json")
MAX_WEIGHT_PATH = os.path.join(DATA_DIR, "fish_fight.json")

# 官服 A 级样本：每克体重的 f5 体力池 / 初始体力比 f6。
STAMINA_PER_GRAM = 2.3880400747623083
INITIAL_STAMINA_RATIO = 0.5628187656402588

# 已实测鱼种的 f5 每克均值（官服 14/14 31 样本）。
_STAMINA_RATE = {
    "merlang": 10.50,
    "piksha": 6.39,
    "s.bream": 5.87,
    "b_gill": 4.07,
    "taran": 3.55,
    "din_l_carp": 2.77,
    "n.pike": 2.76,
    "perch": 2.75,
    "c.carp": 2.52,
    "c.roach": 2.51,
    "g_carp": 2.44,
    "crucian": 2.29,
    "carp": 2.10,
    "b_carp": 2.09,
}

# 已实测鱼种的 f6 抗疲劳系数；未列出的用 INITIAL_STAMINA_RATIO。
_F6_TABLE = {
    "n.pike": 0.80,
    "perch": 0.70,
    "g_carp": 0.70,
    "b_carp": 0.70,
    "carp": 0.65,
    "din_l_carp": 0.65,
    "c.roach": 0.50,
    "taran": 0.50,
    "b_gill": 0.50,
    "merlang": 0.50,
    "piksha": 0.50,
    "crucian": 0.55,
    "c.carp": 0.40,
    "s.bream": 0.30,
}

# 官服样本的体重台阶：>= 阈值时 f6 提高一档。
_F6_STEP = {
    "perch": (500, 0.80),
    "crucian": (450, 0.60),
}

# 习性组：(体力倍率, 曲线池)。关键词按鱼种 id/英文名子串匹配。
_ARCHETYPES = (
    (("shark", "katran", "lamna", "cetorhinus", "somniosus"), 1.55, "e.chub"),
    (("catfish", "burbot", "bullhead", "wels", "som"), 1.65, "e.chub"),
    (("sturgeon", "beluga", "kaluga", "sterlet", "osetr"), 1.75, "e.chub"),
    (("salmon", "trout", "char", "taimen", "lenok", "nelma", "omul",
      "muksun", "peled", "ripus", "vendace", "smelt", "keta", "nerka",
      "golets", "grayling"), 1.28, "e.chub"),
    (("pike", "zander", "walleye", "perch", "barsch", "orfe", "asp",
      "ruffe", "piksha", "sander"), 0.95, "perch"),
    (("eel", "lamprey", "conger"), 0.92, "a.sleeper"),
    (("carp", "bream", "tench", "barbel", "buffalo", "karasekarp"), 1.38, "c.carp"),
    (("roach", "rudd", "dace", "bleak", "gudgeon", "minnow", "vendace",
      "sabrefish", "shemaya", "zubatka", "vobla", "stickleback"), 0.72, "c.roach"),
    (("cod", "herring", "mackerel", "makrel", "tuna", "thynnus", "halibut",
      "kambala", "coalfish", "pollachius", "merluza", "molva", "hake",
      "saithe", "turbot", "flounder", "scorpius", "zoarces"), 1.18, "perch"),
)
_DEFAULT_ARCHETYPE = (1.00, "crucian")

_curves_cache = None
_curves_mtime = None
_max_weight_cache = None
_max_weight_mtime = None


def _norm(species) -> str:
    return (species or "").strip().lower()


def _lookup(table: dict, key: str):
    """鱼种 id 兼容 ``c.carp`` 与 ``c_carp`` 两种写法。"""
    for name in (key, key.replace(".", "_"), key.replace("_", ".")):
        if name in table:
            return table[name]
    return None


def archetype(species) -> tuple[float, str]:
    """鱼种 → (体力倍率, 曲线池名)。"""
    key = _norm(species)
    for words, mult, pool in _ARCHETYPES:
        for word in words:
            if word in key:
                return mult, pool
    return _DEFAULT_ARCHETYPE


def stamina_pool(species, weight_g: int, max_kg: float | None = None) -> float:
    """27.f5 体力池（客户端疲劳容量 = rand(0.7~1.0) × 它）。

    已实测鱼种直接用官服每克均值；未实测鱼种按官服均值 × 习性倍率 ×
    体型系数 (0.66 + 0.58·√(体重/该鱼种最大记录))。
    """
    if type(weight_g) is not int or weight_g <= 0:
        raise ValueError("体重要是正整数克")
    key = _norm(species)
    rate = _lookup(_STAMINA_RATE, key)
    if rate is not None:
        return float(rate) * float(weight_g)
    mult, _pool = archetype(species)
    ratio = 0.5
    if max_kg and float(max_kg) > 0:
        ratio = max(0.03, min(1.0, (float(weight_g) / 1000.0) / float(max_kg)))
    scale = mult * (0.66 + 0.58 * math.sqrt(ratio))
    return STAMINA_PER_GRAM * float(weight_g) * scale


def initial_stamina_ratio(species, weight_g: int) -> float:
    """27.f6 抗疲劳系数：疲劳速率 ∝ (1−f6)，f6=1 永不疲劳。"""
    key = _norm(species)
    base = _lookup(_F6_TABLE, key)
    if base is None:
        return INITIAL_STAMINA_RATIO
    step = _lookup(_F6_STEP, key)
    if step and weight_g >= step[0]:
        return step[1]
    return base


def max_weight_kg(species) -> float | None:
    """该鱼种的体型基准上限（kg）。

    优先用 ``fish_thresholds.json`` 的最大记录（与开源项目
    ``species_weight.max_g`` 同口径），没有时回退
    ``fish_fight.json`` 的官方上限 ``max_kg``。
    """
    global _max_weight_cache, _max_weight_mtime
    try:
        mtime = os.path.getmtime(THRESHOLD_PATH)
    except OSError:
        mtime = None
    if mtime is not None and (_max_weight_cache is None
                              or mtime != _max_weight_mtime):
        try:
            with open(THRESHOLD_PATH, encoding="utf-8") as fh:
                _max_weight_cache = json.load(fh).get("fish") or {}
            _max_weight_mtime = mtime
        except (OSError, ValueError):
            _max_weight_cache = None
    info = _lookup(_max_weight_cache or {}, _norm(species))
    if isinstance(info, dict):
        try:
            record_g = float(info.get("max_record_g") or 0)
        except (TypeError, ValueError):
            record_g = 0
        if record_g > 0:
            return record_g / 1000.0
    # 回退：fish_fight.json 的官方最大体重（kg）。
    try:
        with open(MAX_WEIGHT_PATH, encoding="utf-8") as fh:
            fight = json.load(fh).get("species") or {}
    except (OSError, ValueError):
        return None
    info = _lookup(fight, _norm(species))
    if not isinstance(info, dict):
        return None
    try:
        value = float(info.get("max_kg") or 0)
    except (TypeError, ValueError):
        return None
    return value or None


def _load_curves() -> dict:
    global _curves_cache, _curves_mtime
    try:
        mtime = os.path.getmtime(CURVES_PATH)
    except OSError:
        _curves_cache = _curves_cache or {}
        return _curves_cache
    if _curves_cache is None or mtime != _curves_mtime:
        try:
            with open(CURVES_PATH, encoding="utf-8") as fh:
                _curves_cache = json.load(fh)
            _curves_mtime = mtime
        except (OSError, ValueError):
            _curves_cache = _curves_cache or {}
    return _curves_cache


def curve_rows(species) -> list[list[float]] | None:
    """本鱼种使用的 27.f21 曲线行（19 列数组）；没有表时返回 None。"""
    table = _load_curves()
    pools = table.get("pools") or {}
    _mult, pool = archetype(species)
    entry = _lookup(pools, _norm(species)) or pools.get(pool)
    if isinstance(entry, dict):
        rows = entry.get("rows")
    else:
        rows = entry
    if not isinstance(rows, list) or not rows:
        return None
    return rows


def curve_pool_name(species) -> str:
    table = _load_curves()
    pools = table.get("pools") or {}
    if _lookup(pools, _norm(species)) is not None:
        return _norm(species)
    return archetype(species)[1]
