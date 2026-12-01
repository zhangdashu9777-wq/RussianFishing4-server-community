"""海钓 GummiMakk 这类「自带钩软饵」装在串钩位时的发鱼回归（2026-11-18）。

用户钓组（rig 50 rig_MarinePilker）把 GummiMakk 直接装在 1001/1005 串钩位
和 1003/1004/1007/1008 饵槽上（class 17），没有独立钩（class 12）：
``_bait_context`` 以前对 ``arm != 0`` 的槽跳过拟饵自带钩，这些挂饵位置
全被丢弃 → 鱼种池为空 → 永远不上鱼。
"""

from __future__ import annotations

import struct
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rf4server import dtomodel, handlers, items  # noqa: E402

GUMMI = "gmh_20956_4"
GUMMI_GUID = b"G" * 16
BEAD_GUID = b"B" * 16
HOOK_GUID = b"H" * 16
LEADER_GUID = b"L" * 16
ROD = b"R" * 16


def gummi_element() -> bytes:
    el = items.build_element(GUMMI, GUMMI_GUID, keep_nested=True)
    assert el is not None
    return el


def native_hook_guid() -> bytes:
    hooks = items.lure_hooks_in_element(gummi_element())
    assert hooks, "GummiMakk 元素里没有自带钩"
    return hooks[0]["guid"]


class MarineNativeHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.element = gummi_element()
        self.native = native_hook_guid()

    def _handlers(self, comps):
        obj = object.__new__(handlers.Handlers)
        obj._rig_states = {}
        state = {"type": 50, "comps": comps, "mount": 0}
        obj._load_rig = lambda sess, rod: state
        obj._element_for_guid = lambda sess, guid, **kw: (
            self.element if bytes(guid) == GUMMI_GUID else None)
        obj._system_id_of = lambda sess, guid: (
            GUMMI if bytes(guid) == GUMMI_GUID else "color_bead_001")
        return obj, types.SimpleNamespace(userid=1)

    def test_arm_slots_with_native_hook_enter_bite_pool(self) -> None:
        """1001/1005 串钩位 + 1003/1004 饵槽上的 GummiMakk 都要进池。"""
        comps = [
            [13, LEADER_GUID, 175],
            [12, HOOK_GUID, 250],
            [17, GUMMI_GUID, 325],
            [17, GUMMI_GUID, 1001],
            [17, GUMMI_GUID, 1003],
            [17, GUMMI_GUID, 1004],
            [17, GUMMI_GUID, 1005],
        ]
        obj, sess = self._handlers(comps)
        ctx = handlers.Handlers._bait_context(obj, sess.userid, ROD)
        slots = sorted(f["slot"] for f in ctx["foods"])
        self.assertEqual(slots, [325, 1001, 1003, 1004, 1005])
        for food in ctx["foods"]:
            # 主轴拟饵有 250 独立钩时优先用它；串钩位没有独立钩，用自带钩。
            expect = HOOK_GUID if food["arm"] == 0 else self.native
            self.assertEqual(food["hook_guid"], expect, food["slot"])

    def test_main_shaft_bead_uses_standalone_hook(self) -> None:
        """主轴配件（海洋珠）配 250 独立钩时仍算一个挂饵位置。"""
        comps = [
            [12, HOOK_GUID, 250],
            [17, BEAD_GUID, 300],
        ]
        obj, sess = self._handlers(comps)
        ctx = handlers.Handlers._bait_context(obj, sess.userid, ROD)
        self.assertEqual([f["slot"] for f in ctx["foods"]], [300])
        self.assertEqual(ctx["foods"][0]["hook_guid"], HOOK_GUID)

    def test_rig_hook_uses_native_hook_when_no_standalone_hook(self) -> None:
        """整条钓组没有独立钩时，14/14 的钩 guid 取串钩位拟饵的自带钩。"""
        comps = [
            [17, GUMMI_GUID, 1001],
            [17, GUMMI_GUID, 1003],
        ]
        obj, sess = self._handlers(comps)
        hook, strength = handlers.Handlers._rig_hook(obj, sess, ROD)
        self.assertEqual(hook, self.native)
        self.assertGreater(strength or 0, 0)


if __name__ == "__main__":
    unittest.main()
