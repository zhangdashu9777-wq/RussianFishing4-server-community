"""Atomic map entry fees and permanent map/house ownership.

The protocol handler supplies a validated place and a server-side price. Money
uses account cents; gold uses the integer units of ``accounts.gold``. Wallet,
last place and ownership always live in the current ``accounts.DB`` database.
"""

from __future__ import annotations

import operator
import sqlite3
import time

from rf4state import accounts, dbutil, places, fishing_tours


def _init_conn(c: sqlite3.Connection) -> None:
    accounts._init_conn(c)
    places._init_conn(c)
    fishing_tours._init_conn(c)
    c.execute(
        """CREATE TABLE IF NOT EXISTS travel_ownership(
            userid INTEGER NOT NULL,
            place TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('permanent', 'house')),
            currency TEXT NOT NULL CHECK(currency IN ('money', 'gold')),
            price INTEGER NOT NULL CHECK(price >= 0),
            purchased_at INTEGER NOT NULL,
            PRIMARY KEY(userid, place, kind)
        )"""
    )


def conn() -> sqlite3.Connection:
    return dbutil.cached(accounts.DB, "travel", _init_conn)


def _place(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("place must be a non-empty string")
    return value.strip()


def _amount(value: int) -> int:
    if isinstance(value, bool):
        raise ValueError("price must be a non-negative integer")
    try:
        amount = operator.index(value)
    except TypeError as exc:
        raise ValueError("price must be a non-negative integer") from exc
    if not 0 <= amount <= 0x7FFFFFFFFFFFFFFF:
        raise ValueError("price is outside the non-negative SQLite integer range")
    return amount


def _ownership(c: sqlite3.Connection, userid: int, place: str) -> dict:
    kinds = {
        row["kind"]
        for row in c.execute(
            "SELECT kind FROM travel_ownership WHERE userid=? AND place=?",
            (userid, place),
        )
    }
    return {"permanent": "permanent" in kinds, "house": "house" in kinds}


def ownership(userid: int, place: str) -> dict:
    """Return the two independently purchased rights for this account/place."""
    return _ownership(conn(), int(userid), _place(place))


def owned_places(userid: int) -> dict[str, dict[str, bool]]:
    """Return ``{place: {permanent: bool, house: bool}}`` for owned places."""
    result = {}
    for row in conn().execute(
        "SELECT place,kind FROM travel_ownership WHERE userid=? ORDER BY place,kind",
        (int(userid),),
    ):
        rights = result.setdefault(row["place"], {"permanent": False, "house": False})
        rights[row["kind"]] = True
    return result


def enter(userid: int, place: str, fee_cents: int, now: float | None = None) -> dict:
    """Charge and remember an entry together, or leave both unchanged.

    A repeated entry to the saved place is free, as is entry with either owned
    right. The caller handles map eligibility, login restoration and fee lookup.
    """
    userid, place, fee_cents = int(userid), _place(place), _amount(fee_cents)
    now = fishing_tours._now(now)
    with dbutil.write_transaction(conn()) as c:
        account = c.execute("SELECT money FROM accounts WHERE userid=?", (userid,)).fetchone()
        last = c.execute("SELECT place FROM last_place WHERE userid=?", (userid,)).fetchone()
        result = {
            "allowed": False,
            "charged": 0,
            "balance": int(account["money"]) if account is not None else 0,
            "reason": "account_missing",
            "previous_place": last["place"] if last is not None else None,
            "place": place,
        }
        if account is None:
            return result
        tour = fishing_tours.enter_in_transaction(c, userid, place, now)
        if tour["allowed"]:
            result["tour"] = tour
        if result["previous_place"] == place:
            result.update(allowed=True, reason="same_place")
            return result
        rights = _ownership(c, userid, place)
        has_access = rights["permanent"] or rights["house"] or tour["allowed"]
        charge = 0 if has_access else fee_cents
        if result["balance"] < charge:
            result["reason"] = "insufficient_funds"
            return result
        if charge:
            c.execute("UPDATE accounts SET money=money-? WHERE userid=?", (charge, userid))
        # 飞机票装备不能带出地图：离图收回（背包里看不到），但账本、耐久、
        # 钓组和剩余数量都保留；回图时用原 GUID 恢复同一实例，不重置状态。
        leaving = result["previous_place"]
        if leaving and leaving != place:
            reclaimed = fishing_tours.reclaim_in_transaction(c, userid, leaving, now)
            if reclaimed.get("removed_guids"):
                result["tour_reclaim"] = reclaimed
        c.execute(
            """INSERT INTO last_place(userid,place,at) VALUES(?,?,?)
               ON CONFLICT(userid) DO UPDATE SET place=excluded.place,at=excluded.at""",
            (userid, place, int(now)),
        )
        result.update(
            allowed=True,
            charged=charge,
            balance=result["balance"] - charge,
            reason="tour" if tour["allowed"] else "owned" if has_access else "entered",
        )
        return result


def purchase(userid: int, place: str, kind: str, price: int, currency: str = "money") -> dict:
    """Debit and grant a permanent/house right once, including concurrent calls."""
    userid, place, price = int(userid), _place(place), _amount(price)
    if kind not in ("permanent", "house"):
        raise ValueError("kind must be permanent or house")
    column = accounts._currency_column(currency)
    with dbutil.write_transaction(conn()) as c:
        account = c.execute(f"SELECT {column} FROM accounts WHERE userid=?", (userid,)).fetchone()
        result = {
            "allowed": False,
            "owned": False,
            "charged": 0,
            "balance": int(account[column]) if account is not None else 0,
            "reason": "account_missing",
            "place": place,
            "kind": kind,
            "currency": currency,
        }
        if account is None:
            return result
        if _ownership(c, userid, place)[kind]:
            result.update(allowed=True, owned=True, reason="already_owned")
            return result
        if result["balance"] < price:
            result["reason"] = "insufficient_funds"
            return result
        if price:
            c.execute(f"UPDATE accounts SET {column}={column}-? WHERE userid=?", (price, userid))
        c.execute(
            """INSERT INTO travel_ownership(userid,place,kind,currency,price,purchased_at)
               VALUES(?,?,?,?,?,?)""",
            (userid, place, kind, currency, price, int(time.time())),
        )
        result.update(
            allowed=True, owned=True, charged=price,
            balance=result["balance"] - price, reason="purchased",
        )
        return result
