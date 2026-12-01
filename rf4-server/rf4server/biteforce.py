"""Official numeric force/stage calibration, independent of cast geometry.

原生力两层口径（2026-11-14）：

1. **绝对量级 = 逐鱼种 k 表**（本模块新增）：官方 14/14 抓包里
   ``f8 = 体重kg × k``，k 在 12.6~20.6 N/kg、同鱼种内随体重按
   ``K0 + 0.35·ln(w_kg)`` 缓升（29 条 A 级样本，种内 ±3%）。
   旧实现用单一参考鱼（c.carp）按重量线性外推，等价于全鱼种
   k≈13.5，海鱼/鲟鱼/鲶鱼会偏软 20~50%。
2. **阶段比例 = 官服样本曲线行**：优先使用 `data/fight_curves_sets.json`
   的 16 个鱼种/习性曲线池（复制自开源项目 rf4_server_simulator，MIT），
   按鱼种习性选池；没有池时回退同鱼种（无样本时 c.carp）的阶段表。
   每行两个力列乘同一个 scale（scale = pull / 池首行第 8 列），其余列
   （时长/权重/次数）原样保留。
"""
from functools import lru_cache
import copy
import json
import math
from pathlib import Path

from rf4server import fishstamina

PATH = Path(__file__).resolve().parents[1] / 'data' / 'official_force_calibration.json'
K_PATH = Path(__file__).resolve().parents[1] / 'data' / 'fish_pull_k.json'

# 27.f21 曲线行（type 26）的 19 列，顺序与 dtomodel 布局一致。
_STAGE_COLUMNS = (
    'fopbhlmkcpe', 'aiobpbocjjg', 'bjfefmobfih', 'pabfoglopio',
    'ficekblljic', 'gjebjkpbigo', 'aojbojfcjam', 'mfmgipnjmjh',
    'cpglhiegahi', 'fanpgngohlp', 'oeedloepfdm', 'inpnojfjggg',
    'bdgcidiaihk', 'fgkkoaameeh', 'hkjohejlkgo',
    'opichdlalhg', 'hlbkfjnodei', 'pkllkbnojof', 'leeiddmpnbl',
)
_INT_COLUMNS = frozenset(('fopbhlmkcpe', 'opichdlalhg', 'hlbkfjnodei',
                          'pkllkbnojof', 'leeiddmpnbl'))

# 原生 float 上限（float32 FLT_MAX），超出就拒绝编码。
_FLOAT32_MAX = 3.4028234663852886e38


@lru_cache(maxsize=1)
def samples():
    data = json.loads(PATH.read_text(encoding='utf-8'))
    if data.get('schema_version') != 1:
        raise ValueError('unsupported official force calibration')
    return data['samples']


@lru_cache(maxsize=1)
def k_table():
    """逐鱼种 K0 表 + 习性组 + fallback（data/fish_pull_k.json）。"""
    data = json.loads(K_PATH.read_text(encoding='utf-8'))
    if data.get('schema_version') != 1:
        raise ValueError('unsupported fish pull k table')
    species = {str(k).replace('.', '_'): float(v)
               for k, v in (data.get('species_k0') or {}).items()}
    groups = {str(name): {str(sid).replace('.', '_') for sid in ids}
              for name, ids in (data.get('groups') or {}).items()}
    group_k0 = {str(name): float(v)
                for name, v in (data.get('group_k0') or {}).items()}
    return {
        'ln_slope': float(data.get('ln_slope') or 0.35),
        'fallback_k0': float(data.get('fallback_k0') or 17.5),
        'species_k0': species,
        'group_k0': group_k0,
        'groups': groups,
    }


def reload_tables() -> None:
    """测试/热重载用：丢掉两张表的缓存。"""
    samples.cache_clear()
    k_table.cache_clear()


def _normalize(species: str) -> str:
    return str(species or '').replace('.', '_')


def k0_for(species: str) -> tuple[float, str]:
    """返回 (K0, 来源)。来源 = 鱼种 id / 组名 / "fallback"。"""
    table = k_table()
    sid = _normalize(species)
    if sid in table['species_k0']:
        return table['species_k0'][sid], sid
    for group, members in table['groups'].items():
        if sid in members and group in table['group_k0']:
            return table['group_k0'][group], group
    return table['fallback_k0'], 'fallback'


def pull_newtons(species: str, weight_g: int) -> float:
    """27.f8 原生拉力（牛顿）= 体重kg × (K0 + 0.35·ln(体重kg))。

    官方公式没有对 1kg 以下设下限，ln 为负会让 k 略降（银鲫 193g 实测
    14.47 = K0 15.05 − 0.35·ln(0.193)），所以只把结果钳到正数，
    不额外抬 k，避免小鱼虚胖。
    """
    if type(weight_g) is not int or weight_g <= 0:
        raise ValueError('invalid physical fish weight')
    w_kg = weight_g / 1000.0
    if not math.isfinite(w_kg) or w_kg <= 0:
        raise ValueError('physical fish weight out of float range')
    k0, _source = k0_for(species)
    k = k0 + k_table()['ln_slope'] * math.log(w_kg)
    if k < 1.0:
        k = 1.0
    force = w_kg * k
    if not math.isfinite(force) or not 0 < force <= _FLOAT32_MAX:
        raise ValueError('force outside native float range')
    return force


def calibrated(species, weight_g):
    """返回 (原生力 N, 阶段曲线对象, 参考样本 id)。

    参考样本只决定 f21 的行结构与非力列；力的绝对值由 k 表给出，
    每行两个力列统一按 ``pull / 样本顶层力`` 缩放。
    """
    if type(weight_g) is not int or weight_g <= 0:
        raise ValueError('invalid physical fish weight')
    pull = pull_newtons(species, weight_g)
    # 同鱼种的官服 14/14 实测样本优先：行结构与非力列就是官服原值。
    known = samples()
    key = next((sid for sid in known
                if _normalize(sid) == _normalize(species)), None)
    if key is not None:
        row = known[key]
        scale = pull / float(row['force'])
        stages = copy.deepcopy(row['stages'])
        for stage in stages:
            for name in ('cpglhiegahi', 'fanpgngohlp'):
                stage[name] *= scale
                if not math.isfinite(stage[name]) or abs(stage[name]) > _FLOAT32_MAX:
                    raise ValueError('stage force outside native float range')
        return pull, {'name': '27', 'items': [
            {'type': 26, 'fields': stage} for stage in stages]}, key
    # 没有实测样本：与开源项目一致，按鱼种/习性曲线池给 27.f21 的行结构，
    # 首行第 8 列（张力下限）作 uniform 缩放锚，其余列原样保留。
    pool = fishstamina.curve_rows(species)
    if pool:
        stages = _pool_stages(pool, pull)
        return pull, {'name': '27', 'items': [
            {'type': 26, 'fields': stage} for stage in stages]}, \
            fishstamina.curve_pool_name(species)
    # 连曲线池都读不到（数据文件缺失）：退回 c.carp 样本，行为与旧版一致。
    row = known['c.carp']
    scale = pull / float(row['force'])
    stages = copy.deepcopy(row['stages'])
    for stage in stages:
        for name in ('cpglhiegahi', 'fanpgngohlp'):
            stage[name] *= scale
            if not math.isfinite(stage[name]) or abs(stage[name]) > _FLOAT32_MAX:
                raise ValueError('stage force outside native float range')
    return pull, {'name': '27', 'items': [
        {'type': 26, 'fields': stage} for stage in stages]}, 'c.carp'


def _pool_stages(rows, pull: float) -> list[dict]:
    """把 19 列曲线池行转换成阶段对象，只缩放两个张力列。

    与开源 `buildFightCurves` 完全同口径：``scale = pull / rows[0][8]``；
    时长/角度/次数等非力列不随体重或阶段缩放。
    """
    base = float(rows[0][8])
    if not math.isfinite(base) or base <= 0:
        raise ValueError('fight curve pool has no tension anchor')
    scale = pull / base
    stages = []
    for row in rows:
        if len(row) != len(_STAGE_COLUMNS):
            raise ValueError('fight curve row must have 19 columns')
        fields = {}
        for name, value in zip(_STAGE_COLUMNS, row):
            if name in ('cpglhiegahi', 'fanpgngohlp'):
                value = float(value) * scale
                if not math.isfinite(value) or abs(value) > _FLOAT32_MAX:
                    raise ValueError('stage force outside native float range')
            elif name in _INT_COLUMNS:
                value = int(value)
            else:
                value = float(value)
            fields[name] = value
        stages.append(fields)
    return stages
