"""高级会员在 307 资料里的显示字段与服务端权益保持一致。

客户端资料页读 307.fpfbjmehfoe（会员类型）和 307.lgjnnipnlej（DateTime
ToBinary 到期值）；这两处只由 build_profile 的 premium_until 参数写入。
"""

import importlib
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4server import keepnet, templates, tutorial
from rf4state import accounts, dbutil, progression


class PremiumProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = templates._load("low")["3/1"]["payload"]

    def build(self, premium_until, *, now=1_800_000_000):
        with patch("rf4server.templates.time.time", return_value=now):
            return templates.build_profile(
                self.template, 1000001, "cs1", 60,
                premium_until=premium_until)

    @staticmethod
    def fields(profile):
        start, end = tutorial._field_span(profile, 307, "fpfbjmehfoe")
        assert end - start == 1
        kind = profile[start]
        start, end = tutorial._field_span(profile, 307, "lgjnnipnlej")
        assert end - start == 8
        return kind, struct.unpack_from("<q", profile, start)[0]

    def test_active_member_sets_timed_type_and_ticks_expiry(self):
        now = 1_800_000_000
        until = now + 99999 * 86400
        profile = self.build(until, now=now)
        kind, ticks = self.fields(profile)
        self.assertEqual(kind, templates.PREMIUM_TIMED)
        # 客户端用 new DateTime(ticks) 构造（FILETIME 1601 起算），值不能带 kind 位。
        self.assertLessEqual(ticks, templates.DOTNET_MAX_TICKS)
        self.assertEqual(
            ticks // templates.DOTNET_TICKS_PER_SECOND
            - templates.FILETIME_UNIX_EPOCH_SECONDS, until)

    def test_inactive_or_expired_member_keeps_zero_fields(self):
        now = 1_800_000_000
        for until in (0, now - 1):
            kind, ticks = self.fields(self.build(until, now=now))
            self.assertEqual((kind, ticks), (0, 0))
        # 未传 premium_until 时与模板逐字节一致。
        plain = templates.build_profile(self.template, 1000001, "cs1", 60)
        self.assertEqual(self.build(0, now=now), plain)

    def test_expiry_beyond_dotnet_datetime_is_rejected(self):
        with self.assertRaises(ValueError):
            templates.premium_expiry_ticks(253402300800)  # 9999-12-31 之后
        with self.assertRaises(ValueError):
            templates.premium_expiry_ticks(-62135596801)  # 0001-01-01 之前

    def test_build_profile_preserves_activity_statistics_at_every_level(self):
        source = bytearray(self.template)
        start, end = tutorial._field_span(bytes(source), 307, "doibcbkdbee")
        # The second DTO322 Int32 is an activity counter, not the player level
        # or a switch enabling bonus cards. Exercise a non-template value.
        struct.pack_into("<i", source, start + 5 + 4, 7)
        expected = bytes(source[start:end])
        for level in (1, 16, 60):
            with self.subTest(level=level):
                profile = templates.build_profile(bytes(source), 1000001, "stats", level)
                begin, finish = tutorial._field_span(profile, 307, "doibcbkdbee")
                self.assertEqual(profile[begin:finish], expected)


class HappyHourProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = templates._load("low")["3/1"]["payload"]

    def state(self, *, premium, activated, remaining_seconds,
              now=1_800_000_000):
        profile = templates.build_profile(
            self.template, 1000001, "cs1", 60, premium_until=10**10)
        profile = templates.inject_happy_hour(
            profile, premium=premium, activated=activated,
            remaining_seconds=remaining_seconds, now=now)
        start, end = tutorial._field_span(profile, 307, "pdomjfdnghk")
        self.assertEqual(end - start, 18)
        return profile[start + 5], struct.unpack_from("<i", profile, start + 6)[0]

    def test_status_matches_premium_and_daily_activation(self):
        now = 1_800_000_000
        # 非会员：需要高级会员；会员未激活：就绪；激活：游戏内剩余分钟
        # （现实分钟 × 24，客户端 /24 后显示现实剩余分钟）；用完：已结束。
        self.assertEqual(self.state(premium=False, activated=False,
                                    remaining_seconds=86400), (0, 0))
        self.assertEqual(self.state(premium=True, activated=False,
                                    remaining_seconds=86400),
                         (templates.HAPPY_HOUR_READY, 0))
        self.assertEqual(self.state(premium=True, activated=True,
                                    remaining_seconds=86000),
                         (templates.HAPPY_HOUR_ACTIVATED,
                          templates.happy_hour_game_minutes(86000)))
        self.assertEqual(templates.happy_hour_game_minutes(86400), 34560)
        self.assertEqual(self.state(premium=True, activated=True,
                                    remaining_seconds=0),
                         (templates.HAPPY_HOUR_FINISHED, 0))


    def test_game_clock_uses_cumulative_online_time_and_filetime_deadline(self):
        now, remaining, online = 1800000000, 1200, 500000
        from rf4server.handlers import Handlers, PlayerSession
        from rf4state import playerstats
        profile = templates.build_profile(self.template, 1000001, "hh-clock", 60)
        with patch.object(progression, "happy_hour_status", return_value={
                "activated": True, "remaining_seconds": remaining}), \
                patch.object(playerstats, "snapshot", return_value={"online_seconds": online}), \
                patch("rf4server.handlers.time.time", return_value=now):
            out = Handlers(templates.Templates())._inject_entitlements(
                profile, PlayerSession("hh-clock", 1000001, "hh-clock", 60), premium_until=now+86400)
        self.assertEqual(len(out), len(profile))
        start, _ = tutorial._field_span(out, 307, "pdomjfdnghk")
        state, deadline, ticks = struct.unpack_from("<Biq", out, start+5)
        self.assertEqual(state, templates.HAPPY_HOUR_ACTIVATED)
        self.assertEqual(deadline - round(online*24/60), remaining*24/60)
        self.assertEqual(ticks, (now+remaining+templates.FILETIME_UNIX_EPOCH_SECONDS)*10_000_000)


class PremiumEntitlementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-premium-test-")
        self.db_patch = patch.object(
            accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.db_patch.start()
        self.uid = accounts.create("premium-player", level=1)

    def tearDown(self):
        dbutil.close_cached()
        self.db_patch.stop()
        self.temp.cleanup()

    def test_reads_persisted_service_expiry(self):
        self.assertEqual(progression.premium_until(self.uid), 0)
        progression.set_entitlements(self.uid, premium_until=123456789, now=100)
        self.assertEqual(progression.premium_until(self.uid), 123456789)

    def test_short_custom_window_finishes_without_becoming_ready_again(self):
        base = 20000 * 86400 + 1000
        progression.set_entitlements(self.uid, premium_until=base+86400, now=base)
        progression.session_open(self.uid, "custom-window", now=base)
        try:
            with patch.object(progression, "HAPPY_HOUR_SECONDS", 3600):
                self.assertTrue(progression.activate_happy_hour(self.uid, now=base))
                self.assertEqual(progression.happy_hour_status(self.uid, now=base-1)["remaining_seconds"], 3600)
                ended = progression.happy_hour_status(self.uid, now=base+3600)
                self.assertTrue(ended["activated"])
                self.assertFalse(ended["active"])
                self.assertEqual(ended["remaining_seconds"], 0)
                self.assertFalse(progression.activate_happy_hour(self.uid, now=base+3601))
                self.assertTrue(progression.activate_happy_hour(self.uid, now=(base//86400+1)*86400))
        finally:
            progression.session_close(self.uid, "custom-window", now=base+3602)

    def test_legacy_happy_hour_remaining_decreases_after_reopen(self):
        import sqlite3
        from contextlib import closing
        base = 20000 * 86400 + 1000
        path = accounts.DB
        dbutil.close_cached()
        # Reproduce the actual pre-activated_at schema, not just a new row.
        with closing(sqlite3.connect(path)) as c:
            c.execute("DROP TABLE IF EXISTS xp_happy_hour")
            c.execute("CREATE TABLE xp_happy_hour(userid INTEGER, utc_day INTEGER, "
                      "activated INTEGER, used_seconds INTEGER, PRIMARY KEY(userid,utc_day))")
            c.execute("INSERT INTO xp_happy_hour VALUES(?,?,1,600)", (self.uid, base // 86400))
            c.commit()
        first = progression.happy_hour_status(self.uid, now=base)
        self.assertEqual(first["remaining_seconds"], min(progression.HAPPY_HOUR_SECONDS - 600, 86400 - 1000))
        dbutil.close_cached()
        later = progression.happy_hour_status(self.uid, now=base + 3600)
        self.assertEqual(later["remaining_seconds"], first["remaining_seconds"] - 3600)
        row = progression.conn().execute("SELECT activated_at,used_seconds FROM xp_happy_hour").fetchone()
        self.assertEqual(tuple(row), (base - 600, 600))
        self.assertFalse(progression.happy_hour_status(
            self.uid, now=base + progression.HAPPY_HOUR_SECONDS)["active"])

    def test_legacy_remaining_is_anchored_before_daily_boundary(self):
        base = 20000 * 86400 + 1000
        with progression.conn() as connection:
            connection.execute(
                "INSERT INTO xp_happy_hour(userid,utc_day,activated,used_seconds,activated_at) "
                "VALUES(?,?,1,80000,0)", (self.uid, base // 86400))
        self.assertEqual(progression.happy_hour_status(self.uid, now=base)["remaining_seconds"], 6400)
        dbutil.close_cached()
        self.assertEqual(progression.happy_hour_status(self.uid, now=base+3600)["remaining_seconds"], 2800)
        ended = progression.happy_hour_status(self.uid, now=base+6400)
        self.assertTrue(ended["activated"])
        self.assertFalse(ended["active"])


class PremiumKeepnetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-premium-keepnet-")
        db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                patcher = patch.object(module, "DB", db)
                patcher.start()
                self.patches.append(patcher)

    def tearDown(self):
        dbutil.close_cached()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def test_member_keepnet_capacity_is_3000(self):
        uid = accounts.create("keepnet-player", level=1)
        self.assertEqual(keepnet.capacity(uid), (0, 1000, 1000))
        now = int(time.time())
        progression.set_entitlements(uid, premium_until=now + 86400, now=now)
        self.assertEqual(keepnet.capacity(uid), (0, 3000, 3000))


if __name__ == "__main__":
    unittest.main()
