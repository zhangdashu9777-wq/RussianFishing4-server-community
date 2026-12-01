"""账号背包物品（购买入库）。

官服购买流程是「22/2 回执 + 服务端推送物品」，回执本身不携带物品。
本地服务端先记录每件已购物品的 guid 与商品 id，客户端查询 4/4/4/5
时再把它们拼进模板背包里，这样重新打开背包就能看到。
"""

from __future__ import annotations
import os
import sqlite3
import time
import uuid
import json

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")

# 从鱼护切鱼饵的规格（单件质量/长度、数量上限）来自热加载配置。
_CRAFT_YIELD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "craft_yield_rules.json")
_yield_cache: tuple[float, dict] | None = None


def craft_yield_rules() -> dict:
    """读 data/craft_yield_rules.json（按 mtime 热加载，缺失时返回空表）。"""
    global _yield_cache
    try:
        stamp = os.path.getmtime(_CRAFT_YIELD_PATH)
    except OSError:
        return {"skill_scaling": False, "items": {}}
    if _yield_cache is not None and _yield_cache[0] == stamp:
        return _yield_cache[1]
    try:
        with open(_CRAFT_YIELD_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {"skill_scaling": False, "items": {}}
    if not isinstance(data, dict):
        data = {"skill_scaling": False, "items": {}}
    _yield_cache = (stamp, data)
    return data


def cut_bait_spec(product: str | None) -> tuple[float, float, int, bool] | None:
    """切鱼饵产物的 (单件质量g, 单件长度mm, 单次数量上限, 是否按体重折算)。

    键名以 ``_`` 结尾表示按前缀匹配产物 systemId（fb_lf_* 等尺寸系列）。
    不是切鱼产物（活饵/青蛙等）返回 None。死鱼饵这类固定型号的产物
    ``yield_by_weight`` 为 false：只按规格写质量/长度，产量保持不变。
    """
    if not product:
        return None
    items = craft_yield_rules().get("items") or {}
    for key, spec in items.items():
        if not isinstance(spec, dict):
            continue
        if product == key or (key.endswith("_") and product.startswith(key)):
            return (float(spec.get("weight_g") or 0.0),
                    float(spec.get("length_mm") or 0.0),
                    int(spec.get("max_qty") or 0),
                    bool(spec.get("yield_by_weight", key.endswith("_"))))
    return None


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS inventory(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            item_id TEXT NOT NULL,
            price INTEGER NOT NULL DEFAULT 0,
            count INTEGER NOT NULL DEFAULT 1,
            bought_at INTEGER NOT NULL
        )"""
    )
    # 老库补 count 字段（堆叠数量）
    cols = [row[1] for row in c.execute("PRAGMA table_info(inventory)")]
    if "count" not in cols:
        c.execute("ALTER TABLE inventory ADD COLUMN count INTEGER NOT NULL DEFAULT 1")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_user ON inventory(userid)")
    c.execute("""CREATE TABLE IF NOT EXISTS inventory_template_baits(
        userid INTEGER NOT NULL, guid BLOB NOT NULL,
        PRIMARY KEY(userid,guid))""")
    c.execute("""CREATE TABLE IF NOT EXISTS inventory_merges(
        userid INTEGER NOT NULL, source BLOB NOT NULL, target BLOB NOT NULL,
        PRIMARY KEY(userid,source))""")
    # 制作出来的混合饵料必须记住真实成分：产物 DTO（网络类型 120）里的
    # 基础料/添加剂/香料三个数组来自制作时选的槽位，不存下来的话 4/5
    # 重建元素时只能沿用官服样例的成分（显示成别的玩家的配方）。
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_parts(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            parts TEXT NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 模板背包物品被玩家丢弃后的记录。模板 4/4/4/5 每次登录都会原样回放，
    # 不记住丢弃状态的话，扔掉的模板物品重登就会复活。
    c.execute(
        """CREATE TABLE IF NOT EXISTS discarded(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            at INTEGER NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 模板背包物品被消耗后剩下的数量（目前只有鱼饵会消耗）。模板元素是
    # 官服抓包原样字节、数量写死在模板里（红虫 30、蚯蚓 1…），只能在下发
    # 副本上按这张表改写；扣到 0 时同时记入 discarded，4/4 不再下发。
    c.execute(
        """CREATE TABLE IF NOT EXISTS template_count(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            count INTEGER NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 制作出来的前导线（类别 13）强度由材料决定（线/辅料取小），不是
    # 商品标称值；客户端定义里这类产物根本没有强度字段。按 guid 记住，
    # 4/5、4/22、803 下发元素时写回 nlmnpekipjc（见 items.build_element）。
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_strength(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            kg REAL NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 制作产物的制作者名（物品 DTO 的 `coaedglnojk`）。官服 4/5 样例里
    # 手工引线带着原制作者 “ruokeai”，直接沿用会让玩家做出来的东西顶着
    # 别人的名字；制作时改写成当前账号昵称并按 guid 记住。
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_maker(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 手工引线用掉的线/转环。客户端详情里“材料 + 强度 + 损耗”这一行读的
    # 是元素内嵌的线/转环子对象（baadhdmaonp / mbnambppbom / lbadjgllglo），
    # 不是顶层 nlmnpekipjc；官服样例内嵌的是别人那根 121LB 氟碳线，不换掉
    # 的话界面永远显示 55 公斤（见 items._apply_leader_mats）。
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_leader_mat(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            mats TEXT NOT NULL,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # “我的最爱”（收藏）。物品 DTO 的 dbgaheblmei（+0x5c）是状态位枚举，
    # bit0 = 收藏；4/9 背包操作就是切换它。按 guid 存，模板物品/已购物品
    # 都适用。
    c.execute(
        """CREATE TABLE IF NOT EXISTS item_flag(
            userid INTEGER NOT NULL,
            guid BLOB NOT NULL,
            favorite INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(userid, guid)
        )"""
    )
    # 船票开始使用的时刻（Unix 秒，0 = 未使用）。客户端按它算租期剩余；
    # 到期后由客户端的 VoucherWathDog 弹续票窗口 / 送回岸上。
    cols2 = [row[1] for row in c.execute("PRAGMA table_info(inventory)")]
    if "used_at" not in cols2:
        c.execute("ALTER TABLE inventory ADD COLUMN used_at INTEGER NOT NULL DEFAULT 0")
    # 玩家给拟饵换的钩子（15/1 安装、15/2 卸下）。拟饵每次构造都会重新
    # 生成默认钩子，不记录的话重登就回到出厂钩。
    c.execute(
        """CREATE TABLE IF NOT EXISTS lure_hooks(
            userid INTEGER NOT NULL,
            lure_guid BLOB NOT NULL,
            slot INTEGER NOT NULL,
            hook_guid BLOB NOT NULL,
            hook_item TEXT NOT NULL,
            at INTEGER NOT NULL,
            PRIMARY KEY(userid, lure_guid, slot)
        )"""
    )
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "inventory", _init_conn)


def used_at(userid: int, guid: bytes) -> int:
    """船票开始使用的 Unix 秒（0 = 未使用）。"""
    with conn() as c:
        row = c.execute(
            "SELECT used_at FROM inventory WHERE userid=? AND guid=?",
            (int(userid), bytes(guid)),
        ).fetchone()
    return int(row["used_at"] or 0) if row is not None else 0


def set_used_at(userid: int, guid: bytes, ts: int) -> None:
    """记录船票开始使用的时刻（只写一次，重复调用不覆盖）。"""
    with conn() as c:
        c.execute(
            "UPDATE inventory SET used_at=? WHERE userid=? AND guid=? AND used_at=0",
            (int(ts), int(userid), bytes(guid)),
        )


def add_purchase(userid: int, item_id: str, price: int = 0,
                 stackable: bool = False, qty: int = 1,
                 amount: int | None = None,
                 parts: dict | None = None) -> tuple[bytes, int]:
    """记录一次购买，返回 (guid, 数量/长度)。

    可堆叠物品（食品/鱼饵等有 ``ljnnpokapig`` 字段的 DTO）复用已有的
    同一 systemId 记录并把数量加上 ``qty``：客户端收到同 guid 的 4/22
    只会刷新数量，不会多出一堆。装备类不可堆叠，每次购买都是新 guid。
    仅增加一个未装配的同款堆叠；不能吞掉挂在竿上的单件 GUID。
    旧鱼饵散堆由有删除通知的归并流程处理，购买回执不暗中删除其它卡片。

    ``amount`` 用于“数量字段是长度（米）”的物品（鱼线、编织前导线）：
    每条都是独立实例，记录里存出厂长度而不是份数（``items.length_based``
    判定，调用方必须传 ``stackable=False``）。

    ``parts`` 是制作出来的混合饵料的真实成分（基础料/添加剂/香料），
    存进 ``item_parts`` 表，之后 4/5、4/22 构造元素时要用。
    """
    qty = max(1, int(qty))
    stored = qty if stackable else (max(1, int(amount)) if amount else qty)
    with dbutil.write_transaction(conn()) as c:
        if stackable:
            from rf4state import rigs
            attached = rigs.attached_guids(userid, c)
            rows = c.execute(
                "SELECT id,guid,count FROM inventory WHERE userid=? AND item_id=? ORDER BY id",
                (int(userid), item_id),
            ).fetchall()
            rows = [r for r in rows if _rental_source(c, userid, r["guid"]) is None
                    and bytes(r["guid"]) not in attached
                    and _parts_match(c, userid, r["guid"], parts)]
            if rows:
                keep = max(rows, key=lambda row: (int(row["count"]), -int(row["id"])))
                total = int(keep["count"]) + qty
                c.execute("UPDATE inventory SET count=?,price=? WHERE id=?",
                          (total, int(price), keep["id"]))
                if parts is not None:
                    _write_parts(c, userid, bytes(keep["guid"]), parts)
                return bytes(keep["guid"]), total
        guid = uuid.uuid4().bytes
        c.execute(
            "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
            (int(userid), guid, item_id, int(price), stored, int(time.time())),
        )
        if parts is not None:
            _write_parts(c, userid, guid, parts)
        return guid, stored


def craft_from_keepnet(userid: int, source: bytes, species: str,
                       product: str, qty: int):
    """Consume an owned fish and persist its measurements on the resulting bait.

    加工品的单件质量/长度按产物类型定：
      * 切鱼饵（鱼块 fish_pieces、fb_lf_/fb_sf_/fb_bf_/fb_gf_ 鱼片系列）
        用 ``data/craft_yield_rules.json`` 里的客户端标称值
        （鱼块 7 克/40 mm、小块 15/70、鱼柳 15/150、大块 50/200、
        巨大 350/350）；
      * 青蛙 ``baitfrog`` 50 克、90 mm；
      * 活饵等其它产物沿用整鱼的真实长度/体重（活饵本身就有大小）。
    旧实现把整条鱼的体重和长度写进每一块鱼块，客户端按这两个值渲染
    质量与模型尺寸，玩家看到的就是「592 克一块、上钩后一大坨」。
    """
    from rf4state import corf

    BAITFROG_WEIGHT_G = 50.0
    BAITFROG_LENGTH_MM = 90.0

    corf.conn()  # Initialize the keepnet table in the shared account database.
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT length_m, weight_g FROM corf WHERE userid=? AND guid=? AND system_id=?",
            (userid, source, species),
        ).fetchone()
        if row is None or not 0 < row["length_m"] < float("inf") or row["weight_g"] <= 0:
            return None
        spec = cut_bait_spec(product)
        if spec is not None and spec[0] > 0 and spec[1] > 0:
            piece_weight, piece_length = spec[0], spec[1]
        elif product == "baitfrog":
            piece_weight, piece_length = BAITFROG_WEIGHT_G, BAITFROG_LENGTH_MM
        else:
            piece_weight, piece_length = row["weight_g"], row["length_m"] * 1000
        parts = {"baitfish_length_mm": piece_length,
                 "baitfish_weight_g": piece_weight}
        # 一次入库（同 parts 会合并到同一堆叠）：旧实现每块调一次
        # add_purchase，大鱼切几百块要开几百次写事务，而且返回的
        # N 条同 guid 记录会让 803 结算面板只显示 1 个。
        guid, total = add_purchase(userid, product, parts=parts,
                                   stackable=True, qty=qty)
        c.execute("DELETE FROM corf WHERE userid=? AND guid=?", (userid, source))
        return [(product, guid, int(qty), int(total))], parts


def purchase(userid: int, item_id: str, price: int = 0, qty: int = 1,
             amount: int | None = None, stackable: bool = True,
             currency: str = "money") -> list[tuple[bytes, int]] | None:
    """Debit and deliver one purchase in one transaction; None means insufficient funds.

    ``price`` is the total charge; ``qty`` is the number of delivered items.
    Non-stackable items each get an independent guid (``amount`` is line length).
    """
    from rf4state import accounts
    column = accounts._currency_column(currency)
    price, qty = int(price), int(qty)
    if price < 0 or qty <= 0:
        raise ValueError("price must be non-negative and qty must be positive")
    if os.path.normcase(os.path.abspath(DB)) != os.path.normcase(os.path.abspath(accounts.DB)):
        raise ValueError("accounts and inventory must use the same database")
    accounts.conn()  # Schema initialization must happen before acquiring the write lock.
    with dbutil.write_transaction(conn()) as c:
        changed = c.execute(
            f"UPDATE accounts SET {column}={column}-? WHERE userid=? AND {column}>=?",
            (price, int(userid), price),
        ).rowcount
        if changed != 1:
            return None
        recorded_price = price if currency == "money" else 0
        if stackable:
            return [add_purchase(userid, item_id, recorded_price,
                                 stackable=True, qty=qty)]
        return [add_purchase(userid, item_id, recorded_price,
                             stackable=False, amount=amount) for _ in range(qty)]


def add_stacked(userid: int, item_id: str, qty: int, max_stack: int,
                price: int = 0,
                parts: dict | None = None) -> list[tuple[bytes, int, int]]:
    """按“每组最多 max_stack 个”入库，返回 [(guid, 该组总数, 本次新增)]。

    混合饵料/圆形普通诱饵在官服里是 60 个一组：一次制作产出 60 份就是
    新的一组；已有未满的组先补满，剩下的开新组。历史数据里超过上限的
    组会先拆开（原 guid 保留 max_stack，超出部分挪到新 guid），拆出来的
    组也会出现在返回值里（新增 0），让调用方补一条 4/22。
    """
    qty = max(1, int(qty))
    max_stack = max(1, int(max_stack))
    out: list[tuple[bytes, int, int]] = []
    with dbutil.write_transaction(conn()) as c:
        rows = c.execute(
            "SELECT id,guid,count FROM inventory WHERE userid=? AND item_id=? ORDER BY id",
            (int(userid), item_id),
        ).fetchall()
        rows = [r for r in rows if _rental_source(c, userid, r["guid"]) is None]
        # 1) 拆掉历史超限的组，保证每行 count <= max_stack
        for r in list(rows):
            cur = int(r["count"])
            if cur <= max_stack:
                continue
            c.execute("UPDATE inventory SET count=? WHERE id=?", (max_stack, r["id"]))
            left = cur - max_stack
            while left > 0:
                n = min(max_stack, left)
                g = uuid.uuid4().bytes
                c.execute(
                    "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (int(userid), g, item_id, int(price), n, int(time.time())),
                )
                _copy_metadata(c, userid, bytes(r["guid"]), g)
                out.append((g, n, 0))
                left -= n
            out.append((bytes(r["guid"]), max_stack, 0))
        # 2) 填进未满的组
        rows = c.execute(
            "SELECT id,guid,count FROM inventory WHERE userid=? AND item_id=? ORDER BY id",
            (int(userid), item_id),
        ).fetchall()
        rows = [r for r in rows if _rental_source(c, userid, r["guid"]) is None]
        left = qty
        for r in rows:
            if left <= 0:
                break
            if not _parts_match(c, userid, r["guid"], parts):
                continue
            cur = int(r["count"])
            room = max_stack - cur
            if room <= 0:
                continue
            add = min(room, left)
            c.execute("UPDATE inventory SET count=? WHERE id=?", (cur + add, r["id"]))
            if parts is not None:
                _write_parts(c, userid, bytes(r["guid"]), parts)
            out.append((bytes(r["guid"]), cur + add, add))
            left -= add
        # 3) 剩余开新组
        while left > 0:
            n = min(max_stack, left)
            g = uuid.uuid4().bytes
            c.execute(
                "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)"
                " VALUES(?,?,?,?,?,?)",
                (int(userid), g, item_id, int(price), n, int(time.time())),
            )
            if parts is not None:
                _write_parts(c, userid, g, parts)
            out.append((g, n, n))
            left -= n
    return out


_METADATA_TABLES = {
    "item_parts": "parts", "item_strength": "kg", "item_maker": "name",
    "item_leader_mat": "mats", "item_flag": "favorite",
}


def _rental_source(c: sqlite3.Connection, userid: int, guid: bytes):
    """Read optional tour provenance using this transaction's connection."""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fishing_tour_assets'").fetchone():
        return None
    return c.execute("SELECT * FROM fishing_tour_assets WHERE userid=? AND asset_guid=?",
                     (int(userid), bytes(guid))).fetchone()


def _copy_metadata(c: sqlite3.Connection, userid: int, source: bytes,
                   target: bytes) -> None:
    rental = _rental_source(c, userid, source)
    if rental is not None:
        if rental["revoked_at"] is not None:
            raise ValueError("cannot split a revoked rental")
        c.execute("""INSERT INTO fishing_tour_assets
            (userid,place,grant_id,slot,asset_guid,item_id,count,created_at,root_slot,replaceable)
            SELECT userid,place,grant_id,?, ?,item_id,1,?,root_slot,0
            FROM fishing_tour_assets WHERE userid=? AND asset_guid=?""",
            (rental["root_slot"]+"#split:"+bytes(target).hex(), bytes(target), time.time(),
             int(userid), bytes(source)))
    for table, column in _METADATA_TABLES.items():
        c.execute(
            f"INSERT OR REPLACE INTO {table}(userid,guid,{column}) "
            f"SELECT userid,?,{column} FROM {table} WHERE userid=? AND guid=?",
            (bytes(target), int(userid), bytes(source)),
        )


def _delete_metadata(c: sqlite3.Connection, userid: int, guid: bytes) -> None:
    for table in _METADATA_TABLES:
        c.execute(f"DELETE FROM {table} WHERE userid=? AND guid=?",
                  (int(userid), bytes(guid)))
    c.execute("DELETE FROM lure_hooks WHERE userid=? AND lure_guid=?",
              (int(userid), bytes(guid)))


def _parts_match(c: sqlite3.Connection, userid: int, guid: bytes,
                 parts: dict | None) -> bool:
    row = c.execute("SELECT parts FROM item_parts WHERE userid=? AND guid=?",
                    (int(userid), bytes(guid))).fetchone()
    if row is None:
        return parts is None
    try:
        return json.loads(row["parts"]) == parts
    except (TypeError, ValueError):
        return False


def _same_metadata(c: sqlite3.Connection, userid: int, a: bytes, b: bytes) -> bool:
    left, right = _rental_source(c, userid, a), _rental_source(c, userid, b)
    if (left is None) != (right is None):
        return False
    if left is not None and (left["revoked_at"] is not None or right["revoked_at"] is not None
            or (left["grant_id"], left["root_slot"]) != (right["grant_id"], right["root_slot"])):
        return False
    for table, column in _METADATA_TABLES.items():
        values = []
        for guid in (a, b):
            row = c.execute(f"SELECT {column} FROM {table} WHERE userid=? AND guid=?",
                            (int(userid), bytes(guid))).fetchone()
            value = row[column] if row is not None else None
            if value is not None and column in ("parts", "mats"):
                try:
                    value = json.loads(value)
                except (TypeError, ValueError):
                    pass
            values.append(value)
        if values[0] != values[1]:
            return False
    return True


def _write_parts(c: sqlite3.Connection, userid: int, guid: bytes,
                 parts: dict | None) -> None:
    import json
    c.execute(
        "INSERT INTO item_parts(userid,guid,parts) VALUES(?,?,?) "
        "ON CONFLICT(userid,guid) DO UPDATE SET parts=excluded.parts",
        (int(userid), bytes(guid), json.dumps(parts or {}, ensure_ascii=False)),
    )


def get_parts(userid: int, guid: bytes) -> dict | None:
    """取一件制作产物的真实成分（没有记录返回 None）。"""
    import json
    row = conn().execute(
        "SELECT parts FROM item_parts WHERE userid=? AND guid=?",
        (int(userid), bytes(guid)),
    ).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["parts"])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def set_strength(userid: int, guid: bytes, kg: float) -> None:
    """记录一件制作产物的强度（kg），下发元素时优先于商品标称值。"""
    with conn() as c:
        c.execute(
            "INSERT INTO item_strength(userid,guid,kg) VALUES(?,?,?) "
            "ON CONFLICT(userid,guid) DO UPDATE SET kg=excluded.kg",
            (int(userid), bytes(guid), float(kg)),
        )


def strength_by_guid(guid: bytes) -> float | None:
    """按物品 guid 取制作时记录的强度（guid 全局唯一，不需要 userid）。"""
    row = conn().execute(
        "SELECT kg FROM item_strength WHERE guid=? LIMIT 1",
        (bytes(guid),),
    ).fetchone()
    return float(row["kg"]) if row is not None else None


def set_maker(userid: int, guid: bytes, name: str) -> None:
    """记录制作产物的制作者名（下发元素时写进 coaedglnojk）。"""
    if not name:
        return
    with conn() as c:
        c.execute(
            "INSERT INTO item_maker(userid,guid,name) VALUES(?,?,?) "
            "ON CONFLICT(userid,guid) DO UPDATE SET name=excluded.name",
            (int(userid), bytes(guid), str(name)),
        )


def maker_by_guid(guid: bytes) -> str | None:
    """按物品 guid 取制作时记录的制作者名（guid 全局唯一）。"""
    row = conn().execute(
        "SELECT name FROM item_maker WHERE guid=? LIMIT 1",
        (bytes(guid),),
    ).fetchone()
    return str(row["name"]) if row is not None and row["name"] else None


def set_leader_mats(userid: int, guid: bytes, mats: list[dict]) -> None:
    """记录手工引线用掉的线/转环（[{"item": systemId, "count": 长度/数量}]）。"""
    import json
    with conn() as c:
        c.execute(
            "INSERT INTO item_leader_mat(userid,guid,mats) VALUES(?,?,?) "
            "ON CONFLICT(userid,guid) DO UPDATE SET mats=excluded.mats",
            (int(userid), bytes(guid), json.dumps(mats or [], ensure_ascii=False)),
        )


def leader_mats_by_guid(guid: bytes) -> list[dict] | None:
    """按物品 guid 取手工引线的材料记录（没有记录返回 None）。"""
    import json
    row = conn().execute(
        "SELECT mats FROM item_leader_mat WHERE guid=? LIMIT 1",
        (bytes(guid),),
    ).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["mats"])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, list) else None


def set_favorite(userid: int, guid: bytes, favorite: bool) -> None:
    """设置一件物品的收藏状态（我的最爱）。"""
    with conn() as c:
        c.execute(
            "INSERT INTO item_flag(userid,guid,favorite) VALUES(?,?,?) "
            "ON CONFLICT(userid,guid) DO UPDATE SET favorite=excluded.favorite",
            (int(userid), bytes(guid), 1 if favorite else 0),
        )


def favorite(userid: int, guid: bytes) -> bool | None:
    """该账号这件物品的收藏状态；没有记录返回 None。"""
    row = conn().execute(
        "SELECT favorite FROM item_flag WHERE userid=? AND guid=?",
        (int(userid), bytes(guid)),
    ).fetchone()
    return bool(row["favorite"]) if row is not None else None


def favorite_by_guid(guid: bytes) -> bool | None:
    """按 guid 取收藏状态（guid 全局唯一，构造元素时用）。"""
    row = conn().execute(
        "SELECT favorite FROM item_flag WHERE guid=? LIMIT 1",
        (bytes(guid),),
    ).fetchone()
    return bool(row["favorite"]) if row is not None else None


def list_items(userid: int) -> list[sqlite3.Row]:
    return conn().execute(
        "SELECT guid,item_id,price,count,bought_at,used_at FROM inventory WHERE userid=? ORDER BY id",
        (int(userid),),
    ).fetchall()


def find_by_guid(userid: int, guid: bytes) -> sqlite3.Row | None:
    # A SELECT must not commit a caller's enclosing inventory transaction.
    return conn().execute(
        "SELECT guid,item_id,price,count,used_at FROM inventory WHERE userid=? AND guid=?",
        (int(userid), bytes(guid)),
    ).fetchone()


def consume(userid: int, guid: bytes, qty: int = 1) -> int | None:
    """消耗若干件物品，返回剩余数量；记录不存在返回 None，用完返回 0。"""
    return _consume(userid, guid, max(1, int(qty)), require_full=False)


def try_consume(userid: int, guid: bytes, qty: int = 1) -> int | None:
    """原子扣除完整数量；不足/不存在返回 None，成功返回余量（含 0）。"""
    qty = int(qty)
    if qty <= 0:
        raise ValueError("qty must be positive")
    return _consume(userid, guid, qty, require_full=True)


def try_consume_many(userid: int, quantities: dict[bytes, int]) -> dict[bytes, int] | None:
    """Consume an entire recipe atomically; insufficient material changes nothing."""
    quantities = {bytes(guid): int(qty) for guid, qty in quantities.items()}
    if any(qty <= 0 for qty in quantities.values()):
        raise ValueError("quantities must be positive")
    with dbutil.write_transaction(conn()) as c:
        for guid, qty in quantities.items():
            row = c.execute("SELECT count FROM inventory WHERE userid=? AND guid=?",
                            (int(userid), guid)).fetchone()
            if row is None or int(row["count"]) < qty:
                return None
        return {guid: _consume(userid, guid, qty, require_full=True)
                for guid, qty in quantities.items()}


def _consume(userid: int, guid: bytes, qty: int, require_full: bool) -> int | None:
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT id,count FROM inventory WHERE userid=? AND guid=?",
            (int(userid), bytes(guid)),
        ).fetchone()
        if row is None or (require_full and int(row["count"]) < qty):
            return None
        left = int(row["count"]) - qty
        if left <= 0:
            c.execute("DELETE FROM inventory WHERE id=?", (row["id"],))
            _delete_metadata(c, userid, guid)
            return 0
        c.execute("UPDATE inventory SET count=? WHERE id=?", (left, row["id"]))
        return left


def split_one(userid: int, guid: bytes) -> bytes | None:
    """从堆叠里拆出 1 件装到竿上，返回新实例 guid。

    官服 17/2 装饵的实测口径（2026-11-01 官服抓包 call 65/66）：请求带的是
    **堆叠**的 guid，800 回执里返回的是**新 guid**、`ljnnpokapig`(count)=1、
    `odflendafcg`=竿。原堆叠留在背包里数量减 1。客户端按 count 渲染钓组上
    的饵（749 颗玉米会串成一条 749 米长的“线”），所以这里必须真的拆。

    count<=1（本来就单件）或记录不存在时返回 None，调用方沿用原 guid。
    """
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT id,item_id,price,count FROM inventory WHERE userid=? AND guid=?",
            (int(userid), bytes(guid)),
        ).fetchone()
        if row is None or int(row["count"]) <= 1:
            return None
        new_guid = uuid.uuid4().bytes
        c.execute("UPDATE inventory SET count=? WHERE id=?",
                  (int(row["count"]) - 1, row["id"]))
        c.execute(
            "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)"
            " VALUES(?,?,?,?,?,?)",
            (int(userid), new_guid, row["item_id"], int(row["price"]), 1,
             int(time.time())),
        )
        _copy_metadata(c, userid, guid, new_guid)
        return new_guid


def merge_one(userid: int, guid: bytes) -> bytes | None:
    """把竿上卸下的单件配件并回同款堆叠，返回并入的堆叠 guid。

    与 `split_one` 配对：卸下 count==1 的实例时并回同 item_id 的任意一组，
    该实例行删除。没有同款堆叠（或记录不是单件）时返回 None，物品保持
    独立的一件留在背包里。
    """
    with dbutil.write_transaction(conn()) as c:
        from rf4state import rigs
        attached = rigs.attached_guids(userid, c)
        if bytes(guid) in attached:
            return None
        row = c.execute(
            "SELECT id,item_id,count FROM inventory WHERE userid=? AND guid=?",
            (int(userid), bytes(guid)),
        ).fetchone()
        if row is None or int(row["count"]) != 1:
            return None
        candidates = c.execute(
            "SELECT id,guid,count FROM inventory WHERE userid=? AND item_id=?"
            " AND guid<>? ORDER BY id",
            (int(userid), row["item_id"], bytes(guid)),
        ).fetchall()
        other = next((r for r in candidates
                      if bytes(r["guid"]) not in attached
                      and _same_metadata(c, userid, guid, r["guid"])), None)
        if other is None:
            return None
        source = _rental_source(c, userid, guid)
        if source is not None and source["replaceable"]:
            # Keep the preset's root GUID; descendants can merge back into it.
            # Returning None preserves the API contract that only the requested
            # GUID is removed, so handlers never retain an unreported stale card.
            return None
        c.execute("UPDATE inventory SET count=? WHERE id=?",
                  (int(other["count"]) + 1, other["id"]))
        c.execute("DELETE FROM inventory WHERE id=?", (row["id"],))
        _record_merge(c, userid, guid, other["guid"])
        _delete_metadata(c, userid, guid)
        if source is not None:
            c.execute("UPDATE fishing_tour_assets SET revoked_at=? WHERE userid=? AND asset_guid=?",
                      (time.time(), int(userid), bytes(guid)))
        return bytes(other["guid"])


def list_guids(userid: int) -> list[bytes]:
    return [bytes(row["guid"]) for row in list_items(userid)]


def _record_merge(c, userid, source, target):
    c.execute("INSERT INTO inventory_merges(userid,source,target) VALUES(?,?,?) "
              "ON CONFLICT(userid,source) DO UPDATE SET target=excluded.target",
              (int(userid), bytes(source), bytes(target)))
    # Flatten prior aliases so an old UI reference survives repeated compaction.
    c.execute("UPDATE inventory_merges SET target=? WHERE userid=? AND target=?",
              (bytes(target), int(userid), bytes(source)))


def resolve_merged_guid(userid: int, guid: bytes) -> bytes | None:
    """Resolve a removed stack's UI identity; an exhausted target stays absent."""
    c, current, seen = conn(), bytes(guid), set()
    while current not in seen:
        seen.add(current)
        row = c.execute("SELECT target FROM inventory_merges WHERE userid=? AND source=?",
                        (int(userid), current)).fetchone()
        if row is None:
            if current == bytes(guid):
                return current
            return current if c.execute("SELECT 1 FROM inventory WHERE userid=? AND guid=?",
                                        (int(userid), current)).fetchone() else None
        current = bytes(row["target"])
    return None


def template_bait_materialized(userid: int, guid: bytes) -> bool:
    return conn().execute("SELECT 1 FROM inventory_template_baits WHERE userid=? AND guid=?",
                          (int(userid), bytes(guid))).fetchone() is not None


def normalize_baits(userid: int, templates, bait_ids, *, default_rods=()) -> dict[str, list[bytes]]:
    """Materialize starter bait once, then compact compatible free bait stacks.

    Templates are (GUID, effective system ID, original count). Existing saved
    consumption/discards win. Mounted pieces keep their GUID and one bait;
    spare counts, metadata and owned/rental boundaries are conserved.
    """
    from rf4state import rigs
    removed, updated = set(), set()
    uid, bait_ids = int(userid), set(bait_ids)
    with dbutil.write_transaction(conn()) as c:
        if default_rods:
            rigs._init_conn(c)
        for guid, state in default_rods:
            dropped = c.execute("SELECT 1 FROM discarded WHERE userid=? AND guid=?", (uid, guid)).fetchone()
            saved = c.execute("SELECT 1 FROM rod_rigs WHERE userid=? AND rod_guid=?", (uid, guid)).fetchone()
            if not dropped and not saved:
                rigs.save(uid, guid, state, connection=c)
        attached = rigs.attached_guids(uid, c)
        for guid, item_id, original_count in templates:
            guid = bytes(guid)
            if c.execute("SELECT 1 FROM inventory_template_baits WHERE userid=? AND guid=?",
                         (uid, guid)).fetchone():
                continue
            row = c.execute("SELECT count FROM template_count WHERE userid=? AND guid=?",
                            (uid, guid)).fetchone()
            count = int(row["count"]) if row else int(original_count)
            discarded = c.execute("SELECT 1 FROM discarded WHERE userid=? AND guid=?",
                                   (uid, guid)).fetchone()
            exists = c.execute("SELECT 1 FROM inventory WHERE userid=? AND guid=?",
                                (uid, guid)).fetchone()
            if count > 0 and not discarded and not exists:
                c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) "
                          "VALUES(?,?,?,0,?,?)", (uid, guid, item_id, count, int(time.time())))
                updated.add(guid)
            c.execute("INSERT INTO inventory_template_baits(userid,guid) VALUES(?,?)", (uid, guid))
            c.execute("INSERT OR REPLACE INTO template_count(userid,guid,count) VALUES(?,?,0)", (uid, guid))
            c.execute("INSERT OR IGNORE INTO discarded(userid,guid,at) VALUES(?,?,?)", (uid, guid, int(time.time())))
        rows = c.execute("SELECT * FROM inventory WHERE userid=? ORDER BY id", (uid,)).fetchall()
        # Repair old full stacks attached to rigs without replacing the rig's
        # live GUID. Only the surplus becomes a separate backpack stock.
        for row in rows:
            guid = bytes(row["guid"])
            if row["item_id"] not in bait_ids or guid not in attached or int(row["count"]) <= 1:
                continue
            if _rental_source(c, uid, guid) is not None:
                continue
            spare = uuid.uuid4().bytes
            c.execute("UPDATE inventory SET count=1 WHERE id=?", (row["id"],))
            c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                      (uid, spare, row["item_id"], row["price"], int(row["count"])-1, int(time.time())))
            _copy_metadata(c, uid, guid, spare)
            updated.update((guid, spare))
        rows = c.execute("SELECT * FROM inventory WHERE userid=? ORDER BY count DESC,id", (uid,)).fetchall()
        representatives = {}
        for row in rows:
            guid, item_id = bytes(row["guid"]), row["item_id"]
            if (item_id not in bait_ids or guid in attached or int(row["count"]) <= 0
                    or int(row["used_at"] or 0) or _rental_source(c, uid, guid) is not None):
                continue
            matches = representatives.setdefault(item_id, [])
            target = next((other for other in matches if _same_metadata(c, uid, guid, other)), None)
            if target is None:
                matches.append(guid)
                continue
            c.execute("UPDATE inventory SET count=count+? WHERE userid=? AND guid=?",
                      (int(row["count"]), uid, target))
            c.execute("DELETE FROM inventory WHERE id=?", (row["id"],))
            _record_merge(c, uid, guid, target)
            _delete_metadata(c, uid, guid)
            removed.add(guid)
            updated.add(target)
    return {"removed": sorted(removed), "updated": sorted(updated - removed)}


def discard_template(userid: int, guid: bytes) -> None:
    """记住一件模板背包物品已被丢弃（4/7 请求的 guid 不在 inventory 表里）。"""
    with dbutil.write_transaction(conn()) as c:
        c.execute(
            "INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)",
            (int(userid), bytes(guid), int(time.time())),
        )


def discarded_guids(userid: int) -> set[bytes]:
    return {
        bytes(row["guid"])
        for row in conn().execute("SELECT guid FROM discarded WHERE userid=?", (int(userid),))
    }


def template_count(userid: int, guid: bytes) -> int | None:
    """模板背包物品的剩余数量；没被消耗过返回 None（用模板原值）。

    0 也会原样返回：它表示“已经用完”，下发副本按 0 个写，调用方
    同时会把它记进 discarded，4/4 不再下发。
    """
    row = conn().execute(
        "SELECT count FROM template_count WHERE userid=? AND guid=?",
        (int(userid), bytes(guid)),
    ).fetchone()
    return int(row["count"]) if row is not None else None


def set_template_count(userid: int, guid: bytes, count: int) -> None:
    """记录模板背包物品的剩余数量（0 也保留，避免回落到模板原值）。"""
    with dbutil.write_transaction(conn()) as c:
        c.execute(
            "INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) "
            "ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count",
            (int(userid), bytes(guid), int(count)),
        )


def set_lure_hook(userid: int, lure_guid: bytes, slot: int,
                  hook_guid: bytes, hook_item: str) -> None:
    """记录拟饵某个钩子槽上的钩子（15/1）。"""
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO lure_hooks(userid,lure_guid,slot,hook_guid,hook_item,at)"
            " VALUES(?,?,?,?,?,?)",
            (int(userid), bytes(lure_guid), int(slot), bytes(hook_guid), hook_item,
             int(time.time())),
        )


def clear_lure_hook(userid: int, lure_guid: bytes, slot: int) -> None:
    """把某个钩子槽标记为空（15/2 卸钩）。空字符串 hook_item 表示该槽无钩。"""
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO lure_hooks(userid,lure_guid,slot,hook_guid,hook_item,at)"
            " VALUES(?,?,?,?,?,?)",
            (int(userid), bytes(lure_guid), int(slot), b"", "", int(time.time())),
        )


def lure_hooks(userid: int, lure_guid: bytes) -> list[tuple[int, bytes, str]]:
    """取一件拟饵的钩子覆盖表：[(槽位, 钩子 guid, 钩子 systemId)]。

    ``hook_item`` 为空表示该槽被玩家卸空；没有记录表示保持出厂钩。
    """
    rows = conn().execute(
        "SELECT slot,hook_guid,hook_item FROM lure_hooks WHERE userid=? AND lure_guid=?"
        " ORDER BY slot",
        (int(userid), bytes(lure_guid)),
    ).fetchall()
    return [(int(r["slot"]), bytes(r["hook_guid"] or b""), r["hook_item"] or "") for r in rows]


def restore_item(userid: int, guid: bytes, item_id: str, price: int = 0) -> None:
    """把一件物品按**原 guid** 放回背包（15/2 卸下的钩子）。

    普通 add_purchase 会新建 guid，客户端手里的旧引用就对不上了。
    """
    with dbutil.write_transaction(conn()) as c:
        rental = _rental_source(c, userid, guid)
        if rental is not None and rental["revoked_at"] is not None:
            raise ValueError("cannot restore a revoked rental")
        row = c.execute(
            "SELECT id FROM inventory WHERE userid=? AND guid=?",
            (int(userid), bytes(guid)),
        ).fetchone()
        if row is not None:
            c.execute("UPDATE inventory SET count=count+1 WHERE id=?", (row["id"],))
            return
        c.execute(
            "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
            (int(userid), bytes(guid), item_id, int(price), 1, int(time.time())),
        )


def set_count(userid: int, guid: bytes, value: int) -> None:
    """把某条记录的 count 改成指定值（拆分堆叠时把原记录压到 1）。"""
    with dbutil.write_transaction(conn()) as c:
        c.execute(
            "UPDATE inventory SET count=? WHERE userid=? AND guid=?",
            (max(0, int(value)), int(userid), bytes(guid)),
        )


def count(userid: int) -> int:
    with conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM inventory WHERE userid=?", (int(userid),)).fetchone()
    return int(row["n"]) if row else 0


def clear(userid: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM inventory WHERE userid=?", (int(userid),))
        for table in (*_METADATA_TABLES, "lure_hooks"):
            c.execute(f"DELETE FROM {table} WHERE userid=?", (int(userid),))
