"""统计页（鱼竿种 / 钓组种 / 食物 / 制作）的离线协议与聚合检查。

客户端统计页同一份 321 里的四个数组：
  * kodppdgljcg(316[]) 鱼竿种 → RUIStatisticsRodsPanel
  * hihfakalacd(317[]) 钓组种 → RUIStatisticsRigsPanel
  * aencaeapdpp(318[]) 食物   → RUIStatisticsFoodPanel（吃完）
  * iplfdflplfp(319[]) 制作   → RUIStatisticsCraftPanel（做完/获取）

本测试用独立字节读取器解析，不复用服务端编码器自证。
"""
import importlib
import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4server import playerrecords
from rf4state import accounts, dbutil, itemstats, playerrecords as state, progression


# 与客户端序列化器一致的 321 字段顺序；只列出本测试关心的部分。
_STATISTICS_ORDER = (
    "total_count", "trophy_count", "super_count", "lost_count", "species_count",
    "total_weight_kg", "species", "best_weight", "special_record_1",
    "special_record_2", "special_record_3", "special_total", "best_xp",
    "best_xp_value", "float", "spin", "bottom", "collection_125",
    "collection_126", "unknown_collection", "collection_128", "by_bait",
    "unknown_count",
)
_ROW_316 = ("rod_type", "total_count", "trophy_count", "super_count")
_ROW_317 = ("rig_type", "total_count", "trophy_count", "super_count")
_ROW_318 = ("name", "count")
_ROW_319 = ("bait_class", "bait", "extra", "count")


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if self.pos + n > len(self.data):
            raise AssertionError("truncated wire value")
        raw = self.data[self.pos:self.pos + n]
        self.pos += n
        return raw

    def num(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))[0]

    def string(self):
        n = self.num("B")
        if n == 0xFF:
            return None
        return self.take(n).decode("utf-8")

    def value(self):
        mark = self.num("B")
        if mark == 0:
            return None
        if mark == 3:
            alias = self.take(self.num("B")).decode("ascii")
            return {"alias": alias, "items": [self.value() for _ in range(self.num("H"))]}
        if mark != 1:
            raise AssertionError(f"unexpected marker {mark:#x}")
        tid = self.num("I")
        if tid == 320:
            # 鱼种纪录（客户端序列化器顺序），本测试只跳过它。
            self.string()
            for kind in ("B", "i", "f", "q", "B"):
                self.num(kind)
            self.string()
            self.string()
            for kind in ("q", "i", "i", "i", "i"):
                self.num(kind)
            self.string()
            self.num("B")
            return {"type": tid}
        if tid == 316:
            return {"type": tid, "rod_type": self.num("B"),
                    "total_count": self.num("i"), "trophy_count": self.num("i"),
                    "super_count": self.num("i")}
        if tid == 317:
            return {"type": tid, "rig_type": self.num("B"),
                    "total_count": self.num("i"), "trophy_count": self.num("i"),
                    "super_count": self.num("i")}
        if tid == 318:
            name = self.string()
            return {"type": tid, "name": name, "count": self.num("i")}
        if tid == 319:
            return {"type": tid, "bait_class": self.num("B"), "bait": self.string(),
                    "extra": self.string(), "count": self.num("i")}
        raise AssertionError(f"unexpected statistics element {tid}")


def statistics_rows(payload):
    reader = Reader(payload)
    if reader.num("B") != 1 or reader.num("I") != 321:
        raise AssertionError("not a 321 payload")
    values = {}
    for name in _STATISTICS_ORDER:
        if name in ("total_count", "trophy_count", "super_count", "lost_count",
                    "species_count", "unknown_count"):
            values[name] = reader.num("i")
        elif name == "total_weight_kg":
            values[name] = reader.num("f")
        elif name in ("special_total", "best_xp_value"):
            values[name] = reader.num("q")
        else:
            values[name] = reader.value()
    if reader.pos != len(payload):
        raise AssertionError("unconsumed statistics bytes")
    return values


class StatisticsPageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-statistics-page-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                mocked = patch.object(module, "DB", self.db)
                mocked.start()
                self.patches.append(mocked)
        self.uid = accounts.create("统计玩家", level=20)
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

    def catch(self, *, rod_type=None, rig_type=None, grade=1, species="c_carp"):
        self.sequence += 1
        guid = self.sequence.to_bytes(16, "big")
        details = json.dumps({"grade": grade, "fishing_method": "float"})
        with dbutil.write_transaction(progression.conn()) as c:
            c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (self.uid, guid, species, 1000, 100, 100, 20, details,
                       "level_001_lake", 1700000000 + self.sequence))
            state.record_capture(c, self.uid, guid, grade=grade, bait="worm_01",
                                 place="level_001_lake", caught_at=1700000000 + self.sequence,
                                 rod_type=rod_type, rig_type=rig_type, xp=100)
        return guid

    def stats(self):
        return statistics_rows(playerrecords.statistics_reply(self.uid))

    def test_empty_page_keeps_named_empty_arrays(self):
        rows = self.stats()
        for key, alias in (("collection_125", "125"), ("collection_126", "126"),
                           ("unknown_collection", "127"), ("collection_128", "128")):
            self.assertEqual(rows[key], {"alias": alias, "items": []})

    def test_rod_and_rig_statistics_group_by_catch_equipment(self):
        self.catch(rod_type=3, rig_type=1, grade=1)
        self.catch(rod_type=3, rig_type=1, grade=3, species="n_pike")
        self.catch(rod_type=3, rig_type=1, grade=4, species="n_pike")
        self.catch(rod_type=8, rig_type=12, grade=2)
        rows = self.stats()
        rods = {row["rod_type"]: row for row in rows["collection_125"]["items"]}
        self.assertEqual(set(rods), {3, 8})
        self.assertEqual((rods[3]["total_count"], rods[3]["trophy_count"],
                          rods[3]["super_count"]), (3, 1, 1))
        self.assertEqual((rods[8]["total_count"], rods[8]["trophy_count"],
                          rods[8]["super_count"]), (1, 0, 0))
        rigs = {row["rig_type"]: row for row in rows["collection_126"]["items"]}
        self.assertEqual(set(rigs), {1, 12})
        self.assertEqual((rigs[1]["total_count"], rigs[1]["trophy_count"],
                          rigs[1]["super_count"]), (3, 1, 1))

    def test_catch_without_equipment_stays_out_of_rod_rows(self):
        self.catch()
        rows = self.stats()
        self.assertEqual(rows["collection_125"]["items"], [])
        self.assertEqual(rows["collection_126"]["items"], [])

    def test_food_and_craft_counters_fill_their_own_pages(self):
        self.assertTrue(itemstats.bump(self.uid, "eat", "loaf_01", "req-eat-1"))
        self.assertTrue(itemstats.bump(self.uid, "eat", "loaf_01", "req-eat-2"))
        self.assertTrue(itemstats.bump(self.uid, "craft", "boilies_01", "req-craft-1"))
        rows = self.stats()
        food = rows["unknown_collection"]["items"]
        self.assertEqual([(r["name"], r["count"]) for r in food], [("loaf_01", 2)])
        craft = rows["collection_128"]["items"]
        self.assertEqual([(r["bait"], r["count"]) for r in craft], [("boilies_01", 1)])

    def test_counter_replay_does_not_double_count(self):
        self.assertTrue(itemstats.bump(self.uid, "eat", "loaf_01", "same-request"))
        self.assertFalse(itemstats.bump(self.uid, "eat", "loaf_01", "same-request"))
        self.assertEqual(itemstats.totals(self.uid, "eat"),
                         [{"item_id": "loaf_01", "count": 1}])

    def test_old_history_table_gets_equipment_columns(self):
        legacy = str(Path(self.temp.name) / "legacy.db")
        c = sqlite3.connect(legacy)
        c.execute("""CREATE TABLE catch_history(
            userid INTEGER NOT NULL, guid BLOB NOT NULL, species TEXT NOT NULL,
            weight_g INTEGER NOT NULL, length_m REAL, grade INTEGER, rarity INTEGER,
            bait TEXT, place TEXT, caught_at REAL, xp INTEGER, fishing_method TEXT,
            source TEXT NOT NULL, PRIMARY KEY(userid,guid))""")
        state._schema(c)
        columns = {row[1] for row in c.execute("PRAGMA table_info(catch_history)")}
        self.assertTrue({"rod_type", "rig_type"} <= columns)
        c.close()


if __name__ == "__main__":
    unittest.main()
