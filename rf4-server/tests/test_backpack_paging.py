"""4/4 背包分页：背包超过 500 件时必须按 offset/count 切片下发。

回归背景：服务端原先忽略分页参数、每页都回全量 guid 列表。背包小于一页
时客户端一页拉完看不出问题；超过 500 件（2026-11-07 账号 Amao 815 件）
后客户端认为“还有下一页”，无限按 offset 请求，卡在载入个人资料。
"""
import importlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rf4server.handlers import Handlers, PlayerSession, parse_container_page
from rf4server.templates import Templates
from rf4state import accounts, dbutil, inventory


def page_args(container=0, offset=0, count=500):
    """客户端 4/4 参数：count, flag, 0x0d 容器, 0x10 offset, 0x10 count, 尾 0。"""
    return (b"\x03\x00\x0d" + struct.pack("<i", container)
            + b"\x10" + struct.pack("<i", offset)
            + b"\x10" + struct.pack("<i", count) + b"\x00")


class BackpackPagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-backpack-paging-")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB", str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("paging-test")
        self.sess = PlayerSession("paging-test", self.uid, "paging-test", 2)
        self.h = Handlers(Templates())
        self.h._conn = Mock(session=self.sess)
        # Paging tests inspect the synchronous response. A real delayed refresh
        # could outlive this fixture and open the next test's redirected database.
        self.h._push_element_refresh = Mock()

    def tearDown(self):
        dbutil.close_cached()
        for change in reversed(self.patches):
            change.stop()
        self.temp.cleanup()

    def guids_of(self, raw):
        self.assertEqual(raw[0], 0x06)
        count = struct.unpack_from("<H", raw, 1)[0]
        self.assertEqual(len(raw), 3 + 16 * count)
        return [raw[3 + i * 16:3 + (i + 1) * 16] for i in range(count)]

    def add_items(self, amount):
        # 不存在的 item_id：只验证分页，不触发鱼饵归并等物品语义。
        for _ in range(amount):
            inventory.add_purchase(self.uid, "paging_probe", stackable=False)

    def test_pages_cover_whole_backpack_once(self):
        self.add_items(600)
        everything = self.h._backpack_guids(self.sess)
        self.assertGreater(len(everything), 500)
        first = self.guids_of(self.h._backpack_page(self.sess, page_args(offset=0)))
        second = self.guids_of(self.h._backpack_page(self.sess, page_args(offset=500)))
        self.assertEqual(len(first), 500)
        self.assertLess(len(second), 500)
        self.assertEqual(first + second, everything)
        # 越界页必须回空数组，客户端据此停页。
        self.assertEqual(self.guids_of(self.h._backpack_page(self.sess, page_args(offset=len(everything)))), [])

    def test_capacity_reports_all_guids(self):
        self.add_items(600)
        everything = self.h._backpack_guids(self.sess)
        info = self.h._backpack_info(self.sess)
        self.assertEqual(struct.unpack_from("<I", info, 5)[0], len(everything))

    def test_handle_returns_one_requested_page(self):
        self.add_items(600)
        everything = self.h._backpack_guids(self.sess)
        raw = self.h.handle("4/4", page_args(offset=0), self.sess)
        self.assertEqual(self.guids_of(raw), everything[:500])
        raw = self.h.handle("4/4", page_args(offset=500), self.sess)
        self.assertEqual(self.guids_of(raw), everything[500:])

    def test_internal_callers_still_get_full_list(self):
        # `_repair_guids` 等内部调用不带分页参数，必须保持全量。
        self.add_items(520)
        everything = self.h._backpack_guids(self.sess)
        self.assertEqual(self.guids_of(self.h._backpack_page(self.sess)), everything)

    def test_parse_container_page_rejects_incomplete_requests(self):
        self.assertEqual(parse_container_page(page_args(offset=500, count=315)), (500, 315))
        for bad in (b"", page_args(offset=-1), page_args(count=0), page_args(count=501)):
            with self.subTest(bad=bad.hex()):
                self.assertIsNone(parse_container_page(bad))


if __name__ == "__main__":
    unittest.main()
