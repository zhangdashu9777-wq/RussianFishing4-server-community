"""Player feedback regressions; every state module uses a disposable database."""
import struct
import unittest
from unittest.mock import patch

from rf4proto import phoenix as px
from rf4server import dtomodel, items
from rf4server.handlers import Handlers, RpcError, PLACEHOLDER_TICKET_GUID
from rf4server.templates import Templates
from rf4state import accounts, boattickets, dbutil, inventory, places, progression, rigs
from tests import test_specimens as specimen_tests


def args(*values):
    def encode(value):
        if isinstance(value, bytes):
            return b'\x0c' + value
        if isinstance(value, str):
            raw = value.encode('utf-8')
            return b'\x14' + bytes([len(raw)]) + raw
        return b'\x0d' + struct.pack('<i', value)
    return px.REQUEST_PREFIX + bytes([len(values), 0]) + b''.join(map(encode, values)) + b'\x00'


def fields(element):
    _, obj, end = dtomodel.decode_value(items.layouts(), element)
    assert end == len(element)
    return obj['fields']


class PlayerFeedbackTests(unittest.TestCase):
    setUp = specimen_tests.SpecimenTests.setUp
    add_fish = specimen_tests.SpecimenTests.add_fish
    tearDown = specimen_tests.SpecimenTests.tearDown

    def ticket(self, sid='ticket_boat_komar_120'):
        places.save(self.uid, 'level_001_lake')
        return inventory.add_purchase(self.uid, sid, stackable=False)[0]

    def test_sonar_metadata_returns_native_dto_instead_of_fatal_boolean(self):
        reply = self.h.handle('1/10', args('level_012_north_sea'), self.s)
        self.assertEqual(reply[:5], b'\x01' + struct.pack('<I', 15003))
        self.assertEqual(fields(reply)['bmghpaphpha'], 'level_012_north_sea')
        self.assertIsNone(fields(reply)['anhigambmbn'])
        with self.assertRaises(RpcError):
            self.h.handle('1/10', args(12), self.s)

    def test_online_time_pauses_offline_and_survives_reconnect(self):
        ticket = self.ticket()
        start = 1800000000
        progression.session_open(self.uid, 'first', now=start)
        self.assertFalse(boattickets.state(self.uid, ticket)['active'])
        self.assertEqual(boattickets.state(self.uid, ticket, activate=True, now=start+3600)['remaining_seconds'], 18000)
        progression.session_close(self.uid, 'first', now=start+7200)
        self.assertEqual(boattickets.state(self.uid, ticket)['remaining_seconds'], 14400)
        dbutil.close_cached()
        progression.session_open(self.uid, 'second', now=start+7*86400)
        self.assertEqual(boattickets.state(self.uid, ticket)['remaining_seconds'], 14400)
        progression.session_touch(self.uid, now=start+7*86400+1800)
        self.assertEqual(boattickets.state(self.uid, ticket)['remaining_seconds'], 12600)
        self.assertIsNotNone(inventory.find_by_guid(self.uid, ticket))
        progression.session_close(self.uid, 'second', now=start+7*86400+1800)

    def test_multiple_sessions_and_duplicate_activation_do_not_reset_time(self):
        ticket = self.ticket()
        progression.session_open(self.uid, 'one', now=100)
        boattickets.state(self.uid, ticket, activate=True, now=100)
        progression.session_open(self.uid, 'two', now=200)
        self.assertEqual(boattickets.state(self.uid, ticket, activate=True, now=300)['remaining_seconds'], 17800)
        progression.session_close(self.uid, 'one', now=400)
        progression.session_close(self.uid, 'two', now=500)
        self.assertEqual(boattickets.state(self.uid, ticket)['remaining_seconds'], 17600)

    def test_ticket_rpcs_keep_guid_and_expiry_does_not_activate_another(self):
        ticket = self.ticket()
        with patch('time.time', return_value=1800000000):
            progression.session_open(self.uid, 'boat', now=1800000000)
            reply = self.h.handle('4/8', args(0, ticket), self.s)
            f = fields(reply)
            self.assertFalse(f.get('iaimladeglm'))
            self.assertEqual(inventory.find_by_guid(self.uid, ticket)['count'], 1)
            activated = self.h.handle('3/7', args(1, ticket), self.s)
            self.assertEqual(fields(activated)['cahhdnicmbn'], ticket)
            self.assertTrue(fields(activated)['knpoijanngk'])
        progression.session_close(self.uid, 'boat', now=1800000000+18000)
        fresh = self.ticket()
        expired = self.h.handle('3/7', args(1, ticket), self.s)
        self.assertEqual(fields(expired)['cahhdnicmbn'], PLACEHOLDER_TICKET_GUID)
        self.assertTrue(boattickets.state(self.uid, ticket)['expired'])
        self.assertFalse(boattickets.state(self.uid, fresh)['active'])
        self.assertIsNotNone(inventory.find_by_guid(self.uid, ticket))

    def test_ticket_client_deadline_uses_game_clock_for_every_native_duration(self):
        # 客户端 `jfnimfgkepk.pioghgjeelp`：N = game_clock_minutes - 1，
        # 剩余 = D + min(anchor, N) - N。game_clock_minutes 是 profile 322 的
        # `dijnfpacgko`（在线秒 × 24/60 的游戏分钟），不是 .NET DateTime 分钟；
        # 锚点写错时间轴时 start ≫ N，客户端永远显示满票面。
        clock = 5_000_000           # 账号累计在线游戏分钟
        client_now = clock - 1      # 客户端 N
        for hours in (24, 48, 72, 120):
            sid = 'ticket_boat_komar_' + str(hours)
            duration = items.ticket_game_days(sid) * 1440
            budget = int(duration * 60 / 24)          # 票面折合的现实秒
            half = budget // 2
            anchor = items.ticket_online_anchor(sid, half, clock)
            self.assertLess(anchor, client_now, "锚点必须小于客户端游戏时钟")
            self.assertLess(abs(anchor), 10_000_000, "锚点不能是 DateTime 分钟")
            remaining = duration + min(anchor, client_now) - client_now
            self.assertAlmostEqual(remaining, duration / 2, delta=1)
            # 满余额显示整段票面，零余额显示到期。
            full = items.ticket_online_anchor(sid, budget, clock)
            self.assertAlmostEqual(duration + min(full, client_now) - client_now,
                                   duration, delta=1)
            zero = items.ticket_online_anchor(sid, 0, clock)
            self.assertAlmostEqual(duration + min(zero, client_now) - client_now,
                                   0, delta=1)

    def test_legacy_ticket_migration_and_foreign_ticket(self):
        ticket = self.ticket()
        inventory.set_used_at(self.uid, ticket, 100)
        self.assertEqual(boattickets.state(self.uid, ticket)['remaining_seconds'], 18000)
        other = accounts.create('Other ticket owner')
        self.assertIsNone(boattickets.state(other, ticket, activate=True, now=200))
        self.assertEqual(boattickets.state(self.uid, ticket)['remaining_seconds'], 18000)

    def test_saved_rig_values_survive_new_handler_and_db_connection(self):
        rod = inventory.add_purchase(self.uid, 'feeder_10048_FD390')[0]
        other = inventory.add_purchase(self.uid, 'feeder_10048_FD390')[0]
        settings = [('17/12', 'cjdcmkigbce', 175), ('17/13', 'emcfgollbac', 35),
                    ('17/14', 'cneblbfjidi', 23), ('17/15', 'mbkplnbfajf', 42)]
        before = items.read_rig(self.h._element_for_guid(self.s, other))
        for cmd, field, value in settings:
            self.h.handle(cmd, args(rod, value), self.s)
        dbutil.close_cached()
        reconnected = Handlers(Templates())
        saved = items.read_rig(reconnected._element_for_guid(self.s, rod))
        self.assertEqual(saved['settings'], {field: value for _, field, value in settings})
        self.assertEqual(items.read_rig(reconnected._element_for_guid(self.s, other)), before)
        # Zero is a real setting, not "missing"; unrelated tip/mount saves retain it.
        self.h.handle('17/13', args(rod, 0), self.s)
        state = rigs.load(self.uid, rod)
        state['mount'] = 1
        rigs.save(self.uid, rod, state)
        self.assertEqual(items.read_rig(reconnected._element_for_guid(self.s, rod))['settings']['emcfgollbac'], 0)

    def test_rig_settings_reject_foreign_rod_wrong_item_and_bad_range(self):
        other = accounts.create('Other rod owner')
        foreign = inventory.add_purchase(other, 'feeder_10048_FD390')[0]
        lamp = inventory.add_purchase(self.uid, 'camp_lamp')[0]
        rod = inventory.add_purchase(self.uid, 'feeder_10048_FD390')[0]
        for guid, value in [(foreign, 20), (lamp, 20), (b'x'*16, 20), (rod, -1), (rod, 30)]:
            with self.subTest(guid=guid, value=value), self.assertRaises(RpcError):
                self.h.handle('17/14', args(guid, value), self.s)
        self.assertIsNone(rigs.load(other, foreign))


if __name__ == '__main__':
    unittest.main()
