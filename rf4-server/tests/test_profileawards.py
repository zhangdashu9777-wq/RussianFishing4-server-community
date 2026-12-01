"""Account-isolated award earning, persistence and independent wire verification."""
import importlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from rf4server import dtomodel, items, profileawards, qualifications
from rf4state import accounts, catchrecords, dbutil, inventory, playerrecords, profileawards as state, rankingawards
from rf4state import qualificationawards, baitkinds
from test_qualifications_protocol import read as read_qualification


PLACE = "level_001_lake"
CATALOGUE = {PLACE: ("c.carp", "rutilus_rutilus")}


class ProfileAwardsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-profile-awards-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                mocked = patch.object(module, "DB", self.db)
                mocked.start()
                self.patches.append(mocked)
        self.uid = accounts.create("Award angler")
        self.other = accounts.create("Other angler")
        self.sequence = 0
        state.conn()

    def tearDown(self):
        dbutil.close_cached()
        for mocked in reversed(self.patches):
            mocked.stop()
        self.temp.cleanup()

    def catch(self, species, *, grade=3, place=PLACE, at=1700000000, userid=None,
              connection=None, bait=None, rarity=None, xp=None):
        self.sequence += 1
        c = state.conn() if connection is None else connection
        with dbutil.write_transaction(c):
            c.execute("INSERT INTO catch_history(userid,guid,species,weight_g,grade,place,"
                      "caught_at,source,bait,rarity,xp) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (self.uid if userid is None else userid,
                      self.sequence.to_bytes(16, "little"), species.replace(".", "_"),
                      1000, grade, place, at, "test", bait, rarity, xp))

    def sync(self, **kwargs):
        return [row for row in state.sync(self.uid, definitions=CATALOGUE, **kwargs)
                if row["source"] != "species_milestone"]

    def test_species_milestones_count_distinct_species_across_waters(self):
        self.catch("c_carp", at=1700000010)
        self.catch("c.carp", place="level_002_kirzah_river", at=1700000020)
        self.catch("perch", grade=4, at=1700000030)
        self.catch("pike", grade=2, at=1700000040)
        self.assertEqual([r["item_id"] for r in state.sync(self.uid, definitions={})],
                         ["statuette_supertrophy_1"])
        self.catch("pike", at=1700000050)
        rows = state.sync(self.uid, definitions={})
        self.assertEqual([(r["item_id"], r["awarded_at"]) for r in rows], [
            ("statuette_fisherman_3", 1700000050),
            ("statuette_supertrophy_1", 1700000030),
        ])
        self.assertEqual(state.sync(self.uid, definitions={}), rows)
        self.assertEqual(state.sync(self.other, definitions={}), [])

    def test_leaderboard_awards_close_once_per_item_across_species_and_years(self):
        third = accounts.create("Third angler")
        c = state.conn()
        catchrecords.epoch_rowid(connection=c)

        def timestamp(year, month, day):
            return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp())

        def entry(userid, species, weight, when):
            self.sequence += 1
            with dbutil.write_transaction(c):
                c.execute("INSERT INTO catch_xp_awards VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (userid, self.sequence.to_bytes(16, "little"), species,
                           weight, 0, 0, 1, "{}", PLACE, when))

        def awards(userid):
            return {(row["item_id"], row["position"]) for row in
                    state.sync(userid, definitions={})}

        for species in ("c.carp", "perch"):
            for userid, weight in ((self.uid, 3000), (self.other, 2000), (third, 1000)):
                entry(userid, species, weight, timestamp(2025, 12, 22))
        rankingawards.settle(now=timestamp(2025, 12, 28))
        self.assertEqual(awards(self.uid), set())
        rankingawards.settle(now=timestamp(2025, 12, 30))
        self.assertEqual(awards(self.uid), {("weekly_medal_1", 1)})
        self.assertEqual(awards(self.other), set())
        rankingawards.settle(now=timestamp(2026, 1, 1) + 60)
        self.assertEqual(awards(self.uid), {("weekly_medal_1", 1), ("ann_rec_1", 1)})
        self.assertEqual(awards(self.other), {("ann_rec_2", 2)})
        self.assertEqual(awards(third), {("ann_rec_3", 3)})

        entry(self.uid, "perch", 4000, timestamp(2026, 1, 2))
        entry(self.other, "perch", 5000, timestamp(2026, 1, 2))
        entry(self.uid, "c.carp", 4000, timestamp(2026, 1, 2))
        rankingawards.settle(now=timestamp(2027, 1, 2))
        rankingawards.settle(now=timestamp(2027, 1, 2))
        self.assertEqual(awards(self.uid), {
            ("weekly_medal_1", 1), ("ann_rec_1", 1), ("ann_rec_2", 2)})
        self.assertEqual(len(state.sync(self.uid, definitions={})), 3)

    def test_jigging_cup_requires_every_stage_and_progress_survives_reload(self):
        userid = accounts.create("Jig angler", level=10)
        c = state.conn()

        def land(species, rig, *, grade=2, weight=10000, place=PLACE):
            with dbutil.write_transaction(c):
                self.catch(species, grade=grade, place=place, userid=userid, connection=c)
                guid = self.sequence.to_bytes(16, "little")
                c.execute("UPDATE catch_history SET weight_g=? WHERE userid=? AND guid=?",
                          (weight, userid, guid))
                qualificationawards.record_catch(c, userid, guid, rig, 1)

        land("e.pikeperch", 5)
        # rig=5 不满足汲钩条件（2001/2003），但其它无钓组限制的资格可以记录；
        # 通用实现下这里只验证汲钩线没有推进。
        jig_only = [row for row in qualificationawards.progress(userid)
                    if row["condition_id"] in {2001, 2002, 2003}]
        self.assertEqual(jig_only, [])
        land("e.pikeperch", 6, weight=1000)
        first = read_qualification(qualifications.progress_reply(userid))["fields"]
        jig_tasks = {task["fields"]["condition"]: bool(task["fields"]["complete_at"])
                     for task in first["tasks"]["items"]
                     if task["fields"]["condition"] in {2001, 2002, 2003}}
        self.assertEqual(jig_tasks, {2001: False, 2003: True})
        self.assertEqual(state.sync(userid, definitions={}), [])

        for stage in qualificationawards._jig_stages():
            for rule in stage:
                wanted = rule["okjbdjjgihe"]
                for index in range(rule["ljnnpokapig"]):
                    species = (wanted or [f"fish_{index}"])[0]
                    land(species, rule["aijfabckckk"][0], grade=3,
                         weight=max(10000, int(rule["lmpohjeehpe"] * 1000)),
                         place=(rule["kpibcoeckpk"] or [PLACE])[0])
        awards = state.sync(userid, definitions={})
        self.assertIn("qual_jig_cup", {row["item_id"] for row in awards})
        dbutil.close_cached()
        result = read_qualification(qualifications.progress_reply(userid))["fields"]
        jig_done = {task["fields"]["condition"]: bool(task["fields"]["complete_at"])
                    for task in result["tasks"]["items"]
                    if task["fields"]["condition"] in {2001, 2002, 2003}}
        self.assertEqual(len(jig_done), 3)
        self.assertTrue(all(jig_done.values()))
        self.assertEqual(state.sync(userid, definitions={}), awards)

    def test_all_eight_qualifications_complete_with_badges_and_cups(self):
        """Every category must finish, write 7 badges and grant its cup + total cup."""
        userid = accounts.create("Qualified angler", level=10)
        c = state.conn()

        def species_for(rule, index):
            wanted = rule["okjbdjjgihe"]
            if wanted:
                return wanted[index % len(wanted)]
            if rule["kecjbbmcegl"] == 4:
                return "qual%d_%d" % (rule["cahhdnicmbn"], index)
            return "c_carp"

        def bait_for(rule, index, rod_type):
            """按条件挑一只真实饵：条件点名的、指定类别/类型的优先。"""
            named = rule["ogdmdeepomp"]
            if named:
                return named[index % len(named)]
            kinds = rule["miodejimbap"]
            if kinds:
                low = rule["adfoflagmpf"]
                high = rule["dggdjkodemm"]
                valid = []
                for sid in baitkinds.baits_of_kinds(kinds):
                    length = baitkinds.bait_length_mm(sid)
                    # 颗粒条件的长度是毫米（7201 的 10 = ≤10mm）。
                    if 0 < low < 3.0e38 and length is not None and length < low:
                        continue
                    if 0 < high < 3.0e38 and length is not None and length > high:
                        continue
                    valid.append(sid)
                if valid and rule["kecjbbmcegl"] == 3:
                    # “10 种不同味道”按客户端家族去重，同味道的
                    # 8/14/18/24 毫米只算一种。
                    dedup = {}
                    for sid in valid:
                        dedup.setdefault(baitkinds.bait_flavor(sid), sid)
                    valid = list(dedup.values())
                if valid:
                    return valid[index % len(valid)]
            types = rule["imppbceanki"]
            if types:
                low = rule["adfoflagmpf"]
                high = rule["dggdjkodemm"]
                # 计数维度 2 要“每种拟饵类型各一条”，按最小匹配类型分组；
                # 条件带长度限制时先筛掉超长/过短的拟饵。
                by_type = {}
                for sid in baitkinds.lures_of_types(types):
                    length = baitkinds.lure_length_mm(sid)
                    if 0 < low < 3.0e38 and length is not None and length < low:
                        continue
                    if 0 < high < 3.0e38 and length is not None and length > high * 10:
                        continue
                    matched = baitkinds.lure_types(sid) & set(types)
                    by_type.setdefault(min(matched), []).append(sid)
                pool = [rows[index % len(rows)] for _type, rows in sorted(by_type.items())]
                if pool:
                    return pool[index % len(pool)]
            mode = rule["kecjbbmcegl"]
            if mode in (1, 3):
                # “N 种不同的饵”：每条换一只；手竿类用鱼饵，其余用拟饵。
                fish_bait_rods = {3, 4, 5, 9, 10, 11, 13, 14}
                pool = (baitkinds.all_baits() if rod_type in fish_bait_rods
                        else baitkinds.all_lures())
                return pool[index % len(pool)]
            return "worm_01"

        def land(rule, species, rod_type, rod_power, index):
            lower = rule["lmpohjeehpe"] or 0
            upper = rule["ohffepleknl"] or 0
            if upper and upper < 3.0e38:
                weight = max(1, int((lower + upper) * 500))
            else:
                weight = int(lower * 1000) + 500 or 1000
            rarity = (rule["lpijominkpi"] or [None])[0]
            xp = rule["fhhfilahffi"] or 1000
            self.catch(species, grade=(rule["llnemibmadi"] or [3])[0],
                       place=(rule["kpibcoeckpk"] or [PLACE])[0],
                       userid=userid, bait=bait_for(rule, index, rod_type),
                       rarity=rarity, xp=xp)
            guid = self.sequence.to_bytes(16, "little")
            rigs = rule["aijfabckckk"] or [1]
            rig_type = rigs[index % len(rigs)]
            with dbutil.write_transaction(c):
                c.execute("UPDATE catch_history SET weight_g=? WHERE userid=? AND guid=?",
                          (weight, userid, guid))
                qualificationawards.record_catch(
                    c, userid, guid, rig_type, rod_type, rod_power,
                    # 运行时限制取“最宽松合法值”：顺水漂流、200 米深、
                    # 夜间 23 点、1kg 主线、小型拟饵、岸边，168 个条件
                    # 都能按描述完成，测试仍走真实判定分支。
                    animation=64, depth_m=200.0, game_hour=23,
                    line_strength=1.0, lure_size=1, from_shore=True)

        for qualification_id, stages in qualificationawards._all_stages().items():
            allowed = sorted(qualificationawards._ALLOWED_ROD_TYPES[qualification_id]) or [1]
            for stage in stages:
                for rule in stage:
                    # 条件自己的竿型子集优先（例如纺车线里的 jerk 竿、飞德的
                    # picker/feeder 两条分支）；轻/超轻再用力量标签。
                    rod_type = (rule["kmhbdgfcbfd"] or allowed)[0]
                    rod_power = (rule["bpcdghohdlf"] or [None])[0]
                    for index in range(rule["ljnnpokapig"]):
                        land(rule, species_for(rule, index), rod_type, rod_power, index)

        rows = state.sync(userid, definitions={})
        awarded = {row["item_id"] for row in rows}
        cups = {category["reward_items"][0] for category in qualificationawards._catalogue()}
        self.assertTrue(cups <= awarded, cups - awarded)
        self.assertIn("qual_total_cup", awarded)

        badges = qualificationawards.badges(userid)
        self.assertEqual(len(badges), 56)
        self.assertEqual({(row["qualification_id"]) for row in badges}, set(range(1, 9)))
        objects = qualifications.badge_objects(userid)
        self.assertEqual(len(objects), 56)
        self.assertTrue(all(obj["type"] == 5010 for obj in objects))
        encoded = dtomodel.encode_value(items.layouts(), {"name": "207", "items": objects})
        _, decoded, end = dtomodel.decode_value(items.layouts(), encoded)
        self.assertEqual(end, len(encoded))
        self.assertEqual(len(decoded["items"]), 56)

        reply = read_qualification(qualifications.progress_reply(userid))["fields"]
        self.assertEqual(len(reply["tasks"]["items"]), 168)
        self.assertTrue(all(task["fields"]["complete_at"] for task in reply["tasks"]["items"]))

        from rf4server import playerrecords as profile_protocol
        from test_playerrecords_protocol import decode_reply
        request = b"\x01\x00\x0d" + struct.pack("<i", userid) + b"\x00"
        profile = decode_reply(profile_protocol.profile_reply(request, viewer_userid=userid),
                               blob=True)
        self.assertEqual(profile["njbceopennj"]["alias"], "207")
        self.assertEqual(len(profile["njbceopennj"]["items"]), 56)

    def test_rod_type_scopes_qualification_progress(self):
        """A hand-rod catch must not advance spinning/feeder/carp/sea lines."""
        userid = accounts.create("Scope angler", level=10)
        c = state.conn()
        counter = [0]

        def counts():
            qualificationawards._schema(c)
            return {row[0]: row[1] for row in c.execute(
                "SELECT condition_id,COUNT(*) FROM qualification_jig_catches "
                "WHERE userid=? GROUP BY condition_id", (userid,))}

        def land(rod_type, rig_type, weight=1000, grade=3, rod_power=2):
            counter[0] += 1
            before = counts()
            # 每种鱼用独立鱼种，避免“按鱼种去重”的条件互相吞掉进度。
            # 4003 是“5 种不同的鱼饵”，需要真实鱼饵；虚构 id 不在
            # baits.csv，按新规则会被拒绝。
            bait = baitkinds.all_baits()[counter[0] % len(baitkinds.all_baits())]
            self.catch("scope_fish_%d" % counter[0], grade=grade, userid=userid,
                       bait=bait)
            guid = self.sequence.to_bytes(16, "little")
            with dbutil.write_transaction(c):
                c.execute("UPDATE catch_history SET weight_g=? WHERE userid=? AND guid=?",
                          (weight, userid, guid))
                qualificationawards.record_catch(
                    c, userid, guid, rig_type, rod_type, rod_power)
            after = counts()
            return {key: after[key] - before.get(key, 0)
                    for key in after if after[key] > before.get(key, 0)}

        tele = land(3, 1)
        self.assertEqual(tele.get(4001), 1)
        self.assertEqual(tele.get(4003), 1)
        # 轻/超轻按鱼竿力量标签（2=轻），不按竿型：手竿钓的鱼也计入 3001/3003。
        self.assertEqual(tele.get(3001), 1)
        self.assertEqual({k for k in tele if k in {1001, 1003, 6001, 7002, 8001}}, set())

        # 同一根手竿但标签是 4=中：仍算手竿，不算轻/超轻。
        medium = land(3, 1, rod_power=4)
        self.assertIn(4001, medium)
        self.assertNotIn(3001, medium)
        self.assertNotIn(3003, medium)

        feeder = land(10, 40)
        self.assertEqual(feeder.get(6001), 1)
        self.assertEqual({k for k in feeder if k in {4001, 4003, 1001, 7002, 8001}}, set())

        spin = land(1, 5)
        self.assertEqual(spin.get(1001), 1)
        self.assertEqual(spin.get(3001), 1)
        self.assertEqual({k for k in spin if k in {4001, 4003, 6001, 7002, 8001}}, set())

        sea = land(15, 50)
        self.assertEqual(sea.get(8001), 1)
        self.assertEqual({k for k in sea if k in {4001, 4003, 1001, 6001, 7002}}, set())

    def test_full_qualification_cup_is_issued_once_from_all_eight_cups(self):
        cups = [category["reward_items"][0] for category in qualificationawards._catalogue()]
        for item in cups[:-1]:
            inventory.add_purchase(self.uid, item)
        self.assertNotIn("qual_total_cup", {row["item_id"] for row in self.sync()})
        inventory.add_purchase(self.uid, cups[-1])
        rows = self.sync()
        self.assertEqual(sum(row["item_id"] == "qual_total_cup" for row in rows), 1)
        self.assertEqual(self.sync(), rows)

    def test_exact_waterbody_species_and_trophy_grade_required(self):
        self.catch("c_carp")
        self.catch("rutilus_rutilus", grade=2)
        self.catch("rutilus_rutilus", place="level_002_kirzah_river")
        self.catch("rutilus_rutilus", userid=self.other)
        self.catch("extra_species")
        self.assertEqual(self.sync(), [])
        self.catch("rutilus_rutilus", grade=4, at=1700000020)
        rows = self.sync()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_id"], "trophy_" + PLACE)
        self.assertEqual(rows[0]["awarded_at"], 1700000020)
        self.assertEqual(state.sync(self.other, definitions=CATALOGUE), [])

    def test_repair_replay_and_reload_do_not_duplicate_or_change_time(self):
        self.catch("c_carp")
        self.catch("rutilus_rutilus", at=1700000030)
        first = self.sync()[0]
        self.catch("rutilus_rutilus", grade=4, at=1700009000)
        self.assertEqual(self.sync(), [first])
        dbutil.close_cached()
        self.assertEqual(self.sync(), [first])
        with dbutil.write_transaction(state.conn()) as c:
            c.execute("DELETE FROM catch_history WHERE userid=?", (self.uid,))
        self.assertEqual(self.sync(), [first])

    def test_completion_is_atomic_with_catch_transaction(self):
        self.catch("c_carp")
        with self.assertRaises(RuntimeError):
            with dbutil.write_transaction(state.conn()) as c:
                self.catch("rutilus_rutilus", connection=c)
                self.assertEqual(len(self.sync(connection=c)), 1)
                raise RuntimeError("abort catch")
        self.assertEqual(self.sync(), [])
        with self.assertRaises(ValueError):
            self.sync(connection=state.conn())

    def test_unknown_dates_stay_unknown(self):
        self.catch("c_carp", at=None)
        self.catch("rutilus_rutilus")
        row = self.sync()[0]
        self.assertIsNone(row["awarded_at"])
        fields = profileawards.award_object(row)["fields"]
        self.assertEqual(fields["iingicaldbk"], 0)
        self.assertEqual(fields["adhajflcpcd"], 0)

    def test_unrelated_unknown_species_does_not_erase_completion_date(self):
        self.catch("c_carp", at=1700000000)
        self.catch("rutilus_rutilus", at=1700000030)
        self.catch("extra_species", at=None)
        self.assertEqual(self.sync()[0]["awarded_at"], 1700000030)

    def test_existing_awards_are_account_owned_and_not_duplicated(self):
        guid, _ = inventory.add_purchase(self.uid, "trophy_" + PLACE)
        inventory.add_purchase(self.uid, "weekly_medal_1")
        inventory.add_purchase(self.other, "weekly_medal_2")
        inventory.add_purchase(self.uid, "worm_01")
        self.catch("c_carp")
        self.catch("rutilus_rutilus")
        rows = self.sync()
        self.assertEqual({row["item_id"] for row in rows}, {"trophy_" + PLACE, "weekly_medal_1"})
        self.assertEqual(next(row["guid"] for row in rows if row["item_id"].startswith("trophy_")), guid)
        self.assertTrue(all(row["position"] == 0 for row in rows))

    def test_native_award_wire_layout_and_inventory_safety(self):
        self.catch("c_carp")
        self.catch("rutilus_rutilus", at=1700000020)
        row = self.sync()[0]
        obj = profileawards.award_object(row)
        encoded = dtomodel.encode_value(dtomodel.Layouts(), obj)
        # Independent of the codec's decoder and layout data: rank i32,
        # flags byte, raw GUID, nullable GUID, container byte, def i32,
        # two floats, two Int64 times, kind i32, two null objects, i32/u16.
        expected = (b"\x01" + struct.pack("<IiB", 2015, 0, 0) + row["guid"] + b"\x00\x00"
                    + struct.pack("<iffqqi", 15752, 1.0, 1.0,
                                  638355968200000000, 133444736200000000, 16793600)
                    + b"\x00\x00" + struct.pack("<iH", 0, 0))
        self.assertEqual(encoded, expected)
        self.assertEqual(items.UNSAFE_CLASSES, {71, 72, 80})
        self.assertIsNone(items.build_element("trophy_" + PLACE, row["guid"]))

    def test_deleted_inventory_awards_disappear_without_resetting_ledger_flags(self):
        guid, _ = inventory.add_purchase(self.uid, "trophy_" + PLACE)
        self.catch("c_carp")
        self.catch("rutilus_rutilus")
        self.assertEqual(len(self.sync()), 1)
        with dbutil.write_transaction(state.conn()) as c:
            c.execute("UPDATE profile_awards SET flags=1 WHERE userid=?", (self.uid,))
        self.assertEqual(self.sync()[0]["flags"], 1)
        inventory.consume(self.uid, guid, 1)
        self.assertEqual(self.sync(), [])
        row = state.conn().execute("SELECT * FROM profile_awards WHERE userid=?", (self.uid,)).fetchone()
        self.assertEqual(row["flags"], 1)
        self.assertEqual(row["source"], "inventory")

    def test_discarded_inventory_is_not_imported_or_returned(self):
        before, _ = inventory.add_purchase(self.uid, "weekly_medal_1")
        inventory.discard_template(self.uid, before)
        self.assertEqual(self.sync(), [])
        after, _ = inventory.add_purchase(self.uid, "weekly_medal_2")
        self.assertEqual(len(self.sync()), 1)
        inventory.discard_template(self.uid, after)
        self.assertEqual(self.sync(), [])

    def test_unknown_account_and_empty_catalogue_cannot_earn_awards(self):
        with self.assertRaises(LookupError):
            state.sync(999999, definitions=CATALOGUE)
        self.catch("c_carp")
        self.assertEqual(state.sync(self.uid, definitions={PLACE: ()}), [])

    def test_hidden_ledger_flags_persist_and_are_private_to_owner(self):
        inventory.add_purchase(self.uid, "weekly_medal_1")
        state.sync(self.uid)
        with dbutil.write_transaction(state.conn()) as c:
            c.execute("UPDATE profile_awards SET flags=1 WHERE userid=?", (self.uid,))
        dbutil.close_cached()
        self.assertEqual(state.sync(self.uid)[0]["flags"], 1)
        self.assertEqual(profileawards.awards(self.uid), [])
        self.assertEqual(profileawards.awards(self.uid, viewer_userid=self.other), [])
        own = profileawards.awards(self.uid, viewer_userid=self.uid)
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0]["fields"]["edodllbkggk"], 1)

    def test_standalone_reward_list_matches_profile_array(self):
        """3/16 returns the same alias-185 award array the profile carries."""
        from rf4proto.wire import RpcError

        inventory.add_purchase(self.uid, "weekly_medal_1")
        rows = profileawards.awards(self.uid, viewer_userid=self.uid)
        self.assertEqual(len(rows), 1)
        for args in (b"", b"\x00\x00\x00", b"\x00\x00\x01"):
            reply = profileawards.rewards_reply(self.uid, args)
            kind, value, end = dtomodel.decode_value(items.layouts(), reply)
            self.assertEqual(end, len(reply))
            self.assertEqual(kind, "arr")
            self.assertEqual(value["name"], "185")
            self.assertEqual(len(value["items"]), 1)
            self.assertEqual(value["items"][0]["type"], 2015)
            self.assertEqual(value["items"][0]["fields"]["cahhdnicmbn"],
                             rows[0]["fields"]["cahhdnicmbn"])
        with self.assertRaises(RpcError):
            profileawards.rewards_reply(self.uid, b"\x00\x00\x02")

    def test_standalone_reward_list_is_account_scoped(self):
        inventory.add_purchase(self.uid, "weekly_medal_1")
        inventory.add_purchase(self.other, "weekly_medal_2")
        mine = dtomodel.decode_value(items.layouts(), profileawards.rewards_reply(self.uid, b""))[1]
        theirs = dtomodel.decode_value(items.layouts(), profileawards.rewards_reply(self.other, b""))[1]
        self.assertEqual(len(mine["items"]), 1)
        self.assertEqual(len(theirs["items"]), 1)
        self.assertNotEqual(mine["items"][0]["fields"]["cahhdnicmbn"],
                            theirs["items"][0]["fields"]["cahhdnicmbn"])

    def test_handler_route_answers_the_reward_page_request(self):
        """3/16 must reach the protocol layer, not the state module."""
        from unittest.mock import Mock

        from rf4proto import phoenix as px
        from rf4server.handlers import Handlers, PlayerSession

        inventory.add_purchase(self.uid, "weekly_medal_1")
        handler = Handlers(Mock())
        session = PlayerSession("reward-route", self.uid, "Award angler", 1)
        reply = handler.handle("3/16", px.REQUEST_PREFIX + b"\x00\x00\x01", session)
        kind, value, end = dtomodel.decode_value(items.layouts(), reply)
        self.assertEqual(end, len(reply))
        self.assertEqual((kind, value["name"], len(value["items"])), ("arr", "185", 1))

    def test_concurrent_repairs_issue_one_award(self):
        self.catch("c_carp")
        self.catch("rutilus_rutilus")
        def worker(_):
            try:
                return state.sync(self.uid, definitions=CATALOGUE)
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(worker, range(12)))
        self.assertTrue(all(len(rows) == 1 for rows in results))
        self.assertEqual(len({rows[0]["guid"] for rows in results}), 1)
        self.assertEqual(state.conn().execute("SELECT COUNT(*) FROM profile_awards WHERE userid=?",
                                             (self.uid,)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
