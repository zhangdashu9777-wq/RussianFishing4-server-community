"""Local player and fish rankings from authoritative persistent server data.

This module deliberately defines no client RPC numbers or wire DTOs. Account
rankings use public identity and progression columns only. Fish rankings use
the permanent catch XP ledger, so keeping, releasing or selling a fish does
not remove its record. Public fish standings use catchrecords' one-time reset
boundary; older catches remain in personal history and earned player XP.
Catches from before the ledger existed are not invented here.
"""
from __future__ import annotations

import json

from rf4state import catchrecords, progression


MAX_PAGE_SIZE = 500


def _init_capture(c):
    c.execute("""CREATE TABLE IF NOT EXISTS ranking_catches(
        userid INTEGER NOT NULL,guid BLOB NOT NULL CHECK(length(guid)=16),
        bait TEXT,fish_size INTEGER,PRIMARY KEY(userid,guid))""")


def record_capture(userid, guid, *, bait=None, fish_size=None, connection=None):
    """Save display metadata in the same transaction as the catch XP award.

    Calling without an external connection is supported for importing known
    metadata only. Existing metadata is immutable on duplicate delivery.
    """
    _int(userid, "userid", minimum=1)
    guid = progression._guid(guid)
    if bait is not None and (not isinstance(bait, str) or len(bait) > 1024):
        raise ValueError("invalid bait identifier")
    if fish_size is not None:
        _int(fish_size, "fish_size", minimum=0, maximum=4)
    c = progression.conn() if connection is None else connection
    if connection is not None and not c.in_transaction:
        raise ValueError("external connection requires an active transaction")
    _init_capture(c)
    if c.execute("SELECT 1 FROM catch_xp_awards WHERE userid=? AND guid=?", (userid, guid)).fetchone() is None:
        raise LookupError("validated catch award is required")
    c.execute("INSERT OR IGNORE INTO ranking_catches VALUES(?,?,?,?)", (userid, guid, bait, fish_size))
    if connection is None:
        c.commit()


def board(*, place=None, since=None, until=None, rod_ids=None, per_species=5, connection=None):
    """Best catch per angler and species; up to five anglers for each species.

    This is the complete 24/21 table, not a global LIMIT across fish species.
    Metadata and XP survive removal from the keepnet. Dot/underscore species
    spellings share one board, matching client asset identifiers. Optional
    rod IDs filter the immutable catch equipment before selecting any best
    fish; current inventory and current XP multipliers are never consulted.
    """
    _int(per_species, "per_species", minimum=1, maximum=100)
    c = progression.conn() if connection is None else connection
    where, args = _catch_filter(place=place, since=since, until=until, connection=c)
    if rod_ids is not None:
        if not isinstance(rod_ids, (tuple, list, set, frozenset)):
            raise ValueError("rod_ids must be a collection of rod identifiers")
        rods = sorted({_text(value, "rod identifier", required=True) for value in rod_ids})
        if not rods:
            return []
        # 14/4 传入本次实际使用的唯一鱼竿（包括无经验加成的竿）。旧流水
        # 只有 equipment 加成字典时，唯一的已知竿键可作为可信历史证据；
        # 多件装备、无装备或损坏 JSON 的鱼获不参与分类榜，不能借用玩家
        # 当前背包或当前竿推测历史归属。
        saved = "CASE WHEN json_valid(c.breakdown_json) THEN c.breakdown_json ELSE '{}' END"
        where += (f" AND CASE WHEN json_type({saved},'$.equipment_ids') IS NOT NULL THEN"
                  f" CASE WHEN json_type({saved},'$.equipment_ids')='array'"
                  f" AND json_array_length({saved},'$.equipment_ids')=1"
                  f" THEN json_extract({saved},'$.equipment_ids[0]') END"
                  f" WHEN json_type({saved},'$.equipment')='object'"
                  f" AND (SELECT COUNT(*) FROM json_each({saved},'$.equipment'))=1"
                  f" THEN (SELECT key FROM json_each({saved},'$.equipment')) END"
                  f" IN ({','.join('?' for _ in rods)})")
        args.extend(rods)
    _init_capture(c)
    sql = f"""WITH eligible AS (
        SELECT c.userid,a.name,a.level,c.guid,replace(c.species,'.','_') AS species,
               c.weight_g,c.xp,c.place,c.awarded_at AS caught_at,c.breakdown_json,
               m.bait,m.fish_size,
               ROW_NUMBER() OVER (PARTITION BY replace(c.species,'.','_'),c.userid
                  ORDER BY c.weight_g DESC,c.awarded_at ASC,c.guid ASC) AS personal
        FROM catch_xp_awards c JOIN accounts a ON a.userid=c.userid
        LEFT JOIN ranking_catches m ON m.userid=c.userid AND m.guid=c.guid
        WHERE {where}
    ), standings AS (
        SELECT *,ROW_NUMBER() OVER (PARTITION BY species
            ORDER BY weight_g DESC,caught_at ASC,userid ASC,guid ASC) AS rank
        FROM eligible WHERE personal=1
    ) SELECT rank,userid,name,level,guid,species,weight_g,xp,place,caught_at,
             breakdown_json,bait,fish_size FROM standings WHERE rank<=?
      ORDER BY species,rank"""
    result = []
    for row in c.execute(sql, [*args, per_species]):
        entry = _catch_row(row)
        try:
            details = json.loads(entry.pop("breakdown_json"))
        except (ValueError, TypeError):
            details = {}
        if entry["fish_size"] is None:
            entry["fish_size"] = details.get("grade") if isinstance(details, dict) else None
        result.append(entry)
    return result


def _int(value, name, *, minimum=0, maximum=(1 << 63) - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def _page(limit, offset):
    return (_int(limit, "limit", minimum=1, maximum=MAX_PAGE_SIZE),
            _int(offset, "offset"))


def _text(value, name, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ValueError(f"{name} must contain 1 to 128 characters")
    return value


def players(*, limit=100, offset=0, search=None):
    """Return public level/XP standings, with stable ordinal positions.

    Higher level takes priority (legacy manually granted levels are valid),
    then greater total XP, then ascending user ID. Filtering and paging do
    not renumber the global position. Search treats '%' and '_' literally.
    """
    limit, offset = _page(limit, offset)
    search = _text(search, "search")
    sql = """WITH standings AS (
        SELECT ROW_NUMBER() OVER (ORDER BY level DESC,exp DESC,userid ASC) AS rank,
               userid,name,level,exp AS total_xp
        FROM accounts WHERE userid IS NOT NULL
    ) SELECT rank,userid,name,level,total_xp FROM standings"""
    args = []
    if search is not None:
        sql += " WHERE instr(lower(name),lower(?))>0"
        args.append(search)
    sql += " ORDER BY rank LIMIT ? OFFSET ?"
    args.extend((limit, offset))
    return [dict(row) for row in progression.conn().execute(sql, args)]


def _catch_filter(*, species=None, place=None, since=None, until=None, connection=None):
    species = _text(species, "species")
    place = _text(place, "place")
    if since is not None:
        since = _int(since, "since")
    if until is not None:
        until = _int(until, "until")
    if since is not None and until is not None and until <= since:
        raise ValueError("until must be later than since")
    where = ["c.weight_g>0", "length(c.guid)=16", "c.rowid>?"]
    args = [catchrecords.epoch_rowid(connection=connection)]
    if species is not None:
        where.append("replace(c.species,'.','_')=?")
        args.append(species.replace(".", "_"))
    for column, value, comparison in (("place", place, "="),
                                       ("awarded_at", since, ">="), ("awarded_at", until, "<")):
        if value is not None:
            where.append(f"c.{column}{comparison}?")
            args.append(value)
    return " AND ".join(where), args


def fish(species, *, place=None, since=None, until=None, limit=100, offset=0):
    """Rank each angler's heaviest validated catch of the selected species.

    Period bounds are UTC Unix seconds [since, until). Ties go to the earlier
    catch, then user ID and fish GUID. Date/place filters apply before taking
    each angler's best fish; a heavier fish from another map cannot hide the
    angler's eligible record. XP is the original saved award, never repriced.
    """
    _text(species, "species", required=True)
    limit, offset = _page(limit, offset)
    c = progression.conn()
    where, args = _catch_filter(species=species, place=place, since=since, until=until, connection=c)
    sql = f"""WITH eligible AS (
        SELECT c.userid,a.name,c.guid,c.species,c.weight_g,c.xp,c.place,
               c.awarded_at AS caught_at,
               ROW_NUMBER() OVER (PARTITION BY c.userid
                 ORDER BY c.weight_g DESC,c.awarded_at ASC,c.guid ASC) AS personal
        FROM catch_xp_awards c JOIN accounts a ON a.userid=c.userid
        WHERE {where}
    ), standings AS (
        SELECT ROW_NUMBER() OVER (ORDER BY weight_g DESC,caught_at ASC,userid ASC,guid ASC) AS rank,
               userid,name,guid,species,weight_g,xp,place,caught_at
        FROM eligible WHERE personal=1
    ) SELECT rank,userid,name,guid,species,weight_g,xp,place,caught_at
      FROM standings ORDER BY rank LIMIT ? OFFSET ?"""
    return [_catch_row(row) for row in c.execute(sql, [*args, limit, offset])]


def records(*, place=None, since=None, until=None, limit=100, offset=0):
    """One winning catch per species, sorted by species ID for stable paging."""
    limit, offset = _page(limit, offset)
    c = progression.conn()
    where, args = _catch_filter(place=place, since=since, until=until, connection=c)
    sql = f"""WITH eligible AS (
        SELECT c.userid,a.name,c.guid,c.species,c.weight_g,c.xp,c.place,
               c.awarded_at AS caught_at,
               ROW_NUMBER() OVER (PARTITION BY replace(c.species,'.','_')
                 ORDER BY c.weight_g DESC,c.awarded_at ASC,c.userid ASC,c.guid ASC) AS winner
        FROM catch_xp_awards c JOIN accounts a ON a.userid=c.userid
        WHERE {where}
    ) SELECT userid,name,guid,species,weight_g,xp,place,caught_at
      FROM eligible WHERE winner=1 ORDER BY species LIMIT ? OFFSET ?"""
    return [_catch_row(row) for row in c.execute(sql, [*args, limit, offset])]


def _catch_row(row):
    result = dict(row)
    result["fish_guid"] = bytes(result.pop("guid")).hex()
    return result
