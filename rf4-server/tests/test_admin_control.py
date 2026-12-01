"""Operator actions against temporary saves and an isolated loopback API."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import importlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

from rf4admin import api
from rf4admin.service import Service
from rf4server import dtomodel, experience
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, admincontrol, dbutil, places, skills


class AdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-admin-", ignore_cleanup_errors=True)
        self.redirects = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start(); self.redirects.append(change)
        self.uid = accounts.register("admin_test", "a"*40, nickname="管理测试玩家")
        from tests.legacyfixture import legacy_start
        legacy_start(self.uid)
        self.other = accounts.create("另一个玩家")
        self.sessions = Mock()
        self.sessions.admin_online.return_value = []
        self.sessions.admin_disconnect.return_value = 2
        self.service = Service(self.sessions, self.templates, log_dir=Path(self.temp.name)/"logs",
                               backup_dir=Path(self.temp.name)/"backups")
        self.service.connection()
        places.save(self.uid, "level_005_volhov")

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.redirects): change.stop()
        self.temp.cleanup()

    def request(self, action, **params):
        return dict(request_id=uuid.uuid4().hex, operator="测试管理员", userid=self.uid,
                    action=action, reason="隔离验证", params=params)

    def act(self, action, **params):
        return self.service.execute(self.request(action, **params))

    def test_credits_debits_and_replay_are_atomic_and_audited(self):
        initial = accounts.get_money(self.uid)
        req = self.request("credit_silver", amount=12345)
        first = self.service.execute(req)
        self.assertEqual(first["account"]["money"], initial + 12345)
        self.assertEqual(first["disconnected"], 2)
        self.assertTrue(self.service.execute(req)["replayed"])
        self.assertEqual(accounts.get_money(self.uid), initial + 12345)
        self.assertEqual(len(self.service.audit(self.uid)), 1)
        self.act("debit_silver", amount=12345)
        self.assertEqual(accounts.get_money(self.uid), initial)
        self.assertEqual(accounts.get_gold(self.other), 0)

    def test_conflicting_replay_rejected(self):
        req = self.request("credit_gold", amount=50)
        self.service.execute(req)
        req["params"]["amount"] = 500
        with self.assertRaises(ValueError): self.service.execute(req)
        self.assertEqual(accounts.get_gold(self.uid), 50)

    def test_invalid_amount_does_not_mutate_or_disconnect(self):
        for amount in (-1, 0, True, 1.1, 1 << 63):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.act("credit_gold", amount=amount)
        with self.assertRaises(ValueError): self.act("debit_gold", amount=1)
        self.assertEqual(len(self.service.audit(self.uid)), 0)
        self.sessions.admin_disconnect.assert_not_called()

    def test_parallel_credits_have_no_lost_updates(self):
        requests = [self.request("credit_gold", amount=3) for _ in range(12)]
        def apply(request):
            try: return self.service.execute(request)
            finally: dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(apply, requests))
        self.assertEqual(accounts.get_gold(self.uid), 36)
        self.assertEqual(len(self.service.audit(self.uid)), 12)

    def test_failed_audit_rolls_back_currency(self):
        c = self.service.connection()
        c.execute("CREATE TRIGGER refuse_admin_audit BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError): self.act("credit_gold", amount=5)
        self.assertEqual(accounts.get_gold(self.uid), 0)
        self.sessions.admin_disconnect.assert_not_called()

    def test_levels_and_experience_stay_consistent(self):
        row = self.act("set_level", level=20)["account"]
        thresholds = experience.load_rules()["level_thresholds"]
        self.assertEqual(row["exp"], thresholds[19]["total_xp"])
        row = self.act("add_xp", amount=1)["account"]
        self.assertEqual(row["level"], 20)
        self.assertEqual(row["exp"], thresholds[19]["total_xp"]+1)

    def test_lower_level_refuses_to_destroy_spent_points(self):
        skills.conn().execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid,1,501,3))
        skills.conn().commit()
        with self.assertRaises(ValueError): self.act("set_level", level=1)
        self.act("reset_points")
        self.assertEqual(self.act("set_level", level=1)["account"]["allocated_points"], 0)

    def test_ban_blocks_password_and_realtime_session(self):
        from rf4server.realtime import Conn
        self.act("ban", minutes=0)
        self.assertIsNone(accounts.authenticate("admin_test", "a"*40))
        with self.assertRaises(ValueError): admincontrol.check_login(self.uid)
        conn = Conn.__new__(Conn)
        with self.assertRaises(ValueError): conn._load_session(f"x|9999999999|{self.uid}|y")
        self.act("unban")
        self.assertIsNotNone(accounts.authenticate("admin_test", "a"*40))

    def test_mute_stops_chat_rpc(self):
        from rf4proto.wire import RpcError
        self.act("mute", minutes=10)
        handler = Handlers(self.templates)
        session = PlayerSession("test", self.uid, "玩家", 2)
        with self.assertRaises(RpcError): handler.handle("24/10", b"", session)
        self.act("unmute")
        self.assertFalse(admincontrol.policy(self.uid)["muted"])

    def test_confine_preserves_origin_restrains_map_and_releases(self):
        self.act("confine", minutes=0)
        self.assertEqual(places.load(self.uid), "level_ban")
        self.assertEqual(admincontrol.destination(self.uid, "level_012_north_sea"), "level_ban")
        self.act("confine", minutes=60)
        self.assertEqual(admincontrol.policy(self.uid)["return_place"], "level_005_volhov")
        with self.assertRaises(ValueError): self.act("teleport", place="level_001_lake")
        self.act("release")
        self.assertEqual(places.load(self.uid), "level_005_volhov")
        self.assertFalse(admincontrol.policy(self.uid)["confined"])

    def test_expired_confine_resolves_to_original_map(self):
        self.act("confine", minutes=1)
        future = admincontrol.policy(self.uid)["confined_until"]+1
        with patch("rf4state.admincontrol.time.time", return_value=future):
            self.assertEqual(admincontrol.destination(self.uid, "level_ban"), "level_005_volhov")

    def test_penalty_map_is_complete_205_and_initialization_uses_it(self):
        self.act("confine", minutes=5)
        raw = self.templates.map_object("level_ban")
        _, obj, end = dtomodel.decode_value(dtomodel.Layouts(), raw)
        self.assertEqual(end, len(raw))
        self.assertEqual(obj["fields"]["nhjofmmmngl"], "level_ban")
        handler = Handlers(self.templates)
        session = PlayerSession("test", self.uid, "玩家", 2)
        raw = handler._level_info(session)
        self.assertEqual(session.place, "level_ban")
        self.assertEqual(int.from_bytes(raw[1:5], "little"), 206)

    def test_confined_active_travel_request_cannot_escape_or_charge(self):
        self.act("confine", minutes=0)
        handler = Handlers(self.templates)
        session = PlayerSession("test", self.uid, "玩家", 2)
        from rf4proto import phoenix
        # A real explicit map selection, including the map-list bypass flag.
        import time
        handler._map_list[session.token] = (time.time(), 18)
        initial = accounts.get_money(self.uid)
        args = phoenix.encode_args([phoenix.enc_string("level_012_north_sea"),
                                    bytes((phoenix.T_UINT32,)) + phoenix.u32(0)])
        packet = handler._enter_place("1/14", args, session)
        self.assertIsNotNone(packet)
        self.assertEqual(session.place, "level_ban")
        self.assertEqual(places.load(self.uid), "level_ban")
        self.assertEqual(accounts.get_money(self.uid), initial)

    def test_banned_existing_connection_cannot_issue_rpc(self):
        from rf4proto.wire import RpcError
        self.act("ban", minutes=2)
        with self.assertRaises(RpcError):
            Handlers(self.templates).handle("3/1", b"", PlayerSession("test", self.uid, "玩家", 2))

    def test_password_reset_redacts_and_revokes_token(self):
        accounts.get_or_create_logintoken(self.uid)
        self.act("reset_password", password="new-password-123")
        audit = self.service.audit(self.uid)[0]
        self.assertNotIn("new-password-123", json.dumps(audit))
        row = accounts.get_by_userid(self.uid)
        self.assertIsNone(row["logintoken"])
        self.assertNotEqual(row["password_hash"], "a"*40)

    def test_skill_edit_preserves_other_categories_points_and_accounts(self):
        skills.conn().execute("INSERT INTO skill_points VALUES(?,?,?,?)", (self.uid,1,501,3))
        skills.conn().commit()
        before = self.service.account(self.uid)
        other = self.service.account(self.other)
        req = self.request("set_skill", category=1, progress=150.5)
        result = self.service.execute(req)
        self.assertEqual(skills.get_progress(self.uid, 1), 150.5)
        self.assertEqual(result["account"]["allocated_points"], 3)
        self.assertEqual([s for s in before["skills"] if s["category"] != 1],
                         [s for s in result["account"]["skills"] if s["category"] != 1])
        self.assertEqual(self.service.account(self.other), other)
        self.assertTrue(self.service.execute(req)["replayed"])
        audit = self.service.audit(self.uid)
        self.assertEqual(len(audit), 1)
        self.assertEqual(json.loads(audit[0]["after_json"])["skills"], result["account"]["skills"])

    def test_failed_skill_audit_rolls_back_progress(self):
        before = self.service.account(self.uid)["skills"]
        self.service.connection().execute(
            "CREATE TRIGGER refuse_skill_audit BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError): self.act("set_skill", category=1, progress=150.5)
        self.assertEqual(self.service.account(self.uid)["skills"], before)
        self.sessions.admin_disconnect.assert_not_called()

    def test_skill_cap_and_rename_constraints(self):
        self.act("set_skill", category=1, progress=199.5)
        self.assertEqual(skills.get_progress(self.uid,1),199.5)
        with self.assertRaises(ValueError): self.act("set_skill", category=1, progress=201)
        with self.assertRaises(ValueError): self.act("set_skill", category=1, progress=float("nan"))
        with self.assertRaises(sqlite3.IntegrityError): self.act("rename", name="另一个玩家")
        self.act("rename", name="新昵称")
        self.assertEqual(accounts.get_by_userid(self.uid)["login_name"], "admin_test")

    def test_premium_grant_and_cancel(self):
        self.assertGreater(self.act("premium", days=30)["account"]["premium_until"], 0)
        self.assertEqual(self.act("premium", days=0)["account"]["premium_until"], 0)

    def test_grant_real_item_and_reject_unknown(self):
        self.act("grant_item", item_id="bloodworm", count=10)
        rows = self.service.player_data(self.uid)
        self.assertEqual(rows[0]["item_id"], "bloodworm")
        self.assertEqual(rows[0]["count"], 10)
        with self.assertRaises(ValueError): self.act("grant_item", item_id="not-a-real-item", count=1)
        with self.assertRaises(ValueError): self.act("grant_item", item_id="card_a_catfish", count=1)

    def test_backup_is_consistent_and_contains_committed_account(self):
        self.act("credit_gold", amount=7)
        result = self.service.backup()
        with sqlite3.connect(result["path"]) as c:
            self.assertEqual(c.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(c.execute("SELECT gold FROM accounts WHERE userid=?", (self.uid,)).fetchone()[0], 7)

    def test_search_literal_wildcard_and_no_credentials(self):
        self.assertEqual(self.service.search("%")['total'], 0)
        row = self.service.search("管理测试")['rows'][0]
        self.assertNotIn("password_hash", row)
        self.assertNotIn("logintoken", self.service.account(self.uid))

    def test_logs_bounded_and_cannot_escape_directory(self):
        self.service.log_dir.mkdir()
        (self.service.log_dir/"server.log").write_text("token=secret password_sha1=also-secret\n14/5 test", encoding="utf8")
        text = self.service.logs()["text"]
        self.assertNotIn("secret", text)
        self.assertIn("14/5", text)
        with self.assertRaises(ValueError): self.service.logs("../accounts.db")

    def test_http_requires_auth_host_and_no_browser_origin(self):
        server = api.build_server(self.service, 0, "x"*40)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        port = server.server_address[1]
        def post(headers=None, body=b"{}", route="/status"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("POST", route, body, {"Authorization": "Bearer "+"x"*40,
                    "Content-Type": "application/json", **(headers or {})})
                response = connection.getresponse(); value = json.loads(response.read())
                return response.status, value
            finally: connection.close()
        try:
            self.assertEqual(post()[0], 200)
            self.assertEqual(post({"Authorization": "Bearer bad"})[0], 403)
            self.assertEqual(post({"Origin": "https://example.com"})[0], 403)
            self.assertEqual(post({"Host": "attacker.example"})[0], 403)
            self.assertEqual(post(body=b"x"*17000)[0], 400)
            self.assertEqual(post(body=b"[]")[0], 400)
            status, value = post(body=json.dumps(self.request("credit_gold", amount=9)).encode(), route="/execute")
            self.assertEqual(status, 200)
            self.assertEqual(value["result"]["account"]["gold"], 9)
        finally:
            server.shutdown(); server.server_close(); thread.join(3)

    @unittest.skipUnless((Path(__file__).resolve().parents[1]/"data/certs/api.crt").is_file(),
                         "真实启动测试需要隔离测试目录的一次性PEM证书")
    def test_real_backend_starts_management_api_and_stops_cleanly(self):
        import signal
        import socket
        import time
        import run_server
        from admin_console import api_call
        sockets = [socket.socket() for _ in range(3)]
        for listener in sockets: listener.bind(("127.0.0.1", 0))
        ports = [listener.getsockname()[1] for listener in sockets]
        for listener in sockets: listener.close()
        result = []
        path = Path(self.temp.name)/"admin-control.json"
        def probe_and_stop():
            try:
                for _ in range(100):
                    if path.is_file(): break
                    time.sleep(.05)
                config = json.loads(path.read_text(encoding="utf8"))
                result.append(api_call(config, "/status"))
            except Exception as exc:
                result.append(exc)
            finally:
                stop = signal.getsignal(signal.SIGINT)
                if callable(stop): stop(signal.SIGINT, None)
        timer = threading.Timer(.3, probe_and_stop)
        with patch.object(run_server, "LOG_DIR", str(Path(self.temp.name)/"runtime-logs")):
            timer.start()
            code = run_server.main(["--host", "127.0.0.1", "--http-port", str(ports[0]),
                "--realtime-port", str(ports[1]), "--admin-port", str(ports[2]), "--deny-local-debug"])
            timer.join(8)
        self.assertEqual(code, 0)
        self.assertEqual(len(result), 1)
        if isinstance(result[0], Exception): raise result[0]
        self.assertEqual(result[0]["version"], "1.0")
        self.assertEqual(json.loads(path.read_text())["port"], ports[2])
        self.assertFalse(timer.is_alive())


class PassivePolicyTests(unittest.TestCase):
    def test_policy_check_does_not_create_management_tables(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            with patch.object(accounts, "DB", str(Path(temp)/"account.db")):
                uid = accounts.create("policy-read")
                before = [tuple(r) for r in accounts.conn().execute("SELECT name,sql FROM sqlite_master ORDER BY name")]
                self.assertFalse(admincontrol.policy(uid)["banned"])
                self.assertIsNone(admincontrol.forced_place(uid))
                after = [tuple(r) for r in accounts.conn().execute("SELECT name,sql FROM sqlite_master ORDER BY name")]
                self.assertEqual(before, after)
                dbutil.close_cached()


if __name__ == "__main__":
    unittest.main()
