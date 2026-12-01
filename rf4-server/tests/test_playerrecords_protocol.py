"""Independent personal-profile wire checks, using disposable account saves."""
import importlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import playerrecords
from rf4server.handlers import Handlers, PlayerSession
from rf4state import accounts, corf, dbutil, playerrecords as state, progression, trophytables


# Fixed client serializer order, deliberately independent of dto_layouts.json
# and dtomodel. Strings consume UTF-8 byte lengths; avatar alone uses str16.
SCHEMAS = {
    2002: (
        ("userid", "i"), ("name", "str8"), ("avatar", "str16"),
        ("role", "B"), ("level", "i"), ("trophies", "i"),
        ("online", "bool"), ("region", "B"), ("qualification", "i")),
    2003: (
        ("userid", "i"), ("activity", "value"), ("statistics", "value"),
        ("mffkgngcfgb", "value"), ("cejlkcaplkh", "value"),
        ("fmpbnollnmf", "value"), ("dkbcoaojndk", "value"),
        ("njbceopennj", "value"), ("message", "str8"), ("kiflcpfmehe", "value")),
    322: (
        ("dijnfpacgko", "i"), ("idlonejkjfo", "i"), ("kcffmbgklni", "i"),
        ("hdknlnmaibo", "i"), ("bmddmjhnpgc", "value"),
        ("bnmkchknemg", "i"), ("okkmgclnoeb", "i"), ("aiihoeiebnc", "i")),
    321: (
        ("total_count", "i"), ("trophy_count", "i"), ("super_count", "i"),
        ("lost_count", "i"), ("species_count", "i"), ("total_weight_kg", "f"),
        ("species", "value"), ("best_weight", "value"), ("special_record_1", "value"),
        ("special_record_2", "value"), ("special_record_3", "value"),
        ("special_total", "q"), ("best_xp", "value"), ("best_xp_value", "q"),
        ("float", "value"), ("spin", "value"), ("bottom", "value"),
        ("collection_125", "value"), ("collection_126", "value"),
        ("food", "value"), ("collection_128", "value"),
        ("by_bait", "value"), ("unknown_count", "i")),
    320: (
        ("species", "str8"), ("grade", "B"), ("weight_g", "i"),
        ("length_m", "f"), ("xp", "q"), ("bait_class", "B"),
        ("bait", "str8"), ("place", "str8"), ("caught_filetime", "q"),
        ("total_count", "i"), ("trophy_count", "i"), ("super_count", "i"),
        ("unknown_count", "i"), ("unknown_text", "str8"), ("unknown_enum", "B")),
    319: (("bait_class", "B"), ("bait", "str8"),
          ("unknown_text", "str8"), ("total_count", "i")),
    318: (("name", "str8"), ("count", "i")),
    317: (("rig_type", "B"), ("total_count", "i"),
          ("trophy_count", "i"), ("super_count", "i")),
    316: (("rod_type", "B"), ("total_count", "i"),
          ("trophy_count", "i"), ("super_count", "i")),
    323: (("place", "str8"), ("fish", "value")),
    5010: (("qualification", "B"), ("stage", "i"), ("awarded_filetime", "q")),
    2015: (("position", "i"), ("flags", "B"), ("guid", "16s"),
           ("parent", "guid"), ("container", "B"), ("definition", "i"),
           ("condition1", "f"), ("condition2", "f"), ("version", "q"),
           ("awarded_filetime", "q"), ("kind", "i"), ("extra1", "value"),
           ("extra2", "value"), ("count", "i"), ("item_flags", "H")),
}


class WireReader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, count):
        end = self.pos + count
        if end > len(self.data):
            raise AssertionError(f"truncated wire value at {self.pos}, needs {count} bytes")
        result = self.data[self.pos:end]
        self.pos = end
        return result

    def number(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))[0]

    def field(self, kind):
        if kind == "value":
            return self.value()
        if kind == "guid":
            return self.take(16) if self.field("bool") else None
        if kind in ("str8", "str16"):
            count = self.number("B" if kind == "str8" else "H")
            if count == (255 if kind == "str8" else 65535):
                return None
            return self.take(count).decode("utf-8")
        if kind == "bool":
            value = self.number("B")
            if value not in (0, 1):
                raise AssertionError("boolean field is not 0 or 1")
            return bool(value)
        return self.number(kind)

    def value(self):
        mark = self.number("B")
        if mark == 0:
            return None
        if mark == 3:
            alias = self.take(self.number("B")).decode("ascii")
            return {"alias": alias, "items": [self.value() for _ in range(self.number("H"))]}
        if mark != 1:
            raise AssertionError(f"unexpected object marker {mark:#x}")
        tid = self.number("I")
        if tid not in SCHEMAS:
            raise AssertionError(f"unexpected personal-profile object type {tid}")
        return {"type": tid, **{name: self.field(kind) for name, kind in SCHEMAS[tid]}}

    def finish(self):
        if self.pos != len(self.data):
            raise AssertionError(f"{len(self.data) - self.pos} unconsumed response bytes")


def decode_reply(payload, *, blob):
    reader = WireReader(payload)
    if blob:
        if reader.number("B") != 8:
            raise AssertionError("profile/identity response must be a Phoenix blob")
        body = reader.take(reader.number("I"))
        reader.finish()
        reader = WireReader(body)
    result = reader.value()
    reader.finish()
    return result


class PlayerRecordsProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-personal-profile-wire-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                mocked = patch.object(module, "DB", self.db)
                mocked.start()
                self.patches.append(mocked)
        self.uid = accounts.create("本地玩家 River", level=17)
        self.other = accounts.create("Other angler", level=9)
        state.conn()
        self.sequence = 0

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
    def request(userid, *, prefixed=False, tail=0):
        value = b"\x01\x00\x0d" + struct.pack("<i", userid) + bytes((tail,))
        return (b"\x03\x03\x35\x32\x34" if prefixed else b"") + value

    def catch(self, *, userid=None, species="c_carp", weight=1000, xp=123,
              at=1700000001.125, grade=3, rarity=0, bait="worm_01", method="float",
              place="level_003_viiveri_lake", length=.35):
        self.sequence += 1
        guid = self.sequence.to_bytes(16, "big")
        userid = self.uid if userid is None else userid
        details = json.dumps({"grade": grade, "fishing_method": method})
        with dbutil.write_transaction(progression.conn()) as c:
            c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (userid, guid, species, weight, xp, xp, 17, details, place, int(at)))
            state.record_capture(c, userid, guid, length_m=length, grade=grade,
                                 rarity=rarity, bait=bait, place=place, caught_at=at)
        return guid

    def profile(self, userid=None):
        return decode_reply(playerrecords.profile_reply(
            self.request(self.uid if userid is None else userid)), blob=True)

    def statistics(self, userid=None):
        return decode_reply(playerrecords.statistics_reply(
            self.uid if userid is None else userid), blob=False)

    def identity(self, userid=None):
        return decode_reply(playerrecords.identity_reply(
            self.request(self.uid if userid is None else userid)), blob=True)

    def test_empty_profile_has_real_zero_statistics_and_named_empty_arrays(self):
        profile = self.profile()
        self.assertEqual((profile["type"], profile["userid"]), (2003, self.uid))
        # 322.idlonejkjfo 是奖励卡片开关（客户端 >15 才建奖励卡），与 307
        # 的 build_profile 同源，最低 16；其余字段空账号保持 0/None。
        expected_activity = {"type": 322,
                             **{name: None if kind == "value" else 0
                                for name, kind in SCHEMAS[322]}}
        expected_activity["idlonejkjfo"] = 16
        self.assertEqual(profile["activity"], expected_activity)
        for name, alias in (("mffkgngcfgb", "186"), ("cejlkcaplkh", "311"),
                            ("fmpbnollnmf", "185"), ("dkbcoaojndk", "132"),
                            ("njbceopennj", "207"), ("kiflcpfmehe", "364")):
            self.assertEqual(profile[name], {"alias": alias, "items": []})
        self.assertIsNone(profile["message"])
        stats = profile["statistics"]
        self.assertEqual(stats, self.statistics())
        for key in ("total_count", "trophy_count", "super_count", "lost_count",
                    "species_count", "total_weight_kg", "best_xp_value", "unknown_count"):
            self.assertEqual(stats[key], 0)
        for key, alias in (("species", "129"), ("collection_125", "125"),
                           ("collection_126", "126"), ("collection_128", "128"),
                           ("by_bait", "128"), ("food", "127")):
            self.assertEqual(stats[key], {"alias": alias, "items": []})
        for key in ("best_weight", "best_xp", "float", "spin", "bottom",
                    "special_record_1", "special_record_2", "special_record_3"):
            self.assertIsNone(stats[key])

    def test_statistics_use_history_counts_best_catches_and_int64_experience(self):
        self.catch(weight=1000, grade=3, xp=123, method="float")
        self.catch(species="c.carp", weight=5000, grade=4, xp=456, method="spin",
                   at=1700000002.125, length=.75)
        self.catch(species="n.pike", weight=3000, grade=2, xp=9_000_000_000,
                   method="bottom", bait="profile-test-bait")
        self.catch(species="atlantic_salmon", weight=500, grade=1, xp=0, method="sea")
        stats = self.profile()["statistics"]
        self.assertEqual(stats, self.statistics())
        self.assertEqual((stats["total_count"], stats["trophy_count"],
                          stats["super_count"], stats["species_count"]), (4, 1, 1, 3))
        self.assertAlmostEqual(stats["total_weight_kg"], 9.5)
        rows = {row["species"]: row for row in stats["species"]["items"]}
        self.assertEqual(set(rows), {"c.carp", "n.pike", "atlantic_salmon"})
        carp = rows["c.carp"]
        self.assertEqual((carp["total_count"], carp["trophy_count"], carp["super_count"]), (2, 1, 1))
        self.assertEqual((carp["weight_g"], carp["grade"], carp["xp"]), (5000, 4, 456))
        self.assertAlmostEqual(carp["length_m"], .75)
        self.assertEqual(carp["place"], "level_003_viiveri_lake")
        self.assertEqual(carp["caught_filetime"], 133_444_736_021_250_000)
        self.assertEqual(stats["best_weight"]["weight_g"], 5000)
        self.assertEqual(stats["best_xp"]["species"], "n.pike")
        self.assertEqual(stats["best_xp"]["xp"], 9_000_000_000)
        self.assertEqual(stats["best_xp_value"], 9_000_000_000)
        self.assertEqual([stats[key]["weight_g"] for key in ("float", "spin", "bottom")],
                         [1000, 5000, 3000])
        self.assertEqual({r["bait"]: r["total_count"] for r in stats["by_bait"]["items"]},
                         {"profile-test-bait": 1, "worm_01": 3})

    def test_requested_account_isolation_and_refresh_without_relogin(self):
        self.catch(weight=1100)
        self.catch(userid=self.other, species="perch", weight=99000, xp=777777, grade=4)
        first = self.profile()
        other = self.profile(self.other)
        self.assertEqual((first["userid"], other["userid"]), (self.uid, self.other))
        self.assertEqual(first["statistics"]["best_weight"]["species"], "c.carp")
        self.assertEqual(other["statistics"]["best_weight"]["species"], "perch")
        self.catch(species="burbot", weight=2200, grade=2)
        self.assertEqual(self.profile()["statistics"]["total_count"], 2)
        self.assertEqual(self.statistics()["total_count"], 2)
        self.assertEqual(self.statistics(self.other)["total_count"], 1)
        self.assertEqual(self.identity()["trophies"], 1)
        self.assertEqual(self.identity(self.other)["trophies"], 1)

    def test_trophy_page_uses_saved_map_and_refreshes_to_blue_grade(self):
        catalogue = {"level_003_viiveri_lake": ("c.carp", "perch"),
                     "level_001_lake": ("c.carp", "perch")}
        with patch.object(trophytables, "definitions", return_value=catalogue):
            self.catch(weight=5000, grade=3)
            self.catch(species="perch", grade=2, rarity=2)
            self.catch(userid=self.other, species="perch", grade=4)
            first = self.profile()["dkbcoaojndk"]
            self.assertEqual(first["alias"], "132")
            self.assertEqual(len(first["items"]), 1)
            lake = first["items"][0]
            self.assertEqual((lake["type"], lake["place"]), (323, "level_003_viiveri_lake"))
            self.assertEqual(lake["fish"]["alias"], "129")
            self.assertEqual(len(lake["fish"]["items"]), 1)
            self.assertEqual(lake["fish"]["items"][0]["grade"], 3)
            self.catch(weight=4000, grade=4)
            self.catch(weight=9000, grade=3, place="level_001_lake")
            dbutil.close_cached()
            tables = {t["place"]: t["fish"]["items"]
                      for t in self.profile()["dkbcoaojndk"]["items"]}
            blue = tables["level_003_viiveri_lake"][0]
            self.assertEqual((blue["species"], blue["grade"], blue["weight_g"]),
                             ("c.carp", 4, 4000))
            self.assertEqual((blue["trophy_count"], blue["super_count"]), (1, 1))
            self.assertEqual(tables["level_001_lake"][0]["weight_g"], 9000)

    def test_identity_str16_avatar_public_fields_and_online_session_status(self):
        secrets = ("private-password-hash", "private-login-token", "private-steam-id")
        with accounts.conn() as c:
            c.execute("UPDATE accounts SET password_hash=?,logintoken=?,steam_id=?,"
                      "money=987654321,gold=123456789,exp=7654321 WHERE userid=?",
                      (*secrets, self.uid))
        self.catch(grade=3)
        self.catch(grade=4)
        payload = playerrecords.identity_reply(self.request(self.uid))
        expected = {"type": 2002, "userid": self.uid, "name": "本地玩家 River",
                    "avatar": None, "role": 0, "level": 17, "trophies": 2,
                    "online": False, "region": 0, "qualification": 0}
        self.assertEqual(decode_reply(payload, blob=True), expected)
        name_bytes = expected["name"].encode("utf-8")
        avatar_offset = 5 + 5 + 4 + 1 + len(name_bytes)
        self.assertEqual(payload[avatar_offset:avatar_offset + 2], b"\xff\xff")
        for secret in secrets:
            self.assertNotIn(secret.encode(), payload)
        progression.session_open(self.uid, "profile-session", now=1700000010)
        self.assertTrue(self.identity()["online"])
        self.assertFalse(self.identity(self.other)["online"])
        progression.session_close(self.uid, "profile-session", now=1700000011)
        self.assertFalse(self.identity()["online"])

    def test_completed_trophy_table_returns_stable_native_award_in_profile(self):
        catalogue = {"level_003_viiveri_lake": ("c.carp", "perch")}
        with patch.object(trophytables, "definitions", return_value=catalogue):
            self.catch(grade=3, at=1700000001.125)
            self.assertEqual(self.profile()["fmpbnollnmf"]["items"], [])
            self.catch(species="perch", grade=4, at=1700000020)
            awards = self.profile()["fmpbnollnmf"]
            self.assertEqual(awards["alias"], "185")
            self.assertEqual({award["definition"] for award in awards["items"]},
                             {14904, 15754})
            award = next(award for award in awards["items"] if award["definition"] == 15754)
            self.assertEqual((award["type"], award["definition"], award["flags"]),
                             (2015, 15754, 0))
            self.assertEqual(award["awarded_filetime"], 133444736200000000)
            self.assertEqual(self.profile(self.other)["fmpbnollnmf"]["items"], [])
            dbutil.close_cached()
            self.assertEqual(self.profile()["fmpbnollnmf"], awards)

    def test_unknown_user_and_malformed_requests_raise_rpc_errors(self):
        missing = self.other + 100
        for reply in (playerrecords.profile_reply, playerrecords.identity_reply):
            with self.subTest(reply=reply.__name__, case="unknown"), self.assertRaises(RpcError):
                reply(self.request(missing))
            valid = self.request(self.uid)
            malformed = (b"", b"\x00\x00\x00", valid[:-1], valid + b"\x00",
                         b"\x02" + valid[1:], b"\x01\x01" + valid[2:],
                         valid[:2] + b"\x11" + valid[3:], valid[:-1] + b"\x02",
                         self.request(0), self.request(-1), px.REQUEST_PREFIX + b"\x00")
            for request in malformed:
                with self.subTest(reply=reply.__name__, request=request.hex()), self.assertRaises(RpcError):
                    reply(request)
        with self.assertRaises(RpcError):
            playerrecords.statistics_reply(missing)

    def test_native_int32_marker_resolves_target_account_and_rejects_signed_overflow(self):
        # Native 24/19 @604b60 boxes Int32; @a899b9 emits literal marker 0x10.
        args = px.REQUEST_PREFIX + b"\x01\x00\x10" + struct.pack("<i", self.other) + b"\x01"
        for reply in (playerrecords.profile_reply, playerrecords.identity_reply):
            value = decode_reply(reply(args), blob=True)
            self.assertEqual(value["userid"], self.other)
            for raw in (b"\x00" * 4, b"\xff" * 4, b"\x00\x00\x00\x80"):
                with self.subTest(reply=reply.__name__, raw=raw), self.assertRaises(RpcError):
                    reply(b"\x01\x00\x10" + raw + b"\x01")

    def test_prefixed_requests_and_both_valid_tail_values(self):
        for reply in (playerrecords.profile_reply, playerrecords.identity_reply):
            expected = decode_reply(reply(self.request(self.uid)), blob=True)
            for prefixed in (False, True):
                for tail in (0, 1):
                    with self.subTest(reply=reply.__name__, prefixed=prefixed, tail=tail):
                        self.assertEqual(decode_reply(reply(self.request(
                            self.uid, prefixed=prefixed, tail=tail)), blob=True), expected)

    def test_three_rpc_routes_return_local_records_without_using_templates(self):
        self.catch(weight=1200)
        self.catch(userid=self.other, species="perch", weight=5600, grade=2)
        template = Mock()
        template.get.side_effect = AssertionError("personal records must not replay official templates")
        handler = Handlers(template)
        session = PlayerSession("profile-route", self.uid, "stale cached name", 1)
        profile = decode_reply(handler.handle("24/18", self.request(self.other, prefixed=True), session), blob=True)
        identity = decode_reply(handler.handle("24/19", self.request(self.other, prefixed=True), session), blob=True)
        stats = decode_reply(handler.handle("3/2", px.REQUEST_PREFIX + b"\x00\x00\x00", session), blob=False)
        self.assertEqual((profile["userid"], identity["userid"]), (self.other, self.other))
        self.assertEqual(identity["name"], "Other angler")
        self.assertEqual(identity["level"], 9)
        self.assertEqual(profile["statistics"]["best_weight"]["weight_g"], 5600)
        self.assertEqual(stats["best_weight"]["weight_g"], 1200)
        template.get.assert_not_called()

    def test_unknown_legacy_fields_encode_zero_sentinels_without_sample_fish(self):
        with state.conn() as c:
            c.execute("INSERT INTO catch_history(userid,guid,species,weight_g,source) "
                      "VALUES(?,?,?,?,?)", (self.uid, b"\x01" * 16, "perch", 800, "legacy_keepnet"))
        stats = self.statistics()
        self.assertEqual((stats["total_count"], stats["species_count"]), (1, 1))
        record = stats["best_weight"]
        self.assertEqual((record["species"], record["weight_g"]), ("perch", 800))
        for key in ("grade", "xp", "caught_filetime", "unknown_enum", "length_m"):
            self.assertEqual(record[key], 0)
        self.assertIsNone(record["place"])
        self.assertIsNone(record["bait"])
        self.assertIsNone(stats["best_xp"])


if __name__ == "__main__":
    unittest.main()
