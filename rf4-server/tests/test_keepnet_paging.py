"""4/4 鱼护分页：鱼护超过一页（客户端每页 500）时必须按 offset/count 切片。

回归背景：服务端原先忽略分页参数、每页都回全量 guid 列表。鱼护小于一页
时客户端一页拉完看不出问题；超过 500 条（2026-11-07 账号 yanren 586 条）
后客户端认为“还有下一页”，每 15ms 按 offset+500 无限请求，鱼护界面永远
停在「正在下载」。与背包 815 件卡载入是同一种分页 bug。
"""
import importlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rf4server import keepnet
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, corf, dbutil


def page_args(container=5, offset=0, count=500):
    """客户端 4/4 参数：count, flag, 0x0d 容器, 0x10 offset, 0x10 count, 尾 0。"""
    return (b"\x03\x00\x0d" + struct.pack("<i", container)
            + b"\x10" + struct.pack("<i", offset)
            + b"\x10" + struct.pack("<i", count) + b"\x00")


class KeepnetPagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-keepnet-paging-",
                                                ignore_cleanup_errors=True)
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                change = patch.object(module, "DB",
                                      str(Path(self.temp.name) / "accounts.db"))
                change.start()
                self.patches.append(change)
        self.uid = accounts.create("keepnet-paging-test")
        self.sess = PlayerSession("keepnet-paging-test", self.uid, "keepnet-paging-test", 2)
        self.h = Handlers(Templates())
        self.h._conn = Mock(session=self.sess)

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

    def add_fish(self, amount):
        for i in range(amount):
            corf.add(self.uid, struct.pack("<Q", i) * 2, "c.carp", 1000, 0.3,
                     place="level_001_lake", caught_at=1_700_000_000.0 + i)

    def test_pages_cover_whole_keepnet_once(self):
        self.add_fish(586)
        everything = [bytes(r["guid"]) for r in corf.list_all(self.uid)]
        self.assertEqual(len(everything), 586)
        first = self.guids_of(self.h.handle("4/4", page_args(offset=0), self.sess))
        second = self.guids_of(self.h.handle("4/4", page_args(offset=500), self.sess))
        self.assertEqual(len(first), 500)
        self.assertEqual(len(second), 86)
        self.assertEqual(first + second, everything)
        # 越界页必须回空数组，客户端据此停页（否则就是无限翻页）。
        self.assertEqual(
            self.guids_of(self.h.handle("4/4", page_args(offset=586), self.sess)), [])

    def test_respects_custom_page_size(self):
        self.add_fish(30)
        raw = self.h.handle("4/4", page_args(offset=10, count=5), self.sess)
        everything = [bytes(r["guid"]) for r in corf.list_all(self.uid)]
        self.assertEqual(self.guids_of(raw), everything[10:15])

    def test_internal_call_still_returns_full_list(self):
        self.add_fish(520)
        everything = [bytes(r["guid"]) for r in corf.list_all(self.uid)]
        self.assertEqual(self.guids_of(keepnet.page(self.uid)), everything)

    def test_capacity_reports_entries_beyond_one_page(self):
        self.add_fish(586)
        raw = self.h.handle("4/1", b"\x03\x00\x0d" + struct.pack("<i", 5), self.sess)
        used = struct.unpack_from("<I", raw, 5)[0]
        self.assertEqual(used, 586)


if __name__ == "__main__":
    unittest.main()
