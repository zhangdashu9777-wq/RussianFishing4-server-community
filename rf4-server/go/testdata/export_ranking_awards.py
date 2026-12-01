"""Run via tools/run_tests.py --child go/testdata/export_ranking_awards.py --scratch TEMP.

Reference leaderboard settlement: catches across a year boundary and three
weeks, settled twice (the second run only advances the cursors).
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rf4state import accounts, catchrecords, inventory, profileawards, rankingawards

ts = lambda *a: datetime(*a, tzinfo=timezone.utc).timestamp()
users = [accounts.create(n, level=1) for n in ("alpha", "bravo", "charlie")]
profileawards.conn()
catchrecords.epoch_rowid()
CATCHES = [  # user index, guid byte, species, grams, awarded_at
    (0, 1, "perch", 500, ts(2025, 12, 20, 10)), (1, 2, "perch", 650, ts(2025, 12, 21, 11)),
    (2, 3, "perch", 650, ts(2025, 12, 21, 12)), (0, 4, "c.carp", 3000, ts(2025, 12, 30, 9, 30, 15)),
    (1, 5, "c_carp", 3100, ts(2026, 1, 2, 8)), (2, 6, "pike", 2000, ts(2026, 1, 6, 7)),
    (0, 7, "pike", 2500, ts(2026, 1, 7, 7)), (1, 8, "perch", 700, ts(2026, 1, 13, 7)),
]
with inventory.conn() as c:
    for u, g, sp, w, at in CATCHES:
        c.execute("INSERT INTO catch_xp_awards(userid,guid,species,weight_g,xp,total_after,level_after,breakdown_json,place,awarded_at)"
                  " VALUES(?,?,?,?,1,1,1,'{}','level_001_lake',?)", (users[u], bytes([g]) * 16, sp, w, at))
NOW = [int(ts(2026, 1, 14, 12)), int(ts(2026, 1, 19, 0, 1, 30))]
for now in NOW:
    rankingawards.settle(now=now)
with inventory.conn() as c:
    awards = sorted([r[0], r[1], bytes(r[2]).hex(), r[3], r[4], r[5], r[6]] for r in c.execute(
        "SELECT userid,award_key,guid,item_id,awarded_at,source,position FROM profile_awards"))
    cursors = sorted(list(r) for r in c.execute("SELECT board,next_start FROM ranking_award_cursor"))
Path(__file__).with_name("ranking_awards.json").write_text(json.dumps(dict(
    users=users, catches=[[u, bytes([g]).hex() * 16, sp, w, at] for u, g, sp, w, at in CATCHES], now=NOW,
    awards=awards, cursors=cursors), indent=1) + "\n", encoding="utf-8")
print(awards, cursors)
