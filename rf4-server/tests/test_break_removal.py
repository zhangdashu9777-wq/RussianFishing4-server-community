"""力度条满红断裂后的物品去向：断件本体与下游必须从背包消失。

用户口径（2026-11-08）：
* 钩子炸了 = 钩子没了；
* 引线炸了 = 引线直接没了，并连带拟饵/钩子/挂饵一起没；
* 主线、轮、竿的现有处理不动。
"""
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs, wear


class BreakRemovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-break-removal-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("break-removal")
        self.sess = PlayerSession("break", self.uid, "break-removal", 2)
        self.h = Handlers(Templates())
        for method in ("_maintain_tours", "_schedule_rig_push",
                       "_push_element_refresh", "_push_removed_guids"):
            setattr(self.h, method, Mock())
        self.rod = self.buy("spin_10003_S60UL")
        self.reel = self.buy("spin_5274")
        self.line = self.buy("braid_15001", 100)
        self.leader = self.buy("br_leader_40123")
        self.hook = self.buy("c_hook_20712")
        self.lure = self.buy("spinnerbaits_1002")
        self.bait = self.buy("bloodworm", 6)

    def tearDown(self):
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def buy(self, sid, count=1):
        return inventory.add_purchase(self.uid, sid, amount=count)[0]

    def state(self, comps=None):
        state = {"type": 1, "name": "break-removal",
                 "line": self.line, "reel": self.reel,
                 "comps": list(comps if comps is not None else
                               [[13, self.leader, 150], [12, self.hook, 0],
                                [17, self.lure, 300], [27, self.bait, 0]]),
                 "tip": None}
        rigs.save(self.uid, self.rod, state)
        return state

    def removed(self):
        return {guid for call in self.h._push_removed_guids.call_args_list
                for guid in call.args[0]}

    def refreshed(self):
        return {guid for call in self.h._push_element_refresh.call_args_list
                for guid in call.args[1]}

    def break_piece(self, guid, kind, part, state):
        with patch.object(wear, "pick_weakest",
                          return_value=(1.0, guid, part, kind)):
            return self.h._break_weakest_piece(
                self.sess, self.rod, state, 100, force=True)

    def test_leader_break_removes_leader_and_everything_downstream(self):
        state = self.state()
        result = self.break_piece(self.leader, "leader", "leader", state)
        self.assertTrue(result["broken"])
        # 引线本体与钩/拟饵从背包消失。
        for guid in (self.leader, self.hook, self.lure):
            self.assertIsNone(inventory.find_by_guid(self.uid, guid))
        # 挂饵只掉钩上那一条，剩 5 条留在背包。
        self.assertEqual(inventory.find_by_guid(self.uid, self.bait)["count"], 5)
        self.assertIn(self.bait, self.refreshed())
        # 主线、轮、竿不参与断裂。
        self.assertEqual(inventory.find_by_guid(self.uid, self.line)["count"], 100)
        self.assertIsNotNone(inventory.find_by_guid(self.uid, self.reel))
        self.assertIsNotNone(inventory.find_by_guid(self.uid, self.rod))
        self.assertEqual(rigs.load(self.uid, self.rod)["line"], self.line)
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"], [])
        self.assertEqual(self.removed(), {self.leader, self.hook, self.lure})

    def test_hook_break_removes_hook_and_bait_only(self):
        state = self.state()
        result = self.break_piece(self.hook, "hook", "hook", state)
        self.assertTrue(result["broken"])
        self.assertIsNone(inventory.find_by_guid(self.uid, self.hook))
        self.assertEqual(inventory.find_by_guid(self.uid, self.bait)["count"], 5)
        # 引线、拟饵、主线、轮、竿全部保留。
        for guid in (self.leader, self.lure, self.line, self.reel, self.rod):
            self.assertIsNotNone(inventory.find_by_guid(self.uid, guid))
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"],
                         [[13, self.leader, 150], [17, self.lure, 300]])
        self.assertEqual(self.removed(), {self.hook})

    def test_leader_break_also_removes_hooks_mounted_on_the_lure(self):
        mounted = self.buy("c_hook_20712")
        inventory.set_lure_hook(self.uid, self.lure, 0, mounted, "c_hook_20712")
        self.assertEqual(
            [h["guid"] for h in items.lure_hooks_in_element(
                self.h._element_for_guid(self.sess, self.lure))], [mounted])
        state = self.state(comps=[[13, self.leader, 150], [17, self.lure, 300]])
        result = self.break_piece(self.leader, "leader", "leader", state)
        self.assertTrue(result["broken"])
        self.assertIsNone(inventory.find_by_guid(self.uid, self.lure))
        self.assertIsNone(inventory.find_by_guid(self.uid, mounted))
        self.assertIn(mounted.hex(), result["dropped"])
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure), [])

    def test_lure_hook_break_removes_the_mounted_hook_but_keeps_the_lure(self):
        inventory.set_lure_hook(self.uid, self.lure, 0, self.hook, "c_hook_20712")
        state = self.state(comps=[[17, self.lure, 300]])
        result = self.break_piece(self.hook, "lure_hook", "hook", state)
        self.assertTrue(result["broken"])
        # 钩子炸了就是没了；拟饵保留并摘回背包（断钩后客户端仍卡在挂底）。
        self.assertIsNone(inventory.find_by_guid(self.uid, self.hook))
        self.assertIn(self.hook.hex(), result["lost"])
        self.assertIsNotNone(inventory.find_by_guid(self.uid, self.lure))
        self.assertEqual(inventory.lure_hooks(self.uid, self.lure)[0], (0, b"", ""))
        self.assertEqual(rigs.load(self.uid, self.rod)["comps"], [])


if __name__ == "__main__":
    unittest.main()
