"""Permanent personal catch history, independent of fish ownership and sale.

Old XP awards are authoritative. Remaining keepnet/pending fish can recover
older catches, but never grant XP or reconstruct fish that were already lost.
New history is inserted in the caller's catch-award transaction.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import sqlite3
import time

from rf4state import accounts, corf, dbutil, itemstats, playerstats, progression, rankings


_MIGRATION_KEY = "playerrecords.catch_history.v1"
_METHODS = ("float", "spin", "bottom", "sea")
_COLUMNS = ("userid", "guid", "species", "weight_g", "length_m", "grade",
            "rarity", "bait", "place", "caught_at", "xp", "fishing_method",
            "rod_type", "rig_type", "source")
_PUBLIC_ACCOUNT = "userid,name,level,exp,created_at,last_login"
_TIE_ORDER = "caught_at IS NULL,caught_at ASC,guid ASC"
_TOTALS = """COUNT(*) AS total_count,
    COALESCE(SUM(CASE WHEN grade=3 THEN 1 ELSE 0 END),0) AS trophy_count,
    COALESCE(SUM(CASE WHEN grade=4 THEN 1 ELSE 0 END),0) AS super_count,
    COALESCE(SUM(weight_g),0) AS total_weight_g,
    COALESCE(SUM(xp),0) AS total_xp,
    COALESCE(SUM(CASE WHEN grade IS NULL THEN 1 ELSE 0 END),0) AS unknown_grade_count,
    COALESCE(SUM(CASE WHEN xp IS NULL THEN 1 ELSE 0 END),0) AS unknown_xp_count"""


def _schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS catch_history(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        species TEXT NOT NULL,
        weight_g INTEGER NOT NULL CHECK(weight_g>0),
        length_m REAL CHECK(length_m>0),
        grade INTEGER CHECK(grade BETWEEN 1 AND 4),
        rarity INTEGER CHECK(rarity BETWEEN 0 AND 2),
        bait TEXT,place TEXT,
        caught_at REAL CHECK(caught_at>=0),
        xp INTEGER CHECK(xp>=0),
        fishing_method TEXT,
        rod_type INTEGER CHECK(rod_type BETWEEN 0 AND 255),
        rig_type INTEGER CHECK(rig_type BETWEEN 0 AND 255),
        source TEXT NOT NULL,
        PRIMARY KEY(userid,guid)
    )""")
    # 统计页「鱼竿种 / 钓组种」按上鱼时的竿型（celffbjpmma）与钓组类型
    # （jppmjnahbpo）聚合。旧库就地补列；旧鱼获保持 NULL（未知），不按
    # 现在的装备去猜历史。
    columns = {row[1] for row in c.execute("PRAGMA table_info(catch_history)")}
    for name in ("rod_type", "rig_type"):
        if name not in columns:
            c.execute(f"ALTER TABLE catch_history ADD COLUMN {name} INTEGER")
    c.execute("CREATE INDEX IF NOT EXISTS idx_catch_history_species "
              "ON catch_history(userid,species,weight_g DESC)")


def _source_schema(c):
    # One connection, including during a caller-owned transaction. Opening a
    # second writer here would deadlock SQLite's existing catch transaction.
    progression._init_conn(c)
    corf._init_conn(c)
    rankings._init_capture(c)
    itemstats._init_conn(c)


def _init_conn(c):
    _source_schema(c)
    _schema(c)
    if c.execute("SELECT 1 FROM meta WHERE key=?", (_MIGRATION_KEY,)).fetchone() is None:
        _backfill(c)
        c.execute("INSERT INTO meta(key,value) VALUES(?,?)",
                  (_MIGRATION_KEY, str(int(time.time()))))


def conn():
    """Resolve the configured account database dynamically, including test DBs."""
    return dbutil.cached(accounts.DB, "playerrecords", _init_conn)


def _integer(value, name, *, minimum=0, maximum=(1 << 63) - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid {name}")
    return value


def _text(value, name, *, required=False, maximum=1024):
    if value is None or value == "":
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"invalid {name}")
    return value


def _species(value):
    return _text(value, "species", required=True, maximum=128).replace(".", "_")


def _number(value, name, *, positive=False):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"invalid {name}")
    if value < 0 or (positive and value == 0):
        raise ValueError(f"invalid {name}")
    return float(value)


def _grade(value):
    # Existing fish_size=0 explicitly means that no grade was recorded.
    if value is None or (type(value) is int and value == 0):
        return None
    return _integer(value, "grade", minimum=1, maximum=4)


def _details(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _known(value, validator):
    """Unusable historical metadata stays unknown; it must not invent a value."""
    try:
        return validator(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _first(*values):
    return next((value for value in values if value is not None), None)


def _method(value):
    return value if value in _METHODS else None


def _saved_metadata(c, userid, guid, *, species=None, weight_g=None):
    rows = []
    for table in ("corf", "catch_pending"):
        row = c.execute(f"SELECT * FROM {table} WHERE userid=? AND guid=?",
                        (userid, guid)).fetchone()
        if row is None:
            continue
        row = dict(row)
        # Do not merge a corrupt keepnet row into a different authoritative fish.
        if species is not None and (_known(row["system_id"], _species) != species
                                    or row["weight_g"] != weight_g):
            continue
        rows.append(row)
    return rows


def _from_ledger(c, row):
    row = dict(row)
    userid = _integer(row["userid"], "userid", minimum=1)
    guid = progression._guid(row["guid"])
    species = _species(row["species"])
    weight = _integer(row["weight_g"], "weight_g", minimum=1)
    details = _details(row["breakdown_json"])
    saved = _saved_metadata(c, userid, guid, species=species, weight_g=weight)
    metadata = c.execute("SELECT bait,fish_size FROM ranking_catches WHERE userid=? AND guid=?",
                         (userid, guid)).fetchone()
    metadata = dict(metadata) if metadata is not None else {}
    grades = [_known(metadata.get("fish_size"), _grade),
              _known(details.get("grade"), _grade)]
    grades.extend(_known(fish.get("fish_size"), _grade) for fish in saved)
    lengths = [_known(fish.get("length_m"), lambda v: _number(v, "length_m", positive=True))
               for fish in saved]
    times = [_known(fish.get("caught_at"), lambda v: _number(v, "caught_at")) for fish in saved]
    times.append(_known(row["awarded_at"], lambda v: _number(v, "caught_at")))
    rarities = [_known(fish.get("rarity"), lambda v: _integer(v, "rarity", maximum=2))
                for fish in saved]
    # These are saved rarity names, not a recalculation using today's prices.
    rarities.append({"普通": 0, "稀有": 1, "罕见": 2}.get(details.get("rarity"))
                    if isinstance(details.get("rarity"), str) else None)
    baits = [_known(metadata.get("bait"), lambda v: _text(v, "bait"))]
    baits.extend(_known(fish.get("bait"), lambda v: _text(v, "bait")) for fish in saved)
    places = [_known(row["place"], lambda v: _text(v, "place", maximum=128))]
    places.extend(_known(fish.get("place"), lambda v: _text(v, "place", maximum=128)) for fish in saved)
    return dict(userid=userid, guid=guid, species=species, weight_g=weight,
                length_m=_first(*lengths), grade=_first(*grades), rarity=_first(*rarities),
                bait=_first(*baits), place=_first(*places), caught_at=_first(*times),
                xp=_integer(row["xp"], "xp"), fishing_method=_method(details.get("fishing_method")),
                rod_type=None, rig_type=None, source="xp_ledger")


def _from_legacy(row, source):
    row = dict(row)
    return dict(userid=_integer(row["userid"], "userid", minimum=1),
                guid=progression._guid(row["guid"]), species=_species(row["system_id"]),
                weight_g=_integer(row["weight_g"], "weight_g", minimum=1),
                length_m=_known(row["length_m"], lambda v: _number(v, "length_m", positive=True)),
                grade=_known(row["fish_size"], _grade),
                rarity=_known(row["rarity"], lambda v: _integer(v, "rarity", maximum=2)),
                bait=_known(row["bait"], lambda v: _text(v, "bait")),
                place=_known(row["place"], lambda v: _text(v, "place", maximum=128)),
                caught_at=_known(row["caught_at"], lambda v: _number(v, "caught_at")),
                xp=None, fishing_method=None, rod_type=None, rig_type=None,
                source=source)


def _insert(c, record):
    return c.execute("INSERT OR IGNORE INTO catch_history(" + ",".join(_COLUMNS)
                     + ") VALUES(" + ",".join("?" for _ in _COLUMNS) + ")",
                     [record[key] for key in _COLUMNS]).rowcount == 1


def _backfill(c):
    inserted = 0
    for row in c.execute("SELECT l.* FROM catch_xp_awards l "
                         "JOIN accounts a ON a.userid=l.userid ORDER BY l.userid,l.guid"):
        try:
            record = _from_ledger(c, row)
        except (ValueError, TypeError, OverflowError):
            continue
        inserted += _insert(c, record)
    for table, source in (("corf", "legacy_keepnet"), ("catch_pending", "legacy_pending")):
        for row in c.execute(f"SELECT f.* FROM {table} f JOIN accounts a ON a.userid=f.userid "
                             "ORDER BY f.userid,f.guid"):
            try:
                record = _from_legacy(row, source)
            except (ValueError, TypeError, OverflowError):
                continue
            inserted += _insert(c, record)
    return inserted


def migrate(*, connection=None):
    """Repeat a repair/backfill safely, without granting XP or changing old rows.

    Normal connection initialization runs migration once automatically. Return
    the number inserted by this explicit pass. An optional caller connection
    must already be in a transaction and is never committed here.
    """
    if connection is not None:
        if not connection.in_transaction:
            raise ValueError("external history connection requires an active transaction")
        _source_schema(connection)
        _schema(connection)
        return _backfill(connection)
    with dbutil.write_transaction(conn()) as c:
        return _backfill(c)


def record_capture(connection, userid, guid, *, species=None, weight_g=None,
                   length_m=None, grade=None, rarity=None, bait=None, place=None,
                   caught_at=None, xp=None, fishing_method=None,
                   rod_type=None, rig_type=None):
    """Insert a new, validated catch in the existing XP-award transaction.

    Species, weight and XP must agree with the permanent XP ledger. Display
    metadata may be supplied by the server's actual catch. Missing data stays
    unknown or uses the recorded ledger metadata, never today's fish rules.
    Return False for an existing immutable history row; never commit here.
    """
    if not connection.in_transaction:
        raise ValueError("external history connection requires an active transaction")
    userid = _integer(userid, "userid", minimum=1)
    guid = progression._guid(guid)
    _source_schema(connection)
    _schema(connection)
    ledger = connection.execute("SELECT l.* FROM catch_xp_awards l "
                                "JOIN accounts a ON a.userid=l.userid "
                                "WHERE l.userid=? AND l.guid=?", (userid, guid)).fetchone()
    if ledger is None:
        raise LookupError("validated catch award is required")
    record = _from_ledger(connection, ledger)
    for field, value, validator in (("species", species, _species),
                                     ("weight_g", weight_g, lambda v: _integer(v, "weight_g", minimum=1)),
                                     ("xp", xp, lambda v: _integer(v, "xp"))):
        if value is not None and validator(value) != record[field]:
            raise ValueError(f"{field} differs from the validated catch award")
    for field, value, validator in (
        ("length_m", length_m, lambda v: _number(v, "length_m", positive=True)),
        ("grade", grade, _grade),
        ("rarity", rarity, lambda v: _integer(v, "rarity", maximum=2)),
        ("bait", bait, lambda v: _text(v, "bait")),
        ("place", place, lambda v: _text(v, "place", maximum=128)),
        ("caught_at", caught_at, lambda v: _number(v, "caught_at")),
    ):
        if value is not None:
            record[field] = validator(value)
    if fishing_method is not None:
        if fishing_method not in _METHODS:
            raise ValueError("unknown fishing method")
        if record["fishing_method"] is not None and fishing_method != record["fishing_method"]:
            raise ValueError("fishing method differs from the validated catch award")
        record["fishing_method"] = fishing_method
    # 竿型 / 钓组类型是本次上鱼的真实装备枚举（0..255），只影响统计页
    # 分页，不参与经验或价格。缺失时保持 NULL（未知）。
    for field, value in (("rod_type", rod_type), ("rig_type", rig_type)):
        if value is not None:
            record[field] = _integer(value, field, maximum=255)
    record["source"] = "live"
    return _insert(connection, record)


@contextmanager
def _snapshot(c):
    owned = not c.in_transaction
    if owned:
        c.execute("BEGIN")
    try:
        yield c
    except BaseException:
        if owned:
            c.rollback()
        raise
    else:
        if owned:
            c.commit()


def _catch(row):
    if row is None:
        return None
    value = {key: row[key] for key in _COLUMNS}
    value["guid"] = bytes(value["guid"])
    value["fish_guid"] = value["guid"].hex()
    return value


def _best(c, userid, field="weight_g", *, method=None):
    if field not in ("weight_g", "xp", "length_m"):
        raise ValueError("invalid record field")
    params = [userid]
    where = f"userid=? AND {field} IS NOT NULL"
    if method is not None:
        where += " AND fishing_method=?"
        params.append(method)
    row = c.execute("SELECT * FROM catch_history WHERE " + where
                    + f" ORDER BY {field} DESC," + _TIE_ORDER + " LIMIT 1", params).fetchone()
    return _catch(row)


def trophy_count(userid, connection=None):
    """Return the level badge's lifetime count of grade 3 and grade 4 catches.

    Each distinct catch GUID contributes one star, including repeat catches of
    the same species. Species rarity does not affect this count. The detailed
    profile statistics keep their separate grade 3 / grade 4 totals.

    An optional connection joins the caller's active catch transaction so the
    result includes its uncommitted history row. Never open another connection
    or commit that transaction here.
    """
    userid = _integer(userid, "userid", minimum=1)
    if connection is None:
        c = conn()
    else:
        if not connection.in_transaction:
            raise ValueError("external history connection requires an active transaction")
        c = connection
        _init_conn(c)
    return int(c.execute("SELECT COUNT(*) FROM catch_history "
                         "WHERE userid=? AND grade IN (3,4)", (userid,)).fetchone()[0])


def profile(userid):
    """Return public identity, personal totals and immutable catch records.

    ``overall.total_xp`` sums known fish awards; account.exp is the actual
    account balance of XP, including any previous administrative adjustments.
    Unknown older XP is counted separately instead of being invented.
    Trophy and super counts are exclusive grade 3 / grade 4 counts.
    """
    userid = _integer(userid, "userid", minimum=1)
    with _snapshot(conn()) as c:
        account = c.execute("SELECT " + _PUBLIC_ACCOUNT + " FROM accounts WHERE userid=?",
                            (userid,)).fetchone()
        if account is None:
            raise LookupError("account does not exist")
        overall = dict(c.execute("SELECT " + _TOTALS + ",COUNT(DISTINCT species) AS species_count "
                                 "FROM catch_history WHERE userid=?", (userid,)).fetchone())
        overall["fish_species_count"] = overall["species_count"]
        species = [dict(row) for row in c.execute("SELECT species," + _TOTALS
                   + " FROM catch_history WHERE userid=? GROUP BY species ORDER BY species", (userid,))]
        best_species = {}
        for row in c.execute("""SELECT * FROM (
            SELECT *,ROW_NUMBER() OVER(PARTITION BY species
                ORDER BY weight_g DESC,""" + _TIE_ORDER + """) AS position
            FROM catch_history WHERE userid=?) WHERE position=1 ORDER BY species""", (userid,)):
            best_species[row["species"]] = _catch(row)
        for group in species:
            group["best_catch"] = best_species[group["species"]]
        by_bait = [dict(row) for row in c.execute("SELECT bait," + _TOTALS
                   + " FROM catch_history WHERE userid=? GROUP BY bait ORDER BY bait IS NULL,bait", (userid,))]
        # 统计页「鱼竿种 / 钓组种」：只统计记录了装备枚举的鱼获，旧记录
        # 没有竿型/钓组（NULL）时不伪造。星鱼/蓝冠按 grade 3/4 分开计数，
        # 客户端「稀有鱼」列自己相加。
        by_rod_type = [dict(row) for row in c.execute(
            "SELECT rod_type," + _TOTALS + " FROM catch_history "
            "WHERE userid=? AND rod_type IS NOT NULL GROUP BY rod_type "
            "ORDER BY rod_type", (userid,))]
        by_rig_type = [dict(row) for row in c.execute(
            "SELECT rig_type," + _TOTALS + " FROM catch_history "
            "WHERE userid=? AND rig_type IS NOT NULL GROUP BY rig_type "
            "ORDER BY rig_type", (userid,))]
        return {"account": dict(account), "overall": overall,
                "activity": playerstats.snapshot(userid, connection=c),
                "best_weight": _best(c, userid), "best_xp": _best(c, userid, "xp"),
                "best_length": _best(c, userid, "length_m"),
                "best_by_method": {method: _best(c, userid, method=method) for method in _METHODS},
                "species": species, "by_bait": by_bait,
                "by_rod_type": by_rod_type, "by_rig_type": by_rig_type,
                "crafted": itemstats.totals(userid, "craft", connection=c),
                "eaten": itemstats.totals(userid, "eat", connection=c)}
