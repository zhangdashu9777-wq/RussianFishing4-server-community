"""Resident lifecycle: actual RPC handlers, isolated saves and failure recovery."""
from concurrent.futures import ThreadPoolExecutor
import importlib
from pathlib import Path
import sqlite3
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from rf4proto.wire import RpcError
from rf4server import keepnet, market, namedfish
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, corf, dbutil
from rf4state import namedfish as state


PLACE = "level_001_lake"


def release_args(guid, name="新名字"):
    packet = bytes((2 if name is None else 3, 0)) + b"\x0c" + b"R" * 16 + b"\x0c" + guid
    if name is not None:
        raw = name.encode("utf-8")
        packet += b"\x14" + bytes((len(raw),)) + raw
    return packet + b"\x00"


class NamedFishTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-named-transaction-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for source in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + source.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", self.db)
                change.start()
                self.patches.append(change)
        conf = dict(state.DEFAULT_RULES, enabled=True, listing_history_userid=True)
        change = patch.object(state, "rules", return_value=conf)
        change.start()
        self.patches.append(change)
        self.uid = accounts.create("named-one", level=20)
        self.other = accounts.create("named-two", level=20)
        self.sessions = {u: PlayerSession("test", u, "angler", 2) for u in (self.uid, self.other)}
        self.h = Handlers(Templates())
        self.h._maintain_tours = Mock()
        self.fish = b"F" * 16
        corf.conn()

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def remember(self, *, uid=None, guid=None, grade=4, resident=None):
        corf.remember_catch(uid or self.uid, guid or self.fish, "c.carp", 20500,
                            .92, grade, PLACE, "worm_01", rarity=0,
                            namedfish_id=resident)

    def release(self, name="新名字", *, uid=None, guid=None):
        return self.h.handle("14/6", release_args(guid or self.fish, name), self.sessions[uid or self.uid])

    def keep(self, *, uid=None, guid=None):
        return self.h.handle("14/5", release_args(guid or self.fish, None), self.sessions[uid or self.uid])

    def sell(self, *, uid=None, guid=None):
        args = (b"\x02\x00\x14\x0afmarket_01\x06\x01\x00"
                + (guid or self.fish) + b"\x00")
        reply = self.h.handle("20/2", args, self.sessions[uid or self.uid])
        return struct.unpack_from("<q", reply, 28)[0], reply[-1]

    def resident(self):
        return state.create(self.uid, PLACE, "c.carp", "原名字", 20500, .92)

    def trigger(self, sql):
        with corf.conn() as connection:
            connection.execute(sql)

    def receipt(self, uid=None, guid=None):
        return corf.conn().execute("SELECT * FROM catch_dispositions WHERE userid=? AND guid=?",
                                   (uid or self.uid, guid or self.fish)).fetchone()

    def test_only_blue_may_be_named_and_rejection_preserves_ordinary_fish(self):
        for grade in (0, 1, 2, 3):
            guid = bytes([grade + 1]) * 16
            self.remember(guid=guid, grade=grade)
            with self.assertRaisesRegex(RpcError, "蓝冠"):
                self.release(guid=guid)
            self.assertIsNotNone(corf.pending(self.uid, guid))
            self.assertIsNone(self.receipt(guid=guid))
            self.release(None, guid=guid)
            self.assertIsNone(corf.pending(self.uid, guid))
        self.assertEqual(state.count(PLACE), 0)

    def test_malformed_packets_and_invalid_names_do_not_consume_catch(self):
        self.remember()
        prefix = release_args(self.fish, None)[:-1]
        base = b"\x03\x00" + prefix[2:]
        invalid = [
            b"", b"\x04\x00" + prefix[2:], b"\x02\x01" + prefix[2:],
            b"\x02\x00\x0cshort", b"\x02\x00\x0d" + prefix[3:],
            b"\x02\x00\x0c" + bytes(16) + b"\x0c" + self.fish,
            base + b"\x14\x20AB", base + b"\x14\x02\xff\xff\x00",
            base + b"\x0d\x01\x00\x00\x00", release_args(self.fish) + b"\x00",
            release_args(self.fish, "a"), release_args(self.fish, "a" * 25),
            release_args(self.fish, "a\x00b"),
        ]
        for packet in invalid:
            with self.subTest(packet=packet.hex()), self.assertRaises(RpcError):
                self.h.handle("14/6", packet, self.sessions[self.uid])
            self.assertIsNotNone(corf.pending(self.uid, self.fish))
            self.assertIsNone(self.receipt())
        self.assertEqual(state.count(PLACE), 0)

    def test_null_empty_and_absent_names_remain_ordinary_release(self):
        for index, suffix in enumerate((None, b"\x00\x00", b"\x14\x00\x00")):
            guid = bytes([index + 1]) * 16
            self.remember(guid=guid)
            packet = release_args(guid, None)
            if suffix is not None:
                packet = b"\x03\x00" + packet[2:-1] + suffix
            reply = self.h.handle("14/6", packet, self.sessions[self.uid])
            self.assertEqual(int.from_bytes(reply[1:5], "little"), 807)
            self.assertIsNone(corf.pending(self.uid, guid))
        self.assertEqual(state.count(), 0)

    def test_create_failure_rolls_back_pending_and_retry_is_once(self):
        self.remember()
        self.trigger("CREATE TRIGGER reject_create BEFORE INSERT ON named_fish BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(RpcError):
            self.release()
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertIsNone(self.receipt())
        self.assertEqual(state.count(), 0)
        self.trigger("DROP TRIGGER reject_create")
        self.release()
        dbutil.close_cached()
        self.release("重放名字")
        row = state.list_place(PLACE)[0]
        self.assertEqual(row["name"], "新名字")
        self.assertEqual(len(row["history"]), 1)
        self.assertEqual(row["bait_id"], "worm_01")
        self.assertEqual(namedfish.listing_json(PLACE)["namedfish"][0]["history"][0]["baitID"], "worm_01")
        self.remember()
        self.assertIsNone(corf.pending(self.uid, self.fish), "14/4 replay cannot resurrect a released catch")

    def test_rename_and_history_rollback_together_then_retry(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        self.trigger("CREATE TRIGGER reject_history BEFORE UPDATE OF history ON named_fish BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(RpcError):
            self.release("改名测试")
        self.assertEqual(state.get(resident["id"])["name"], "原名字")
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.trigger("DROP TRIGGER reject_history")
        self.release("改名测试")
        self.release("重放名称")
        row = state.get(resident["id"])
        self.assertEqual((row["name"], row["caught_count"], len(row["history"])), ("改名测试", 1, 1))
        self.assertEqual(row["history"][0]["baitID"], "worm_01")

    def test_keep_failure_rolls_back_move_history_and_deactivation(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        self.trigger("CREATE TRIGGER reject_keep BEFORE UPDATE OF active ON named_fish WHEN NEW.active=0 BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(RpcError):
            self.keep()
        row = state.get(resident["id"])
        self.assertEqual((row["active"], row["history"]), (1, []))
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertIsNone(corf.find(self.uid, self.fish))
        self.assertIsNone(self.receipt())
        self.trigger("DROP TRIGGER reject_keep")
        self.keep()
        dbutil.close_cached()
        self.keep()
        row = state.get(resident["id"])
        self.assertEqual((row["active"], len(row["history"])), (0, 1))
        self.assertEqual(row["history"][0]["baitID"], "worm_01")
        self.assertEqual(corf.find(self.uid, self.fish)["namedfish_id"], resident["id"])
        corf.release(self.uid, self.fish)
        self.remember(resident=resident["id"])
        self.assertIsNone(corf.pending(self.uid, self.fish))

    def test_release_reply_encoding_failure_does_not_commit(self):
        self.remember()
        with patch.object(namedfish, "release_reply", side_effect=ValueError("encoder failure")):
            with self.assertRaises(RpcError):
                self.release()
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertEqual(state.count(), 0)
        self.assertIsNone(self.receipt())

    def test_keep_reply_encoding_failure_does_not_deactivate(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        with patch.object(keepnet, "keep_reply", side_effect=ValueError("encoder failure")):
            with self.assertRaises(RpcError):
                self.keep()
        self.assertEqual(state.get(resident["id"])["active"], 1)
        self.assertEqual(state.get(resident["id"])["history"], [])
        self.assertIsNone(corf.find(self.uid, self.fish))
        self.assertIsNotNone(corf.pending(self.uid, self.fish))

    def test_two_inflight_players_only_one_keeps_other_can_release(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        self.remember(uid=self.other, guid=b"G" * 16, resident=resident["id"])
        barrier = threading.Barrier(2)
        def attempt(pair):
            uid, guid = pair
            try:
                barrier.wait(timeout=10)
                self.keep(uid=uid, guid=guid)
                return uid, guid, True, ""
            except RpcError as exc:
                return uid, guid, False, str(exc)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ((self.uid, self.fish), (self.other, b"G" * 16))))
        self.assertEqual(sum(row[2] for row in results), 1)
        loser, guid, _, error = next(row for row in results if not row[2])
        self.assertIn("放生", error)
        self.assertIsNotNone(corf.pending(loser, guid))
        before = state.get(resident["id"])
        self.release("不能复活", uid=loser, guid=guid)
        self.assertIsNone(corf.pending(loser, guid))
        self.assertEqual(state.get(resident["id"]), before)
        self.assertEqual(corf.count(self.uid) + corf.count(self.other), 1)

    def test_history_reads_under_write_lock_and_keeps_concurrent_entries(self):
        resident = self.resident()
        original_get = state.get
        reads = []
        barrier = threading.Barrier(2)
        def observed_get(fish_id, connection=None):
            reads.append(connection is not None and connection.in_transaction)
            return original_get(fish_id, connection)
        def append(index):
            try:
                barrier.wait(timeout=10)
                state.append_history(resident["id"], {"id": index}, released=True)
            finally:
                dbutil.close_cached()
        with patch.object(state, "get", observed_get), ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(append, (1, 2)))
        row = state.get(resident["id"])
        self.assertEqual(row["caught_count"], 2)
        self.assertEqual({item["id"] for item in row["history"]}, {1, 2})
        self.assertEqual(reads, [True, True])

    def test_pending_resident_sale_claims_once_and_conflicting_copy_can_release(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        self.remember(uid=self.other, guid=b"G" * 16, resident=resident["id"])
        before = accounts.get_money(self.uid)
        amount, code = self.sell()
        self.assertGreater(amount, 0)
        self.assertEqual(code, market.SELL_OK)
        self.assertEqual(accounts.get_money(self.uid), before + amount)
        row = state.get(resident["id"])
        self.assertEqual((row["active"], len(row["history"])), (0, 1))
        self.assertEqual(row["history"][0]["baitID"], "worm_01")
        self.assertEqual(self.receipt()["action"], "sale")
        dbutil.close_cached()
        self.assertEqual(self.sell(), (0, market.SELL_NOT_FOUND))
        self.remember(resident=resident["id"])
        self.assertIsNone(corf.pending(self.uid, self.fish))
        with self.assertRaisesRegex(RpcError, "放生"):
            self.keep(uid=self.other, guid=b"G" * 16)
        other_before = accounts.get_money(self.other)
        self.assertEqual(self.sell(uid=self.other, guid=b"G" * 16), (0, market.SELL_NOT_FOUND))
        self.assertEqual(accounts.get_money(self.other), other_before)
        self.assertIsNotNone(corf.pending(self.other, b"G" * 16))
        self.assertIsNone(self.receipt(self.other, b"G" * 16))
        self.release(None, uid=self.other, guid=b"G" * 16)
        self.assertEqual(state.get(resident["id"]), row)

    def test_sale_wallet_failure_rolls_back_resident_pending_and_receipt(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        before = accounts.get_money(self.uid)
        self.trigger("CREATE TRIGGER reject_sale BEFORE UPDATE OF money ON accounts BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(RpcError):
            self.sell()
        self.assertEqual(accounts.get_money(self.uid), before)
        self.assertEqual(state.get(resident["id"])["active"], 1)
        self.assertEqual(state.get(resident["id"])["history"], [])
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertIsNone(self.receipt())
        self.trigger("DROP TRIGGER reject_sale")
        amount, code = self.sell()
        self.assertEqual(code, market.SELL_OK)
        self.assertEqual(accounts.get_money(self.uid), before + amount)

    def test_sale_encoding_failure_rolls_back_wallet_and_resident(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        before = accounts.get_money(self.uid)
        with patch.object(market, "sold_reply", side_effect=ValueError("encoder failure")):
            with self.assertRaises(RpcError):
                self.sell()
        self.assertEqual(accounts.get_money(self.uid), before)
        self.assertEqual(state.get(resident["id"])["active"], 1)
        self.assertEqual(state.get(resident["id"])["history"], [])
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertIsNone(self.receipt())

    def test_concurrent_sale_and_keep_only_one_claims_resident(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        self.remember(uid=self.other, guid=b"G" * 16, resident=resident["id"])
        before = accounts.get_money(self.uid)
        barrier = threading.Barrier(2)
        def attempt(sale):
            try:
                barrier.wait(timeout=10)
                if sale:
                    amount, code = self.sell()
                    return sale, code == market.SELL_OK, amount
                self.keep(uid=self.other, guid=b"G" * 16)
                return sale, True, 0
            except RpcError as exc:
                self.assertIn("放生", str(exc))
                return sale, False, 0
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (True, False)))
        self.assertEqual(sum(success for _, success, _ in results), 1)
        sale_won = results[0][1]
        self.assertEqual(corf.count(self.other), 0 if sale_won else 1)
        self.assertEqual(accounts.get_money(self.uid), before + results[0][2])
        self.assertEqual(len(state.get(resident["id"])["history"]), 1)
        loser = self.other if sale_won else self.uid
        guid = b"G" * 16 if sale_won else self.fish
        self.assertIsNotNone(corf.pending(loser, guid))
        self.release(None, uid=loser, guid=guid)
        self.assertIsNone(corf.pending(loser, guid))

    def test_sale_other_account_cannot_claim_pending_resident(self):
        resident = self.resident()
        self.remember(resident=resident["id"])
        before = accounts.get_money(self.other)
        self.assertEqual(self.sell(uid=self.other), (0, market.SELL_NOT_FOUND))
        self.assertEqual(accounts.get_money(self.other), before)
        self.assertEqual(state.get(resident["id"])["active"], 1)
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertIsNone(self.receipt())

    def test_other_account_cannot_consume_pending_or_receipt(self):
        self.remember()
        self.release(uid=self.other)
        self.keep(uid=self.other)
        self.assertIsNotNone(corf.pending(self.uid, self.fish))
        self.assertEqual(state.count(), 0)
        self.assertIsNone(self.receipt())

    def test_same_fish_concurrent_release_is_idempotent(self):
        self.remember()
        barrier = threading.Barrier(2)
        def release(_):
            try:
                barrier.wait(timeout=10)
                self.release()
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(release, (1, 2)))
        self.assertEqual(state.count(), 1)
        self.assertEqual(len(state.list_place(PLACE)[0]["history"]), 1)


if __name__ == "__main__":
    unittest.main()
