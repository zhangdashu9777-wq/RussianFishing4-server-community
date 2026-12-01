"""明星居民：命名放生、24/24 列表、14/4 鱼获字段、蓝冠替换。

协议依据（2026-11-16 反汇编）见 ``rf4server/namedfish.py`` 头部；
所有用例都用临时数据库，不碰真实账号库。
"""
import json
import struct
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rf4proto import phoenix as px
from rf4server import biterandom, dtomodel, namedfish
from rf4state import accounts, dbutil
from rf4state import namedfish as state


TEMPLATE = Path(__file__).resolve().parents[1] / "data" / "templates" / "full.json"


def catch_payload() -> bytes:
    data = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    return bytes.fromhex(data["templates"]["14/4"]["payload"])


def decode_catch(payload: bytes) -> tuple[dict, int, int]:
    layouts = dtomodel.Layouts()
    pos = payload.find(b"\x01" + struct.pack("<I", 25))
    kind, value, end = dtomodel.decode_value(layouts, payload, pos)
    return value["fields"], pos, end


class ParseTests(unittest.TestCase):
    def test_release_args(self):
        rod = b"R" * 16
        fish = b"F" * 16
        name = "老鲤".encode("utf-8")
        args = (bytes((3, 0)) + b"\x0c" + rod + b"\x0c" + fish
                + b"\x14" + bytes((len(name),)) + name + b"\x00")
        parsed = namedfish.parse_args(args)
        self.assertEqual(parsed["rod"], rod)
        self.assertEqual(parsed["fish"], fish)
        self.assertEqual(parsed["name"], "老鲤")

    def test_release_args_without_name(self):
        args = bytes((2, 0)) + b"\x0c" + b"R" * 16 + b"\x0c" + b"F" * 16 + b"\x00"
        parsed = namedfish.parse_args(args)
        self.assertEqual(parsed["fish"], b"F" * 16)
        self.assertIsNone(parsed["name"])

    def test_place_arg(self):
        args = b"\x01\x00\x14\x16" + b"level_003_viiveri_lake" + b"\x00"
        self.assertEqual(namedfish.parse_place_arg(args), "level_003_viiveri_lake")

    def test_name_validation(self):
        conf = state.rules()
        ok, _ = namedfish.validate_name("a" * (conf["name_min_length"] - 1))
        self.assertFalse(ok)
        ok, _ = namedfish.validate_name("a" * conf["name_max_length"])
        self.assertTrue(ok)
        self.assertTrue(namedfish.validate_name("")[0])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-namedfish-")
        self.patch = patch.object(accounts, "DB",
                                  str(Path(self.temp.name) / "accounts.db"))
        self.patch.start()
        state.reset_cache()
        self.uid = accounts.create("angler", level=20)

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.temp.cleanup()
        state.reset_cache()

    def make(self, **kwargs):
        data = dict(place="level_001_lake", system_id="c.carp", name="老鲤",
                    weight_g=20000, length_m=0.9, now=1_700_000_000)
        data.update(kwargs)
        return state.create(self.uid, data["place"], data["system_id"],
                            data["name"], data["weight_g"], data["length_m"],
                            bait_id="worm_01", owner_name="angler",
                            now=data["now"])

    def test_create_and_list(self):
        row = self.make()
        self.assertTrue(row["id"])
        rows = state.list_place("level_001_lake", now=1_700_000_000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "老鲤")
        self.assertEqual(rows[0]["weight_g"], 20000)

    def test_growth_over_time(self):
        self.make()
        later = 1_700_000_000 + 30 * 86400
        row = state.list_place("level_001_lake", now=later)[0]
        # 每日 +0.4%，30 天 = +12%（封顶 1.6 倍）
        self.assertAlmostEqual(row["weight_g"], round(20000 * 1.12), delta=2)
        self.assertGreater(row["length_m"], 0.9)
        # 封顶
        far = 1_700_000_000 + 3650 * 86400
        row = state.list_place("level_001_lake", now=far)[0]
        self.assertEqual(row["weight_g"], 32000)

    def test_history_and_deactivate(self):
        row = self.make()
        state.append_history(row["id"], {"id": 2, "catched": 1, "weight": 20.5,
                                         "length": 0.91, "baitID": "worm_01"},
                             released=True)
        again = state.get(row["id"])
        self.assertEqual(len(again["history"]), 1)
        self.assertEqual(again["caught_count"], 1)
        self.assertTrue(state.deactivate(row["id"]))
        self.assertEqual(state.list_place("level_001_lake", now=1_700_000_100), [])
        self.assertFalse(state.deactivate(row["id"]))

    def test_listing_json_structure(self):
        self.make()
        data = namedfish.listing_json("level_001_lake", now=1_700_000_000)
        self.assertTrue(data["success"])
        self.assertEqual(data["placeid"], "level_001_lake")
        self.assertEqual(len(data["namedfish"]), 1)
        item = data["namedfish"][0]
        # 英文 key 与混淆字段名两套都必须在
        self.assertTrue({"id", "name", "systemID", "history"} <= set(item))
        self.assertTrue({"cahhdnicmbn", "kdihicjpggi", "cemjmlpafmc",
                         "jfhjlnelijm"} <= set(item))

    def test_listing_payload_is_json(self):
        """24/24 必须是 JSON blob：2502 不在客户端 OpenTypeResolver 注册表里。

        Player.log 实测：发 typed 数组会报
        ``OpenTypeResolver.GetType not found: 2502`` 并断线。
        """
        self.make()
        # 强制 full 预设：真实规则文件可能被调试端点切成别的预设
        conf = dict(state.DEFAULT_RULES, listing_preset="full",
                    listing_history_userid=False)
        with patch.object(state, "rules", return_value=conf):
            payload = namedfish.listing_payload("level_001_lake",
                                                now=1_700_000_000)
        self.assertEqual(payload[0], px.T_BLOB)
        body = json.loads(payload[5:].decode("utf-8"))
        self.assertEqual(body["placeid"], "level_001_lake")
        self.assertEqual(len(body["namedfish"]), 1)
        item = body["namedfish"][0]
        # 英文 key 与混淆字段名两套同时给出，客户端读哪套都能命中
        self.assertEqual(item["id"], item["cahhdnicmbn"])
        self.assertEqual(item["name"], item["kdihicjpggi"])
        self.assertEqual(item["systemID"], item["cemjmlpafmc"])
        self.assertEqual(item["history"], item["jfhjlnelijm"])
        self.assertEqual(item["name"], "老鲤")
        self.assertEqual(item["systemID"], "c.carp")
        # 历史每条的 key 由运行时探针确认（bdffkgnamff.pejbciknlni）
        history = item["history"]
        self.assertEqual(len(history), 1)          # 不能为空（First() 会抛）
        entry = history[0]
        self.assertEqual(set(entry),
                         {"id", "catched", "weight", "length", "baitID"})
        self.assertIsInstance(entry["catched"], int)
        # Unix 秒（客户端会 *1000*10000 再挂到 1970 上）
        self.assertGreater(entry["catched"], 1_600_000_000)
        self.assertLess(entry["catched"], 2_000_000_000)
        self.assertEqual(entry["weight"], 20.0)     # 千克
        self.assertAlmostEqual(entry["length"], 0.9, places=3)

    def test_listing_history_blank_switch(self):
        """``listing_preset=blank`` 只发 [{}]，用来隔离字段解析问题。"""
        self.make()
        conf = dict(state.DEFAULT_RULES, listing_preset="blank")
        with patch.object(state, "rules", return_value=conf):
            payload = namedfish.listing_payload("level_001_lake",
                                                now=1_700_000_000)
        body = json.loads(payload[5:].decode("utf-8"))
        if body["namedfish"]:
            self.assertEqual(body["namedfish"][0]["history"], [{}])

    def test_listing_preset_drops_fields(self):
        """``listing_preset=no_catched`` 时不发 catched（二分用）。"""
        self.make()
        conf = dict(state.DEFAULT_RULES, listing_preset="no_catched")
        with patch.object(state, "rules", return_value=conf):
            payload = namedfish.listing_payload("level_001_lake",
                                                now=1_700_000_000)
        body = json.loads(payload[5:].decode("utf-8"))
        if body["namedfish"]:
            entry = body["namedfish"][0]["history"][0]
            self.assertEqual(set(entry),
                             {"id", "weight", "length", "baitID"})

    def test_listing_payload_empty(self):
        payload = namedfish.listing_payload("level_001_lake", now=1_700_000_000)
        self.assertEqual(payload[0], px.T_BLOB)
        body = json.loads(payload[5:].decode("utf-8"))
        self.assertEqual(body["namedfish"], [])


class CatchObjectTests(unittest.TestCase):
    """14/4 的鱼获对象（type 25）字段改写。"""

    def setUp(self):
        self.patch = patch.object(state, "rules",
                                  return_value=dict(state.DEFAULT_RULES))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_super_flag_only(self):
        cfg = {"catch_fish_size": 4, "species": "c.carp", "weight_g": 490,
               "length_m": 0.27}
        out = namedfish.rewrite_catch_object(catch_payload(), cfg)
        fields, pos, end = decode_catch(out)
        self.assertTrue(fields["hgaijieklek"] & namedfish.SUPER_TROPHY_FLAG)
        # 没名字时历史保持原样
        self.assertIsNone(fields["phoglfnffah"])
        self.assertIsNone(fields["jfhjlnelijm"])
        # 其它字段不变
        self.assertEqual(fields["gmafbfjkjpb"], "c.carp")

    def test_named_fish_fields(self):
        """默认只写名字；历史数组默认不下发（2501 不是 OpenType）。"""
        history_entry = {"id": 1, "catched": 1_700_000_000_000_000_000,
                         "weight": 20.5, "length": 0.92, "baitID": "worm_01"}
        cfg = {"catch_fish_size": 4, "species": "c.carp", "weight_g": 20500,
               "length_m": 0.92,
               "namedfish": {"id": "x", "name": "老鲤", "system_id": "c.carp",
                             "weight_g": 20500, "length_m": 0.92,
                             "history": [history_entry]}}
        out = namedfish.rewrite_catch_object(catch_payload(), cfg)
        fields, _pos, end = decode_catch(out)
        self.assertEqual(fields["phoglfnffah"], "老鲤")
        # Player.log 实测：下发 2501 会让客户端读包线程抛
        # OpenTypeResolver.GetType not found: 2501 并断线。
        self.assertIsNone(fields["jfhjlnelijm"])
        # 重编码后的对象仍能被完整解析，且只替换对象本身
        layouts = dtomodel.Layouts()
        _k, value, stop = dtomodel.decode_value(layouts, out, out.find(
            b"\x01" + struct.pack("<I", 25)))
        self.assertEqual(stop, end - (out.find(b"\x01" + struct.pack("<I", 25))
                                      - decode_catch(catch_payload())[1]))

    def test_history_array_shape_when_enabled(self):
        """``catch_history`` 打开时的数组结构（离线结构校验，勿上线）。"""
        entry = {"id": 1, "catched": 1_700_000_000_000_000_000,
                 "weight": 20.5, "length": 0.92, "baitID": "worm_01"}
        arr = namedfish.history_array([entry])
        self.assertEqual(arr["name"], "2501")
        self.assertEqual(len(arr["items"]), 1)
        item = arr["items"][0]["fields"]
        self.assertEqual(item["jfflfjglkhc"], 1)
        self.assertEqual(item["daknlhmlpbj"], 20500)
        self.assertEqual(item["ndmhgbbpoch"], "worm_01")
        self.assertAlmostEqual(item["hkgndoipdlc"], 0.92)
        # 读取器会拆箱这个 12 字节值类型，null 会抛 NRE
        self.assertIsNotNone(item["ffgojdlggan"])
        self.assertEqual(item["ffgojdlggan"]["type"], namedfish.HISTORY_STAMP_TYPE)

    def test_release_reply_is_type807_null_fields(self):
        reply = namedfish.release_reply()
        layouts = dtomodel.Layouts()
        _k, value, end = dtomodel.decode_value(layouts, reply)
        self.assertEqual(value["type"], 807)
        self.assertEqual(end, len(reply))
        self.assertTrue(all(v is None for k, v in value["fields"].items()
                            if k != "_off"))


class BiteReplacementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-namedbite-")
        self.patch = patch.object(accounts, "DB",
                                  str(Path(self.temp.name) / "accounts.db"))
        self.patch.start()
        state.reset_cache()
        self.uid = accounts.create("angler", level=20)
        state.create(self.uid, "level_001_lake", "c.carp", "老鲤",
                    20000, 0.9, now=1_700_000_000)

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.temp.cleanup()
        state.reset_cache()

    def cfg(self, tier):
        return {"tier": tier, "species": "c.carp", "weight_g": 25000,
                "length_m": 1.0, "fish_size": 4, "catch_fish_size": 4}

    def test_only_super_is_replaced(self):
        out = namedfish.apply_to_bite(self.cfg(biterandom.TIER_STAR),
                                      "level_001_lake", _Rng(0.0))
        self.assertNotIn("namedfish", out)

    def test_super_replaced_and_marked(self):
        with patch.object(state, "rules",
                          return_value={**state.DEFAULT_RULES,
                                        "bite_share_of_super": 1.0}):
            out = namedfish.apply_to_bite(self.cfg(biterandom.TIER_SUPER),
                                          "level_001_lake", _Rng(0.0))
        self.assertIn("namedfish", out)
        self.assertEqual(out["namedfish"]["name"], "老鲤")
        self.assertEqual(out["namedfish_id"], out["namedfish"]["id"])
        expected = state.list_place("level_001_lake")[0]["weight_g"]
        self.assertEqual(out["weight_g"], expected)
        self.assertEqual(out["catch_fish_size"], namedfish.CATCH_SUPER)


class FlowTests(unittest.TestCase):
    """完整链路：命名放生 → 24/24 可见 → 再捕获入户后消失。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-namedflow-")
        path = str(Path(self.temp.name) / "accounts.db")
        self.patch = patch.object(accounts, "DB", path)
        self.patch.start()
        from rf4state import corf
        # corf 有自己的随机 DB 常量，不 patch 会写进真实账号库。
        self.corf_patch = patch.object(corf, "DB", path)
        self.corf_patch.start()
        state.reset_cache()
        self.uid = accounts.create("angler", level=20)
        self.corf = corf
        self.handler = object.__new__(
            __import__("rf4server.handlers", fromlist=["Handlers"]).Handlers)

    def tearDown(self):
        dbutil.close_cached()
        self.patch.stop()
        self.corf_patch.stop()
        self.temp.cleanup()
        state.reset_cache()

    def remember(self, guid, *, namedfish_id=None, weight_g=20500):
        self.corf.remember_catch(
            self.uid, guid, "c.carp", weight_g, 0.92, 4,
            "level_001_lake", "worm_01", rarity=0, namedfish_id=namedfish_id)

    def release(self, rod, fish, name):
        text = name.encode("utf-8")
        args = (bytes((3, 0)) + b"\x0c" + rod + b"\x0c" + fish
                + b"\x14" + bytes((len(text),)) + text + b"\x00")
        return self.handler._release_fish(_Session(self.uid), args)

    def test_release_creates_and_keep_removes(self):
        rod = b"R" * 16
        fish = b"F" * 16
        self.remember(fish)
        reply = self.release(rod, fish, "老鲤")
        layouts = dtomodel.Layouts()
        _k, value, end = dtomodel.decode_value(layouts, reply)
        self.assertEqual(value["type"], 807)
        self.assertEqual(end, len(reply))

        rows = state.list_place("level_001_lake")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "老鲤")
        # 待入护记录已被消耗（放生不能再入护）
        self.assertIsNone(self.corf.pending(self.uid, fish))

        listing = namedfish.listing_json("level_001_lake")
        self.assertEqual([n["name"] for n in listing["namedfish"]], ["老鲤"])

        # 再次钓到同一条明星居民：登记新 guid 并带 namedfish_id，入护后消失
        again = b"G" * 16
        self.remember(again, namedfish_id=rows[0]["id"])
        pending = self.corf.pending(self.uid, again)
        self.assertTrue(namedfish.on_kept(pending))
        self.assertEqual(state.list_place("level_001_lake"), [])
        self.assertTrue(namedfish.listing_json("level_001_lake")["namedfish"] == [])

    def test_rerelease_renames_named_fish(self):
        """再次钓到并改名放生：名字更新，id 与历史保留（用户反馈 bug）。"""
        rod = b"R" * 16
        fish = b"F" * 16
        self.remember(fish)
        self.release(rod, fish, "老鲤")
        first = state.list_place("level_001_lake")[0]
        self.assertEqual(first["name"], "老鲤")

        again = b"G" * 16
        self.remember(again, namedfish_id=first["id"])
        self.release(rod, again, "二姐")

        rows = state.list_place("level_001_lake")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first["id"])         # 同一条鱼
        self.assertEqual(rows[0]["name"], "二姐")            # 名字已更新
        self.assertGreaterEqual(len(rows[0]["history"]), 2)  # 历史累加

    def test_rerelease_same_name_keeps_it(self):
        rod = b"R" * 16
        fish = b"F" * 16
        self.remember(fish)
        self.release(rod, fish, "老鲤")
        first = state.list_place("level_001_lake")[0]
        again = b"G" * 16
        self.remember(again, namedfish_id=first["id"])
        self.release(rod, again, "老鲤")
        rows = state.list_place("level_001_lake")
        self.assertEqual(rows[0]["name"], "老鲤")
        self.assertEqual(rows[0]["id"], first["id"])

    def test_release_without_name_keeps_plain_release(self):
        fish = b"F" * 16
        self.remember(fish)
        self.handler._release_fish(_Session(self.uid),
                                   bytes((2, 0)) + b"\x0c" + b"R" * 16
                                   + b"\x0c" + fish + b"\x00")
        self.assertEqual(state.list_place("level_001_lake"), [])


class ModeTests(unittest.TestCase):
    """调试发鱼模式：全蓝（all_super）/ 明星（named）。"""

    def test_debug_tier(self):
        for value, expected in (("all_super", namedfish.CATCH_SUPER),
                                ("named", namedfish.CATCH_SUPER),
                                ("normal", None)):
            with self.subTest(mode=value):
                with patch.object(state, "rules",
                                  return_value={**state.DEFAULT_RULES,
                                                "mode": value}):
                    self.assertEqual(namedfish.debug_tier(), expected)

    def test_all_super_forces_blue_tier(self):
        import random
        with patch.object(state, "rules",
                          return_value={**state.DEFAULT_RULES,
                                        "mode": "all_super"}):
            cfg = biterandom.pick("level_001_lake", rng=random.Random(7),
                                  userid=None)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["tier"], biterandom.TIER_SUPER)
        self.assertEqual(cfg["catch_fish_size"], biterandom.TIER_SUPER)
        self.assertGreaterEqual(cfg["weight_g"], cfg["super_g"])

    def test_normal_mode_keeps_random_tier(self):
        import random
        with patch.object(state, "rules",
                          return_value={**state.DEFAULT_RULES,
                                        "mode": "normal"}):
            cfg = biterandom.pick("level_001_lake", rng=random.Random(7),
                                  userid=None)
        self.assertIsNotNone(cfg)
        self.assertIn(cfg["tier"], (biterandom.TIER_UNDER,
                                    biterandom.TIER_VALUE,
                                    biterandom.TIER_STAR,
                                    biterandom.TIER_SUPER))

    def test_set_mode_writes_rule_file(self):
        temp = tempfile.TemporaryDirectory(prefix="rf4-namedmode-")
        path = Path(temp.name) / "namedfish_rules.json"
        path.write_text(json.dumps({"enabled": True, "mode": "normal",
                                    "_说明": "keep me"}, ensure_ascii=False),
                        encoding="utf-8")
        try:
            with patch.object(state, "RULES_PATH", str(path)):
                state.reset_cache()
                conf = state.set_mode("named")
                self.assertEqual(conf["mode"], "named")
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["mode"], "named")
                self.assertEqual(saved["_说明"], "keep me")
                self.assertEqual(state.mode(), "named")
                with self.assertRaises(ValueError):
                    state.set_mode("bogus")
                state.reset_cache()
        finally:
            state.reset_cache()
            temp.cleanup()


class ModeBiteTests(unittest.TestCase):
    """明星模式必定替换，全蓝模式必定不替换（用临时库造一条明星居民）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-namedmodes-")
        self.patch_db = patch.object(accounts, "DB",
                                     str(Path(self.temp.name) / "accounts.db"))
        self.patch_db.start()
        state.reset_cache()
        self.uid = accounts.create("angler", level=20)
        state.create(self.uid, "level_001_lake", "c.carp", "老鲤",
                     20000, 0.9, now=1_700_000_000)

    def tearDown(self):
        dbutil.close_cached()
        self.patch_db.stop()
        self.temp.cleanup()
        state.reset_cache()

    def cfg(self):
        return {"tier": biterandom.TIER_SUPER, "species": "c.carp",
                "weight_g": 25000, "length_m": 1.0, "fish_size": 4,
                "catch_fish_size": 4}

    def test_named_mode_always_replaces(self):
        with patch.object(state, "rules",
                          return_value={**state.DEFAULT_RULES,
                                        "mode": "named"}):
            out = namedfish.apply_to_bite(self.cfg(), "level_001_lake",
                                          _Rng(0.99))
        self.assertIn("namedfish", out)
        self.assertEqual(out["namedfish"]["name"], "老鲤")

    def test_all_super_mode_never_replaces(self):
        with patch.object(state, "rules",
                          return_value={**state.DEFAULT_RULES,
                                        "mode": "all_super"}):
            out = namedfish.apply_to_bite(self.cfg(), "level_001_lake",
                                          _Rng(0.0))
        self.assertNotIn("namedfish", out)

    def test_named_mode_without_any_named_fish_falls_back(self):
        with patch.object(state, "rules",
                          return_value={**state.DEFAULT_RULES,
                                        "mode": "named"}):
            out = namedfish.apply_to_bite(self.cfg(), "level_002_kirzah_river",
                                          _Rng(0.0))
        self.assertNotIn("namedfish", out)


class _Session:
    def __init__(self, userid):
        self.userid = userid


class _Rng:
    """最小随机源：random() 返回固定值，供 apply_to_bite 使用。"""

    def __init__(self, value):
        self.value = value

    def random(self):
        return self.value


if __name__ == "__main__":
    unittest.main()
