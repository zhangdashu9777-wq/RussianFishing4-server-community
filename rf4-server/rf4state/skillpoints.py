"""Level-earned shared skill points and atomic allocation.

Native ``pipkmlmdcdg.jfpeaangjbe`` (GameAssembly RVA 0xbca810) grants
one point at levels 2..19, two at 20..29, three at 30..39 and four at 40+.
Existing allocations are never reduced when they exceed the earned budget.
"""

from __future__ import annotations

import os
import sqlite3

from rf4state import accounts, dbutil, skills


DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "data", "accounts.db")
# Optional server policy: extra starting points, in addition to level earnings.
# No implicit 1000-point grant for a newly registered player.
EXTRA_INITIAL_POINTS = max(0, int(os.environ.get("RF4_SPARE_SKILL_POINTS", "0")))


def _init_conn(connection: sqlite3.Connection) -> None:
    accounts._init_conn(connection)
    skills._init_conn(connection)
    reward_schema(connection)


def reward_schema(c: sqlite3.Connection) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS skill_point_rewards(
        userid INTEGER NOT NULL, source TEXT NOT NULL, reward_key TEXT NOT NULL,
        points INTEGER NOT NULL CHECK(points>0), awarded_at INTEGER NOT NULL,
        PRIMARY KEY(userid,source,reward_key)
    )""")


def conn() -> sqlite3.Connection:
    return dbutil.cached(DB, "skillpoints", _init_conn)


def total_for_level(level: int) -> int:
    """Return lifetime earned points; level 1 (or below) has no points."""
    if type(level) is not int:
        raise ValueError("level must be an integer")
    return (min(max(level - 1, 0), 18)
            + 2 * min(max(level - 19, 0), 10)
            + 3 * min(max(level - 29, 0), 10)
            + 4 * max(level - 39, 0))


def gained(previous: int, current: int) -> int:
    """Points earned by a possibly multi-level upgrade; decreases grant none."""
    return max(0, total_for_level(current) - total_for_level(previous))


def available(userid: int, connection: sqlite3.Connection | None = None) -> int:
    """Read remaining shared points without committing the caller's transaction.

    A caller-owned connection sees the level and allocations from that exact
    transaction. Old over-budget allocations remain intact and leave zero
    available points until subsequent level earnings cover the total spent.
    """
    c = connection if connection is not None else conn()
    row = c.execute(
        "SELECT level, COALESCE((SELECT SUM(points) FROM skill_points "
        "WHERE userid=accounts.userid),0) AS used, "
        "COALESCE((SELECT SUM(points) FROM skill_point_rewards "
        "WHERE userid=accounts.userid),0) AS rewarded FROM accounts WHERE userid=?",
        (userid,),
    ).fetchone()
    if row is None:
        return 0
    return max(0, total_for_level(int(row["level"])) + EXTRA_INITIAL_POINTS
               + int(row["rewarded"])
               - max(0, int(row["used"])))


def spend(userid: int, category: int, skill: int) -> int | None:
    """Allocate one shared point atomically, returning the new skill level.

    Unknown accounts, exhausted budgets, invalid categories and capped skills
    return ``None`` without changing saved allocations. Categories without a
    server-side cap (``skills.max_level`` returns ``None``) only require a free
    point. The request handler still validates the skill's template membership
    and unlock threshold. ``skills.add_point`` remains the explicit
    administrative/test primitive.
    """
    if (type(category) is not int or category not in skills.ALL_CATEGORIES
            or type(skill) is not int or skill <= 0):
        return None
    cap = skills.max_level(category, skill)
    if cap is not None and cap <= 0:
        return None
    with dbutil.write_transaction(conn()) as c:
        row = c.execute(
            "SELECT points FROM skill_points WHERE userid=? AND category=? AND skill=?",
            (userid, category, skill),
        ).fetchone()
        current = int(row["points"]) if row else 0
        if (cap is not None and current >= cap) or available(userid, connection=c) < 1:
            return None
        points = max(0, current) + 1
        if cap is not None:
            points = min(points, cap)
        c.execute(
            "INSERT INTO skill_points(userid,category,skill,points) VALUES(?,?,?,?) "
            "ON CONFLICT(userid,category,skill) DO UPDATE SET points=excluded.points",
            (userid, category, skill, points),
        )
        return points
