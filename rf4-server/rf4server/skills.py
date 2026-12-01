"""玩家进度（5/1）响应构造与技能大类对象（9/3 挖饵回包用）。

5/1 的 DTO 是 `hbhfmnncgfk`（网络类型 311），字段顺序：

    ifieemgdomp     int       未知计数
    fmnfmoeopif     ficpllhkhbp[]   11 个技能大类
    olccocjinkf     int64
    ejljipgbpfm     bool

`ficpllhkhbp`（网络类型 312）：
    ndnngghaelp     int       大类 id（1..11）
    ggflehiachl     float     大类进度（百分数，客户端进度条除以 100）
    oalocpjcokm     float     大类数值
    hfahneklkcp     bkedogkggfj[]   子技能列表

`bkedogkggfj`（网络类型 313）：
    iiijkdapekg     int       子技能 id
    dlmaaeecbci     float     解锁所需的大类进度（恒为阈值，官服抓包确认）
    dgpphdckegl     int       子技能类别（决定图标/名称分组）
    dfmeofjoiio     int       卡片显示的技能等级（`lbkkhlejbmf.dfmeofjoiio`）
    oalocpjcokm     int
    nlhmndaggei     int
    amfiahegdje     bool      是否已解锁

大类 1 是“浮子钓鱼”（进度上限 200%）、大类 2 是“纺车钓法”（进度上限
200%）、大类 3 是“水底钓鱼”（上限 200%）、大类 11 是“海洋钓鱼”（上限
200%）、大类 4 是“捕获鱼饵”、大类 6 是“烹调术”、大类 7 是“配置诱饵”、
大类 8 是“制作拟饵”：`rf4state.skills` 持久化它们的进度（大类 1/2/3/11
为 0..200，其它按对应上限）和每个子技能的点数；全部 11 类都从账号存档
读取，未初始化进度为 0%，子技能按原阈值解锁，点数从 0 开始。
5/2 加点后同样返回一棵新的技能树。

浮子钓鱼的子技能按本地化描述的等级条数封顶（501/503/507 七级、514 五级、
其余三级、纯解锁项零级），加成的实际效果见
`rf4state.skills.float_fishing_bonus`：100%~120% 每 +1% 进度鱼的体型 +1%，
120%~200% 每 +1% 进度稀有鱼概率 +0.001。

纺车钓法（大类 2）同口径：子技能 701~722 按描述封顶（702/708/715 七级、
701/709/717/718/721 五级、其余三级、722 零级），每条路亚鱼 +0.1%、
上限 200%，加成见 `rf4state.skills.spin_fishing_bonus`。

水底钓鱼（大类 3）与海洋钓鱼（大类 11）同样按描述封顶：302/307/310/
315/316 与 1001/1010/1015/1023 七级，313 与 1002/1008/1020 五级，
其余三级，312/332/1006/1007/1014/1016/1017/1021/1024 零级；飞德/
派克/鲤鱼等底钓竿、柳叶亮片/船竿每条鱼 +0.1%，上限 200%，加成见
`bottom_fishing_bonus` / `sea_fishing_bonus`。四个大类的加成在
`fishing_skill_bonus` 里合并（sbirolino 同时属于浮钓与纺车）。

9/3（使用铲子/长柄勺挖饵）和 9/1（制作/烹饪）的响应 803 里都带一个大类
对象（`pihmbmniond`），这里用 `build_category` 构造同一个 312 对象：挖饵
传大类 4、制作传配方所属大类（6 烹调 / 7 配置诱饵 / 8 制作拟饵）。
"""

from __future__ import annotations

import struct

from rf4server import dtomodel
from rf4state import skillpoints
from rf4state import skills as skill_state

# 保留旧调用使用的常量；新账号没有预置技能点或大类进度。
SKILL_LEVEL = 0.0
# 大类进度采用百分数：1.0 表示 1%，100.0 表示 100%。
SKILL_PROGRESS = skill_state.DEFAULT_PROGRESS
# 兼容旧管理/测试调用：仅表示显式配置的额外起始点，正常余额由等级计算。
SPARE_POINTS = skillpoints.EXTRA_INITIAL_POINTS


def _strip_off(value) -> None:
    if isinstance(value, dict):
        value.pop("_off", None)
        for v in value.values():
            _strip_off(v)
    elif isinstance(value, list):
        for v in value:
            _strip_off(v)


def _apply_category(cf: dict, progress: float, points: dict[int, int]) -> None:
    """把某个大类的字段改成账号当前状态（原地修改）。

    「存入点」的算法在客户端 `gfaepcldomm.bkikbaekcgc`（RVA 0x9753f0）：
    遍历子技能列表，用 `nlhmndaggei`（+0x24）做 key 去重——**同一组只累加
    第一个成员的点数**，后面的组员直接跳过。`nlhmndaggei > 0` 的组在官服
    表示同一个「能力」的多种装备类型（501 手竿 / 503 博洛尼亚竿、铲子各饵、
    纺车轮各轮型），组内等级上限完全相同。

    本服允许在同一组的任意成员上分别加点（各技能各自封顶、加成也按竿型
    各取各的点数），所以下发时把这个分组 id 清 0：客户端逐项独立累计，
    「存入点」等于玩家实际投入，也不会把组内点数伪装成另一个技能的数字
    （2026-11-11 实测：保留分组、把组合计挂到组长会让「手竿自动跟着加」，
    用户不接受）。
    """
    cf["ggflehiachl"] = float(progress)
    subs = cf.get("hfahneklkcp")
    if not isinstance(subs, dict):
        return
    for sub in subs.get("items", []):
        if not isinstance(sub, dict):
            continue
        subf = sub.get("fields", {})
        skill_id = int(subf.get("iiijkdapekg") or 0)
        # 模板里的初始值就是解锁所需的大类进度：0/20/25/.../100。
        threshold = float(subf.get("dlmaaeecbci") or 0.0)
        unlocked = progress >= threshold
        subf["amfiahegdje"] = unlocked
        # 客户端卡片数字 = dfmeofjoiio，且只有 amfiahegdje 为真才显示
        # （`lbkkhlejbmf.mbnnhpibljd` 反编译：+0x1c 为 0 直接返回 0）。
        subf["dfmeofjoiio"] = int(points.get(skill_id, 0))
        subf["oalocpjcokm"] = 0
        # 官服真值（2026-11-01 官服抓包确认）：`dlmaaeecbci` **恒为解锁
        # 阈值**，加点后也不改成点数。证据：官服 503 已满 7 级，dl 仍是
        # 30.0；5/2 加点响应里 504 从 0 级变 1 级，dl 仍保持 35.0。
        # 客户端把它当阈值/等级比例用，写成点数会让技能状态偏离官服。
        # （2026-11-11 曾临时改成“已解锁就发 0”，实测对技能页“存入点”无效，已还原。）
        subf["dlmaaeecbci"] = threshold
        # 清掉「同能力分组」id，见上方说明：客户端“存入点”按它去重，
        # 保留原值会让组内只有第一个成员被统计。
        subf["nlhmndaggei"] = 0


# 旧名字保留：挖饵代码里一直用这个名字。
_apply_bait_category = _apply_category


def thresholds(payload: bytes, lay: dtomodel.Layouts,
               category_id: int) -> dict[int, float]:
    """从 5/1 原始模板读某大类各子技能的解锁阈值。

    `dlmaaeecbci` 在模板里是**解锁所需的大类进度百分比**（401/404=0、
    405=15、406=30 …… 415/403=100）。官服抓包确认它**恒为阈值**（加点
    后也不变），但校验仍从原始 payload 读，不依赖下发改写后的值。
    返回 `{子技能 id: 阈值}`；解析失败返回空字典。
    """
    if not payload or len(payload) < 5 or payload[0] != 0x01:
        return {}
    tid = int.from_bytes(payload[1:5], "little")
    if lay.get(tid) is None:
        return {}
    try:
        fields, _end = dtomodel.decode_body(lay, tid, payload, 5)
    except Exception:  # noqa: BLE001 - 模板损坏时按“无阈值”处理
        return {}
    categories = fields.get("fmnfmoeopif")
    if not isinstance(categories, dict):
        return {}
    for category in categories.get("items", []):
        if not isinstance(category, dict):
            continue
        cf = category.get("fields", {})
        if int(cf.get("ndnngghaelp") or 0) != category_id:
            continue
        subs = cf.get("hfahneklkcp")
        if not isinstance(subs, dict):
            return {}
        out: dict[int, float] = {}
        for sub in subs.get("items", []):
            if not isinstance(sub, dict):
                continue
            subf = sub.get("fields", {})
            skill_id = int(subf.get("iiijkdapekg") or 0)
            if skill_id:
                out[skill_id] = float(subf.get("dlmaaeecbci") or 0.0)
        return out
    return {}


def build_world_state(payload: bytes, lay: dtomodel.Layouts,
                      userid: int | None = None,
                      level: float = SKILL_LEVEL,
                      reset_cost: int | None = None) -> bytes | None:
    """重新编码 5/1 响应。

    全部 11 类按账号数据下发：进度来自 `skill_state.progress`，各子技能按
    解锁阈值和已加点数填写；缺少账号时按新账号的 0% / 0 点构造。
    ``level`` 仅保留旧调用签名，不再用它覆盖原始解锁阈值。
    ``reset_cost`` 写进顶层 `olccocjinkf`：
    这是客户端技能页“返点”按钮显示的金币价格（单位分），**不是**玩家
    余额，别写余额。
    """
    if not payload or len(payload) < 5 or payload[0] != 0x01:
        return None
    tid = int.from_bytes(payload[1:5], "little")
    if lay.get(tid) is None:
        return None
    fields, _end = dtomodel.decode_body(lay, tid, payload, 5)
    _strip_off(fields)

    categories = fields.get("fmnfmoeopif")
    if not isinstance(categories, dict) or "items" not in categories:
        return None
    if reset_cost is not None and "olccocjinkf" in fields:
        fields["olccocjinkf"] = int(reset_cost)
    # 闲余技能点：客户端技能页顶部“闲余的点数”，所有大类共用。
    # 每次下发都按“等级累计点数 + 额外起始点 - 已投入点数”计算。
    if "ifieemgdomp" in fields:
        fields["ifieemgdomp"] = skillpoints.available(userid) if userid is not None else 0

    for category in categories["items"]:
        if not isinstance(category, dict):
            continue
        cf = category.get("fields", {})
        subs = cf.get("hfahneklkcp")
        if not isinstance(subs, dict):
            continue
        cat_id = int(cf.get("ndnngghaelp") or 0)
        progress = (skill_state.get_progress(userid, cat_id)
                    if userid is not None else skill_state.DEFAULT_PROGRESS)
        points = skill_state.capped_points(userid, cat_id) if userid is not None else {}
        _apply_category(cf, progress, points)

    body = dtomodel.encode_body(lay, tid, fields)
    return b"\x01" + tid.to_bytes(4, "little") + body


def build_category(payload: bytes, lay: dtomodel.Layouts,
                   userid: int, category_id: int) -> bytes | None:
    """返回 803 里 `pihmbmniond` 的完整带类型值（`01 <u32 312>` + body）。

    从 5/1 模板里取指定大类的对象，按账号进度/点数改写后再编码成 312。
    挖饵（9/3）用大类 4，制作（9/1）用大类 6。
    """
    if not payload or len(payload) < 5 or payload[0] != 0x01:
        return None
    tid = int.from_bytes(payload[1:5], "little")
    if lay.get(tid) is None:
        return None
    fields, _end = dtomodel.decode_body(lay, tid, payload, 5)
    _strip_off(fields)
    categories = fields.get("fmnfmoeopif")
    if not isinstance(categories, dict):
        return None
    progress = skill_state.get_progress(userid, category_id)
    points = skill_state.capped_points(userid, category_id)
    for category in categories.get("items", []):
        if not isinstance(category, dict):
            continue
        cf = category.get("fields", {})
        if int(cf.get("ndnngghaelp") or 0) != category_id:
            continue
        _apply_category(cf, progress, points)
        type_id = int(category.get("type") or 312)
        body = dtomodel.encode_body(lay, type_id, cf)
        return b"\x01" + type_id.to_bytes(4, "little") + body
    return None


def build_categories_array(payload: bytes, lay: dtomodel.Layouts,
                           userid: int, *, snapshot: dict | None = None) -> bytes | None:
    """返回 5/1 里 `fmnfmoeopif` 整个数组的字节（11 个技能大类）。

    格式与 5/1 完全一致：``03 03 "121" <u16 数量>`` + 每个
    ``01 <u32 312>`` + 312 body，全部按账号进度/点数改写。

    14/4 的响应 DTO 是 801（`deocnichdpi`），它的第 7 个字段
    `fmnfmoeopif` 就是同一个 312 数组（官服抓包模板里是 null）。
    客户端在收线结算的回调里用它更新本地技能树——挖饵之所以能实时
    看到进度、上鱼看不到，就是因为 803 下发了 `pihmbmniond`，而
    801 这一格一直是 null。把这段填进 801 就能让技能页在上鱼后即时刷新。

    ``snapshot`` 可传入同一结算事务内的技能快照；此时不另开连接读库，
    能编码尚未提交的增长及解锁；快照包含全部 11 个大类的已有存档。
    解析失败返回 None（调用方保持原样，绝不能让结算响应坏掉）。
    """
    if not payload or len(payload) < 5 or payload[0] != 0x01:
        return None
    tid = int.from_bytes(payload[1:5], "little")
    if lay.get(tid) is None:
        return None
    try:
        fields, _end = dtomodel.decode_body(lay, tid, payload, 5)
    except Exception:  # noqa: BLE001 - 模板损坏时按“没有技能数据”处理
        return None
    _strip_off(fields)
    categories = fields.get("fmnfmoeopif")
    if not isinstance(categories, dict):
        return None
    items = [c for c in categories.get("items", [])
             if isinstance(c, dict) and isinstance(c.get("fields"), dict)]
    if not items:
        return None
    out = bytearray(b"\x03\x03" + b"121")
    out += struct.pack("<H", len(items))
    for category in items:
        cf = category["fields"]
        cat_id = int(cf.get("ndnngghaelp") or 0)
        if snapshot is None:
            progress = skill_state.get_progress(userid, cat_id)
            points = skill_state.capped_points(userid, cat_id)
        else:
            current = snapshot.get(cat_id, {"progress": skill_state.DEFAULT_PROGRESS, "points": {}})
            progress, points = current["progress"], current["points"]
        _apply_category(cf, progress, points)
        type_id = int(category.get("type") or 312)
        try:
            body = dtomodel.encode_body(lay, type_id, cf)
        except Exception:  # noqa: BLE001
            return None
        out += b"\x01" + struct.pack("<I", type_id) + body
    return bytes(out)


def build_bait_category(payload: bytes, lay: dtomodel.Layouts,
                        userid: int) -> bytes | None:
    """返回 9/3 响应里 `pihmbmniond` 的完整带类型值（挖饵大类 4）。"""
    return build_category(payload, lay, userid, skill_state.BAIT_CATEGORY)


def build_cook_category(payload: bytes, lay: dtomodel.Layouts,
                        userid: int) -> bytes | None:
    """返回 9/1 响应里 `pihmbmniond` 的完整带类型值（烹调大类 6）。"""
    return build_category(payload, lay, userid, skill_state.COOK_CATEGORY)
