"""船票按票面时长在线计时、到期出包的离线回归。

用户口径（2026-11-12）：
* 票面一天 = 现实一小时：`_24` = 3600 秒、`_48` = 7200、`_72` = 10800、
  `_120` = 18000；调试票 `_2min` = 5 秒；
* 激活后只累计账号在线的现实时间，离线暂停；
* 倒计时归零后票从背包删除（保活线程随后推 4/21），继续租船/租车必须
  用新票重新激活，旧票不能续期；
* `ticket_quad_*`（琥珀湖四轮摩托车票）与船票共用同一套计时。

跑法：python -X utf8 -m unittest tests.test_boat_ticket_duration
"""

from __future__ import annotations

import importlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, boattickets, dbutil, inventory, progression


class BoatTicketDurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-ticket-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                self.patches.append(patch.object(
                    module, "DB", str(Path(self.temp.name) / "accounts.db")))
        # 固定用内置默认规则（1 游戏天 = 1 现实小时），不受 data 目录改动影响。
        self.patches.append(patch.object(
            boattickets, "RULES_PATH", str(Path(self.temp.name) / "missing.json")))
        for patcher in self.patches:
            patcher.start()
        boattickets._RULES_CACHE = (None, None)
        self.uid = accounts.create("Ticket tester")
        inventory.clear(self.uid)

    def tearDown(self):
        dbutil.close_cached()
        for patcher in reversed(self.patches):
            patcher.stop()
        boattickets._RULES_CACHE = (None, None)
        self.temp.cleanup()

    def ticket(self, system_id: str) -> bytes:
        return inventory.add_purchase(self.uid, system_id, 0, stackable=False)[0]

    def test_ticket_faces_convert_to_real_online_seconds(self):
        cases = {
            "ticket_boat_komar_24": 3600,
            "ticket_boat_komar_48": 7200,
            "ticket_boat_komar_72": 10800,
            "ticket_boat_komar_120": 18000,
            "ticket_boat_komar_2min": 5,
            "ticket_quad_carp_120": 18000,
        }
        for system_id, expected in cases.items():
            with self.subTest(system_id=system_id):
                self.assertEqual(boattickets.duration_seconds(system_id), expected)

    def test_activation_counts_only_connected_time(self):
        ticket = self.ticket("ticket_boat_komar_24")
        start = 1800000000
        self.assertFalse(boattickets.state(self.uid, ticket)["active"])
        progression.session_open(self.uid, "first", now=start)
        active = boattickets.state(self.uid, ticket, activate=True, now=start)
        self.assertTrue(active["active"])
        self.assertEqual(active["remaining_seconds"], 3600)
        self.assertFalse(active["expired"])
        progression.session_touch(self.uid, now=start + 600)
        self.assertEqual(boattickets.state(self.uid, ticket)["remaining_seconds"], 3000)
        progression.session_close(self.uid, "first", now=start + 600)

        # 离线七天不扣余额（账号重新登录也不补扣）。
        progression.session_open(self.uid, "second", now=start + 7 * 86400)
        self.assertEqual(boattickets.state(self.uid, ticket)["remaining_seconds"], 3000)
        progression.session_close(self.uid, "second", now=start + 7 * 86400)

    def test_expired_ticket_leaves_backpack_and_needs_a_new_one(self):
        ticket = self.ticket("ticket_boat_komar_24")
        progression.session_open(self.uid, "run", now=1000)
        boattickets.state(self.uid, ticket, activate=True, now=1000)
        progression.session_touch(self.uid, now=1000 + 3600)
        expired = boattickets.state(self.uid, ticket)
        self.assertTrue(expired["expired"])
        self.assertEqual(expired["remaining_seconds"], 0)
        # 余额为 0 的旧票不能被重新激活（续租要用新票）。
        self.assertTrue(boattickets.state(self.uid, ticket, activate=True, now=2000)["expired"])

        removed = boattickets.expire(self.uid)
        self.assertEqual([r["guid"] for r in removed], [ticket])
        self.assertEqual(removed[0]["item_id"], "ticket_boat_komar_24")
        self.assertIsNone(inventory.find_by_guid(self.uid, ticket))
        self.assertEqual(boattickets.expire(self.uid), [])  # 幂等
        self.assertIsNone(boattickets.state(self.uid, ticket, activate=True))

        # 新票从自己的票面重新开始，不受旧票影响。
        fresh = self.ticket("ticket_boat_komar_48")
        again = boattickets.state(self.uid, fresh, activate=True, now=2000)
        self.assertEqual(again["remaining_seconds"], 7200)
        self.assertFalse(again["expired"])
        progression.session_close(self.uid, "run", now=2000)

    def test_quad_ticket_uses_the_same_clock_and_expires(self):
        quad = self.ticket("ticket_quad_carp_120")
        progression.session_open(self.uid, "quad", now=5000)
        active = boattickets.state(self.uid, quad, activate=True, now=5000)
        self.assertEqual(active["remaining_seconds"], 18000)
        progression.session_touch(self.uid, now=5000 + 18000)
        self.assertTrue(boattickets.state(self.uid, quad)["expired"])
        removed = boattickets.expire(self.uid)
        self.assertEqual([r["item_id"] for r in removed], ["ticket_quad_carp_120"])
        self.assertIsNone(inventory.find_by_guid(self.uid, quad))
        progression.session_close(self.uid, "quad", now=5000 + 18000)

    def test_legacy_five_hour_balance_is_clamped_to_ticket_face(self):
        ticket = self.ticket("ticket_boat_komar_24")
        inventory.set_used_at(self.uid, ticket, 100)
        with dbutil.write_transaction(boattickets.conn()) as c:
            c.execute("INSERT INTO boat_ticket_time VALUES(?,?,?)",
                      (self.uid, ticket, 18000))
        state = boattickets.state(self.uid, ticket)
        self.assertTrue(state["active"])
        self.assertEqual(state["remaining_seconds"], 3600)

    def test_discarded_ticket_rows_are_cleaned_without_touching_items(self):
        ticket = self.ticket("ticket_boat_komar_72")
        boattickets.state(self.uid, ticket, activate=True, now=100)
        inventory.consume(self.uid, ticket, 1)
        self.assertEqual(boattickets.expire(self.uid), [])
        self.assertIsNone(inventory.find_by_guid(self.uid, ticket))

    def test_keepalive_hook_pushes_removal_for_expired_ticket(self):
        class FakeConn:
            def __init__(self):
                self.pushes = []

            def push(self, main, sub, payload):
                self.pushes.append((main, sub, payload))

        ticket = self.ticket("ticket_boat_komar_2min")
        handler = Handlers(Templates())
        handler._conn = FakeConn()
        session = PlayerSession("ticket-offline", self.uid, "Tester", 2)
        progression.session_open(self.uid, "keepalive", now=9000)
        boattickets.state(self.uid, ticket, activate=True, now=9000)
        progression.session_touch(self.uid, now=9000 + 5)
        handler._expire_boat_tickets(session)
        self.assertIsNone(inventory.find_by_guid(self.uid, ticket))
        self.assertEqual(len(handler._conn.pushes), 1, handler._conn.pushes)
        main, sub, payload = handler._conn.pushes[0]
        self.assertEqual((main, sub), (4, 21))
        # 4/21 args：guid16[]，末尾带 tail。
        self.assertIn(struct.pack("<H", 1), payload)
        self.assertIn(ticket, payload)
        progression.session_close(self.uid, "keepalive", now=9000 + 5)


if __name__ == "__main__":
    unittest.main()
