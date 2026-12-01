"""咖啡厅订单（Cafe offers）。

协议真值来自客户端反编译 + 官服抓包，不是猜的：

* 咖啡厅界面的「订单」页（`RUICafeOffersExplorerPanel` /
  `RUICafeOffersTable`）拿的是 **20/3** 的响应：容器名 ``"110"``，
  元素是网络类型 **301**（`apflmkhkbil`）。官服模板
  ``data/templates/full.json`` 的 ``20/3`` 正好是 10 条订单，与游戏内
  每张地图 10 个订单一致。
* 301 的序列化顺序（`dto_layouts.json` type 301 + 模板逐字节核对）::

      guid 16B | str8 地图place | i64 FILETIME 过期时间 | u8 flag
      | str8 鱼种systemId | u8 档位(1~4) | f32 要求重量kg
      | i32 数量 | i64 总价(分)

* 提交订单是 **20/4**（`bbpmdcodcee.ggopjkgknin(marketId, 订单guid,
  鱼guid[], cb)`，反汇编 0x601700：参数按 marketId → guid → guid[] 的
  顺序写入，方法号 4、类别 0x14），响应容器 ``"109"`` + 网络类型 **300**
  = ``i64 金额(分) + u8 结果码``。
* 客户端判断「这条鱼是否满足订单」（`ldgeellghcf.epikggpcjbg`，
  RVA 0xed4190）依次比较：**place 相等 → 鱼种 systemId 相等 →
  鱼重量(克) ≥ 订单重量(kg)×1000**。档位字段只用于显示颜色，不参与匹配。
* 咖啡厅 ``Cafe.marketID`` 与同一场景里的鱼市 ``FishMarket.marketID``
  同值（level5 场景里 ``fmarket_01`` 出现两次），所以 20/3/20/4 的
  marketId 可以直接按 ``data/cafe_markets.json`` 映射到地图。

生成规则（用户 2026-11-01 口径）：

* 每张地图 **10 个订单**：1 个蓝冠单、2 个星鱼单、7 个达标单；
* 每个订单要 **1~3 条** 同种鱼，每条都要 ≥ 订单标注重量；
* 奖励 = **订单标注重量(kg) × 公斤鱼价 × 倍数 × 条数**，
  倍数：达标 15 / 星 25 / 蓝 35（比鱼市 1.2/1.5/2.0 高一个量级，与官服
  「咖啡厅比鱼市赚得多」的设定一致）；
* 玩家提交后，**只刷新被提交的那一条**（保持该条的档位，重新抽鱼种/
  重量/条数），其余 9 条不动。订单 7 天过期，过期后第一次拉列表时自动
  按原档位重生成。

鱼种池与阈值都来自 ``data/F_DATA``：鱼种清单取
``map_fish_manual.json``（每图可钓鱼），达标/星/蓝阈值与公斤价取
``fish_prices.json``（由 ``鱼种体重表.xlsx`` 生成）。
"""

from __future__ import annotations
import json
import math
import os
import random
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "accounts.db")
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data")
MARKETS_PATH = os.path.join(DATA_DIR, "cafe_markets.json")
PRICES_PATH = os.path.join(DATA_DIR, "fish_prices.json")
MAP_FISH_PATH = os.path.join(DATA_DIR, "F_DATA", "map_fish_manual.json")

OFFERS_PER_PLACE = 10
# 档位 → (订单数, 奖励倍数)
GRADE_VALUABLE = 2
GRADE_TROPHY = 3
GRADE_SUPER = 4
SUPER_REWARD_GOLD_CENTS = 500  # 2026-11-08: fixed five gold coins
GRADE_PLAN = {GRADE_SUPER: 1, GRADE_TROPHY: 2, GRADE_VALUABLE: 7}
GRADE_MULT = {GRADE_VALUABLE: 15, GRADE_TROPHY: 25, GRADE_SUPER: 35}

# 订单可达性：官服抓包的 10 条订单全是本地常见小鱼（最大要求 1.07kg），
# 所以达标/星鱼两档给阈值上限（5kg/8kg）并排除稀有/罕见鱼，避免出现
# 玩家根本钓不到的星单。
# **蓝冠单例外**（用户 2026-11-01 口径）：不限体型、不排除稀有鱼，
# 允许「25kg 绿鲤」「百公斤鲶鱼」这类大蓝单，且只交 1 条鱼。
MAX_WEIGHT_KG = {GRADE_VALUABLE: 5.0, GRADE_TROPHY: 8.0}
DROP_RARITY = ("稀有", "罕见")

OFFER_TTL = 7 * 24 * 3600          # 订单有效期（秒）
FILETIME_EPOCH = 11644473600       # 1601-01-01 → 1970-01-01

_cache: dict = {"prices": None, "prices_mtime": None,
                "pools": None, "pools_mtime": None, "markets": None}


# ---------------------------------------------------------------- 数据表


def _read_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def prices() -> dict[str, dict[str, dict]]:
    """按 mtime 热加载 fish_prices.json 的 places 表。"""
    try:
        mtime = os.path.getmtime(PRICES_PATH)
    except OSError:
        return {}
    if _cache["prices_mtime"] != mtime:
        _cache["prices"] = _read_json(PRICES_PATH).get("places") or {}
        _cache["prices_mtime"] = mtime
    return _cache["prices"] or {}


def fish_pools() -> dict[str, list[str]]:
    """按 mtime 热加载「地图 → 可钓鱼种」清单。"""
    try:
        mtime = os.path.getmtime(MAP_FISH_PATH)
    except OSError:
        return {}
    if _cache["pools_mtime"] != mtime:
        raw = _read_json(MAP_FISH_PATH)
        pools = {}
        for place, info in raw.items():
            if not isinstance(info, dict):
                continue
            ids = [str(f.get("id")) for f in (info.get("fish") or [])
                   if isinstance(f, dict) and f.get("id")]
            if ids:
                pools[place] = ids
        _cache["pools"] = pools
        _cache["pools_mtime"] = mtime
    return _cache["pools"] or {}


def market_place(market_id: str | None) -> str | None:
    """marketId → 地图 place；不认识返回 None（调用方回退当前地图）。"""
    if _cache["markets"] is None:
        try:
            _cache["markets"] = _read_json(MARKETS_PATH).get("markets") or {}
        except OSError:
            _cache["markets"] = {}
    if not market_id:
        return None
    return _cache["markets"].get(str(market_id))


def place_for(market_id: str | None, current_place: str | None) -> str | None:
    """先按 marketId 映射，再退回玩家当前地图。"""
    return market_place(market_id) or (current_place or None)


# ---------------------------------------------------------------- 持久化


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS cafe_orders(
            userid INTEGER NOT NULL,
            place TEXT NOT NULL,
            guid BLOB NOT NULL,
            species TEXT NOT NULL,
            grade INTEGER NOT NULL,
            weight_g INTEGER NOT NULL,
            fish_count INTEGER NOT NULL,
            reward_cents INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_cafe_user_place"
              " ON cafe_orders(userid, place)")
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "cafe", _init_conn)


def _row_to_offer(row: sqlite3.Row) -> dict:
    return {
        "guid": bytes(row["guid"]),
        "place": str(row["place"]),
        "species": str(row["species"]),
        "grade": int(row["grade"]),
        "weight_g": int(row["weight_g"]),
        "count": int(row["fish_count"]),
        "reward_cents": (SUPER_REWARD_GOLD_CENTS if int(row["grade"]) == GRADE_SUPER else int(row["reward_cents"])),
        "currency": "gold" if int(row["grade"]) == GRADE_SUPER else "silver",
        "expires_at": int(row["expires_at"]),
        "created_at": int(row["created_at"]),
    }


def list_offers(userid: int, place: str) -> list[dict]:
    c = conn()
    try:
        rows = c.execute(
            "SELECT * FROM cafe_orders WHERE userid=? AND place=?"
            " ORDER BY created_at, rowid",
            (int(userid), place),
        ).fetchall()
    finally:
        c.close()
    return [_row_to_offer(r) for r in rows]


def _delete(c: sqlite3.Connection, userid: int, guid: bytes) -> None:
    c.execute("DELETE FROM cafe_orders WHERE userid=? AND guid=?",
              (int(userid), bytes(guid)))


def _insert(c: sqlite3.Connection, userid: int, place: str,
            offer: dict) -> None:
    c.execute(
        "INSERT OR REPLACE INTO cafe_orders"
        "(userid, place, guid, species, grade, weight_g, fish_count,"
        " reward_cents, expires_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (int(userid), place, bytes(offer["guid"]), offer["species"],
         int(offer["grade"]), int(offer["weight_g"]), int(offer["count"]),
         int(offer["reward_cents"]), int(offer["expires_at"]),
         int(time.time())),
    )


# ---------------------------------------------------------------- 订单生成


def _thresholds(place: str, species: str) -> dict | None:
    row = (prices().get(place) or {}).get(species)
    if row is None:
        return None
    if not (row.get("valuable_kg") and row.get("price_per_kg")):
        return None
    return row


def _grade_pool(place: str, grade: int) -> list[str]:
    """该图能出这个档位的鱼种。

    * 达标/星鱼：排除稀有/罕见，并要求档位阈值 ≤ ``MAX_WEIGHT_KG``；
    * **蓝冠：不限体型、不排除稀有鱼**（用户 2026-11-01 口径：取消大鱼
      限制，允许 25kg 绿鲤、百公斤级鲶鱼这类蓝单），只要求有 ``super_kg``。
    """
    pools = fish_pools().get(place) or []
    limit = MAX_WEIGHT_KG.get(grade)
    out = []
    for species in pools:
        row = _thresholds(place, species)
        if row is None:
            continue
        if grade == GRADE_SUPER:
            # 蓝冠档：不限体型、不排除稀有鱼
            need = float(row.get("super_kg") or 0)
            if not need:
                continue
        else:
            if (row.get("rarity") or "") in DROP_RARITY:
                continue
            if grade == GRADE_TROPHY:
                need = float(row.get("trophy_kg") or 0)
            else:
                need = float(row.get("valuable_kg") or 0)
            if not need or (limit is not None and need > limit):
                continue
        # 数据保护：阈值比全服最大记录还大（如 l_sturgeon 的 super=9999kg
        # 占位值）时订单永远无法完成，直接不参与。
        max_kg = float(row.get("max_kg") or 0)
        if max_kg and need > max_kg * 0.99:
            continue
        out.append(species)
    return out


def _shot_weight(row: dict, grade: int) -> float:
    """按档位抽一个「要求重量」（kg，3 位小数）。

    区间取阈值往上 8~20%，并卡在该档位上限之内，保证玩家真能钓到
    （不会要一条超过全服最大记录、或已经跨到下一档的鱼）。
    """
    valuable = float(row.get("valuable_kg") or 0)
    trophy = float(row.get("trophy_kg") or 0)
    super_kg = float(row.get("super_kg") or 0)
    max_kg = float(row.get("max_kg") or 0)
    if grade == GRADE_SUPER:
        lo = super_kg
        hi = min(super_kg * random.uniform(1.0, 1.08),
                 (max_kg or super_kg) * 0.99)
    elif grade == GRADE_TROPHY:
        lo = trophy
        hi = min(trophy * random.uniform(1.0, 1.10),
                 (super_kg or trophy) * 0.99)
    else:
        lo = valuable
        hi = min(valuable * random.uniform(1.0, 1.20),
                 (trophy or valuable * 1.5) * 0.99)
    hi = max(hi, lo)
    weight = random.uniform(lo, hi)
    # 向上取整到克：四舍五入可能把 0.0085kg 抹成 0.008kg，低于阈值导致
    # 「鱼明明达标却交不了」。
    rounded = max(1, math.ceil(weight * 1000.0 - 1e-9))
    return rounded / 1000.0


def make_offer(place: str, grade: int,
               species: str | None = None) -> dict | None:
    """生成一条订单；该图没有可用鱼种时返回 None。"""
    pool = _grade_pool(place, grade)
    if not pool:
        return None
    if species not in pool:
        species = random.choice(pool)
    row = _thresholds(place, species) or {}
    weight_kg = _shot_weight(row, grade)
    weight_g = max(1, int(round(weight_kg * 1000.0)))
    # 蓝冠单只交 1 条（用户 2026-11-01 口径）；达标/星鱼随机 1~3 条。
    count = 1 if grade == GRADE_SUPER else random.randint(1, 3)
    mult = GRADE_MULT[grade]
    per_fish = weight_kg * float(row.get("price_per_kg") or 0) * mult
    reward_cents = max(int(round(per_fish * 100.0)) * count, 100 * count)
    if grade == GRADE_SUPER:
        reward_cents = SUPER_REWARD_GOLD_CENTS
    now = int(time.time())
    return {
        "guid": os.urandom(16),
        "place": place,
        "species": species,
        "grade": grade,
        "weight_g": weight_g,
        "count": count,
        "reward_cents": int(reward_cents),
        "expires_at": now + OFFER_TTL,
        "created_at": now,
    }


def ensure_offers(userid: int, place: str) -> list[dict]:
    """保证该玩家在这张图上正好有 10 条有效订单（缺什么补什么）。

    只按档位计数补齐（蓝 1 / 星 2 / 达标 7），所以玩家提交掉一条蓝单后
    拉列表会自动补一条新的蓝单，整体结构恒定。过期的订单也在这里重生成。
    """
    now = int(time.time())
    c = conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute(
            "SELECT * FROM cafe_orders WHERE userid=? AND place=?",
            (int(userid), place),
        ).fetchall()
        offers = [_row_to_offer(r) for r in rows]
        # 过期订单先删掉（下面按档位补齐）
        alive: list[dict] = []
        for offer in offers:
            if offer["expires_at"] <= now:
                _delete(c, userid, offer["guid"])
            else:
                alive.append(offer)
        # 按档位补齐到计划数量；未知档位（旧数据）按达标算
        for grade, want in GRADE_PLAN.items():
            have = [o for o in alive if o["grade"] == grade]
            for _ in range(want - len(have)):
                offer = make_offer(place, grade)
                if offer is None:
                    continue
                _insert(c, userid, place, offer)
                alive.append(offer)
        c.commit()
    finally:
        c.close()
    return sorted(alive, key=lambda o: (o["grade"], o["created_at"], o["guid"]))


def refresh_offer(userid: int, place: str, old_guid: bytes) -> dict | None:
    """提交成功后：删掉旧订单，在**同一档位**生成一条新的。"""
    grade = GRADE_VALUABLE
    offer = None
    c = conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT * FROM cafe_orders WHERE userid=? AND guid=? AND place=?",
            (int(userid), bytes(old_guid), place),
        ).fetchone()
        if row is None:
            return None
        grade = int(row["grade"])
        _delete(c, userid, old_guid)
        offer = make_offer(place, grade)
        if offer is not None:
            _insert(c, userid, place, offer)
        c.commit()
    finally:
        c.close()
    return offer


def reset(userid: int, place: str | None = None) -> int:
    """调试：清空订单（place 为空则清全部）。返回删除条数。"""
    c = conn()
    try:
        if place:
            cur = c.execute(
                "DELETE FROM cafe_orders WHERE userid=? AND place=?",
                (int(userid), place))
        else:
            cur = c.execute("DELETE FROM cafe_orders WHERE userid=?",
                            (int(userid),))
        c.commit()
        return cur.rowcount
    finally:
        c.close()


# ---------------------------------------------------------------- 交付计算


def find_offer(userid: int, guid: bytes) -> dict | None:
    c = conn()
    try:
        row = c.execute(
            "SELECT * FROM cafe_orders WHERE userid=? AND guid=?",
            (int(userid), bytes(guid)),
        ).fetchone()
    finally:
        c.close()
    return _row_to_offer(row) if row is not None else None


def match_fish(offer: dict, fish: dict) -> tuple[bool, str]:
    """客户端同款判断：地图 → 鱼种 → 重量。返回 (是否满足, 原因)。"""
    place = (fish.get("place") or "").strip()
    if place and offer["place"] and place != offer["place"]:
        return False, "place"
    if str(fish.get("system_id") or "") != offer["species"]:
        return False, "species"
    if int(fish.get("weight_g") or 0) < int(offer["weight_g"]):
        return False, "weight"
    # Official guide: cafes accept only fresh fish caught at this waterbody.
    from rf4server.market import is_spoiled
    if is_spoiled(fish.get("caught_at")):
        return False, "spoiled"
    return True, ""


def deliver(userid: int, place: str, order_guid: bytes,
            fish_guids: list[bytes]) -> dict:
    """Validate, remove fish, credit reward and replace an order atomically.

    Returns status (ok/no_offer/expired/bad_fish/no_account), cents, and the new
    offer. Replayed or concurrent requests cannot claim the same order or fish.
    """
    from rf4state import accounts, corf, playerstats
    db_path = os.path.normcase(os.path.abspath(DB))
    if any(os.path.normcase(os.path.abspath(module.DB)) != db_path
           for module in (accounts, corf)):
        raise ValueError("accounts, corf and cafe must use the same database")
    accounts.conn()
    corf.conn()

    def result(status, cents=0, offer=None):
        return {"status": status, "cents": cents, "offer": offer,
                "currency": "gold" if status == "ok" and offer_grade == GRADE_SUPER else "silver"}

    offer_grade = None
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT * FROM cafe_orders WHERE userid=? AND guid=? AND place=?",
            (int(userid), bytes(order_guid), place),
        ).fetchone()
        if row is None:
            return result("no_offer")
        offer = _row_to_offer(row)
        offer_grade = int(offer["grade"])
        if offer["expires_at"] <= int(time.time()):
            return result("expired")
        fish_guids = [bytes(g) for g in fish_guids]
        if not 1 <= len(fish_guids) <= offer["count"] or len(set(fish_guids)) != len(fish_guids):
            return result("bad_fish")
        for guid in fish_guids:
            fish = c.execute("SELECT * FROM corf WHERE userid=? AND guid=?",
                             (int(userid), guid)).fetchone()
            if fish is None or not match_fish(offer, dict(fish))[0]:
                return result("bad_fish")
        cents = deliver_reward_cents(offer, len(fish_guids))
        column = "gold" if offer_grade == GRADE_SUPER else "money"
        changed = c.execute(f"UPDATE accounts SET {column}={column}+? WHERE userid=? AND {column}<=?",
                            (cents, int(userid), (1 << 63) - 1 - cents)).rowcount
        if changed != 1:
            return result("no_account")
        for guid in fish_guids:
            c.execute("DELETE FROM corf WHERE userid=? AND guid=?", (int(userid), guid))
            c.execute("DELETE FROM catch_pending WHERE userid=? AND guid=?", (int(userid), guid))
        _delete(c, userid, order_guid)
        new_offer = make_offer(place, int(offer["grade"]))
        if new_offer is not None:
            _insert(c, userid, place, new_offer)
        playerstats.record(userid, "cafe_orders", bytes(order_guid), connection=c)
        return result("ok", cents, new_offer)


def deliver_reward_cents(offer: dict, fish_count: int) -> int:
    """按订单标注重量结算：标注重量 × 公斤价 × 倍数 × 实际条数。"""
    if int(offer["grade"]) == GRADE_SUPER:
        return SUPER_REWARD_GOLD_CENTS
    row = _thresholds(offer["place"], offer["species"]) or {}
    weight_kg = int(offer["weight_g"]) / 1000.0
    mult = GRADE_MULT.get(int(offer["grade"]), GRADE_MULT[GRADE_VALUABLE])
    per_fish = weight_kg * float(row.get("price_per_kg") or 0) * mult
    return max(int(round(per_fish * 100.0)) * int(fish_count),
               100 * int(fish_count))


def filetime(unix_ts: int | float) -> int:
    return int((float(unix_ts) + FILETIME_EPOCH) * 10_000_000)
