"""Real catalogue and isolated-ledger checks for ranking fish labels and IDs.

The captured 24/21 response supplies only the client species-ID contract.
All player rows below are locally created fixtures; names use fish_prices.json
directly, with no mocked market lookup or live service/game process.
"""

from datetime import datetime, timedelta, timezone
import importlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4proto import phoenix as px
from rf4server import fishids, rankings
from rf4state import accounts, catchrecords, dbutil, progression, rankings as state


ROOT = Path(__file__).resolve().parents[1]
DOT_SPECIES = {
    "a.sleeper": ("葛氏鲈塘鳢", "Chinese Sleeper"),
    "c.carp": ("金鲫", "Crucian Carp"),
    "c.roach": ("常见拟鲤", "Common Roach"),
    "e.chub": ("诸子鲦", "Chub"),
    "e.pikeperch": ("梭鲈鱼", "Zander"),
    "n.pike": ("常见狗鱼", "Pike"),
    "s.bream": ("银鲷鱼", "White Bream"),
    "s.orfe": ("圆腹雅罗鱼", "Ide"),
}


class RankingSpeciesNamesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prices = json.loads((ROOT / "data/fish_prices.json").read_text(encoding="utf-8"))["places"]
        cls.species = {sid: row for rows in cls.prices.values() for sid, row in rows.items()}
        sample = json.loads((ROOT / "data/templates/full.json").read_text(encoding="utf-8"))
        payload = bytes.fromhex(sample["templates"]["24/21"]["payload"])
        kind, data, end = px.decode_typed(payload)
        if kind != px.T_BLOB or end != len(payload):
            raise AssertionError("24/21 catalogue fixture is not a complete JSON blob")
        # Do not retain/reuse the captured player rows.
        cls.client_ids = {group["fish"]["id"] for group in json.loads(data)["records"]}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-ranking-species-")
        self.addCleanup(self.temp.cleanup)
        environment = patch.dict(os.environ, {
            "RF4_LOG_DIR": str(Path(self.temp.name) / "logs"),
            "RF4_STREAM_STATE_FILE": str(Path(self.temp.name) / "streams.pkl"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        # Cover the profile/star-count backfill dependency as well as rankings.
        for path in (ROOT / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "test.db"))
                change.start()
                self.addCleanup(change.stop)
        self.addCleanup(dbutil.close_cached)
        self.users = [accounts.create(f"Local ranking angler {i}", level=10 + i) for i in range(7)]
        progression.conn()
        catchrecords.conn()  # Establish the public reset before new catches.
        self.now = int(datetime(2026, 11, 4, 12, tzinfo=timezone.utc).timestamp())
        today = datetime.fromtimestamp(self.now, timezone.utc)
        self.monday = int((today - timedelta(days=today.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp())
        self.lake = "level_001_lake"
        self.other_lake = "level_004_torfyanoe_ozero"

    def catch(self, user, weight, *, species="c_carp", place=None, at=None, xp=123):
        guid = uuid.uuid4().bytes
        with progression.conn() as connection:
            connection.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)", (
                self.users[user], guid, species, weight, xp, xp, 1, '{"grade":1}',
                self.lake if place is None else place, self.now if at is None else at,
            ))
            state.record_capture(self.users[user], guid, bait="worm_01", fish_size=1, connection=connection)
        return guid

    def reply(self, board="weekly", locale="zh-CN"):
        request = px.encode_args([
            px.enc_string(board), bytes((px.T_INT32,)) + px.i32(0),
            px.enc_string("DEF"), px.enc_string(locale),
        ])
        payload = rankings.records_reply(request, now=self.now)
        kind, data, end = px.decode_typed(payload)
        self.assertEqual((kind, end), (px.T_BLOB, len(payload)))
        result = json.loads(data)
        self.assertEqual((result["success"], result["id"], result["locale"]), (True, board, locale))
        return result["records"]

    def assert_order_and_values(self, actual, source):
        """Compare persisted rows in order, including fields unrelated to names."""
        expected = [(row["userid"], row["weight_g"], row["caught_at"], row["xp"], row["place"], row["bait"])
                    for row in source]
        observed = [(row["user"]["id"], row["weight"], row["date"], row["exp"],
                     row["location"]["id"], row["bait_lure"]["id"])
                    for group in actual for row in group["records"]]
        self.assertEqual(observed, expected)

    def test_eight_dot_species_have_real_chinese_and_english_names(self):
        self.assertEqual({sid for sid in self.species if "." in sid}, set(DOT_SPECIES))
        for sid, (chinese, english) in DOT_SPECIES.items():
            for stored in (sid, sid.replace(".", "_")):
                with self.subTest(stored=stored):
                    self.assertEqual(fishids.wire_species_id(stored), sid)
                    # A missing map still uses the real same-species catalogue fallback.
                    self.assertEqual(rankings._species_name(stored, "missing_test_map", "zh-CN"), chinese)
                    self.assertEqual(rankings._species_name(stored, "missing_test_map", "en-US"), english)

    def test_all_611_map_rows_resolve_names_and_client_ids_without_lookup_mocks(self):
        self.assertEqual(sum(map(len, self.prices.values())), 611)
        self.assertEqual(len(self.species), 252)
        for place, rows in self.prices.items():
            for sid, row in rows.items():
                stored = sid.replace(".", "_")
                with self.subTest(place=place, species=stored):
                    self.assertEqual(fishids.wire_species_id(stored), sid)
                    self.assertEqual(rankings._species_name(stored, place, "zh-CN"), row["name_cn"])
                    self.assertEqual(rankings._species_name(stored, place, "en-US"), row["name_en"])

    def test_output_ids_match_the_full_captured_client_catalogue(self):
        self.assertEqual(self.client_ids, set(self.species))
        for sid in self.client_ids:
            with self.subTest(species=sid):
                self.assertEqual(fishids.wire_species_id(sid), sid)
                self.assertEqual(fishids.wire_species_id(sid.replace(".", "_")), sid)

    def test_real_underscore_ids_and_unknown_future_ids_are_not_rewritten(self):
        underscore_ids = {sid for sid in self.client_ids if "_" in sid}
        self.assertGreater(len(underscore_ids), 100)
        for sid in underscore_ids | {"future_fish_name", "unknown.carp", "carp"}:
            with self.subTest(species=sid):
                self.assertEqual(fishids.wire_species_id(sid), sid)

    def test_weekly_merges_dot_alias_before_best_catch_and_time_filter(self):
        self.catch(0, 1100, species="c.carp", at=self.monday + 10)
        best = self.catch(0, 1200, species="c_carp", at=self.monday + 20, xp=456)
        self.catch(0, 9900, species="c.carp", at=self.monday - 1)
        self.catch(1, 1500, species="c.carp", at=self.monday)
        self.catch(2, 1400, species="c_carp", at=self.now)
        self.catch(3, 9800, species="c_carp", at=self.now + 1)
        expected = state.board(since=self.monday, until=self.now + 1)
        self.assertEqual([row["species"] for row in expected], ["c_carp"] * 3)
        self.assertEqual([row["weight_g"] for row in expected], [1500, 1400, 1200])
        self.assertEqual(expected[-1]["fish_guid"], best.hex())
        for locale, name in (("zh-CN", "金鲫"), ("en-US", "Crucian Carp")):
            with self.subTest(locale=locale):
                groups = self.reply(locale=locale)
                self.assertEqual([group["fish"] for group in groups], [{"id": "c.carp", "name": name}])
                self.assert_order_and_values(groups, expected)

    def test_absolute_keeps_top_five_and_earliest_tie_with_correct_fish_id(self):
        for user in range(7):
            self.catch(user, 1500, species="c.carp" if user % 2 else "c_carp", at=self.monday - user)
            self.catch(user, 500, species="c_carp", at=self.now)
        expected = state.board()
        self.assertEqual([row["userid"] for row in expected], list(reversed(self.users[2:])))
        groups = self.reply("absolute")
        self.assertEqual([group["fish"] for group in groups], [{"id": "c.carp", "name": "金鲫"}])
        self.assert_order_and_values(groups, expected)

    def test_waterbody_filters_before_same_user_best_and_keeps_species_name(self):
        self.catch(0, 1000, species="c.carp")
        self.catch(0, 9000, species="c_carp", place=self.other_lake)
        self.catch(1, 8000, species="c_carp", at=self.monday - 1)
        self.catch(2, 5000, species="c.carp", place=self.other_lake)
        for place, weights in ((self.lake, [8000, 1000]), (self.other_lake, [9000, 5000])):
            with self.subTest(place=place):
                expected = state.board(place=place)
                self.assertEqual([row["weight_g"] for row in expected], weights)
                groups = self.reply(place)
                self.assertEqual([group["fish"] for group in groups], [{"id": "c.carp", "name": "金鲫"}])
                self.assert_order_and_values(groups, expected)

    def test_crucian_common_wild_and_grass_carp_are_four_distinct_species(self):
        for sid in ("c_carp", "c.carp", "carp", "common_carp", "g_carp"):
            self.catch(0, 1000, species=sid)
        expected_fish = {
            "c.carp": "金鲫", "carp": "普通鲤鱼", "common_carp": "三花鲤鱼", "g_carp": "草鱼",
        }
        self.assertEqual(len(state.board()), 4)
        for board in ("weekly", "absolute", self.lake):
            with self.subTest(board=board):
                groups = self.reply(board)
                self.assertEqual({group["fish"]["id"]: group["fish"]["name"] for group in groups}, expected_fish)
                self.assertEqual([len(group["records"]) for group in groups], [1] * 4)

    def test_all_252_species_wire_groups_preserve_database_sort_and_catch_values(self):
        for index, (sid, row) in enumerate(self.species.items()):
            place = next(place for place, entries in self.prices.items() if sid in entries)
            self.catch(0, 1000 + index, species=sid.replace(".", "_"), place=place, xp=321 + index)
        expected = state.board(since=self.monday, until=self.now + 1)
        expected_ids = [next(sid for sid in self.client_ids if sid.replace(".", "_") == row["species"])
                        for row in expected]
        for locale, key in (("zh-CN", "name_cn"), ("en-US", "name_en")):
            with self.subTest(locale=locale):
                groups = self.reply(locale=locale)
                self.assertEqual(len(groups), 252)
                self.assertEqual([group["fish"]["id"] for group in groups], expected_ids)
                for group, source in zip(groups, expected):
                    sid = group["fish"]["id"]
                    self.assertEqual(group["fish"]["name"], self.prices[source["place"]][sid][key])
                self.assert_order_and_values(groups, expected)

    def test_unknown_species_keeps_its_readable_identifier_in_all_boards(self):
        self.catch(0, 1234, species="future_fish_name")
        for board in ("weekly", "absolute", self.lake):
            for locale in ("zh-CN", "en-US"):
                with self.subTest(board=board, locale=locale):
                    groups = self.reply(board, locale)
                    self.assertEqual(groups[0]["fish"], {"id": "future_fish_name", "name": "future_fish_name"})
                    self.assertEqual(groups[0]["records"][0]["weight"], 1234)

    def test_replies_do_not_rewrite_ledger_identity_values_or_ranking_order(self):
        self.catch(0, 1000, species="c.carp")
        self.catch(1, 2000, species="c_carp")
        self.catch(0, 3000, species="g_carp")
        connection = progression.conn()
        ledger = [tuple(row) for row in connection.execute("SELECT * FROM catch_xp_awards ORDER BY rowid")]
        before = state.board()
        for locale in ("zh-CN", "en-US"):
            for board in ("weekly", "absolute", self.lake):
                self.assert_order_and_values(self.reply(board, locale), before)
        self.assertEqual(state.board(), before)
        self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM catch_xp_awards ORDER BY rowid")], ledger)
        dbutil.close_cached()
        self.assert_order_and_values(self.reply(), before)
        self.assertEqual(state.board(), before)


if __name__ == "__main__":
    unittest.main()
