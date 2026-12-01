"""3/13 野外厨房热饭：每游戏日一次；冷却期静默成功。

客户端 `dchjlkidjdc.lapcaibjebj` 的文案表里没有
`kOperationResult_FoodAidAvailableOnceADay`（该字面量在整个
GameAssembly.dll 里没有任何引用），回 16 会显示「内部错误（错误代码：
ORE16）」，回普通异常则只弹无代码的通用内部错误。因此冷却期按用户要求
回 null 成功、不改状态、不推 2/2，客户端不弹任何提示。
"""
import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import (
    CALL_ERROR, CALL_REQUEST, CALL_RESPONSE, DATA,
    Envelope, Frame, Rc4, iter_frames,
)
from rf4server import realtime
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, vitals


def read_error(payload):
    """拆 -3 信封的两个 str32（异常类型、message）。"""
    values, pos = [], 0
    for _ in range(2):
        length = struct.unpack_from("<I", payload, pos)[0]
        pos += 4
        values.append(payload[pos:pos + length].decode("utf-8"))
        pos += length
    if pos != len(payload):
        raise AssertionError("Unexpected trailing error fields")
    return values


class HotMealTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-hot-meal-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                p.start()
                self.patches.append(p)
        self.uid = accounts.create("hot-meal", level=1)
        self.session = PlayerSession("hot-meal-token", self.uid, "tester", 1)
        # 野外厨房只在三张图里；用克马羚诺也湖避开 places 查询。
        self.session.place = "level_001_lake"

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def serve_calls(self, handler, calls):
        sock = Mock()
        conn = realtime.Conn(sock, ("offline-test", 0), handler)
        conn.session = self.session
        conn.first_data = False
        key = b"offline-hot-meal-test"
        conn.cipher_in = Rc4(key)
        conn.cipher_out = Rc4(key)
        client_cipher = Rc4(key)
        frames = [
            Frame(DATA, i, client_cipher.crypt(
                Envelope(CALL_REQUEST, call_id, main, sub, payload).encode()))
            for i, (call_id, main, sub, payload) in enumerate(calls, 1)
        ]
        with patch.object(conn, "handshake", return_value=True), \
                patch.object(conn, "start_keepalive"), \
                patch.object(conn, "_log_packet"), \
                patch.object(conn, "read_frame", side_effect=frames + [None]):
            conn.serve()
        sent = [frame for _, frame in iter_frames(
            b"".join(call.args[0] for call in sock.sendall.call_args_list))]
        client_receive_cipher = Rc4(key)
        responses = [Envelope.decode(client_receive_cipher.crypt(frame.body))[0]
                     for frame in sent if frame.type == DATA]
        return sent, responses

    @staticmethod
    def kitchen_request():
        return px.REQUEST_PREFIX + px.encode_args(
            [px.enc_string("kitchen_01")], tail=0)

    def condition(self):
        return vitals.snapshot(self.uid)

    def lower_bars(self, energy=0.4, hunger=0.5, comfort=0.6):
        with vitals.conn() as c:
            c.execute("UPDATE player_vitals SET energy=?,hunger=?,comfort=? "
                      "WHERE userid=?", (energy, hunger, comfort, self.uid))

    def test_first_meal_fills_three_bars_then_cooldown_is_silent(self):
        vitals.update_activity(self.uid, {})
        self.lower_bars()
        request = self.kitchen_request()
        with patch("rf4server.handlers.weather.day_number", return_value=1000):
            _sent, responses = self.serve_calls(Handlers(Templates()), [
                (91, 3, 13, request), (92, 3, 13, request),
            ])
        by_call = {r.call_id: r for r in responses if r.call_id in (91, 92)}
        self.assertEqual(by_call[91].marker, CALL_RESPONSE)
        self.assertEqual(by_call[91].payload, b"\x00")
        self.assertEqual((self.condition()["energy"], self.condition()["hunger"],
                          self.condition()["comfort"]), (1.0, 1.0, 1.0))
        # 同游戏日第二次：静默成功（客户端没有 FoodAid 文案分支，回任何码
        # 都只会弹「内部错误（错误代码：ORE…）」）。
        self.assertEqual(by_call[92].marker, CALL_RESPONSE)
        self.assertEqual(by_call[92].payload, b"\x00")
        self.assertEqual(self.condition()["hunger"], 1.0)
        # 冷却期间不重复回满，也不回任何错误帧。
        self.lower_bars(energy=0.3, hunger=0.3, comfort=0.3)
        with patch("rf4server.handlers.weather.day_number", return_value=1000):
            _sent, responses = self.serve_calls(Handlers(Templates()), [
                (93, 3, 13, request),
            ])
        self.assertEqual(responses[0].marker, CALL_RESPONSE)
        self.assertEqual(responses[0].payload, b"\x00")
        state = self.condition()
        self.assertEqual((state["energy"], state["hunger"], state["comfort"]),
                         (0.3, 0.3, 0.3))

    def test_next_game_day_allows_hot_meal_again(self):
        vitals.update_activity(self.uid, {})
        self.lower_bars()
        request = self.kitchen_request()
        with patch("rf4server.handlers.weather.day_number", return_value=2000):
            _sent, responses = self.serve_calls(Handlers(Templates()), [
                (94, 3, 13, request),
            ])
        self.assertEqual(responses[0].marker, CALL_RESPONSE)
        self.lower_bars()
        with patch("rf4server.handlers.weather.day_number", return_value=2001):
            _sent, responses = self.serve_calls(Handlers(Templates()), [
                (95, 3, 13, request),
            ])
        self.assertEqual(responses[0].marker, CALL_RESPONSE)
        self.assertEqual(self.condition()["hunger"], 1.0)

    def test_unknown_kitchen_is_still_a_plain_business_error(self):
        request = px.REQUEST_PREFIX + px.encode_args(
            [px.enc_string("kitchen_99")], tail=0)
        _sent, responses = self.serve_calls(Handlers(Templates()), [
            (96, 3, 13, request),
        ])
        self.assertEqual(responses[0].marker, CALL_ERROR)
        kind, message = read_error(responses[0].payload)
        self.assertEqual(kind, "System.Exception")
        self.assertIn("厨房", message)

    def test_elk_lake_kitchen_19_is_a_hot_meal_point(self):
        # 埃尔克湖（level27 = level_019_american_pond）场景里的物件 ID 是
        # kitchen_19；白名单按地图编号命名，03~18 没有厨房。
        self.session.place = "level_019_american_pond"
        vitals.update_activity(self.uid, {})
        self.lower_bars()
        request = px.REQUEST_PREFIX + px.encode_args(
            [px.enc_string("kitchen_19")], tail=0)
        with patch("rf4server.handlers.weather.day_number", return_value=3000):
            _sent, responses = self.serve_calls(Handlers(Templates()), [
                (97, 3, 13, request),
            ])
        self.assertEqual(responses[0].marker, CALL_RESPONSE)
        self.assertEqual(responses[0].payload, b"\x00")
        state = self.condition()
        self.assertEqual((state["energy"], state["hunger"], state["comfort"]),
                         (1.0, 1.0, 1.0))
