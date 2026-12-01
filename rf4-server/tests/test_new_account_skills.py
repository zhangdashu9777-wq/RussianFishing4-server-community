"""Fresh accounts must not inherit captured full skill trees or old defaults."""

import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from rf4server import dtomodel, skills as protocol
from rf4server.templates import Templates
from rf4state import accounts, dbutil, skills


class NewAccountSkillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = Templates()
        cls.layouts = dtomodel.Layouts()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-new-account-skills-")
        self.patches = []
        database = str(Path(self.temp.name) / "accounts.db")
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                p = patch.object(module, "DB", database)
                p.start()
                self.patches.append(p)
        self.uid = accounts.register("fresh-skills", "a" * 40)

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def decode_world(self, raw):
        fields, end = dtomodel.decode_body(self.layouts, 311, raw, 5)
        self.assertEqual(end, len(raw))
        return {item["fields"]["ndnngghaelp"]: item["fields"]
                for item in fields["fmnfmoeopif"]["items"]}

    def decode_array(self, raw):
        _, value, end = dtomodel.decode_value(self.layouts, raw)
        self.assertEqual(end, len(raw))
        return {item["fields"]["ndnngghaelp"]: item["fields"] for item in value["items"]}

    def assert_category(self, fields, progress, points=None):
        self.assertAlmostEqual(fields["ggflehiachl"], progress, places=4)
        for sub in fields["hfahneklkcp"]["items"]:
            sf = sub["fields"]
            self.assertEqual(sf["dfmeofjoiio"], (points or {}).get(sf["iiijkdapekg"], 0))
            self.assertEqual(sf["amfiahegdje"], progress >= sf["dlmaaeecbci"])

    def test_registered_account_starts_at_zero_in_all_eleven_categories(self):
        # 2026-11-17 用户口径：新账号技能进度 0%（不再是 11-08 的 100%）。
        for category in range(1, 12):
            self.assertEqual(skills.get_progress(self.uid, category), 0.0)
            self.assertEqual(skills.get_points(self.uid, category), {})
        for source in (self.templates.get("5/1"), self.templates.get_full("5/1")):
            tree = self.decode_world(protocol.build_world_state(source, self.layouts, self.uid))
            self.assertEqual(set(tree), set(range(1, 12)))
            for fields in tree.values():
                self.assert_category(fields, 0.0)
        # 阈值 0 的子技能在 0% 进度下同样已解锁；其它子技能仍未解锁。
        self.assertTrue(next(sub["fields"] for sub in tree[1]["hfahneklkcp"]["items"]
                             if sub["fields"]["iiijkdapekg"] == 501)["amfiahegdje"])

    def test_captured_progress_levels_and_unlock_flags_never_seed_new_user(self):
        source = self.templates.get("5/1")
        fields, _ = dtomodel.decode_body(self.layouts, 311, source, 5)
        protocol._strip_off(fields)
        for item in fields["fmnfmoeopif"]["items"]:
            cf = item["fields"]
            cf["ggflehiachl"] = 100.0
            for sub in cf["hfahneklkcp"]["items"]:
                sub["fields"].update(dfmeofjoiio=100, amfiahegdje=True)
        full = source[:5] + dtomodel.encode_body(self.layouts, 311, fields)
        for uid in (self.uid, None):
            tree = self.decode_world(protocol.build_world_state(full, self.layouts, uid))
            for cf in tree.values():
                self.assert_category(cf, 0.0)
            for category in tree:
                actual = {sub["fields"]["iiijkdapekg"]: sub["fields"]["dlmaaeecbci"]
                          for sub in tree[category]["hfahneklkcp"]["items"]}
                self.assertEqual(actual, protocol.thresholds(source, self.layouts, category))

    def test_first_catch_starts_at_zero_and_single_array_world_responses_agree(self):
        source = self.templates.get("5/1")
        for category in (1, 2, 3, 11):
            with dbutil.write_transaction(skills.conn()) as c:
                changes = skills.award_catch_in_transaction(c, self.uid, uuid.uuid4().bytes, [category])
                self.assertEqual(changes[0]["before"], 0.0)
                self.assertEqual(changes[0]["after"], 0.1)
                snapshot = skills.snapshot_in_transaction(c, self.uid)
                self.assertEqual(set(snapshot), set(range(1, 12)))
                raw = protocol.build_categories_array(source, self.layouts, self.uid, snapshot=snapshot)
            tree = self.decode_world(protocol.build_world_state(source, self.layouts, self.uid))
            array = self.decode_array(raw)
            for cat in range(1, 12):
                expected = snapshot[cat]["progress"]
                self.assert_category(tree[cat], expected)
                self.assert_category(array[cat], expected)
                single = protocol.build_category(source, self.layouts, self.uid, cat)
                fields, end = dtomodel.decode_body(self.layouts, 312, single, 5)
                self.assertEqual(end, len(single))
                self.assert_category(fields, expected)

    def test_saved_progress_and_points_survive_relogin_and_catch_snapshot(self):
        source = self.templates.get("5/1")
        original = self.decode_world(source)
        old = {}
        for category in range(1, 12):
            progress = 100.0 if category == 1 else 25.0 + category
            points = {}
            for sub in original[category]["hfahneklkcp"]["items"]:
                sf = sub["fields"]
                # 无上限大类（max_level 返回 None）也允许加点。
                cap = skills.max_level(category, sf["iiijkdapekg"])
                if cap is None or cap > 0:
                    points[sf["iiijkdapekg"]] = 1
                    break
            skills.set_progress(self.uid, progress, category)
            with skills.conn() as c:
                c.executemany("INSERT INTO skill_points VALUES(?,?,?,?)",
                              [(self.uid, category, sid, n) for sid, n in points.items()])
            old[category] = {"progress": progress, "points": points}
        self.assertEqual(accounts.register("fresh-skills", "b" * 40), self.uid)
        tree = self.decode_world(protocol.build_world_state(source, self.layouts, self.uid))
        with dbutil.write_transaction(skills.conn()) as c:
            snapshot = skills.snapshot_in_transaction(c, self.uid)
            self.assertEqual(snapshot, old)
            array = self.decode_array(protocol.build_categories_array(
                source, self.layouts, self.uid, snapshot=snapshot))
        for cat, saved in old.items():
            self.assert_category(tree[cat], **saved)
            self.assert_category(array[cat], **saved)


if __name__ == "__main__":
    unittest.main()
