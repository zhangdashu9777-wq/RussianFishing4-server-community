"""Lifetime trophy badges and native profile fields, using disposable saves."""

import importlib
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch

from rf4proto import phoenix as px
from rf4server import dtomodel, playerrecords as protocol, travel
from rf4server.templates import Templates, build_profile, old_profile_fields
from rf4state import accounts, corf, dbutil, playerrecords, progression


def profile_fields(payload):
    """Retain every field's original bytes, including native str16 URLs."""
    if payload[:5] != px.enc_object(307, b""):
        raise AssertionError("expected a native player profile")
    layouts, pos, fields = dtomodel.Layouts(), 5, {}
    for field in layouts.get(307)["fields"]:
        end = travel._skip_field(layouts, 307, field, payload, pos)
        fields[field["name"]] = (pos, end, payload[pos:end])
        pos = end
    if pos != len(payload):
        raise AssertionError("unconsumed profile bytes")
    return fields


def identity_badge(payload):
    """Read the public identity's fixed native order independently of layouts."""
    if payload[:1] != b"\x08" or struct.unpack_from("<I", payload, 1)[0] != len(payload) - 5:
        raise AssertionError("expected one complete blob")
    body = payload[5:]
    if body[:5] != px.enc_object(2002, b""):
        raise AssertionError("expected type 2002")
    pos = 9  # object header, userid
    pos += 1 + body[pos]  # str8 name
    avatar_length = struct.unpack_from("<H", body, pos)[0]
    pos += 2 + (0 if avatar_length == 0xFFFF else avatar_length)
    pos += 1 + 4  # role, level
    value = struct.unpack_from("<i", body, pos)[0]
    if pos + 4 + 1 + 1 + 4 != len(body):
        raise AssertionError("identity tail is malformed")
    return value


class TrophyBadgeStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-trophy-badge-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                mocked = patch.object(module, "DB", self.db)
                mocked.start()
                self.patches.append(mocked)
        self.uid = accounts.create("星数测试", level=5)
        self.other = accounts.create("Other", level=2)
        progression.conn()
        corf.conn()

    def tearDown(self):
        dbutil.close_cached()
        for mocked in reversed(self.patches):
            mocked.stop()
        self.temp.cleanup()

    def capture(self, c, number, *, grade=3, rarity=0, userid=None):
        userid = self.uid if userid is None else userid
        guid = number.to_bytes(16, "big")
        c.execute("INSERT OR IGNORE INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (userid, guid, "c_carp", 1000, 10, 10, 5,
                   json.dumps({"grade": grade}), "level_001_lake", 1700000000 + number))
        return playerrecords.record_capture(c, userid, guid, grade=grade, rarity=rarity)

    def test_badge_counts_every_trophy_grade_and_keeps_statistics_exclusive(self):
        playerrecords.conn()
        self.assertEqual(playerrecords.trophy_count(self.uid), 0)
        with dbutil.write_transaction(progression.conn()) as c:
            for number, grade, rarity in ((1, 3, 0), (2, 3, 2), (3, 4, 1),
                                          (4, 1, 2), (5, 2, 2), (6, None, 2)):
                self.assertTrue(self.capture(c, number, grade=grade, rarity=rarity))
            self.assertFalse(self.capture(c, 3, grade=4, rarity=1))
            self.capture(c, 7, grade=4, userid=self.other)
        self.assertEqual(playerrecords.trophy_count(self.uid), 3)
        self.assertEqual(playerrecords.trophy_count(self.other), 1)
        totals = playerrecords.profile(self.uid)["overall"]
        self.assertEqual((totals["trophy_count"], totals["super_count"],
                          totals["total_count"], totals["species_count"]), (2, 1, 6, 1))
        dbutil.close_cached()
        self.assertEqual(playerrecords.trophy_count(self.uid), 3)

    def test_transaction_count_sees_pending_award_without_committing_or_opening_connection(self):
        playerrecords.conn()
        c = progression.conn()
        with self.assertRaisesRegex(RuntimeError, "abort catch"):
            with dbutil.write_transaction(c):
                self.capture(c, 1, grade=4)
                with patch.object(playerrecords, "conn", side_effect=AssertionError("second connection")):
                    self.assertEqual(playerrecords.trophy_count(self.uid, connection=c), 1)
                self.assertTrue(c.in_transaction)
                with closing(sqlite3.connect(self.db)) as observer:
                    self.assertEqual(observer.execute("SELECT COUNT(*) FROM catch_history").fetchone()[0], 0)
                raise RuntimeError("abort catch")
        self.assertEqual(playerrecords.trophy_count(self.uid), 0)
        with self.assertRaises(ValueError):
            playerrecords.trophy_count(self.uid, connection=c)

    def test_legacy_keepnet_migration_recovers_stars_once_and_survives_sale(self):
        with corf.conn() as c:
            for number, grade in ((1, 3), (2, 4), (3, 2)):
                for table in ("corf", "catch_pending"):
                    c.execute(f"INSERT INTO {table}(userid,guid,system_id,weight_g,length_m,"
                              "fish_size,place,caught_at) VALUES(?,?,?,?,?,?,?,?)",
                              (self.uid, number.to_bytes(16, "big"), "c_carp", 1000,
                               .3, grade, "level_001_lake", 1700000000 + number))
        self.assertEqual(playerrecords.trophy_count(self.uid), 2)
        with corf.conn() as c:
            c.execute("DELETE FROM corf")
            c.execute("DELETE FROM catch_pending")
        self.assertEqual(playerrecords.migrate(), 0)
        dbutil.close_cached()
        self.assertEqual(playerrecords.trophy_count(self.uid), 2)

    def test_public_identity_uses_same_badge_and_statistics_stay_separate(self):
        playerrecords.conn()
        with dbutil.write_transaction(progression.conn()) as c:
            self.capture(c, 1, grade=3)
            self.capture(c, 2, grade=4)
            self.capture(c, 3, grade=2, rarity=2)
        request = b"\x01\x00\x0d" + struct.pack("<i", self.uid) + b"\x00"
        self.assertEqual(identity_badge(protocol.identity_reply(request)),
                         playerrecords.trophy_count(self.uid))
        stats = protocol.statistics_object(playerrecords.profile(self.uid))["fields"]
        self.assertEqual((stats["leklbplmgkj"], stats["iidphfokfdd"]), (1, 1))


class TrophyBadgeProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()

    def profiles(self):
        yield self.templates.get("3/1")
        yield self.templates.get_full("3/1")
        for cmd in ("1/14", "1/17"):
            from rf4server.tutorial import entry_profile_span
            entry = self.templates.get_full(cmd)
            start, end = entry_profile_span(entry)
            yield entry[start:end]

    def test_trophies_patch_only_native_badge_and_preserve_long_strings_and_flags(self):
        for source in self.profiles():
            before = build_profile(source, 987654, "上星上蓝" * 15, 20,
                                   balance=12345678, gold=876,
                                   exp_total=2**40, exp_in_level=123, exp_to_next=456)
            for name in ("jpjpjellifi", "pglnncllkih"):
                start, end, _ = profile_fields(before)[name]
                url = ("https://example.invalid/" + "头像" * 150).encode("utf-8")
                before = before[:start] + struct.pack("<H", len(url)) + url + before[end:]
            start, end, _ = profile_fields(before)["hgaijieklek"]
            before = before[:start] + struct.pack("<H", 0x8191) + before[end:]
            userid, nickname, level = old_profile_fields(before)
            for trophies in (0, 7, (1 << 31) - 1):
                after = build_profile(before, userid, nickname, level, trophies=trophies)
                original, changed = profile_fields(before), profile_fields(after)
                for name, (_, _, data) in changed.items():
                    with self.subTest(length=len(source), trophies=trophies, field=name):
                        if name == "kgpgemhhiik":
                            self.assertEqual(struct.unpack("<i", data)[0], trophies)
                        elif name == "hgaijieklek":
                            self.assertEqual(struct.unpack("<H", data)[0], 0x819B)
                        else:
                            self.assertEqual(data, original[name][2])

    def test_omitted_trophies_preserve_value_and_invalid_counts_are_rejected(self):
        source = self.templates.get("3/1")
        seeded = build_profile(source, 1, "badge", 2, trophies=91)
        kept = build_profile(seeded, 2, "另一个昵称", 3)
        self.assertEqual(struct.unpack("<i", profile_fields(kept)["kgpgemhhiik"][2])[0], 91)
        for count in (-1, 1 << 31, True, 1.5, "12"):
            with self.subTest(count=count), self.assertRaises(ValueError):
                build_profile(source, 1, "badge", 2, trophies=count)


if __name__ == "__main__":
    unittest.main()
