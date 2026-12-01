"""Personal-history migration and atomic catch capture using disposable DBs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4state import accounts, carddrops, cardstorage, corf, dbutil, inventory, playerrecords, progression, rankings


class PlayerRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-playerrecords-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        # Startup also migrates card ownership before binding. All modules
        # participating in that transaction must resolve the same temporary DB.
        self.patches = [patch.object(module, "DB", self.db)
                        for module in (accounts, corf, inventory, carddrops)]
        for mocked in self.patches:
            mocked.start()
        self.uid = accounts.create("History", level=1)
        self.other = accounts.create("Other", level=1)
        progression.conn()
        corf.conn()

    def tearDown(self):
        dbutil.close_cached()
        with progression._online_lock:
            for key in list(progression._online):
                if key[0] == str(Path(self.db).absolute()):
                    progression._online.pop(key)
        for mocked in reversed(self.patches):
            mocked.stop()
        self.temp.cleanup()

    @staticmethod
    def guid(number):
        return number.to_bytes(16, "big")

    def ledger(self, number, *, species="c.carp", weight=1000, xp=10, at=100,
               method=None, grade=None, userid=None, raw=None, connection=None):
        userid = self.uid if userid is None else userid
        details = {"fishing_method": method, "grade": grade}
        params = (userid, self.guid(number), species, weight, xp, xp, 1,
                  json.dumps(details) if raw is None else raw, "lake", at)
        if connection is not None:
            connection.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)", params)
        else:
            with progression.conn() as c:
                c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)", params)
        return self.guid(number)

    def old_fish(self, number, *, pending=False, weight=1000, species="c.carp",
                 length=.3, grade=2, bait=None, at=100.125, rarity=0):
        table = "catch_pending" if pending else "corf"
        with corf.conn() as c:
            c.execute(f"INSERT INTO {table}(userid,guid,system_id,weight_g,length_m,fish_size,"
                      "place,caught_at,bait,rarity) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (self.uid, self.guid(number), species, weight, length, grade,
                       "lake", at, bait, rarity))

    def test_empty_profile_is_real_zero_and_public_identity_only(self):
        with accounts.conn() as c:
            c.execute("UPDATE accounts SET password_hash=?,logintoken=?,steam_id=?,money=?,gold=?,exp=? "
                      "WHERE userid=?", ("private-hash", "private-token", "private-steam", 99999, 50, 876, self.uid))
        profile = playerrecords.profile(self.uid)
        self.assertEqual(set(profile["account"]), {"userid", "name", "level", "exp", "created_at", "last_login"})
        self.assertEqual(profile["account"]["exp"], 876)
        self.assertEqual(profile["overall"]["total_count"], 0)
        self.assertEqual(profile["overall"]["total_xp"], 0)
        self.assertTrue(all(value == 0 for value in profile["overall"].values()))
        self.assertEqual(profile["species"], [])
        self.assertEqual(profile["by_bait"], [])
        for key in ("best_weight", "best_length", "best_xp"):
            self.assertIsNone(profile[key])
        self.assertEqual(profile["best_by_method"], dict.fromkeys(("float", "spin", "bottom", "sea")))
        with self.assertRaises(LookupError):
            playerrecords.profile(self.other + 100)

    def test_migration_prefers_ledger_deduplicates_and_keeps_removed_fish(self):
        self.ledger(1, xp=0, grade=3, method="float")
        self.ledger(2, species="c_carp", weight=5000, xp=99, at=200, grade=4, method="spin")
        self.ledger(90, weight=999999, userid=self.other)
        self.old_fish(1, grade=2, bait="old-bait")
        rankings.record_capture(self.uid, self.guid(1), bait="worm_01", fish_size=3)
        self.old_fish(3, species="pike", weight=3000, length=.8, bait="spinner", at=300.25)
        self.old_fish(3, pending=True, species="pike", weight=3000, length=.8, bait="spinner", at=300.25)
        self.old_fish(4, pending=True, species="perch", weight=2500, length=0, grade=0,
                      rarity=None, at=400.5)
        before_exp = accounts.get_by_userid(self.uid)["exp"]
        profile = playerrecords.profile(self.uid)
        totals = profile["overall"]
        self.assertEqual((totals["total_count"], totals["total_weight_g"], totals["total_xp"]),
                         (4, 11500, 99))
        self.assertEqual((totals["trophy_count"], totals["super_count"], totals["unknown_grade_count"]),
                         (1, 1, 1))
        self.assertEqual((totals["species_count"], totals["unknown_xp_count"]), (3, 2))
        self.assertEqual([group["species"] for group in profile["species"]], ["c_carp", "perch", "pike"])
        self.assertEqual(profile["species"][0]["total_count"], 2)
        self.assertEqual(profile["best_weight"]["guid"], self.guid(2))
        self.assertEqual(profile["best_xp"]["xp"], 99)
        self.assertEqual(profile["best_length"]["guid"], self.guid(3))
        self.assertEqual(profile["best_length"]["source"], "legacy_keepnet")
        old_star = profile["best_by_method"]["float"]
        self.assertEqual((old_star["bait"], old_star["grade"], old_star["caught_at"]),
                         ("worm_01", 3, 100.125))
        self.assertEqual({r["bait"]: r["total_count"] for r in profile["by_bait"]},
                         {None: 2, "worm_01": 1, "spinner": 1})
        with corf.conn() as c:
            c.execute("DELETE FROM corf")
            c.execute("DELETE FROM catch_pending")
        self.assertEqual(playerrecords.migrate(), 0)
        dbutil.close_cached()
        self.assertEqual(playerrecords.profile(self.uid), profile)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], before_exp)
        self.assertEqual(progression.conn().execute("SELECT COUNT(*) FROM catch_xp_awards WHERE userid=?",
                                                   (self.uid,)).fetchone()[0], 2)

    def test_unknown_legacy_metadata_stays_unknown(self):
        self.old_fish(1, grade=0, length=0, rarity=None)
        profile = playerrecords.profile(self.uid)
        record = profile["best_weight"]
        for key in ("xp", "length_m", "grade", "rarity", "fishing_method", "bait"):
            self.assertIsNone(record[key])
        self.assertIsNone(profile["best_xp"])
        self.assertIsNone(profile["best_length"])
        self.assertEqual(profile["overall"]["unknown_grade_count"], 1)
        self.assertEqual(profile["overall"]["unknown_xp_count"], 1)

    def test_bad_old_metadata_and_corrupt_fish_do_not_fabricate_records(self):
        self.ledger(1, raw='{"grade":true,"rarity":{},"fishing_method":[]}')
        self.ledger(2, raw="broken json")
        # A different fish with the same GUID must not donate display fields.
        self.old_fish(1, species="pike", weight=9999, grade=4, length=9, rarity=2, bait="wrong")
        self.old_fish(3, weight=0)
        profile = playerrecords.profile(self.uid)
        self.assertEqual(profile["overall"]["total_count"], 2)
        self.assertEqual(profile["overall"]["unknown_grade_count"], 2)
        self.assertIsNone(profile["best_length"])
        self.assertIsNone(profile["best_weight"]["bait"])
        self.assertEqual(profile["best_weight"]["weight_g"], 1000)

    def test_capture_requires_award_and_outer_transaction_and_matches_authority(self):
        c = progression.conn()
        with self.assertRaises(ValueError):
            playerrecords.record_capture(c, self.uid, self.guid(1))
        playerrecords.conn()
        with dbutil.write_transaction(c):
            with self.assertRaises(LookupError):
                playerrecords.record_capture(c, self.uid, self.guid(1))
            self.ledger(1, grade=3, method="bottom", connection=c)
            for values in ({"species": "pike"}, {"weight_g": 1001}, {"xp": 20},
                           {"fishing_method": "spin"}, {"length_m": float("nan")},
                           {"grade": True}, {"rarity": 3}):
                with self.subTest(values=values), self.assertRaises(ValueError):
                    playerrecords.record_capture(c, self.uid, self.guid(1), **values)
            self.assertTrue(playerrecords.record_capture(c, self.uid, self.guid(1),
                species="c_carp", weight_g=1000, xp=10, length_m=.35, grade=3,
                rarity=1, bait="worm_01", caught_at=99.625))
            self.assertFalse(playerrecords.record_capture(c, self.uid, self.guid(1),
                length_m=9, bait="replayed-bait", caught_at=9999))
        record = playerrecords.profile(self.uid)["best_weight"]
        self.assertEqual((record["length_m"], record["bait"], record["caught_at"], record["source"]),
                         (.35, "worm_01", 99.625, "live"))
        self.assertEqual(record["fishing_method"], "bottom")

    def test_real_award_and_history_commit_or_rollback_together(self):
        playerrecords.conn()
        def capture(c):
            playerrecords.record_capture(c, self.uid, self.guid(1), length_m=.3, grade=2,
                                         caught_at=100.25, bait="worm_01")
        award = progression.award_catch(self.uid, self.guid(1), "c.carp", 500,
                    place="level_001_lake", fishing_method="float", now=100, on_award=capture)
        profile = playerrecords.profile(self.uid)
        self.assertEqual(profile["overall"]["total_count"], 1)
        self.assertEqual(profile["overall"]["total_xp"], award["catch_xp"])
        self.assertEqual(profile["best_weight"]["caught_at"], 100.25)
        self.assertEqual(profile["best_by_method"]["float"]["guid"], self.guid(1))
        before = accounts.get_by_userid(self.uid)["exp"]
        def fail_after_history(c):
            playerrecords.record_capture(c, self.uid, self.guid(2), length_m=.4, grade=3)
            raise RuntimeError("later catch side effect failed")
        with self.assertRaises(RuntimeError):
            progression.award_catch(self.uid, self.guid(2), "c.carp", 1000,
                place="level_001_lake", now=200, on_award=fail_after_history)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)
        self.assertEqual(accounts.get_by_userid(self.uid)["exp"], before)
        self.assertIsNone(progression.conn().execute("SELECT 1 FROM catch_xp_awards WHERE guid=?",
                                                    (self.guid(2),)).fetchone())

    def test_parallel_duplicate_awards_only_record_once(self):
        playerrecords.conn()
        def run(_):
            try:
                return progression.award_catch(self.uid, self.guid(1), "c.carp", 500,
                    place="level_001_lake", now=100,
                    on_award=lambda c: playerrecords.record_capture(c, self.uid, self.guid(1), grade=2))
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=8) as pool:
            awards = list(pool.map(run, range(16)))
        self.assertEqual(sum(row["awarded"] for row in awards), 1)
        profile = playerrecords.profile(self.uid)
        self.assertEqual(profile["overall"]["total_count"], 1)
        self.assertEqual(profile["overall"]["total_xp"], awards[0]["catch_xp"])

    def test_personal_bests_and_methods_have_stable_time_guid_ties(self):
        playerrecords.conn()
        with dbutil.write_transaction(progression.conn()) as c:
            for number, species, method, at in ((3, "c.carp", "float", 200),
                                               (2, "c_carp", "float", 100),
                                               (1, "c.carp", "float", 100),
                                               (4, "pike", "bottom", 300),
                                               (5, "perch", "sea", 400)):
                self.ledger(number, species=species, method=method, at=at, xp=0, connection=c)
                playerrecords.record_capture(c, self.uid, self.guid(number), length_m=.5)
        profile = playerrecords.profile(self.uid)
        for key in ("best_weight", "best_xp", "best_length"):
            self.assertEqual(profile[key]["guid"], self.guid(1))
        self.assertEqual(profile["species"][0]["best_catch"]["guid"], self.guid(1))
        self.assertEqual(profile["species"][0]["total_count"], 3)
        self.assertEqual(profile["best_by_method"]["bottom"]["guid"], self.guid(4))
        self.assertEqual(profile["best_by_method"]["sea"]["guid"], self.guid(5))
        self.assertIsNone(profile["best_by_method"]["spin"])

    def test_explicit_migration_joins_caller_transaction_without_committing(self):
        playerrecords.conn()
        self.old_fish(1)
        c = progression.conn()
        with self.assertRaises(ValueError):
            playerrecords.migrate(connection=c)
        with self.assertRaises(RuntimeError):
            with dbutil.write_transaction(c):
                self.assertEqual(playerrecords.migrate(connection=c), 1)
                raise RuntimeError("abort migration")
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 0)
        self.assertEqual(playerrecords.migrate(), 1)
        self.assertEqual(playerrecords.migrate(), 0)

    def test_database_path_follows_accounts_dynamically(self):
        self.old_fish(1)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)
        other_path = str(Path(self.temp.name) / "second.db")
        with patch.object(accounts, "DB", other_path):
            other_uid = accounts.create("Separate", level=1)
            profile = playerrecords.profile(other_uid)
            self.assertEqual(profile["account"]["name"], "Separate")
            self.assertEqual(profile["overall"]["total_count"], 0)
        self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)

    @contextmanager
    def offline_server(self):
        # Importing realtime must not read a saved production RC4 stream.
        with patch.dict(os.environ, {
            "RF4_LOG_DIR": str(Path(self.temp.name) / "logs"),
            "RF4_STREAM_STATE_FILE": str(Path(self.temp.name) / "streams.pkl"),
        }):
            from rf4server import realtime
        sock = Mock()
        sock.getsockname.return_value = ("127.0.0.1", 19341)
        with patch.object(realtime, "Handlers"), patch.object(realtime, "Templates"), \
                patch.object(realtime.socket, "socket", return_value=sock), \
                patch.object(realtime, "LOG_DIR", str(Path(self.temp.name) / "logs")):
            server = realtime.RealtimeServer(port=19341)
            try:
                yield server, sock
            finally:
                server.close()

    def test_startup_migrates_legacy_fish_before_binding_or_client_removal(self):
        self.old_fish(1, weight=2345, grade=3)
        self.assertIsNone(progression.conn().execute(
            "SELECT 1 FROM sqlite_master WHERE name='catch_history'").fetchone())

        def require_migration_before_bind(address):
            # Query the source connection directly: calling profile() here
            # would itself initialize history and conceal a late migration.
            c = progression.conn()
            row = c.execute("SELECT weight_g FROM catch_history WHERE userid=? AND guid=?",
                            (self.uid, self.guid(1))).fetchone()
            self.assertEqual(row["weight_g"], 2345)
            self.assertIsNotNone(c.execute("SELECT 1 FROM meta WHERE key=?",
                                          (playerrecords._MIGRATION_KEY,)).fetchone())

        with self.offline_server() as (server, sock):
            sock.bind.side_effect = require_migration_before_bind
            server.start()
            sock.bind.assert_called_once_with(("127.0.0.1", 19341))
            sock.listen.assert_called_once_with(16)
            self.assertTrue(corf.release(self.uid, self.guid(1)))
            profile = playerrecords.profile(self.uid)
            self.assertEqual(profile["overall"]["total_count"], 1)
            self.assertEqual(profile["best_weight"]["weight_g"], 2345)

    def test_startup_migration_failure_never_binds_and_can_retry_cleanly(self):
        self.old_fish(1)
        with self.offline_server() as (server, sock):
            with patch.object(playerrecords, "_backfill", side_effect=RuntimeError("migration failed")):
                with self.assertRaisesRegex(RuntimeError, "migration failed"):
                    server.start()
            sock.bind.assert_not_called()
            sock.listen.assert_not_called()
            self.assertFalse(server._started)
            self.assertIsNone(progression.conn().execute("SELECT 1 FROM meta WHERE key=?",
                                      (playerrecords._MIGRATION_KEY,)).fetchone())
            # A failed cached connection must not skip migration on retry.
            server.start()
            self.assertEqual(playerrecords.profile(self.uid)["overall"]["total_count"], 1)
            sock.bind.assert_called_once()
            sock.listen.assert_called_once()

    def test_startup_card_migration_failure_never_binds_and_retries_without_losing_reward(self):
        fish, card = self.guid(1), self.guid(101)
        self.ledger(1, weight=2345, grade=3)
        with progression.conn() as c:
            inventory._init_conn(c)
            c.execute("""CREATE TABLE catch_card_rolls(
                userid INTEGER NOT NULL,fish_guid BLOB NOT NULL,grade INTEGER NOT NULL,
                tier TEXT NOT NULL,probability REAL NOT NULL,roll REAL NOT NULL,
                item_id TEXT,item_guid BLOB,awarded_at INTEGER NOT NULL,
                PRIMARY KEY(userid,fish_guid))""")
            c.execute("INSERT INTO catch_card_rolls VALUES(?,?,?,?,?,?,?,?,?)",
                      (self.uid, fish, 3, "trophy", .75, .5, "card_c_carp", card, 100))
            c.execute("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,?,?,?)",
                      (self.uid, card, "card_c_carp", 0, 1, 100))
        migrate = cardstorage._migrate_pending

        def fail_after_card_migration(c, mapper):
            self.assertEqual(migrate(c, mapper), 1)
            self.assertEqual(cardstorage.get_instance(self.uid, card, connection=c)["state"], "pending")
            self.assertIsNone(c.execute("SELECT 1 FROM inventory WHERE userid=? AND guid=?",
                                       (self.uid, card)).fetchone())
            raise RuntimeError("card migration failed after ownership move")

        with self.offline_server() as (server, sock):
            with patch.object(cardstorage, "_migrate_pending", side_effect=fail_after_card_migration):
                with self.assertRaisesRegex(RuntimeError, "card migration failed"):
                    server.start()
            sock.bind.assert_not_called()
            sock.listen.assert_not_called()
            self.assertFalse(server._started)
            c = progression.conn()
            self.assertIsNotNone(c.execute("SELECT 1 FROM inventory WHERE userid=? AND guid=?",
                                          (self.uid, card)).fetchone())
            self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='player_card_states'").fetchone())
            self.assertEqual(c.execute("SELECT item_guid FROM catch_card_rolls WHERE userid=? AND fish_guid=?",
                                       (self.uid, fish)).fetchone()[0], card)

            def require_pending_before_bind(address):
                row = progression.conn().execute("SELECT state FROM player_card_states WHERE userid=? AND guid=?",
                                                  (self.uid, card)).fetchone()
                self.assertEqual(row["state"], "pending")

            sock.bind.side_effect = require_pending_before_bind
            server.start()
            sock.bind.assert_called_once_with(("127.0.0.1", 19341))
            sock.listen.assert_called_once_with(16)
            self.assertTrue(server._started)
            self.assertIsNone(inventory.find_by_guid(self.uid, card))
            self.assertEqual([(r["guid"], r["fish_guid"]) for r in cardstorage.list_pending(self.uid)], [(card, fish)])


if __name__ == "__main__":
    unittest.main()
