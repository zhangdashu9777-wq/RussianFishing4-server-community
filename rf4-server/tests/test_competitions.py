"""Competition creation and retries use disposable account databases."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4state import accounts, competitions as state, dbutil


class CompetitionStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = patch.object(accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.db.start()
        self.owner = accounts.create("比赛创建者", level=20)
        self.other = accounts.create("另一玩家", level=20)
        self.parameters = {"name": "测试比赛", "fee": 0, "map": "level_001_lake"}

    def tearDown(self):
        dbutil.close_cached()
        self.db.stop()
        self.temp.cleanup()

    def create(self, **kwargs):
        return state.create(self.owner, self.parameters, **kwargs)

    def test_create_persists_across_reconnect_and_keeps_account_money(self):
        money = accounts.get_by_userid(self.owner)["money"]
        created = self.create(request_id="connection:1", now=100)
        dbutil.close_cached()
        self.assertEqual(state.current(self.owner), created)
        self.assertEqual(state.list_open(), [created])
        self.assertEqual(created["owner"], self.owner)
        self.assertEqual(accounts.get_by_userid(self.owner)["money"], money)
        self.assertIsNone(state.current(self.other))

    def test_replayed_and_repeated_clicks_create_one_lobby(self):
        first = self.create(request_id="connection:1")
        self.assertEqual(self.create(request_id="connection:1"), first)
        self.assertEqual(self.create(request_id="connection:2"), first)
        self.assertEqual(self.create(), first)
        self.assertEqual(len(state.list_open()), 1)

    def test_reusing_request_with_different_parameters_is_rejected(self):
        self.create(request_id="connection:1")
        with self.assertRaisesRegex(state.CompetitionError, "参数不一致"):
            state.create(self.owner, dict(self.parameters, name="另一比赛"), request_id="connection:1")
        self.assertEqual(state.current(self.owner)["parameters"], self.parameters)

    def test_owner_cannot_create_second_open_lobby(self):
        self.create()
        with self.assertRaisesRegex(state.CompetitionError, "已有"):
            state.create(self.owner, dict(self.parameters, name="另一比赛"))

    def test_other_account_cannot_cancel_and_can_create_own_lobby(self):
        created = self.create()
        with self.assertRaisesRegex(state.CompetitionError, "创建者"):
            state.cancel(self.other, created["id"])
        other = state.create(self.other, self.parameters, request_id="same-request")
        self.assertNotEqual(other["id"], created["id"])
        self.assertEqual(len(state.list_open()), 2)

    def test_cancel_is_idempotent_and_replayed_create_cannot_resurrect(self):
        created = self.create(request_id="connection:1")
        cancelled = state.cancel(self.owner, created["id"], now=200)
        self.assertEqual(state.cancel(self.owner, created["id"], now=300), cancelled)
        self.assertIsNone(state.current(self.owner))
        self.assertEqual(self.create(request_id="connection:1"), cancelled)
        self.assertEqual(state.list_open(), [])
        self.assertNotEqual(self.create(request_id="connection:2")["id"], created["id"])

    def test_invalid_or_paid_creation_has_no_side_effect(self):
        for params in (dict(self.parameters, name=""), dict(self.parameters, name="a" * 33),
                       dict(self.parameters, fee=100), dict(self.parameters, fee=-1)):
            with self.subTest(params=params), self.assertRaises(state.CompetitionError):
                state.create(self.owner, params)
        with self.assertRaises(state.CompetitionError):
            state.create(999999, self.parameters)
        self.assertEqual(state.list_open(), [])

    def test_concurrent_retries_create_one_lobby(self):
        def create_once(_):
            try:
                return self.create(request_id="same-request")["id"]
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=4) as pool:
            identifiers = list(pool.map(create_once, range(8)))
        self.assertEqual(len(set(identifiers)), 1)
        self.assertEqual(len(state.list_open()), 1)

    def test_no_argument_cancel_replay_cannot_cancel_replacement_lobby(self):
        old = self.create(request_id="create:1")
        state.leave(self.owner, request_id="leave:1")
        self.assertIsNotNone(state.get(old["id"])["cancelled_at"])
        new = self.create(request_id="create:2")
        state.leave(self.owner, request_id="leave:1")
        self.assertEqual(state.current(self.owner), new)

    def test_empty_cancel_is_recorded_before_later_creation(self):
        state.leave(self.owner, request_id="leave:1")
        new = self.create(request_id="create:1")
        state.leave(self.owner, request_id="leave:1")
        self.assertEqual(state.current(self.owner), new)


if __name__ == "__main__":
    unittest.main()
