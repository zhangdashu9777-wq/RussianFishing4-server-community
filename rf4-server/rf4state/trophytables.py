"""Waterbody trophy tables from permanent, account-scoped catch history.

The Chinese client calls these tables "稀有鱼". They collect trophy grades,
not the unrelated species-rarity flag. Ordinary catches and fish from other
waterbodies cannot fill a cell. Sale/release never removes the source history.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path

from rf4state import playerrecords


DATA = Path(__file__).resolve().parents[1] / "data"


@lru_cache(maxsize=1)
def definitions():
    """Return the native waterbody/species catalogue, in its original order."""
    raw = json.loads((DATA / "trophy_table_defs.json").read_text(encoding="utf-8"))
    return {place: tuple(species) for place, species in raw["tables"].items()}


def tables(userid, *, connection=None, definitions=None):
    """Return caught trophy cells; the client creates missing cells itself.

    ``definitions`` is an optional native catalogue supplied by an offline
    caller. Fish identifiers are normalized only for history lookup; emitted
    rows retain their recorded data. The best grade wins before weight, so an
    older, larger yellow trophy cannot hide a blue trophy after rule changes.
    An external connection must already own a transaction and is never committed.
    """
    userid = playerrecords._integer(userid, "userid", minimum=1)
    catalogue = globals()["definitions"]() if definitions is None else definitions
    if connection is None:
        c = playerrecords.conn()
    else:
        if not connection.in_transaction:
            raise ValueError("external trophy-table connection requires an active transaction")
        c = connection
        playerrecords._init_conn(c)
    with playerrecords._snapshot(c):
        if c.execute("SELECT 1 FROM accounts WHERE userid=?", (userid,)).fetchone() is None:
            raise LookupError("account does not exist")
        groups = {}
        for row in c.execute("""SELECT place,species,COUNT(*) AS total_count,
            SUM(CASE WHEN grade=3 THEN 1 ELSE 0 END) AS trophy_count,
            SUM(CASE WHEN grade=4 THEN 1 ELSE 0 END) AS super_count,
            MIN(caught_at) AS first_trophy_at,
            MIN(CASE WHEN grade=4 THEN caught_at END) AS first_super_at
            FROM catch_history WHERE userid=? AND grade IN (3,4)
            AND place IS NOT NULL GROUP BY place,species""", (userid,)):
            groups[(row["place"], row["species"])] = dict(row)
        for row in c.execute("""SELECT * FROM (
            SELECT *,ROW_NUMBER() OVER(PARTITION BY place,species
                ORDER BY grade DESC,weight_g DESC,""" + playerrecords._TIE_ORDER + """) AS position
            FROM catch_history WHERE userid=? AND grade IN (3,4)
            AND place IS NOT NULL) WHERE position=1""", (userid,)):
            groups[(row["place"], row["species"])]["best_catch"] = playerrecords._catch(row)
        result = []
        for place, species in catalogue.items():
            cells = [groups[(place, sid.replace(".", "_"))] for sid in species
                     if (place, sid.replace(".", "_")) in groups]
            if cells:
                result.append({"place": place, "fish": cells})
        return result
