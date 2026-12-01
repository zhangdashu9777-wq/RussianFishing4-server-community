"""Independent account fishing sessions; disposable saves and memory sockets."""
import importlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid


class MultiAccountBiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-multi-account-")
        self.addCleanup(self.temp.cleanup)
        root = Path(__file__).resolve().parents[1]
        env = patch.dict(os.environ, {
            "RF4_LOG_DIR": self.temp.name,
            "RF4_STREAM_STATE_FILE": str(Path(self.temp.name) / "streams.pkl"),
        })
        env.start()
        self.addCleanup(env.stop)
        db = str(Path(self.temp.name) / "accounts.db")
        for path in (root / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", db)
                redirect.start()
                self.addCleanup(redirect.stop)
        from rf4server import dtomodel, handlers, items, realtime
        from rf4server.templates import Templates
        from rf4state import accounts, dbutil
        self.addCleanup(dbutil.close_cached)
        self.rt, self.handlers = realtime, handlers
        self.dto, self.items = dtomodel, items
        self.accounts = accounts
        for name, value in (("_OWNERS", {}), ("_STREAM_STATES", {}),
                            ("STREAM_STATE_FILE", str(Path(self.temp.name) / "streams.pkl"))):
            redirect = patch.object(realtime, name, value)
            redirect.start()
            self.addCleanup(redirect.stop)
        self.base = handlers.Handlers(Templates())
        self.sessions = realtime.SessionHandlers(self.base.tpl)
        self.uids = [accounts.create("session-a"), accounts.create("session-b")]
        self.tokens = [realtime.tokenlib.generate(uid) for uid in self.uids]
        self.cfg = json.loads((root / "data" / "bite_fish.json").read_text("utf-8"))
        self.cfg.update(species="perch", weight_g=1234, physical_weight_g=1234,
                        length_m=.41, fish_size=2, catch_fish_size=2,
                        raw_sample=False, randomized=False, sync_progress=False,
                        replace_species="c.carp")
        self.workers = []
        queue = self.workers

        class QueuedThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                queue.append(self.target)

            def join(self, timeout=None):
                pass

        for redirect in (patch.object(handlers.threading, "Thread", QueuedThread),
                         patch.object(handlers, "BITE_ACK_WINDOW", 0)):
            redirect.start()
            self.addCleanup(redirect.stop)

    def conn(self, index=0, token=None):
        conn = self.rt.Conn(Mock(), ("offline", index), self.base, self.sessions)
        conn.token = token or self.tokens[index]
        conn._load_session(conn.token)
        conn.push = Mock()
        return conn

    def schedule(self, conn, rod=None, **changes):
        rod = rod or uuid.uuid4().bytes
        st = conn.handlers._rig_state(conn.session.userid, rod)
        st["in_water"] = True
        cfg = dict(self.cfg, **changes)
        conn.handlers._schedule_bite(
            rod, conn.session.userid, delay=0, hook_guid=uuid.uuid4().bytes,
            hook_strength=100, distance=25, in_water=True, cfg=cfg)
        self.assertTrue(self.workers)
        return rod, st

    def run_workers(self):
        while self.workers:
            self.workers.pop(0)()

    def bite(self, conn):
        calls = [call.args for call in conn.push.call_args_list if call.args[:2] == (14, 14)]
        self.assertEqual(len(calls), 1)
        payload = calls[0][2]
        fields, end = self.dto.decode_body(self.items.layouts(), 27, payload, 29)
        self.assertEqual(payload[end:], b"\x01")
        return payload[8:24], fields

    def test_second_login_does_not_cancel_first_queued_bite_or_inherit_rod(self):
        one = self.conn(0)
        rod_a, st_a = self.schedule(one)
        one.handlers._held_rod = one.handlers._last_rig = rod_a
        two = self.conn(1)
        self.assertIsNot(one.handlers, two.handlers)
        self.assertIs(one.handlers._conn, one)
        self.assertIs(two.handlers._conn, two)
        self.assertIsNone(two.handlers._held_rod)
        self.assertIsNone(two.handlers._last_rig)
        self.assertIsNone(self.base._conn)
        rod_b, st_b = self.schedule(two, species="crucian", weight_g=735,
                                    physical_weight_g=735, length_m=.23)
        self.run_workers()
        for conn, rod, st, species, weight in (
                (one, rod_a, st_a, "perch", 1234),
                (two, rod_b, st_b, "crucian", 735)):
            wire_rod, fish = self.bite(conn)
            self.assertEqual(wire_rod, rod)
            self.assertEqual(fish["nhjofmmmngl"], species)
            self.assertEqual(fish["daknlhmlpbj"], weight)
            self.assertEqual(fish["cahhdnicmbn"], st["fish_guid"])
            self.assertEqual(st["accepted_fish"]["species"], species)
        self.assertNotEqual(st_a["fish_guid"], st_b["fish_guid"])
        self.assertEqual(set(one.handlers._rig_states), {(self.uids[0], rod_a)})
        self.assertEqual(set(two.handlers._rig_states), {(self.uids[1], rod_b)})

    def test_vitals_and_inventory_updates_stay_on_originating_account(self):
        one, two = self.conn(0), self.conn(1)
        one.handlers._push_vitals(one.session)
        one.handlers._push_removed_guids([uuid.uuid4().bytes])
        self.assertEqual([call.args[:2] for call in one.push.call_args_list],
                         [(2, 2), (4, 21)])
        two.push.assert_not_called()

    def test_same_token_reconnect_preserves_accepted_and_pending_settlement_fish(self):
        one = self.conn()
        rod, st = self.schedule(one)
        self.run_workers()
        st["landing_pending"] = True
        one.handlers._held_rod = one.handlers._last_rig = rod
        accepted, guid = st["accepted_fish"], st["fish_guid"]
        self.sessions.release(one)
        self.assertIsNone(one.handlers._conn)
        resumed = self.conn()
        self.assertIs(resumed.handlers, one.handlers)
        current = resumed.handlers._rig_state(self.uids[0], rod)
        self.assertIs(current, st)
        self.assertIs(current["accepted_fish"], accepted)
        self.assertEqual(current["fish_guid"], guid)
        self.assertTrue(current["landing_pending"])
        self.assertEqual(resumed.handlers._held_rod, rod)
        self.assertEqual(resumed.handlers._last_rig, rod)
        # Teardown racing behind a reconnect cannot unbind the replacement.
        self.sessions.release(one)
        self.assertIs(resumed.handlers._conn, resumed)
        one.push.reset_mock()
        resumed.handlers._push_removed_guids([guid])
        resumed.push.assert_called_once()
        one.push.assert_not_called()

    def test_new_token_for_same_account_has_separate_runtime_state(self):
        one = self.conn()
        rod, st = self.schedule(one)
        self.run_workers()
        two = self.conn(token=self.rt.tokenlib.generate(self.uids[0]))
        self.assertIsNot(two.handlers, one.handlers)
        self.assertIsNone(two.handlers._rig_state(self.uids[0], rod)["accepted_fish"])
        self.assertIsNotNone(st["accepted_fish"])
        self.assertIs(one.handlers._conn, one)

    def test_protocol_reconnect_reuses_handler_for_the_same_token(self):
        one = self.conn()
        rod, st = self.schedule(one)
        self.run_workers()
        one.active = False
        one._closed.set()
        self.sessions.release(one)
        self.rt._OWNERS[one.token] = one
        resumed = self.rt.Conn(Mock(), ("offline-reconnect", 0), self.base, self.sessions)
        key = one.token.encode("ascii")
        with patch.object(resumed, "recv_exact", return_value=key), \
                patch.object(self.rt.time, "sleep"):
            self.assertTrue(resumed._handshake_reconnect(len(key)))
        self.assertIs(resumed.handlers, one.handlers)
        self.assertIs(resumed.handlers._rig_state(self.uids[0], rod), st)
        self.assertEqual(resumed.session.userid, one.session.userid)
        self.assertIs(self.rt._OWNERS[one.token], resumed)

    def test_accept_loop_assigns_the_server_session_registry_to_every_client(self):
        listener, client_a, client_b = Mock(), Mock(), Mock()
        with patch.object(self.rt.socket, "socket", return_value=listener):
            server = self.rt.RealtimeServer(port=0)
        accepts = iter(((client_a, ("offline-a", 1)), (client_b, ("offline-b", 2))))

        def accept():
            try:
                return next(accepts)
            except StopIteration:
                server._stopped.set()
                raise OSError("offline accept loop complete")

        listener.accept.side_effect = accept
        with patch.object(server, "start"):
            server.run()
        connections = list(server._clients)
        self.assertEqual(len(connections), 2)
        for conn, token in zip(connections, self.tokens):
            self.assertIs(conn._sessions, server._sessions)
            conn._load_session(token)
        self.assertIsNot(connections[0].handlers, connections[1].handlers)
        self.assertIs(server.handler_for_user(self.uids[0]), connections[0].handlers)
        self.assertIs(server.handler_for_user(self.uids[1]), connections[1].handlers)
        self.assertIsNone(server.handlers._conn)
        server.close()

    def test_disconnected_queued_worker_is_cancelled_without_losing_other_account(self):
        one, two = self.conn(0), self.conn(1)
        self.schedule(one)
        self.schedule(two)
        self.sessions.release(one)
        resumed = self.conn(0)
        self.run_workers()
        one.push.assert_not_called()
        resumed.push.assert_not_called()
        self.bite(two)

    def test_invalid_or_unknown_account_never_creates_default_session(self):
        for token in ("invalid-token", self.rt.tokenlib.generate(999999999)):
            conn = self.rt.Conn(Mock(), ("offline", 0), self.base, self.sessions)
            with self.assertRaises(ValueError):
                conn._load_session(token)
            self.assertIsNone(conn.session)
        self.assertEqual(self.sessions._sessions, {})
        self.assertEqual(len(self.accounts.list_accounts()), 2)
        self.assertIsNone(self.base._conn)

    def test_only_disconnected_sessions_expire(self):
        one, two = self.conn(0), self.conn(1)
        with patch.object(self.rt.time, "monotonic", return_value=100):
            self.sessions.release(one)
        with patch.object(self.rt.time, "monotonic", return_value=100 + self.rt.STREAM_STATE_TTL + 1):
            resumed = self.conn(0)
        self.assertIsNot(resumed.handlers, one.handlers)
        self.assertIs(self.sessions.active_for(self.uids[1]), two.handlers)

    def test_diagnostic_target_requires_unique_active_session(self):
        self.assertIsNone(self.sessions.active_for())
        one = self.conn(0)
        self.assertIs(self.sessions.active_for(), one.handlers)
        two = self.conn(1)
        with self.assertRaises(ValueError):
            self.sessions.active_for()
        self.assertIs(self.sessions.active_for(self.uids[0]), one.handlers)
        self.assertIs(self.sessions.active_for(self.uids[1]), two.handlers)
        same_user = self.conn(0, token=self.rt.tokenlib.generate(self.uids[0]))
        with self.assertRaises(ValueError):
            self.sessions.active_for(self.uids[0])
        self.sessions.release(same_user)
        self.assertIs(self.sessions.active_for(self.uids[0]), one.handlers)
        two.active = False
        self.assertIsNone(self.sessions.active_for(self.uids[1]))

    def test_serve_teardown_releases_handler_but_keeps_reconnect_state(self):
        one = self.conn()
        rod, st = self.schedule(one)
        self.run_workers()
        with patch.object(one, "handshake", return_value=True), \
                patch.object(one, "start_keepalive"), \
                patch.object(one, "read_frame", return_value=None):
            one.serve()
        self.assertIsNone(one.handlers._conn)
        self.assertTrue(one._closed.is_set())
        resumed = self.conn()
        self.assertIs(resumed.handlers._rig_state(self.uids[0], rod), st)
        self.assertIsNotNone(st["accepted_fish"])


if __name__ == "__main__":
    unittest.main()
