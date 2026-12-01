"""发鱼保底计数：按账号累计「已上鱼的条数」。

规则由 ``data/bite_random.json`` 顶层的 ``pity`` 段配置（见
``biterandom.pity_config``）：

* 每 ``cycle`` 条为一轮（默认 800）；
* 第 200 条必星鱼、第 600 条必蓝冠、第 700 条必稀有星、第 800 条必稀有蓝；
* **中途随机抽到的星鱼/蓝冠不清零、不重新计算**，按总条数继续累计。

计数只在 **14/4 判定上鱼成立** 时 +1（``handlers._handle_14_4`` 的
``landed`` 分支），咬钩抽鱼时只读不写，所以：

* 脱钩、空钩、收线没有鱼都不推进保底；
* 同一次咬钩被重复调度（14/2 兜底 + 14/3 各抽一次）读到的是同一个
  条数，不会把保底额度算重。
"""

from __future__ import annotations
import os
import sqlite3
import time

from rf4state import dbutil

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "accounts.db")

# 与 ``biterandom`` 的强制档位一一对应，用于统计命中次数。
FIELDS = ("star", "super", "rare_star", "rare_super")


def _init_conn(c: sqlite3.Connection) -> None:
    c.execute(
        """CREATE TABLE IF NOT EXISTS bite_pity(
            userid INTEGER PRIMARY KEY,
            count INTEGER NOT NULL DEFAULT 0,
            star INTEGER NOT NULL DEFAULT 0,
            super INTEGER NOT NULL DEFAULT 0,
            rare_star INTEGER NOT NULL DEFAULT 0,
            rare_super INTEGER NOT NULL DEFAULT 0,
            at INTEGER NOT NULL DEFAULT 0
        )"""
    )
    pass


def conn() -> sqlite3.Connection:
    """线程本地复用的连接（建表只在首次连接时执行一次）。"""
    return dbutil.cached(DB, "pity", _init_conn)


def load(userid: int) -> dict:
    """读某账号的保底计数；没记录时返回全 0（不建行）。"""
    with conn() as c:
        row = c.execute(
            "SELECT count, star, super, rare_star, rare_super, at "
            "FROM bite_pity WHERE userid=?", (int(userid),)
        ).fetchone()
    if row is None:
        return {"userid": int(userid), "count": 0, "star": 0, "super": 0,
                "rare_star": 0, "rare_super": 0, "at": 0}
    out = {"userid": int(userid)}
    out.update({key: int(row[key] or 0) for key in
                ("count", "star", "super", "rare_star", "rare_super", "at")})
    return out


def bump(userid: int, field: str | None = None) -> dict:
    """上鱼一条：``count`` +1，可选给某个保底档位记一次命中。"""
    if field is not None and field not in FIELDS:
        raise ValueError("未知的保底档位：%r" % (field,))
    now = int(time.time())
    with conn() as c:
        c.execute(
            """INSERT INTO bite_pity(userid,count,star,super,rare_star,
                                     rare_super,at)
               VALUES(?,1,?,?,?,?,?)
               ON CONFLICT(userid) DO UPDATE SET
                 count=bite_pity.count+1,
                 star=bite_pity.star+excluded.star,
                 super=bite_pity.super+excluded.super,
                 rare_star=bite_pity.rare_star+excluded.rare_star,
                 rare_super=bite_pity.rare_super+excluded.rare_super,
                 at=excluded.at""",
            (int(userid),
             1 if field == "star" else 0,
             1 if field == "super" else 0,
             1 if field == "rare_star" else 0,
             1 if field == "rare_super" else 0,
             now),
        )
    return load(userid)


def reset(userid: int) -> None:
    """清空某账号的保底计数（调试用）。"""
    with conn() as c:
        c.execute("DELETE FROM bite_pity WHERE userid=?", (int(userid),))


def reset_all() -> int:
    """清空所有账号的保底计数，返回删除行数（调试用）。"""
    with conn() as c:
        cur = c.execute("DELETE FROM bite_pity")
        return int(cur.rowcount or 0)
