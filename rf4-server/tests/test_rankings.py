"""Offline standings checks using isolated accounts; no game process needed."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4state import accounts, catchrecords, corf, dbutil, progression, rankings


class RankingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-ranking-")
        path = str(Path(self.temp.name) / "accounts.db")
        self.patches = [patch.object(accounts, "DB", path), patch.object(corf, "DB", path)]
        for mocked in self.patches:
            mocked.start()
        self.a = accounts.create("Alpha", level=1)
        self.b = accounts.create("Beta", level=1)
        self.c = accounts.create("Percent%_Name", level=1)
        progression.conn()
        catchrecords.conn()  # Fixtures below represent catches after the reset.

    def tearDown(self):
        dbutil.close_cached()
        for mocked in reversed(self.patches):
            mocked.stop()
        self.temp.cleanup()

    def award(self, uid, weight, *, species="perch", place="lake_a", at=100, xp=10, guid=None):
        guid = guid or uuid.uuid4().bytes
        with progression.conn() as conn:
            conn.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (uid, guid, species, weight, xp, xp, 1, "{}", place, at))
        return guid

    def test_player_positions_follow_level_then_int64_xp_then_userid(self):
        with accounts.conn() as conn:
            conn.execute("UPDATE accounts SET level=10,exp=? WHERE userid IN (?,?)", (9_000_000_000, self.a, self.b))
            conn.execute("UPDATE accounts SET level=11,exp=0 WHERE userid=?", (self.c,))
        rows = rankings.players()
        self.assertEqual([r["userid"] for r in rows], [self.c, self.a, self.b])
        self.assertEqual([r["rank"] for r in rows], [1, 2, 3])
        self.assertEqual(rows[1]["total_xp"], 9_000_000_000)

    def test_paging_and_literal_search_preserve_global_position(self):
        self.assertEqual(rankings.players(limit=1, offset=1)[0]["rank"], 2)
        self.assertEqual(rankings.players(search="%_")[0]["userid"], self.c)
        self.assertEqual(rankings.players(search="%_")[0]["rank"], 3)
        self.assertEqual(rankings.players(search="' OR 1=1 --"), [])
        self.assertEqual(rankings.players(offset=100), [])

    def test_public_player_projection_never_returns_credentials_or_currency(self):
        row = rankings.players()[0]
        self.assertEqual(set(row), {"rank", "userid", "name", "level", "total_xp"})

    def test_fish_board_uses_one_best_catch_per_angler_and_earliest_tie(self):
        self.award(self.a, 1000, at=80)
        first = self.award(self.a, 2000, at=90, xp=123)
        self.award(self.a, 2000, at=100, xp=999)
        self.award(self.b, 2000, at=85)
        self.award(self.c, 500, at=70)
        rows = rankings.fish("perch")
        self.assertEqual([r["userid"] for r in rows], [self.b, self.a, self.c])
        self.assertEqual(rows[1]["fish_guid"], first.hex())
        self.assertEqual(rows[1]["xp"], 123)
        self.assertEqual(rankings.fish("perch", limit=1, offset=1)[0]["rank"], 2)

    def test_place_and_time_filters_apply_before_personal_best_selection(self):
        wanted = self.award(self.a, 1000, place="lake_a", at=100)
        self.award(self.a, 9000, place="lake_b", at=100)
        self.award(self.a, 8000, place="lake_a", at=200)
        self.award(self.b, 500, place="lake_a", at=99)
        rows = rankings.fish("perch", place="lake_a", since=100, until=200)
        self.assertEqual([r["fish_guid"] for r in rows], [wanted.hex()])

    def test_species_records_are_independent_and_stably_sorted(self):
        self.award(self.a, 3000, species="n.pike")
        self.award(self.b, 4000, species="n.pike")
        self.award(self.c, 500, species="perch")
        rows = rankings.records()
        self.assertEqual([(r["species"], r["userid"]) for r in rows], [("n.pike", self.b), ("perch", self.c)])

    def test_selling_or_releasing_does_not_remove_permanent_record(self):
        fish = self.award(self.a, 1500)
        # The ledger catch has no corresponding pending/keepnet entry; it is
        # still eligible after either release or sale removes inventory data.
        corf.conn()
        self.assertIsNone(corf.find(self.a, fish))
        self.assertEqual(rankings.fish("perch")[0]["fish_guid"], fish.hex())
        dbutil.close_cached()
        self.assertEqual(rankings.records()[0]["weight_g"], 1500)

    def test_rename_is_reflected_without_rewriting_catch_history(self):
        self.award(self.a, 1500)
        accounts.rename(self.a, "Renamed")
        self.assertEqual(rankings.fish("perch")[0]["name"], "Renamed")

    def test_empty_boards_and_invalid_filters(self):
        self.assertEqual(rankings.fish("perch"), [])
        self.assertEqual(rankings.records(), [])
        for kwargs in ({"limit": 0}, {"limit": 501}, {"limit": True}, {"offset": -1}, {"search": ""}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                rankings.players(**kwargs)
        for kwargs in ({"since": 5, "until": 5}, {"since": -1}, {"until": True}, {"place": ""}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                rankings.fish("perch", **kwargs)
        with self.assertRaises(ValueError):
            rankings.fish(None)

    def test_reset_hides_legacy_public_fish_but_preserves_history_and_player_xp(self):
        self.award(self.a, 9000, xp=12345)
        with progression.conn() as c:
            c.execute("UPDATE accounts SET exp=12345,level=9 WHERE userid=?", (self.a,))
            # Model an upgraded save whose new v1 boundary is not set yet.
            c.execute("DELETE FROM record_epoch")
        before = rankings.players()
        self.assertEqual(rankings.board(), [])
        self.assertEqual(rankings.fish("perch"), [])
        self.assertEqual(rankings.records(), [])
        self.assertEqual(rankings.players(), before)
        self.assertEqual(catchrecords.ranges(self.a, "perch", "lake_a", 100)["personal_g"], 9000)
        new = self.award(self.b, 1000, at=101)
        for rows in (rankings.board(), rankings.fish("perch"), rankings.records()):
            self.assertEqual([row["fish_guid"] for row in rows], [new.hex()])
        dbutil.close_cached()
        self.assertEqual(rankings.records()[0]["fish_guid"], new.hex())
        self.assertEqual(progression.conn().execute("SELECT COUNT(*) FROM catch_xp_awards").fetchone()[0], 2)

    def test_fish_and_species_records_share_dot_underscore_identity(self):
        self.award(self.a, 1000, species="n.pike")
        best = self.award(self.a, 2000, species="n_pike")
        self.award(self.b, 1500, species="n.pike")
        self.assertEqual(rankings.fish("n.pike"), rankings.fish("n_pike"))
        self.assertEqual([row["weight_g"] for row in rankings.fish("n.pike")], [2000, 1500])
        self.assertEqual([row["fish_guid"] for row in rankings.records()], [best.hex()])


if __name__ == "__main__":
    unittest.main()
