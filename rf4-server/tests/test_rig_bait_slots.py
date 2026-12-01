"""切换钓组类型后，客户端隐藏的旧饵槽不参与发鱼/扣饵。

客户端按当前钓组类型的 prefab 重建钓组面板，旧类型残留在
``rod_rigs.comps`` 里的槽位不会显示。服务端以前遍历全部 comps，会按
“看不见的旧饵”抽鱼种、扣饵。本测试覆盖：

  * ``items.bait_slot_visible`` 的类型/槽位判定（海钓逐类型、路亚组、兜底）；
  * ``_bait_context`` 发鱼上下文只收可见槽；
  * ``_consume_bait`` 只扣可见槽的饵；
  * ``_rig_bait``（鱼护详情“鱼饵”）不读隐藏槽。
"""

from __future__ import annotations

import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rf4server import items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory, rigs


class BaitSlotVisibilityTests(unittest.TestCase):
    def test_sea_rig_keeps_arm_slots(self):
        self.assertTrue(items.bait_slot_visible(50, 1002))
        self.assertTrue(items.bait_slot_visible(50, 325))
        self.assertTrue(items.bait_slot_visible(50, 350))

    def test_sea_subtype_hides_slots_it_does_not_render(self):
        # 只有 50/51/52 有辅助钩串；55/57 等从它们切过来后 1001~1012 全不渲染
        # （2026-11-18 用户实测 rig 57 的 3 个 GummiMakk 在 250/251/252）。
        self.assertTrue(items.bait_slot_visible(50, 1001))
        self.assertTrue(items.bait_slot_visible(51, 1002))
        self.assertFalse(items.bait_slot_visible(57, 1001))
        self.assertFalse(items.bait_slot_visible(57, 1002))
        self.assertFalse(items.bait_slot_visible(55, 1001))
        self.assertFalse(items.bait_slot_visible(55, 1002))
        self.assertFalse(items.bait_slot_visible(53, 1002))
        # 300 在所有类型都保留（jhead 铅头钩也挂在 300）。
        self.assertTrue(items.bait_slot_visible(54, 300))
        self.assertTrue(items.bait_slot_visible(57, 300))

    def test_freshwater_rig_hides_sea_only_slots(self):
        self.assertFalse(items.bait_slot_visible(12, 1002))
        self.assertFalse(items.bait_slot_visible(1, 325))
        self.assertTrue(items.bait_slot_visible(12, 350))

    def test_lure_rig_hides_bait_slots(self):
        self.assertFalse(items.bait_slot_visible(5, 350))
        self.assertFalse(items.bait_slot_visible(5, 351))
        self.assertTrue(items.bait_slot_visible(5, 300))

    def test_unknown_rig_keeps_old_behaviour(self):
        self.assertTrue(items.bait_slot_visible(0, 1002))
        self.assertTrue(items.bait_slot_visible(None, 350))


class HiddenBaitSlotHandlersTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-rig-slots-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("rig-slots-test")
        self.sess = PlayerSession("rig-slots-test", self.uid, "rig-slots-test", 2)
        self.h = Handlers(Templates())
        self.h._conn = Mock(session=self.sess)
        self.h._conn.push.side_effect = lambda *args: 1
        # Slot ownership and consumption are synchronous; delayed UI delivery
        # must not escape this fixture and read another test's redirected DB.
        self.h._push_element_refresh = Mock()
        self.rod = inventory.add_purchase(self.uid, "feeder_10048_FD390")[0]

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        import gc
        gc.collect()
        self.temp.cleanup()

    def _bait(self, sid: str) -> bytes:
        return inventory.add_purchase(self.uid, sid, stackable=False)[0]

    def _save(self, comps, rig_type=12):
        # 主轴钩 250：_bait_context 只把“挂在钩上”的饵计入咬钩点。
        hook = [12, b"\x11" * 16, 250]
        rigs.save(self.uid, self.rod, {"type": rig_type,
                                       "name": items.rig_name(rig_type),
                                       "comps": [hook] + list(comps)})

    def test_context_and_consume_skip_hidden_slot(self):
        visible, hidden = self._bait("dough_honey"), self._bait("vypolzok_01")
        self._save([[27, visible, 350], [27, hidden, 1002]])

        context = self.h._bait_context(self.uid, self.rod)
        self.assertEqual([food["slot"] for food in context["foods"]], [350])
        self.assertEqual(context["main"]["guid"], visible)

        self.h._consume_bait(self.sess, self.rod)

        self.assertGreaterEqual(int(self.h._item_count_of(self.sess, hidden) or 0), 1)
        comps = (rigs.load(self.uid, self.rod) or {}).get("comps") or []
        self.assertTrue(any(bytes(c[1]) == hidden and int(c[2]) == 1002 for c in comps))
        self.assertFalse(any(bytes(c[1]) == visible for c in comps))
        self.h._push_element_refresh.assert_any_call(self.sess, [self.rod])

    def test_rig_bait_ignores_hidden_slot(self):
        hidden = self._bait("dough_honey")
        self._save([[27, hidden, 1002]])
        self.assertIsNone(self.h._rig_bait(self.sess, self.rod))

    def test_sea_rig_still_uses_arm_bait(self):
        visible, arm = self._bait("dough_honey"), self._bait("vypolzok_01")
        self._save([[12, b"\x22" * 16, 1001],
                    [27, visible, 350], [27, arm, 1002]], rig_type=50)
        context = self.h._bait_context(self.uid, self.rod)
        self.assertEqual(sorted(food["slot"] for food in context["foods"]),
                         [350, 1002])
        self.assertEqual(len(context["arms"]), 1)


if __name__ == "__main__":
    unittest.main()
