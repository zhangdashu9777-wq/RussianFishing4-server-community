"""Native competition requests must return a real lobby or an RPC error."""
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4proto import phoenix as px
from rf4proto.wire import RpcError
from rf4server import competitions, dtomodel, items
from rf4server.handlers import Handlers
from rf4state import accounts, competitions as state, dbutil


def native_meta(**overrides):
    fields = {"kdihicjpggi": "本地免费比赛", "dhaenhabecc": "level_001_lake",
              "cddnjehkknm": "GL", "nlgdmdafmpj": 1, "ecdgbohiooi": 1,
              "celfaalpngg": 10, "hboieaoebjn": 1, "acmpcmegfjj": 100,
              "focbbngicfc": 0, "pkicepplhca": 2, "fganmgjlifl": 0,
              "dhmdgifbcme": 0, "kmhbdgfcbfd": 0, "nkebgeoajep": 0}
    fields.update(overrides)
    return {"type": 1, "fields": fields}


def create_request(password="", **overrides):
    return px.encode_args([dtomodel.encode_value(items.layouts(), native_meta(**overrides)),
                           px.enc_string(password)])


def filter_request(**overrides):
    body = bytearray(px.enc_object(2, b""))
    for field in items.layouts().get(2)["fields"]:
        key = field["name"]
        value = overrides.get(key)
        if field["kind"] == "str32":
            body.extend(px.enc_str32(value))
        elif field["kind"] == "val":
            body.extend(px.i32(value or 0))
        elif value is None:
            body.append(0)
        else:
            alias = competitions.FILTER_ENUMS[key][0]
            body.extend(b"\x07" + px.enc_str8(alias) + px.u16(len(value)))
            body.extend(struct.pack("<" + "i" * len(value), *value))
    return px.encode_args([bytes(body)])


class CompetitionProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = patch.object(accounts, "DB", str(Path(self.temp.name) / "accounts.db"))
        self.db.start()
        self.owner = accounts.create("比赛创建者", level=20)
        self.other = accounts.create("其他玩家", level=20)
        self.handler = Handlers.__new__(Handlers)
        self.handler.stats = {}
        self.handler._maintain_tours = Mock()
        self.handler.tpl = Mock()
        self.handler.tpl.get.side_effect = AssertionError("competition must not replay templates")
        self.session = Mock(userid=self.owner, rpc_request_id="session:1")

    def tearDown(self):
        dbutil.close_cached()
        self.db.stop()
        self.temp.cleanup()

    def read(self, data):
        _, result, end = dtomodel.decode_value(items.layouts(), data)
        self.assertEqual(end, len(data))
        return result

    def test_native_creation_parameters_ignore_untrusted_owner_state_and_members(self):
        request = create_request(nmimkghpoig=self.other, fopghcfbnnb=3,
                                 cahhdnicmbn="injected-id", koadaccifnb=9999,
                                 opllepjpnnk=9999, mldegklibie=500)
        values = competitions.parse_args(request)
        params = competitions.create_parameters(values[0][1], values[1][1])
        self.assertEqual(params["name"], "本地免费比赛")
        for key in ("nmimkghpoig", "fopghcfbnnb", "cahhdnicmbn", "koadaccifnb",
                    "opllepjpnnk", "mldegklibie", "ciakccpnncd"):
            self.assertNotIn(key, params["fields"])

    def test_request_decoder_rejects_truncation_wrong_object_and_trailing_bytes(self):
        request = create_request()
        for bad in (request[:-1], request + b"\x00", b"\x01\x00\x01\xff\xff\xff\xff\x00",
                    request[:10], b"\x09\x00\x00", b"\x00\x01\x00"):
            with self.subTest(bad=bad[:10]), self.assertRaises((ValueError, dtomodel.DecodeError)):
                competitions.parse_args(bad)

    def test_fee_password_invalid_map_and_level_ranges_are_rejected(self):
        for overrides in ({"focbbngicfc": 100}, {"focbbngicfc": -1},
                          {"dhaenhabecc": "unknown"}, {"dplgljpgnhb": True},
                          {"hboieaoebjn": 20, "acmpcmegfjj": 10},
                          {"kdihicjpggi": "a" * 33}):
            values = competitions.parse_args(create_request(**overrides))
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                competitions.create_parameters(values[0][1], values[1][1])
        self.assertIsNone(state.current(self.owner))

    def test_handler_creates_lists_restores_and_cancels_native_lobby(self):
        response = self.handler.handle("6/4", px.REQUEST_PREFIX + create_request(), self.session)
        created = self.read(response)
        fields = created["fields"]
        self.assertEqual(created["type"], 1)
        self.assertEqual(fields["nmimkghpoig"], self.owner)
        self.assertEqual(fields["fopghcfbnnb"], 1)
        members = fields["ciakccpnncd"]
        self.assertEqual(members["name"], "5")
        self.assertEqual(members["items"][0]["fields"]["jfflfjglkhc"], self.owner)
        self.assertEqual(members["items"][0]["fields"]["emegkdcimkp"], 1)
        self.assertEqual(self.handler.handle("6/4", create_request(), self.session), response)
        dbutil.close_cached()
        self.assertEqual(self.handler.handle("6/2", b"\x00\x00\x00", self.session), response)
        results = self.read(self.handler.handle("6/3", b"", self.session))
        self.assertEqual(results["type"], 4)
        members = results["fields"]["cpmeihcedob"]
        self.assertEqual(members["name"], "8")
        member = members["items"][0]
        self.assertEqual(member["type"], 6)
        self.assertEqual(member["fields"]["jfflfjglkhc"], self.owner)
        self.assertEqual(member["fields"]["imppoolkenn"]["fields"]["peipahjmida"],
                         {"name": "9", "items": []})
        filters = dtomodel.encode_value(items.layouts(), {"type": 2, "fields": {}})
        listed = self.read(self.handler.handle("6/1", px.encode_args([filters]), self.session))
        self.assertEqual(listed["name"], "3")
        self.assertEqual(listed["items"][0]["fields"]["cahhdnicmbn"], fields["cahhdnicmbn"])
        self.session.rpc_request_id = "session:2"
        self.assertEqual(self.handler.handle("6/8", b"\x00\x00\x00", self.session), b"\x0e")
        self.assertEqual(self.handler.handle("6/2", b"", self.session), b"\x00")

    def test_create_any_waterbody_lobby_through_current_and_list(self):
        for place, selection in (("", None), (None, {"strings": []}),
                                 ("level_001_lake", {"strings": []})):
            with self.subTest(place=place):
                self.session.rpc_request_id = "create-" + str(place)
                request = create_request(dhaenhabecc=place, poenepaeehe=selection,
                                         pkicepplhca=5, celfaalpngg=4, acmpcmegfjj=80)
                created = self.handler.handle("6/4", px.REQUEST_PREFIX + request, self.session)
                self.assertEqual(self.read(created)["fields"]["dhaenhabecc"], place or "")
                self.assertEqual(self.handler.handle("6/2", b"", self.session), created)
                listed = self.read(self.handler.handle("6/1", filter_request(), self.session))
                self.assertEqual(listed["items"][0]["fields"]["cahhdnicmbn"],
                                 self.read(created)["fields"]["cahhdnicmbn"])
                self.session.rpc_request_id = "leave-" + str(place)
                self.handler.handle("6/8", b"", self.session)

    def test_invalid_handler_request_is_error_and_valid_retry_succeeds(self):
        for request in (create_request(focbbngicfc=100), create_request(password="secret"),
                        create_request(nlgdmdafmpj=0), create_request(ecdgbohiooi=5),
                        create_request(dhmdgifbcme=36), create_request()[:-1],
                        create_request(poenepaeehe={"strings": ["nonexistent_fish"]})):
            with self.subTest(request=request[:10]), self.assertRaises(RpcError):
                self.handler.handle("6/4", request, self.session)
        self.assertIsNone(state.current(self.owner))
        self.assertEqual(self.read(self.handler.handle("6/4", create_request(), self.session))["type"], 1)

    def test_response_encoding_failure_rolls_back_lobby_and_request_ledger(self):
        # Fail only response preparation, after native request decoding succeeds.
        with patch.object(competitions, "definition", side_effect=ValueError("encode failed")):
            with self.assertRaises(RpcError):
                self.handler.handle("6/4", create_request(), self.session)
        self.assertIsNone(state.current(self.owner))
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM competition_create_requests").fetchone()[0], 0)
        self.assertEqual(self.read(self.handler.handle("6/4", create_request(), self.session))["type"], 1)

    def test_unsupported_competition_actions_return_explicit_error(self):
        for cmd in ("6/5", "6/6", "6/7", "6/9", "6/10", "6/11", "6/12", "6/13", "6/14"):
            with self.subTest(cmd=cmd), self.assertRaises(RpcError):
                self.handler.handle(cmd, b"", self.session)

    def test_native_nonempty_enum_filters_select_lobbies_and_reject_invalid_alias(self):
        self.handler.handle("6/4", create_request(), self.session)
        for fields, count in (({}, 1), ({"amhbkaohlmp": [1], "mpgoibheelo": [2],
                                      "dahgacbnjki": [1], "jkkdjaofgbm": [0]}, 1),
                              ({"jkkdjaofgbm": [100]}, 1), ({"jkkdjaofgbm": [1]}, 0),
                              ({"amhbkaohlmp": [2]}, 0), ({"mpgoibheelo": [1]}, 0),
                              ({"dahgacbnjki": [2]}, 0), ({"kdihicjpggi": "不存在"}, 0),
                              ({"bocobfhdpba": "level_001_lake"}, 1)):
            with self.subTest(fields=fields):
                result = self.read(self.handler.handle("6/1", filter_request(**fields), self.session))
                self.assertEqual(len(result["items"]), count)
        malformed = filter_request(amhbkaohlmp=[1]).replace(b"261", b"262")
        with self.assertRaises(RpcError):
            self.handler.handle("6/1", malformed, self.session)
        with self.assertRaises(RpcError):
            self.handler.handle("6/1", filter_request(jkkdjaofgbm=[3]), self.session)

    def test_win_condition_requires_its_native_fish_selection_shape(self):
        for condition in (1, 4, 7, 10):
            with self.subTest(condition=condition):
                values = competitions.parse_args(create_request(
                    pkicepplhca=condition, poenepaeehe={"strings": ["n_pike"]}))
                params = competitions.create_parameters(values[0][1], values[1][1])
                self.assertEqual(params["fields"]["poenepaeehe"], {"strings": ["n.pike"]})
        for condition in (2, 5, 6, 8, 11):
            with self.subTest(condition=condition):
                values = competitions.parse_args(create_request(pkicepplhca=condition))
                params = competitions.create_parameters(values[0][1], values[1][1])
                self.assertNotIn("poenepaeehe", params["fields"])
        selected = {"strings": ["perch", "carp", "n.pike"]}
        values = competitions.parse_args(create_request(pkicepplhca=3, poenepaeehe=selected))
        self.assertEqual(competitions.create_parameters(values[0][1], values[1][1])["fields"]["poenepaeehe"], selected)

    def test_wrong_condition_fish_counts_never_create_a_lobby(self):
        cases = [(condition, None) for condition in (1, 4, 7, 10)]
        cases += [(condition, ["perch"]) for condition in (2, 5, 6, 8, 11)]
        cases += [(3, None), (3, ["perch"]), (3, ["perch", "carp"]),
                  (3, ["perch", "perch", "carp"]), (1, ["perch", "carp"]),
                  (9, None), (9, ["perch", "carp"])]
        for condition, fishes in cases:
            request = create_request(pkicepplhca=condition,
                                     poenepaeehe={"strings": fishes} if fishes is not None else None)
            with self.subTest(condition=condition, fishes=fishes), self.assertRaises(RpcError):
                self.handler.handle("6/4", request, self.session)
        self.assertIsNone(state.current(self.owner))
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM competition_create_requests").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
