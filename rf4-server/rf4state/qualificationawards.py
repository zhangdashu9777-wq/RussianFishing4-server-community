"""Qualification awards backed by recorded, condition-matching catches.

All eight permanent qualifications share one ledger table. Each landing may
advance the first unfinished stage of every category whose conditions match.
Completing a stage writes a profile badge (DTO5010); completing the final
stage grants that category's cup, and all eight cups grant the total cup.

计数维度来自条件字段 ``kecjbbmcegl``（cgjicfailpf），不是每种条件都按
“每条鱼”计数；见 ``_match_key`` 的说明。判定原则是**已知则严格、未知则
放宽**：只有拿到能证明不符合的现场数据时才拒绝这条鱼，避免某个未收录的
鱼饵让任务永远无法完成。
"""
from functools import lru_cache
import json
from pathlib import Path

from rf4state import baitkinds, profileawards


# 资格任务水深下限的允许误差（米）：用户 2026-11-13 要求 ±0.5 米。
# 客户端 14/7 的 halihhfpmih 本身在深水点会少报 1.2~1.4 米，留出边界
# 余量，避免玩家在临界深度反复试也判不过。
DEPTH_TOLERANCE_M = 0.5


@lru_cache(maxsize=1)
def _catalogue():
    path = Path(__file__).resolve().parents[1] / "data" / "qualification_defs.json"
    return json.loads(path.read_text(encoding="utf-8"))["qualifications"]


@lru_cache(maxsize=1)
def _all_stages():
    """Qualification id -> tuple of stages; each stage is a tuple of rules."""
    return {category["id"]: tuple(
        tuple(condition["raw_fields"] for task in stage["tasks"]
              for condition in task["conditions"])
        for stage in category["stages"])
        for category in _catalogue()}


@lru_cache(maxsize=1)
def _cups():
    return {category["id"]: category["reward_items"][0] for category in _catalogue()}


# 竿类型枚举 celffbjpmma（物品定义 +0xa4，见 playerrecords.casting_equipment_types）：
#   1 spin  2 cast  3 tele  4 bolo  5 match  6 rouba  7/8 ffish
#   9 picker  10 feeder  11 carp  12 jerk  13 spod  14 mark  15 pilkr  16 boatr
# 资格类别 → 允许的竿类型。条件里的 kmhbdgfcbfd 是同一枚举的子集；这里补上
# 类别级限制，避免无 kmh 的条件（例如“累计 10 条”）把手竿的鱼也算进鲤鱼、
# 飞德等其它资格。汲钩由钓组类型 [6] 限定，竿不限。
_ALLOWED_ROD_TYPES = {
    1: frozenset({1, 2, 6, 12}),   # 传统纺车：spin/cast/传统轮/jerk
    2: frozenset(range(1, 17)),    # 汲钩：竿不限，钓组类型限定
    3: frozenset(),                # 轻/超轻：竿型不限，只按竿力量标签判定
    4: frozenset({3}),             # 手竿（tele）
    5: frozenset({4, 5}),          # 博洛尼亚 / 赛竿
    6: frozenset({9, 10}),         # 飞德 / 改良飞德（picker）
    7: frozenset({11, 13, 14}),    # 鲤鱼 / 投饵 / 标记竿
    8: frozenset({15, 16}),        # 海洋：船竿 / 岸竿
}

# 计数维度 kecjbbmcegl（cgjicfailpf）。官服任务描述逐条对照：
#   0 “钓获 N 条…”                 每条鱼各记一次
#   1 “用 N 种不同的拟饵/鱼饵”      按饵 systemId 去重
#   2 “使用每种以下的拟饵…”          按拟饵类型去重（imppbceanki 指定的类型）
#   3 “使用 N 种不同味道的颗粒饵”    按饵 systemId 去重
#   4 “钓获 N 种鱼”                  按鱼种去重
#   5 “使用每种飞德/底部发丝钓组”    按钓组类型去重
_COUNT_EACH = 0
_COUNT_BAIT = 1
_COUNT_LURE_TYPE = 2
_COUNT_FLAVOR = 3
_COUNT_SPECIES = 4
_COUNT_RIG = 5


def _jig_stages():
    return _all_stages()[2]


@lru_cache(maxsize=1)
def targets():
    """Every condition id -> required count, across all eight qualifications."""
    return {rule["cahhdnicmbn"]: rule["ljnnpokapig"]
            for stages in _all_stages().values() for stage in stages for rule in stage}


def jig_targets():
    """Backward-compatible alias; the progress encoder needs all condition targets."""
    return targets()


def _schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS qualification_jig_catches(
        userid INTEGER NOT NULL, condition_id INTEGER NOT NULL, match_key TEXT NOT NULL,
        guid BLOB NOT NULL, rig_type INTEGER NOT NULL,
        PRIMARY KEY(userid,condition_id,match_key))""")


def _badge_schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS qualification_badges(
        userid INTEGER NOT NULL, qualification_id INTEGER NOT NULL,
        stage INTEGER NOT NULL, awarded_at REAL,
        PRIMARY KEY(userid, qualification_id, stage))""")


def _matches(rule, fish, rig_type, rod_type=None, rod_power=None,
             rod_strict=True, line_style=None, cast_dist=None,
             depth_m=None, game_hour=None, line_strength=None,
             lure_size=None, animation=None, from_shore=None):
    """条件是否由这条鱼满足。``fish`` 来自 catch_history 的整行。

    ``rod_strict=False`` 供历史进度迁移使用：旧记录没有竿力量标签，
    不能因此把轻/超轻的历史进度全部判死；饵/鱼种/重量等仍有记录，
    照常判定。``line_style`` 是主线材质（1 尼龙 / 2 碳氟 / 0 其它），
    ``cast_dist`` 是本次抛竿距离（米），未知时对应条件放宽。

    以下参数来自客户端运行时状态，全部由 ``handlers`` 从 14/2 与 14/7
    解出：``depth_m`` 是饵所在深度（米），``game_hour`` 是游戏内小时
    0..23，``line_strength`` 是主线强度（公斤），``lure_size`` 是拟饵
    尺寸档（1 小型 … 6 超级巨大），``animation`` 是 14/7 的
    ``lanebkckgpi``（``fhiclnhgoge`` 位掩码，64 = 顺水漂流），
    ``from_shore`` 表示这杆是否从岸边抛（用户口径：岸边 = 没在船上；
    14/2 的 ``kojjcjhpejj`` 为真时表示在船上，此时岸边条件不计入）。
    """
    # 条件里的竿类型子集；rod_type 未知时不做额外限制。
    if rule.get("kmhbdgfcbfd") and rod_type and rod_type not in rule["kmhbdgfcbfd"]:
        return False
    # 竿力量标签（befnkekakei）：1 超轻 2 轻 3 中轻 4 中 5 中重 6 重 7 超重。
    # 轻/超轻资格按用户口径只看鱼竿能力，不看竿型；能力读不到就不计入。
    if rod_strict and rule.get("bpcdghohdlf"):
        if rod_power is None or rod_power not in rule["bpcdghohdlf"]:
            return False
    if rule["aijfabckckk"] and rig_type not in rule["aijfabckckk"]:
        return False
    # llnemibmadi 是体型档 dohoaehalpj：3 = 上星（奖杯），4 = 上蓝冠。
    # 任务描述里的“稀有鱼”指的就是这两个档位，不是鱼种罕见性。
    if rule["llnemibmadi"] and fish["grade"] not in rule["llnemibmadi"]:
        return False
    if rule["kpibcoeckpk"] and fish["place"] not in rule["kpibcoeckpk"]:
        return False
    species = rule["okjbdjjgihe"]
    if species and fish["species"] not in {sid.replace(".", "_") for sid in species}:
        return False
    lower, upper = rule["lmpohjeehpe"], rule["ohffepleknl"]
    if (lower or upper) and not (lower <= fish["weight_g"] / 1000 <= upper):
        return False
    bait = fish["bait"]
    # mode1 的“不同拟饵/不同鱼饵”：按类别段校验饵的种类（条件本身没有
    # 类型字段）。纺车线（1xxx）只算拟饵，手竿线（4xxx）只算鱼饵；
    # 海洋线（8xxx）文案是“拟饵和鱼饵”，两者都算。
    mode = int(rule.get("kecjbbmcegl") or 0)
    qualification = int(rule["cahhdnicmbn"]) // 1000
    if mode == _COUNT_BAIT and bait is not None:
        if qualification == 1 and not baitkinds.has_lure(bait):
            return False
        if qualification == 4 and not baitkinds.has_bait(bait):
            return False
    # ogdmdeepomp：描述里点名的鱼饵 systemId（蚯蚓、苍蝇饵、各种面团）。
    named = rule.get("ogdmdeepomp")
    if named and bait is not None and bait not in named:
        return False
    # imppbceanki：拟饵类型。用鱼饵的渔获不算“使用旋转亮片/勺子…”；
    # 收录在 lures.csv 但不属于目标类型的软饵同样不算。只有完全未知的
    # 物品（csv 里没有）才放宽，避免未收录物品卡死任务。
    wanted = set(rule.get("imppbceanki") or ())
    if wanted and bait is not None:
        types = baitkinds.lure_types(bait)
        if types:
            if not (types & wanted):
                return False
        elif baitkinds.has_lure(bait) or baitkinds.has_bait(bait):
            return False
    # miodejimbap：鱼饵类别（幼虫/昆虫/颗粒/人造玉米）。拟饵不满足鱼饵类别；
    # 蚯蚓、面团等已知但不属于目标类别的饵同样不算。
    kinds = set(rule.get("miodejimbap") or ())
    if kinds and bait is not None:
        found = baitkinds.bait_kinds(bait)
        if found:
            if not (found & kinds):
                return False
        elif baitkinds.has_bait(bait) or baitkinds.has_lure(bait):
            return False
    # adfoflagmpf 长度下界（毫米）/ dggdjkodemm 上界。
    # 拟饵条件用厘米（3301 的 4 = 4cm = 40mm）；颗粒鱼饵条件用毫米
    # （7201 的 10 = 不超过 10mm）。0 与 ±3.4e38 都表示“无限制”。
    low_mm = rule.get("adfoflagmpf") or 0.0
    high_cm = rule.get("dggdjkodemm") or 0.0
    low_limited = 0.0 < low_mm < 3.0e38
    high_limited = 0.0 < high_cm < 3.0e38
    if (low_limited or high_limited) and bait is not None:
        if baitkinds.has_lure(bait):
            length = baitkinds.lure_length_mm(bait)
            high_mm = high_cm * 10
        elif baitkinds.has_bait(bait):
            length = baitkinds.bait_length_mm(bait)
            high_mm = high_cm
        else:
            length = None
            high_mm = high_cm
        if length is not None:
            if low_limited and length < low_mm:
                return False
            if high_limited and length > high_mm:
                return False
    # lpijominkpi：鱼种罕见性（0 常见 / 1 罕见 / 2 极其罕见）。
    # 全表只有 8603「钓获罕见或极其罕见的鱼种」用它；描述里的“稀有鱼”
    # 一律走上面的 llnemibmadi（上星/上蓝冠）。
    rarity = rule.get("lpijominkpi")
    if rarity and fish["rarity"] is not None and fish["rarity"] not in rarity:
        return False
    # kgdcbmmmana：主线材质（1 尼龙 / 2 碳氟）。4502 的描述是
    # “尼龙线或碳塑线”；材质未知（没装线/读不到）时放宽。
    wire = rule.get("kgdcbmmmana")
    if wire and line_style is not None and line_style not in wire:
        return False
    # pnjgebkoipk：抛竿距离下限（米），5402「竞赛竿 30 米」用。
    distance = rule.get("pnjgebkoipk") or 0.0
    if distance > 0 and cast_dist is not None and cast_dist < distance:
        return False
    # fhhfilahffi：这条鱼获得的经验值下限。
    if rule.get("fhhfilahffi") and fish["xp"] is not None:
        if fish["xp"] < rule["fhhfilahffi"]:
            return False
    # ejpaclaplhg：顺水漂流。条件值是 RigAnimationType 位掩码（64 =
    # kRigAnimationType_StreamMoving），14/7 的 lanebkckgpi 上报的是同一
    # 枚举。没收到 14/7（无法证明当时在漂流）就不计入。
    drift = int(rule.get("ejpaclaplhg") or 0)
    if drift:
        if animation is None or not (int(animation) & drift):
            return False
    # bajehibbpok：饵所在深度下限（米）。13/4 米与海洋 120 米都用它。
    # 判定允许 -0.5 米误差（用户 2026-11-13 要求）：depth_m + 0.5 >= 下限
    # 即算通过，3.5 米也算满足 4 米。
    min_depth = rule.get("bajehibbpok") or 0.0
    if 0.0 < min_depth < 3.0e38:
        if depth_m is None or depth_m + DEPTH_TOLERANCE_M < min_depth:
            return False
    # nhceminnkcd：主线强度上限（公斤）。4502 的描述是“线强度 1.5 公斤
    # 以下”，字段值 1.5 就是上限。
    line_cap = rule.get("nhceminnkcd") or 0.0
    if 0.0 < line_cap < 3.0e38:
        if line_strength is None or line_strength > line_cap:
            return False
    # ifjkeifehfm：拟饵尺寸档（cbjenjdnflh，1 小型 … 6 超级巨大）。
    size_need = rule.get("ifjkeifehfm")
    if size_need:
        if lure_size is None or int(lure_size) != int(size_need):
            return False
    # nfgfflpekpb：bigoobeakeb 位掩码，1 = 岸边、4 = 夜间（23:00~04:00）。
    place_flag = int(rule.get("nfgfflpekpb") or 0)
    if place_flag:
        if place_flag & 1 and from_shore is False:
            # 用户口径：岸边 = 没在船上。14/2 的 kojjcjhpejj 为真表示
            # 客户端在船上（抓包里 true 的样本都在 20~81 米深水/海图），
            # 这种抛竿不算“从岸边”。
            return False
        if place_flag & 4:
            if game_hour is None or not (game_hour >= 23 or game_hour < 4):
                return False
    return True


def _match_key(rule, fish, rig_type, guid):
    """按条件的计数维度给这条鱼一个去重键；None 表示不能计入该条件。"""
    mode = int(rule.get("kecjbbmcegl") or 0)
    bait = fish["bait"]
    if mode == _COUNT_SPECIES:
        return fish["species"]
    if mode == _COUNT_BAIT:
        return "bait:" + bait if bait else None
    if mode == _COUNT_LURE_TYPE:
        if not bait or not baitkinds.has_lure(bait):
            return None
        types = baitkinds.lure_types(bait)
        wanted = set(rule.get("imppbceanki") or ())
        matched = (types & wanted) if wanted else types
        return "ltype:%d" % min(matched) if matched else None
    if mode == _COUNT_FLAVOR:
        if not bait:
            return None
        # 颗粒饵按“味道”去重：同味道的 8/14/18/24 毫米算一种。
        return "flavor:" + (baitkinds.bait_flavor(bait) or bait)
    if mode == _COUNT_RIG:
        return "rig:%d" % int(rig_type or 0)
    return bytes(guid).hex()


def _grant_badge(c, userid, qualification_id, stage, at):
    c.execute("INSERT OR IGNORE INTO qualification_badges"
              "(userid,qualification_id,stage,awarded_at) VALUES(?,?,?,?)",
              (userid, qualification_id, stage, at))


def record_catch(c, userid, guid, rig_type, rod_type=None, rod_power=None,
                 advanced=None, line_style=None, cast_dist=None,
                 depth_m=None, game_hour=None, line_strength=None,
                 lure_size=None, animation=None, from_shore=None):
    """Advance every matching qualification inside the authoritative landing transaction.

    ``rod_type`` is the native celffbjpmma rod enum and ``rod_power`` the
    befnkekakei power label (1 ultralight, 2 light, …). The category-level set
    keeps a hand-rod catch from advancing spinning, feeder or carp
    qualifications; the light/ultralight line is scoped by the rod power label
    instead of the rod type.

    ``advanced``（可选 set）只收到**本次真正写入进度**的条件 id。以前这里
    收集的是当前阶段的全部条件，结果阶段里早已完成的任务也被写回 14/4，
    上鱼界面每条鱼都会反复弹“完成了 N 任务资格”。只回传新增进度行对应
    的条件，历史完成的任务就不会再出现；本次刚好达标的任务仍会显示完成。
    """
    fish = c.execute("""SELECT h.*,a.level FROM catch_history h
        JOIN accounts a ON a.userid=h.userid WHERE h.userid=? AND h.guid=?""",
                     (userid, guid)).fetchone()
    if fish is None or fish["level"] < 10:
        return
    _schema(c)
    _badge_schema(c)
    if c.execute("SELECT 1 FROM qualification_jig_catches WHERE userid=? AND guid=?",
                 (userid, guid)).fetchone():
        return
    counts = {row[0]: row[1] for row in c.execute(
        "SELECT condition_id,COUNT(*) FROM qualification_jig_catches "
        "WHERE userid=? GROUP BY condition_id", (userid,))}
    stages_by_qualification = _all_stages()
    cups = _cups()
    changed = False
    for qualification_id, stages in stages_by_qualification.items():
        # 轻/超轻没有**类别级**竿型限制（手竿、飞德只要力量标签对就行），
        # 但条件自己写了 kmhbdgfcbfd 的仍按条件走：3302/3501/3601 明确写
        # 了 [1,2]（纺车/枪柄），用户要求按官方限制。
        if qualification_id != 3:
            allowed = _ALLOWED_ROD_TYPES.get(qualification_id)
            if allowed and rod_type and rod_type not in allowed:
                continue
        if c.execute("SELECT 1 FROM profile_awards WHERE userid=? AND item_id=?",
                     (userid, cups[qualification_id])).fetchone():
            continue
        for number, stage in enumerate(stages, 1):
            missing = [rule for rule in stage
                       if counts.get(rule["cahhdnicmbn"], 0) < rule["ljnnpokapig"]]
            if not missing:
                continue
            for rule in missing:
                if not _matches(rule, fish, rig_type, rod_type, rod_power,
                                line_style=line_style, cast_dist=cast_dist,
                                depth_m=depth_m, game_hour=game_hour,
                                line_strength=line_strength,
                                lure_size=lure_size, animation=animation,
                                from_shore=from_shore):
                    continue
                key = _match_key(rule, fish, rig_type, guid)
                if key is None:
                    continue
                condition = rule["cahhdnicmbn"]
                inserted = c.execute("INSERT OR IGNORE INTO qualification_jig_catches "
                                     "VALUES(?,?,?,?,?)",
                                     (userid, condition, key, guid, rig_type))
                counts[condition] = counts.get(condition, 0) + inserted.rowcount
                if inserted.rowcount > 0:
                    changed = True
                    # 只有本次新增了进度行的条件才回传 14/4。阶段里已经
                    # 达标的任务不在 missing 里，不会进 advanced；同饵重复
                    # 上鱼被 OR IGNORE 吞掉时也不算推进。
                    if advanced is not None:
                        advanced.add(condition)
            if all(counts.get(rule["cahhdnicmbn"], 0) >= rule["ljnnpokapig"]
                   for rule in stage):
                _grant_badge(c, userid, qualification_id, number, fish["caught_at"])
                changed = True
                if number == len(stages):
                    profileawards._grant(c, userid, f"qualification:{qualification_id}",
                                         cups[qualification_id], fish["caught_at"],
                                         "qualification")
                    sync_total(c, userid)
            # One landing advances only the current stage of each category.
            break
    return changed


# Existing callers of the jig-only name keep working.
record_jig_catch = record_catch


def progress(userid, connection=None):
    """按条件列出的已记录渔获；可复用调用方事务里的连接。

    14/4 结算要把刚写入的进度带回上鱼界面，必须和记账用同一个连接，
    否则会读到事务外的旧数据。
    """
    c = connection if connection is not None else profileawards.conn()
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                     "AND name='qualification_jig_catches'").fetchone():
        return []
    return c.execute("""SELECT j.condition_id,j.rig_type,h.*
        FROM qualification_jig_catches j JOIN catch_history h
        ON h.userid=j.userid AND h.guid=j.guid WHERE j.userid=?
        ORDER BY j.condition_id,h.caught_at,h.guid""", (userid,)).fetchall()


def badges(userid):
    """Completed qualification stages shown as profile badges (DTO5010)."""
    c = profileawards.conn()
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                     "AND name='qualification_badges'").fetchone():
        return []
    return c.execute("""SELECT qualification_id,stage,awarded_at
        FROM qualification_badges WHERE userid=? ORDER BY qualification_id,stage""",
                     (userid,)).fetchall()


def sync_total(c, userid):
    """The eight individually earned cups are durable proof of full completion."""
    required = {item for category in _catalogue() for item in category["reward_items"]}
    rows = c.execute("""SELECT a.item_id,a.awarded_at FROM profile_awards a
        WHERE a.userid=? AND substr(a.item_id,1,5)='qual_' AND (a.source<>'inventory' OR EXISTS(
            SELECT 1 FROM inventory i WHERE i.userid=a.userid AND i.guid=a.guid
            AND i.item_id=a.item_id AND i.count>0 AND NOT EXISTS(
                SELECT 1 FROM discarded d WHERE d.userid=i.userid AND d.guid=i.guid)))""",
                     (userid,)).fetchall()
    cups = {row["item_id"]: row["awarded_at"] for row in rows if row["item_id"] in required}
    if cups.keys() == required and not any(row["item_id"] == "qual_total_cup" for row in rows):
        dates = list(cups.values())
        profileawards._grant(c, userid, "qualification:total", "qual_total_cup",
                             max(dates) if all(dates) else None, "qualification")
