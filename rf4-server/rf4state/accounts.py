"""本地账号库（SQLite）。"""

from __future__ import annotations
import hmac
import os
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "accounts.db")


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS accounts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            userid INTEGER UNIQUE,
            name TEXT UNIQUE NOT NULL,
            level INTEGER NOT NULL DEFAULT 1,
            exp INTEGER NOT NULL DEFAULT 0,
            money INTEGER NOT NULL DEFAULT 5000,
            gold INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_login INTEGER,
            steam_id TEXT,
            starter_bait TEXT NOT NULL DEFAULT 'worm_01'
        )"""
    )
    # 老库补 gold 字段
    cols = [row[1] for row in c.execute("PRAGMA table_info(accounts)")]
    if "gold" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN gold INTEGER NOT NULL DEFAULT 0")
    # 模板饵种跟随账号创建时的配置；升级时保留旧账号的蚯蚓。
    if "starter_bait" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN starter_bait TEXT NOT NULL DEFAULT 'worm_01'")
    # 账号密码登录：password_hash 存客户端上送的 SHA-1 十六进制
    # （客户端 /login.php 传的是 SHA1(明文)，见 2026-11-02 内存抓包）。
    if "password_hash" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN password_hash TEXT")
    # Existing names were both credentials and public nicknames.
    if "login_name" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN login_name TEXT")
        c.execute("UPDATE accounts SET login_name=name")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS accounts_login_name ON accounts(login_name)")
    # 长期登录 token（Session.dat 的 login_token），用于 /login_token.php 自动登录
    if "logintoken" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN logintoken TEXT")
    if "logintoken_expires" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN logintoken_expires INTEGER")
    # 新年礼包补发标记：0=还没补过，1=已补发过（卖掉/丢掉也不再补）。
    if "new_year_gift" not in cols:
        c.execute("ALTER TABLE accounts ADD COLUMN new_year_gift INTEGER NOT NULL DEFAULT 0")
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "accounts", _init_conn)


def next_userid(c: sqlite3.Connection) -> int:
    row = c.execute("SELECT MAX(userid) AS m FROM accounts").fetchone()
    return (row["m"] or 1000000) + 1


def get_by_name(name: str):
    with conn() as c:
        return c.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()


def get_by_userid(userid: int):
    with conn() as c:
        return c.execute("SELECT * FROM accounts WHERE userid=?", (userid,)).fetchone()


def get_by_login(login_name: str):
    return conn().execute("SELECT * FROM accounts WHERE login_name=?", (login_name,)).fetchone()


def starter_bait(userid: int) -> str:
    """账号初始模板里的饵种；旧账号和未知账号沿用蚯蚓。"""
    with conn() as c:
        row = c.execute("SELECT starter_bait FROM accounts WHERE userid=?", (userid,)).fetchone()
        return str(row["starter_bait"]) if row is not None else "worm_01"


def create(name: str, steam_id: str | None = None, level: int = 1) -> int:
    with dbutil.write_transaction(conn()) as c:
        row = c.execute("SELECT userid FROM accounts WHERE name=?", (name,)).fetchone()
        if row:
            return int(row["userid"])
        userid = next_userid(c)
        # Steam/debug-created profiles retain the old default login when available.
        login_name = name if get_by_login(name) is None else None
        c.execute(
            "INSERT INTO accounts(userid,name,login_name,level,created_at,steam_id,money,starter_bait) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (userid, name, login_name, level, int(time.time()), steam_id, 5000, "bloodworm"),
        )
        from rf4state import newplayer
        newplayer.initialize(c, userid)
        return userid


def ensure_default(name: str = "Angler") -> int:
    row = get_by_name(name)
    if row:
        return int(row["userid"])
    return create(name)


def rename(userid: int, name: str) -> None:
    with conn() as c:
        c.execute("UPDATE accounts SET name=? WHERE userid=?", (name, userid))


def touch_login(userid: int) -> None:
    with conn() as c:
        c.execute("UPDATE accounts SET last_login=? WHERE userid=?", (int(time.time()), userid))


def set_level(userid: int, level: int) -> None:
    with conn() as c:
        c.execute("UPDATE accounts SET level=? WHERE userid=?", (level, userid))


def list_accounts() -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM accounts ORDER BY userid").fetchall()


def get_money(userid: int) -> int:
    """余额（分）。读取不修改余额；新账号在 create 时获得 5000 分。"""
    with conn() as c:
        row = c.execute("SELECT money FROM accounts WHERE userid=?", (userid,)).fetchone()
        return int(row["money"]) if row is not None else 0


def set_money(userid: int, money: int) -> None:
    with conn() as c:
        c.execute("UPDATE accounts SET money=? WHERE userid=?", (int(money), userid))


def get_gold(userid: int) -> int:
    """金币余额的协议整数单位（100 对应界面 1 金币）。"""
    with conn() as c:
        row = c.execute("SELECT gold FROM accounts WHERE userid=?", (userid,)).fetchone()
        return int(row["gold"]) if row else 0


def set_gold(userid: int, gold: int) -> None:
    with conn() as c:
        c.execute("UPDATE accounts SET gold=? WHERE userid=?", (int(gold), userid))


def _currency_column(currency: str) -> str:
    if currency not in ("money", "gold"):
        raise ValueError("currency must be money or gold")
    return currency


def try_debit(userid: int, amount: int, currency: str = "money") -> bool:
    """Atomically debit a non-negative amount only if the account has enough funds."""
    column = _currency_column(currency)
    amount = int(amount)
    if amount < 0:
        raise ValueError("amount must not be negative")
    with dbutil.write_transaction(conn()) as c:
        return c.execute(
            f"UPDATE accounts SET {column}={column}-? WHERE userid=? AND {column}>=?",
            (amount, int(userid), amount),
        ).rowcount == 1


def credit(userid: int, amount: int, currency: str = "money") -> bool:
    """Atomically credit an existing account without overwriting another update."""
    column = _currency_column(currency)
    amount = int(amount)
    if amount < 0:
        raise ValueError("amount must not be negative")
    with dbutil.write_transaction(conn()) as c:
        return c.execute(
            f"UPDATE accounts SET {column}={column}+? WHERE userid=?",
            (amount, int(userid)),
        ).rowcount == 1


# ---- 账号密码登录 -------------------------------------------------------

def set_password(login_name: str, sha1_hex: str) -> None:
    """设置账号密码（存客户端上送的 SHA-1 十六进制）。"""
    with dbutil.write_transaction(conn()) as c:
        c.execute("UPDATE accounts SET password_hash=? WHERE login_name=?",
                  (sha1_hex.lower(), login_name))


def authenticate(login_name: str, sha1_hex: str):
    row = get_by_login(login_name)
    if row and row["password_hash"] and hmac.compare_digest(
            str(row["password_hash"]).lower().encode(), sha1_hex.lower().encode()):
        from rf4state import admincontrol
        if not admincontrol.policy(int(row["userid"]))["banned"]:
            return row
    return None


def check_password(login_name: str, sha1_hex: str) -> bool:
    return authenticate(login_name, sha1_hex) is not None


def claim_new_year_gift(userid: int) -> list[str]:
    """登录时补发新年礼包，每个账号只补一次。

    老账号注册时还没有这份礼包，这里在首次登录补上；补过之后把
    accounts.new_year_gift 置 1，玩家卖掉/丢掉也不再重复发。
    返回本次实际补发的 systemId 列表（空表示不补）。
    """
    import time as _time
    import uuid as _uuid

    from rf4state import inventory as _inventory
    from rf4state import newplayer as _newplayer

    with dbutil.write_transaction(conn()) as c:
        row = c.execute("SELECT new_year_gift FROM accounts WHERE userid=?",
                        (int(userid),)).fetchone()
        if row is None or int(row["new_year_gift"] or 0):
            return []
        _inventory._init_conn(c)
        have = {str(r["item_id"]) for r in
                c.execute("SELECT item_id FROM inventory WHERE userid=?", (int(userid),))}
        missing = [sid for sid in _newplayer.NEW_YEAR_GIFTS if sid not in have]
        if missing:
            now = int(_time.time())
            c.executemany(
                "INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) "
                "VALUES(?,?,?,0,1,?)",
                [(int(userid), _uuid.uuid4().bytes, sid, now) for sid in missing])
        c.execute("UPDATE accounts SET new_year_gift=1 WHERE userid=?", (int(userid),))
        return missing


def register(name: str, sha1_hex: str, level: int = 1, *, nickname: str | None = None) -> int:
    """Register a new login and public nickname in one transaction."""
    with dbutil.write_transaction(conn()) as c:
        existing = get_by_login(name)
        if existing is not None:
            if nickname is not None:
                raise ValueError("登录账号已存在。")
            # Legacy callers can still reset the password by login name.
            set_password(name, sha1_hex)
            return int(existing["userid"])
        display = name if nickname is None else nickname.strip()
        if nickname is not None and (not display or len(display) > 20 or not display.isprintable()):
            raise ValueError("游戏 ID 须为 1~20 个可显示字符。")
        if c.execute("SELECT 1 FROM accounts WHERE name=?", (display,)).fetchone():
            raise ValueError("这个游戏 ID 已被使用。")
        userid = next_userid(c)
        c.execute(
            "INSERT INTO accounts(userid,name,login_name,level,created_at,starter_bait,password_hash) "
            "VALUES(?,?,?,?,?,?,?)",
            (userid, display, name, level, int(time.time()), "bloodworm", sha1_hex.lower()),
        )
        from rf4state import newplayer
        newplayer.initialize(c, userid)
        return userid


def get_or_create_logintoken(userid: int, ttl: int = 30 * 24 * 3600) -> tuple[str, int]:
    """返回 (login_token, 过期时间戳)。已有且未过期就复用。"""
    now = int(time.time())
    with conn() as c:
        row = c.execute(
            "SELECT logintoken, logintoken_expires FROM accounts WHERE userid=?",
            (userid,)).fetchone()
        if row and row["logintoken"] and int(row["logintoken_expires"] or 0) > now:
            return str(row["logintoken"]), int(row["logintoken_expires"])
        token = os.urandom(24).hex()  # 48 hex，和官服 Session.dat 的 login_token 同格式
        exp = now + ttl
        c.execute("UPDATE accounts SET logintoken=?, logintoken_expires=? WHERE userid=?",
                  (token, exp, userid))
        return token, exp


def get_by_logintoken(token: str):
    with conn() as c:
        return c.execute(
            "SELECT * FROM accounts WHERE logintoken=? AND "
            "(logintoken_expires IS NULL OR logintoken_expires > ?)",
            (token, int(time.time()))).fetchone()
