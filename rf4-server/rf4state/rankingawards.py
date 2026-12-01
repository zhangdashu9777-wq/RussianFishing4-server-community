"""Settle closed UTC leaderboard periods using the authoritative catch ledger."""
from datetime import datetime, timedelta, timezone
import time

from rf4state import catchrecords, dbutil, profileawards, rankings


def _week_start(when):
    midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=midnight.weekday())


def _year_start(when):
    return datetime(when.year, 1, 1, tzinfo=timezone.utc)


def _settle_period(c, board, since, until, per_species):
    for row in rankings.board(since=since, until=until, per_species=per_species, connection=c):
        rank = row["rank"]
        item_id = "weekly_medal_1" if board == "weekly" else f"ann_rec_{rank}"
        userid = row["userid"]
        # The award item is the lifetime identity, even across species and periods.
        existing = c.execute(
            "SELECT 1 FROM profile_awards WHERE userid=? AND item_id=? "
            "UNION ALL SELECT 1 FROM inventory WHERE userid=? AND item_id=? AND count>0 LIMIT 1",
            (userid, item_id, userid, item_id)).fetchone()
        if existing is None:
            profileawards._grant(c, userid, "ranking:" + item_id, item_id, until, "ranking", rank)


def settle(*, now=None):
    """Atomically close elapsed periods and backfill missed runs after downtime."""
    timestamp = int(time.time()) if now is None else now
    # A catch started just before the boundary may still be committing.
    ready = datetime.fromtimestamp(timestamp - 60, timezone.utc)
    c = profileawards.conn()
    with dbutil.write_transaction(c):
        c.execute("""CREATE TABLE IF NOT EXISTS ranking_award_cursor(
            board TEXT PRIMARY KEY, next_start INTEGER NOT NULL)""")
        cursors = dict(c.execute("SELECT board,next_start FROM ranking_award_cursor"))
        if not {"weekly", "absolute"} <= cursors.keys():
            cutoff = catchrecords.epoch_rowid(connection=c)
            first = c.execute(
                "SELECT MIN(awarded_at) FROM catch_xp_awards "
                "WHERE rowid>? AND awarded_at BETWEEN 1 AND ? AND weight_g>0",
                (cutoff, timestamp)).fetchone()[0]
            if first is None:
                return
            first_catch = datetime.fromtimestamp(first, timezone.utc)
        for board, floor, per_species in (("weekly", _week_start, 1), ("absolute", _year_start, 3)):
            cursor = cursors.get(board)
            start = datetime.fromtimestamp(cursor, timezone.utc) if cursor is not None else floor(first_catch)
            boundary = floor(ready)
            while start < boundary:
                end = (start + timedelta(weeks=1) if board == "weekly"
                       else start.replace(year=start.year + 1))
                _settle_period(c, board, int(start.timestamp()), int(end.timestamp()), per_species)
                start = end
            if cursor != int(start.timestamp()):
                c.execute("INSERT OR REPLACE INTO ranking_award_cursor VALUES(?,?)",
                          (board, int(start.timestamp())))
