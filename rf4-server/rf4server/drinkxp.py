"""饮品经验加成：按口数累加、每款各自封顶，并向上鱼结算提供加成明细。

规则来自 ``data/drink_xp_rules.json``，保存后按 mtime 热加载。
每款饮品各自计时：每次饮用都把该款的有效时间刷新为整段游戏时间，
失效时刻按喝酒时刻起算，离线期间不推进。总口数封顶（默认 50 口），
超限时各款按喝下的口数等比例折算后相加，各自的加成都会计入。
"""
from __future__ import annotations

import json
import math
from fractions import Fraction
import re
import time
from pathlib import Path

from rf4server.weather import WORLD_DAY_SECONDS

RULES_PATH = Path(__file__).resolve().parents[1] / "data/drink_xp_rules.json"
DEFAULT_MAX_PORTIONS = 50

# 结算面板「奖励」卡（310 pblgcopjhff.dmcgapifbdm 元素 liampcgfchp）的
# kodcfpihaig 枚举。2026-11-10 反汇编 RUIPlayerProgressStackItemExpBonus
# .OnInvalidate（RVA 0x8c97b0）→ jblbpkhihgh.mjabjooddal / plihhdiikom
# （RVA 0x12a06b0 / 0x12a0a80）得到 switch 分支，再用 global-metadata
# 字符串字面量池（按字典序相邻）逐条对上本地化键：
#   1=UL渔具  2=L渔具  3=ML渔具  4=高级
#   55=酒兴(ExpAlco)  56=奖金体验(Exp，默认)  57=欢乐时光(ExpHappyHour)
#   58=双倍经验(ExpDoubleXP)  59=经验加倍！(ExpNonAlco)
# 不在表里的值（例如旧配置误写的 6/7/9）客户端一律走 default，显示「奖金体验」。
KIND_ROD_UL = 1
KIND_ROD_L = 2
KIND_ROD_ML = 3
KIND_PREMIUM = 4
KIND_ALCOHOL = 55
KIND_XP_BONUS = 56
KIND_HAPPY_HOUR = 57
KIND_DOUBLE_XP = 58
KIND_NONALCOHOL = 59
_cache: tuple[int, dict] | None = None


def rules() -> dict:
    """返回加成规则；文件改动后下一次调用即生效。"""
    global _cache
    stamp = RULES_PATH.stat().st_mtime_ns
    if _cache is None or _cache[0] != stamp:
        _cache = (stamp, json.loads(RULES_PATH.read_text("utf-8")))
    return _cache[1]


def schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS player_drink_xp(
        userid INTEGER NOT NULL, item_id TEXT NOT NULL, portions INTEGER NOT NULL,
        remaining_seconds REAL NOT NULL, PRIMARY KEY(userid,item_id))""")


def grant(c, userid, item_id):
    """记一口；同款最多累计到上限，并把该款的有效时间重新拉满。"""
    config = rules()
    spec = config["items"].get(item_id)
    if spec is None:
        return
    limit = int(config.get("max_portions", DEFAULT_MAX_PORTIONS))
    duration = spec["game_hours"] * WORLD_DAY_SECONDS / 24
    c.execute("""INSERT INTO player_drink_xp VALUES(?,?,1,?)
        ON CONFLICT(userid,item_id) DO UPDATE SET
        portions=MIN(?,portions+1),remaining_seconds=excluded.remaining_seconds""",
              (userid, item_id, duration, limit))


def elapse(c, userid, seconds):
    c.execute("UPDATE player_drink_xp SET remaining_seconds=MAX(0,remaining_seconds-?) WHERE userid=?",
              (max(0, seconds), userid))
    c.execute("DELETE FROM player_drink_xp WHERE userid=? AND remaining_seconds<=0", (userid,))


def status(c, userid) -> dict:
    """当前生效的加成：分类百分比、总倍率与逐款明细。

    百分比单位是“百分点”（5.5 表示 +5.5%）。总口数封顶（默认 50 口）；
    超限时各款按自己喝下的口数等比例折算，再按各自百分比相加，
    不会出现「一款喝满、别的款整个不算」。
    """
    config = rules()
    limit = int(config.get("max_portions", DEFAULT_MAX_PORTIONS))
    active = []
    for row in c.execute("SELECT item_id,portions,remaining_seconds FROM player_drink_xp "
                         "WHERE userid=? AND remaining_seconds>0", (userid,)):
        spec = config["items"].get(row["item_id"])
        if spec is None:
            continue
        active.append({
            "item_id": row["item_id"],
            "portions": min(limit, int(row["portions"])),
            "percent_per_serving": float(spec["percent_per_serving"]),
            "alcohol": bool(spec.get("alcohol", True)),
            "remaining_seconds": float(row["remaining_seconds"]),
        })
    # 2026-11-11 用户口径：总口数还是封顶 50 口，但各款的加成都要算——
    # 超限时按各自喝下的口数等比例折算，不能把弱酒整个丢弃（旧逻辑会）。
    total = sum(max(0, int(item["portions"])) for item in active)
    scale = min(1.0, limit / total) if total > 0 else 1.0
    alcohol = non_alcohol = 0.0
    used = 0.0
    for item in sorted(active, key=lambda row: row["percent_per_serving"], reverse=True):
        take = max(0.0, float(item["portions"]) * scale)
        if take <= 0:
            continue
        used += take
        value = item["percent_per_serving"] * take
        if item["alcohol"]:
            alcohol += value
        else:
            non_alcohol += value
    return {"portions": int(round(used)), "limit": limit,
            "alcohol_percent": round(alcohol, 6),
            "nonalcohol_percent": round(non_alcohol, 6),
            "percent": round(alcohol + non_alcohol, 6),
            "multiplier": 1 + (alcohol + non_alcohol) / 100,
            "items": active}


def multiplier(c, userid):
    return status(c, userid)["multiplier"]


def reward_rows(status_dict: dict) -> list[dict]:
    """上鱼结算面板里的「奖励」卡片（5004 kkdcklpbnek，枚举 kodcfpihaig）。

    官方界面上这一排是「奖励 +N XP 酒兴 / 高级 / 欢乐时光 / 奖金体验」，
    与 306（``pgnhniiedkf``，记录通道）不是一回事。每张卡片只带枚举和
    这次加成换来的经验值，文案由客户端按枚举取本地化文本。

    ``status_dict`` 需要 ``base_xp``（未加成的本次经验）与两个百分比。
    客户端对字典里没有的枚举会直接跳过，不会崩，所以可以安全地一次
    探测多个枚举（``reward_probe``，经验值 1000 递增便于区分）。
    """
    config = rules().get("result_bonus") or {}
    if not config.get("enabled", True) or not config.get("reward_cards", True):
        return []
    probe = config.get("reward_probe")
    if probe:
        return [{"type": int(kind), "xp": 1000 * (i + 1)}
                for i, kind in enumerate(probe)]
    base = float(status_dict.get("base_xp") or 0)
    rows = []
    for key, percent_key, default in (
            ("alcohol_reward_type", "alcohol_percent", KIND_ALCOHOL),
            ("nonalcohol_reward_type", "nonalcohol_percent", KIND_NONALCOHOL)):
        percent = float(status_dict.get(percent_key) or 0)
        kind = config.get(key, default)
        if kind is None or percent <= 0:
            continue
        # 向上取整：官服样本 base 14657、酒兴 60% 显示 8,795（8794.2 进位），
        # 而 100% / 200% 两类整除，不受影响。
        rows.append({"type": int(kind), "xp": int(math.ceil(base * percent / 100.0))})
    return rows


_ROD_GRADE_RE = re.compile(r"(\d+)(UL|ML|L)(?![A-Z])", re.IGNORECASE)


# 用户 2026-11-10 口径：手竿等能对上轻/超轻档的竿走 UL/L/ML 渔具卡；
# 底杆（picker/feeder）和海杆（pilkr）这类不给渔具档位，经验加成一律走
# 「奖金体验」卡。其它竿先看型号调性，再看加成档位。
_BONUS_XP_ROD_PREFIXES = ("picker_", "feeder_", "pilkr_")
_ROD_HEAVY_RE = re.compile(r"(?<![A-Z])(?:XH|MH|H|M)(?![A-Z])")
_GRADE_BY_MULTIPLIER = {2.0: KIND_ROD_UL, 1.5: KIND_ROD_L, 1.25: KIND_ROD_ML}


def _rod_grade_kind(rod_id, multiplier=None) -> int | None:
    """竿型 → 奖励卡枚举：1=UL、2=L、3=ML；判不出轻量档时返回 None。

    规则（用户 2026-11-10）：

    0. 底杆/海杆（``picker_*``/``feeder_*``/``pilkr_*``）→ None，
       经验加成一律走「奖金体验」卡，不借用渔具档位；
    1. 型号自带调性（``spin_10001_S60ML``、``cast_10159_F66L_be``、
       ``tele_10175_5`` 之类手竿、``bolo_10023_700ML``）→ 1/2/3；
    2. 型号写明重型/中型调性（``PF88H``、``270M``、``P300-MH``、``XF88XH``）
       → None，调用方放进「奖金体验」卡；
    3. 型号看不出调性（手竿 ``tele_10175_5``、``match_10118_3_9``）→
       按加成档位兜底（2.0=UL、1.5=L、1.25=ML）；
    4. 仍判不出 → None（奖金体验）。
    """
    if not rod_id:
        return None
    text = str(rod_id).upper()
    if text.lower().startswith(_BONUS_XP_ROD_PREFIXES):
        return None
    probe = text.replace("ULL", "UL")
    kinds = {"UL": KIND_ROD_UL, "ML": KIND_ROD_ML, "L": KIND_ROD_L}
    match = _ROD_GRADE_RE.search(probe)
    if match:
        return kinds.get(match.group(2).upper())
    for segment in probe.split("_"):
        if segment in kinds:
            return kinds[segment]
    if _ROD_HEAVY_RE.search(probe):
        return None
    if multiplier:
        return _GRADE_BY_MULTIPLIER.get(round(float(multiplier), 4))
    return None


def result_bonus_items(status_dict: dict) -> list[dict]:
    """310 ``pblgcopjhff.dmcgapifbdm`` 里的「奖励」行清单。

    客户端 ``RUIPlayerProgressModernWidget.nhmpebihacm`` 遍历这个数组，
    只有 ``fopbhlmkcpe == 9`` 的元素才创建 ``oajndoejjkh`` 行，最终渲染成
    ``RUIPlayerProgressStackItemExpBonus``（官服结算界面那排「奖励 +N XP」卡）。

    客户端显示逻辑是「点数经验 = 310 总经验 − 奖励卡之和」，所以这里按
    各项倍率的贡献把「总经验 − 捕鱼基础经验」分摊到渔具/高级/饮料卡上，
    保证合计精确等于差额。
    """
    config = rules().get("result_bonus") or {}
    if not config.get("enabled", True) or not config.get("result_bonus_items", False):
        return []
    probe = config.get("result_bonus_probe")
    if probe:
        # 探测：一次发多个枚举，经验值 1000 递增，界面文案会告诉我们哪个是酒兴。
        return [{"kind": int(kind), "xp": 1000 * (i + 1), "percent": 0.0}
                for i, kind in enumerate(probe)]
    total = int(status_dict.get("total_xp") or 0)
    if total <= 0:
        return []
    breakdown = status_dict.get("breakdown") or {}
    drink = Fraction(str(breakdown.get("drink_multiplier") or 1))
    equipment = Fraction(str(breakdown.get("equipment_multiplier") or 1))
    premium = Fraction(str(breakdown.get("premium_multiplier") or 1))
    happy = Fraction(str(breakdown.get("happy_hour_multiplier") or 1))
    # 捕鱼核心经验（鱼种×重量×钓法，不含任何奖励倍率）。取整后与总经验相减，
    # 保证客户端「点数经验 = 总经验 − 奖励卡之和」正好落在整数上。
    core = round(total / max(Fraction(1, 10**9), drink * equipment * premium * happy))
    diff = total - core
    if diff <= 0:
        return []
    factors = []
    alcohol = Fraction(str(status_dict.get("alcohol_percent") or 0))
    nonalcohol = Fraction(str(status_dict.get("nonalcohol_percent") or 0))
    if alcohol > 0:
        factors.append((int(config.get("alcohol_type", KIND_ALCOHOL)), alcohol / 100))
    if nonalcohol > 0:
        factors.append((int(config.get("nonalcohol_type", KIND_NONALCOHOL)), nonalcohol / 100))
    if equipment > 1:
        # 轻量路亚竿按 UL/L/ML 发渔具卡；其它竿型（picker/feeder/bolo…）
        # 的奖金加成走「奖金体验」卡，不能只并进点数经验里看不见。
        kind = _rod_grade_kind(status_dict.get("rod_id"), equipment) or KIND_XP_BONUS
        factors.append((kind, equipment - 1))
    if premium > 1:
        factors.append((KIND_PREMIUM, premium - 1))
    if happy > 1:
        # 欢乐时光走客户端自己的枚举 57；旧配置的 9 会落到默认「奖金体验」，
        # 和酒兴卡撞成两张同文案的卡。
        factors.append((int(config.get("exp_type", KIND_HAPPY_HOUR)), happy - 1))
    weight = sum(value for _, value in factors)
    if weight <= 0:
        return []
    rows, used, cumulative = [], 0, 0
    for kind, value in factors:
        # Round cumulative shares, not each card independently. Small awards
        # otherwise overdraw the remainder, and float arithmetic loses int64 XP.
        cumulative += value
        target = round(diff * cumulative / weight)
        xp = target - used
        used = target
        if xp > 0:
            rows.append({"kind": kind, "xp": xp,
                         "percent": round(float(value * 100), 4)})
    return rows



def reward_alias() -> bytes:
    """奖励卡片数组在 801 里的别名（客户端 ``njhhjeijlim`` 类型表的十进制键）。

    结算面板的「奖励 +N XP 酒兴」走 ``801.jofdadhnlgd``（plhpmhpadcg[]，811），
    实测别名 **173**（同表 onobdmohahp=61、mocgolkdmnh=115、kkdcklpbnek=201
    全部吻合，见 ``data/type_aliases.json``）。配置写错时回落到实测值。
    """
    config = rules().get("result_bonus") or {}
    value = str(config.get("reward_alias") or "173").encode("ascii", "ignore")
    if not value.isdigit() or len(value) > 3:
        value = b"173"
    return value


def _filetime_now() -> int:
    """当前 UTC 的 FILETIME（100ns 自 1601）。用作 306 的 ``pafgjdfomlj``。"""
    return int((time.time() + 11644473600) * 10_000_000)


def bonus_rows(status_dict: dict) -> list[dict]:
    """整理成 14/4 结算面板的「奖励」行（306 ``pgnhniiedkf``）。

    官服实测（2026-11-09 截图）：
        ML 渔具  +4 XP   （枚举 5）
        经验加倍! +1 XP  （枚举 7）
    两张卡都是蓝色/绿色圆形图标 + 「奖励」标签 + 「+N XP」+ 名称，点开有说明文本，
    与「个人最佳」纪录卡完全不同。

    306 五个字段的含义（按客户端 ``RUIPlayerProgressModernWidget.cmeohkcpjge``
    的判定 ``object+0x1c > 15`` 反推）：

    * ``fopbhlmkcpe`` ogabdjigcde 枚举  奖励类型
    * ``knhkjpdnldl`` Int32            这张卡加的经验值
    * ``pafgjdfomlj`` Int64            **奖励时间戳（FILETIME）**，高位必须非零，
                                       否则客户端不建「奖励」卡，只落成「个人最佳」
    * ``cfchmikbcpd`` Single           百分比
    * ``hgefgofokjb`` str32            客户端不读，留 null

    ``probe_types`` 是排障配置：一次发多个枚举，经验值按序号递增（1000/2000…），
    上鱼界面上哪张卡写「酒兴」就能直接反推枚举。
    """
    config = rules().get("result_bonus") or {}
    if not config.get("enabled", True):
        return []
    if not config.get("bonus_rows", True):
        return []
    stamp = _filetime_now()
    probe = config.get("probe_types")
    if probe:
        return [{"type": int(kind), "percent": 0.0,
                 "int32": 1000 * (i + 1), "int64": stamp}
                for i, kind in enumerate(probe)]
    rows = []
    base = float(status_dict.get("base_xp") or 0)
    # 306 是纪录通道，类型号是另一套 ogabdjigcde 枚举（4~7 在实测里显示
    # 「个人最佳」），和 310 奖励卡的 kodcfpihaig 数值空间不同，所以用
    # record_* 独立键，避免和酒兴卡的 55/59 混用。
    if status_dict.get("alcohol_percent"):
        percent = float(status_dict["alcohol_percent"])
        # 官服卡片只显示「+N XP」和名称，percent 留 0、text 留 null。
        rows.append({"type": int(config.get("record_alcohol_type", 6)), "percent": 0.0,
                     "int32": int(math.ceil(base * percent / 100.0)),
                     "int64": stamp})
    if status_dict.get("nonalcohol_percent"):
        percent = float(status_dict["nonalcohol_percent"])
        rows.append({"type": int(config.get("record_nonalcohol_type", 7)), "percent": 0.0,
                     "int32": int(math.ceil(base * percent / 100.0)),
                     "int64": stamp})
    return rows
