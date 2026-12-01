"""Captured 24/21 JSON shape with local records; no live account or client."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4proto import phoenix as px
from rf4server import rankings
from rf4state import accounts, catchrecords, dbutil, playerrecords, progression, rankings as state


class RankingProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-records-wire-")
        self.db = patch.object(accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.db.start()
        self.users = [accounts.create(f"Angler {i}", level=10 + i) for i in range(7)]
        progression.conn()
        catchrecords.conn()  # These fixtures are newly landed post-reset fish.
        self.maps = patch.object(rankings, "_maps", return_value={
            "lake_a": {"name_cn": "甲湖", "name_en": "Lake A"},
            "lake_b": {"name_cn": "乙湖", "name_en": "Lake B"}})
        self.maps.start()
        self.names = patch.object(rankings.market, "lookup", return_value={"name_cn": "白斑狗鱼", "name_en": "Northern Pike"})
        self.names.start()
        self.now = int(datetime(2026, 11, 4, 12, tzinfo=timezone.utc).timestamp())

    def tearDown(self):
        dbutil.close_cached()
        self.names.stop()
        self.maps.stop()
        self.db.stop()
        self.temp.cleanup()

    def catch(self, index, weight, *, species="n.pike", place="lake_a", at=None, xp=123,
              bait="worm_01", equipment=None):
        uid, guid = self.users[index], uuid.uuid4().bytes
        details = {"grade": 3}
        if equipment is not None:
            details["equipment_ids"] = equipment
        with progression.conn() as c:
            c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (uid, guid, species, weight, xp, xp, 1, json.dumps(details), place, at or self.now))
            if bait is not None:
                state.record_capture(uid, guid, bait=bait, fish_size=3, connection=c)
        return guid

    def request(self, board_id="absolute", region=0, kind="DEF", locale="zh-CN"):
        return px.encode_args([px.enc_string(board_id), bytes((px.T_INT32,)) + px.i32(region),
                               px.enc_string(kind), px.enc_string(locale)])

    def reply(self, **kwargs):
        payload = rankings.records_reply(self.request(**kwargs), now=self.now)
        tag, value, end = px.decode_typed(payload)
        self.assertEqual(tag, px.T_BLOB)
        self.assertEqual(end, len(payload))
        return json.loads(value)

    def test_empty_board_is_parseable_and_contains_no_template_players(self):
        result = self.reply()
        self.assertEqual(result, {"success": True, "id": "absolute", "type": "DEF", "locale": "zh-CN",
                                  "region": "GL", "modified": self.now, "records": []})

    def test_wire_matches_observed_json_properties_and_real_account(self):
        self.catch(0, 9000, bait="spoon_test")
        result = self.reply()
        group = result["records"][0]
        self.assertEqual(group["fish"], {"id": "n.pike", "name": "白斑狗鱼"})
        record = group["records"][0]
        self.assertEqual(set(record), {"skin", "weight", "location", "bait_lure", "date", "exp", "user"})
        self.assertEqual(record["user"]["name"], "Angler 0")
        self.assertEqual(record["user"]["level"], 10)
        self.assertEqual(record["location"], {"id": "lake_a", "name": "甲湖"})
        self.assertEqual(record["bait_lure"]["id"], "spoon_test")
        self.assertEqual(record["exp"], 123)
        self.assertEqual(record["user"]["trph"], 1)

    def test_best_per_user_top_five_per_species_and_normalized_ids(self):
        for i in range(7):
            self.catch(i, 1000 + i * 100)
            self.catch(i, 10, species="n_pike")
            self.catch(i, 2000 + i, species="perch")
        groups = self.reply()["records"]
        self.assertEqual([g["fish"]["id"] for g in groups], ["n.pike", "perch"])
        self.assertEqual([len(g["records"]) for g in groups], [5, 5])
        self.assertEqual([r["weight"] for r in groups[0]["records"]], [1600, 1500, 1400, 1300, 1200])

    def test_map_and_week_filters_are_applied_before_personal_best(self):
        self.catch(0, 1000, place="lake_a")
        self.catch(0, 9000, place="lake_b")
        self.catch(1, 8000, place="lake_a", at=self.now - 7 * 86400)
        self.assertEqual([r["weight"] for r in self.reply(board_id="lake_a")["records"][0]["records"]], [8000, 1000])
        self.assertEqual([r["weight"] for r in self.reply(board_id="weekly")["records"][0]["records"]], [9000])

    def test_unknown_filter_returns_empty_instead_of_wrong_board(self):
        self.catch(0, 1000)
        # PICKER 只有本地化文案，不在客户端选择器（DEF/UL/L/TL/BL/SEA）里。
        for kwargs in ({"board_id": "missing"}, {"region": 50}, {"kind": "PICKER"}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.reply(**kwargs)["records"], [])

    def test_tackle_classes_use_the_saved_rod_and_filter_before_ranking(self):
        rods = {
            "UL": "spin_10003_S60UL",
            "L": "spin_10001_S60L",
            "TL": "tele_10012_tl16",
            "BL": "picker_10052_P300-MH",
            "SEA": "pilkr_10208_f88",
        }
        for i in range(7):
            for kind, rod in rods.items():
                self.catch(i, 1000 + i, species=kind, equipment=[rod])
            # ML 竿只是普通鱼获，不能混进任何器材榜。
            self.catch(i, 1000 + i, species="none", equipment=["spin_10001_S60ML"])
        for board_id in ("absolute", "weekly", "lake_a"):
            for kind, wanted in (("UL", {"UL"}), ("L", {"UL", "L"}), ("TL", {"TL"}),
                                 ("BL", {"BL"}), ("SEA", {"SEA"})):
                with self.subTest(board=board_id, kind=kind):
                    result = self.reply(board_id=board_id, kind=kind)
                    self.assertEqual(result["type"], kind)
                    groups = {g["fish"]["id"]: g for g in result["records"]}
                    self.assertEqual(set(groups), wanted)
                    for group in groups.values():
                        self.assertEqual([r["weight"] for r in group["records"]],
                                         [1006, 1005, 1004, 1003, 1002])
        self.assertIn("none", [g["fish"]["id"] for g in self.reply()["records"]])

    def test_classification_requires_unambiguous_saved_equipment(self):
        # 旧账本只有唯一加成键时仍可作为历史证据；新快照优先。
        rows = (
            ({"equipment": {"spin_10003_S60UL": 2.0}}, 1000),
            ({"equipment": {"tele_10175_5": 2.0}}, 2000),
            ({"equipment": {"spin_10003_S60UL": 2.0}, "equipment_ids": ["picker_10052_P300-MH"]}, 3000),
            ({"equipment": {"spin_10003_S60UL": 2.0, "tele_10175_5": 2.0}}, 4000),
            ({"equipment": {"spin_10003_S60UL": 2.0}, "equipment_ids": []}, 5000),
            ({"equipment_ids": ["spin_10003_S60UL", "picker_10052_P300-MH"]}, 6000),
        )
        for details, weight in rows:
            guid = self.catch(0, weight, species="mixed", equipment=None)
            with progression.conn() as c:
                c.execute("UPDATE catch_xp_awards SET breakdown_json=? WHERE userid=? AND guid=?",
                          (json.dumps(details), self.users[0], guid))
        # 无装备、未知定义与损坏 JSON 都不进入分类榜。
        self.catch(0, 7000, species="mixed")
        self.catch(0, 8000, species="mixed", equipment=["invented_123_UL"])
        broken = self.catch(0, 9000, species="mixed")
        with progression.conn() as c:
            c.execute("UPDATE catch_xp_awards SET breakdown_json=? WHERE userid=? AND guid=?",
                      ("{invalid", self.users[0], broken))
        dbutil.close_cached()
        ul = {g["fish"]["id"]: g for g in self.reply(kind="UL")["records"]}
        self.assertEqual(ul["mixed"]["records"][0]["weight"], 2000)
        bl = {g["fish"]["id"]: g for g in self.reply(kind="BL")["records"]}
        self.assertEqual(bl["mixed"]["records"][0]["weight"], 3000)
        tl = {g["fish"]["id"]: g for g in self.reply(kind="TL")["records"]}
        self.assertEqual(tl["mixed"]["records"][0]["weight"], 2000)

    def test_ultralight_rod_levels_cover_names_without_a_bonus_entry(self):
        # spin_10145_SPF60UL 名称是 UL，但 arr38 没有加成；原生竿等级为 1。
        self.catch(0, 1000, equipment=["spin_10145_SPF60UL"])
        for kind in ("UL", "L"):
            record = self.reply(kind=kind)["records"][0]["records"][0]
            self.assertEqual(record["weight"], 1000)
        # ML 竿只属于普通榜，不混进 L/UL。
        self.catch(0, 2000, species="ml", equipment=["spin_10001_S60ML"])
        self.assertNotIn("ml", [g["fish"]["id"] for g in self.reply(kind="L")["records"]])
        self.assertIn("ml", [g["fish"]["id"] for g in self.reply()["records"]])

    def test_hand_rod_classification_includes_native_telescopic_types(self):
        # tele_10175_5 是原生 UL 手竿，可同时进 UL 与 TL；surv_rod 也属手竿。
        self.catch(0, 1000, species="ul_tl", equipment=["tele_10175_5"])
        self.catch(0, 2000, species="bamboo", equipment=["surv_rod"])
        tl = {g["fish"]["id"]: g for g in self.reply(kind="TL")["records"]}
        self.assertEqual(set(tl), {"ul_tl", "bamboo"})
        ul = {g["fish"]["id"]: g for g in self.reply(kind="UL")["records"]}
        self.assertEqual(set(ul), {"ul_tl"})

    def test_legacy_missing_bait_stays_unknown_and_xp_int32_display_does_not_overflow(self):
        self.catch(0, 1000, bait=None, xp=9_000_000_000)
        record = self.reply()["records"][0]["records"][0]
        self.assertEqual(record["bait_lure"], {"id": "", "name": ""})
        self.assertEqual(record["exp"], (1 << 31) - 1)
        self.assertEqual(state.board()[0]["xp"], 9_000_000_000)

    def test_capture_metadata_is_idempotent_and_rolls_back_with_award(self):
        guid = self.catch(0, 1000, bait="original")
        state.record_capture(self.users[0], guid, bait="replayed", fish_size=1)
        self.assertEqual(state.board()[0]["bait"], "original")
        with self.assertRaises(LookupError):
            state.record_capture(self.users[0], uuid.uuid4().bytes, bait="invented")
        with self.assertRaises(ValueError):
            state.record_capture(self.users[0], guid, connection=progression.conn())
        second = uuid.uuid4().bytes
        with self.assertRaises(RuntimeError):
            with progression.conn() as c:
                c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (self.users[1], second, "perch", 123, 1, 1, 1, "{}", "lake_a", self.now))
                state.record_capture(self.users[1], second, bait="rollback", connection=c)
                raise RuntimeError("transaction failed")
        self.assertIsNone(progression.conn().execute("SELECT 1 FROM ranking_catches WHERE guid=?", (second,)).fetchone())

    def test_malformed_and_trailing_request_data_are_rejected(self):
        args = self.request()
        for malformed in (b"", args[:-1], args + b"junk", bytes((3,)) + args[1:], self.request(region=-1)):
            with self.subTest(args=malformed[:10]), self.assertRaises(ValueError):
                rankings.records_reply(malformed, now=self.now)
        self.assertEqual(rankings.records_reply(px.REQUEST_PREFIX + args, now=self.now), rankings.records_reply(args, now=self.now))

    def test_actual_most_exp_request_returns_local_players_in_progression_order(self):
        # Original 2026-10-29 24/20 request from packets.log.1.
        args = px.REQUEST_PREFIX + b"\x02\x00\x14\x08most_exp\x0d" + bytes(5)
        with accounts.conn() as c:
            c.execute("UPDATE accounts SET level=50,exp=? WHERE userid=?", (8_000_000_000, self.users[0]))
            c.execute("UPDATE accounts SET level=50,exp=? WHERE userid=?", (9_000_000_000, self.users[1]))
        tag, data, end = px.decode_typed(rankings.players_reply(args, now=self.now))
        result = json.loads(data)
        self.assertEqual(tag, px.T_BLOB)
        self.assertEqual(set(result), {"success", "id", "region", "modified", "users"})
        self.assertEqual(result["id"], "most_exp")
        self.assertEqual([r["id"] for r in result["users"][:2]], [self.users[1], self.users[0]])
        self.assertEqual(set(result["users"][0]), {"id", "name", "avatar", "level", "game_time"})
        self.assertEqual(result["users"][0]["level"], 50)
        self.assertEqual(result["users"][0]["game_time"], 0)

    def test_player_unknown_board_or_region_is_empty_and_updates_are_visible(self):
        for rating, region in (("unknown", 0), ("most_exp", 50)):
            args = px.encode_args([px.enc_string(rating), bytes((px.T_INT32,)) + px.i32(region)])
            result = json.loads(px.decode_typed(rankings.players_reply(args, now=self.now))[1])
            self.assertEqual(result["users"], [])
        accounts.rename(self.users[-1], "最新昵称")
        args = px.encode_args([px.enc_string("most_exp"), bytes((px.T_INT32,)) + px.i32(0)])
        result = json.loads(px.decode_typed(rankings.players_reply(args, now=self.now))[1])
        self.assertEqual(result["users"][0]["name"], "最新昵称")
        with self.assertRaises(ValueError):
            rankings.players_reply(args[:-1])

    def test_public_reset_and_realtime_updates_apply_to_all_three_record_boards(self):
        self.catch(0, 9000)
        with progression.conn() as c:
            c.execute("DELETE FROM record_epoch")  # Pre-migration boundary missing.
        for board in ("absolute", "weekly", "lake_a"):
            self.assertEqual(self.reply(board_id=board)["records"], [])
        self.catch(1, 1000)
        for board in ("absolute", "weekly", "lake_a"):
            rows = self.reply(board_id=board)["records"][0]["records"]
            self.assertEqual([row["weight"] for row in rows], [1000])
            self.assertEqual(rows[0]["user"]["id"], self.users[1])
        dbutil.close_cached()
        self.assertEqual(self.reply()["records"][0]["records"][0]["weight"], 1000)

    def test_player_star_count_uses_all_history_and_is_queried_once_per_user(self):
        self.catch(0, 8000)
        with progression.conn() as c:
            c.execute("DELETE FROM record_epoch")
        catchrecords.epoch_rowid()
        self.catch(0, 9000)
        self.catch(0, 1000, species="perch")
        with patch.object(playerrecords, "trophy_count", wraps=playerrecords.trophy_count) as count:
            groups = self.reply()["records"]
        self.assertEqual([g["records"][0]["user"]["trph"] for g in groups], [3, 3])
        count.assert_called_once_with(self.users[0])


if __name__ == "__main__":
    unittest.main()
