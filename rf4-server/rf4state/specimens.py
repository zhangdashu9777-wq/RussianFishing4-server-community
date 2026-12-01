"""Paid taxidermy from an owned keepnet fish, committed as one transaction."""
from __future__ import annotations

import math
import os

from rf4state import accounts, corf, dbutil, inventory

# Both silver and gold are stored in hundredths, matching wallet/shop DTOs.
PRICES = {
    "craft_fish_board_s": ("money", 80000),
    "craft_fish_board_m": ("money", 160000),
    "craft_fish_board_l": ("money", 320000),
    "craft_fish_stand_xl": ("gold", 100),
    "craft_fish_ceil_xxl": ("gold", 200),
}


def quote(userid, recipe, source, species, coupon=None):
    """Read current ownership for a quote; never charge or consume materials."""
    if recipe.get("s58") not in PRICES:
        return None
    c = corf.conn()
    fish = c.execute("SELECT weight_g,length_m FROM corf WHERE userid=? AND guid=? AND system_id=?",
                     (userid, source, species)).fetchone()
    if fish is None or fish["weight_g"] <= 0 or not math.isfinite(fish["length_m"]) or fish["length_m"] <= 0:
        return None
    currency, price = PRICES[recipe["s58"]]
    if coupon is not None:
        c = inventory.conn()
        row = c.execute("SELECT count FROM inventory WHERE userid=? AND guid=? AND item_id='coupon_chuchelo'",
                        (userid, coupon)).fetchone()
        if row is None or row["count"] <= 0 or inventory._rental_source(c, userid, coupon):
            return None
        price = 0
    return currency, price


def craft(userid, recipe, source, species, coupon, name, encode):
    """Return (GUID, metadata, remaining coupon, encoded response), or None.

    Pre-encode the complete reply before charging. Replays cannot reuse the fish;
    SQLite's write lock also serializes concurrent requests for the same catch.
    """
    family = recipe.get("s58")
    if family not in PRICES:
        return None
    paths = {os.path.normcase(os.path.abspath(m.DB)) for m in (accounts, corf, inventory)}
    if len(paths) != 1:
        raise ValueError("taxidermy requires one shared account database")
    accounts.conn()
    corf.conn()
    c = inventory.conn()
    with dbutil.write_transaction(c):
        fish = c.execute("SELECT * FROM corf WHERE userid=? AND guid=? AND system_id=?",
                         (userid, source, species)).fetchone()
        if fish is None or fish["weight_g"] <= 0 or not math.isfinite(fish["length_m"]) or fish["length_m"] <= 0:
            return None
        currency, price = PRICES[family]
        account = c.execute(f"SELECT {currency} AS balance FROM accounts WHERE userid=?", (userid,)).fetchone()
        if account is None:
            return None
        if coupon is not None:
            row = c.execute("SELECT count FROM inventory WHERE userid=? AND guid=? AND item_id='coupon_chuchelo'",
                            (userid, coupon)).fetchone()
            if row is None or row["count"] <= 0 or inventory._rental_source(c, userid, coupon):
                return None
            price = 0
        if account["balance"] < price:
            return None
        saved = dict(fish)
        saved["guid"] = bytes(saved["guid"]).hex()
        parts = {"specimen_fish": saved, "specimen_name": name or ""}
        guid, _ = inventory.add_purchase(userid, recipe["product"], parts=parts)
        remaining = {} if coupon is None else inventory.try_consume_many(userid, {coupon: 1})
        if remaining is None:
            raise RuntimeError("validated coupon disappeared")
        response = encode(guid, parts, remaining)
        if not response:
            raise ValueError("cannot encode taxidermy response")
        c.execute(f"UPDATE accounts SET {currency}={currency}-? WHERE userid=?", (price, userid))
        c.execute("DELETE FROM corf WHERE userid=? AND guid=?", (userid, source))
        return guid, parts, remaining, response
