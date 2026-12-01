"""商店价目数据块（1/4 / 1/5）：块可解码、哈希被替换、客户端缓存能往返。"""

from __future__ import annotations

import hashlib
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4proto import phoenix as px
from rf4server import datablocks
from tools import build_price_block as bpb

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / "data" / "datablocks" / "hashes.json"


def _has_block() -> bool:
    return META.exists()


@unittest.skipUnless(_has_block(), "未生成 data/datablocks/hashes.json")
class DataBlockTests(unittest.TestCase):
    """价目块：解置换 / LZMA / 加酒 / 1/5 替换 的端到端验证。"""

    def setUp(self) -> None:
        datablocks.reset_cache()
        self.meta = __import__("json").load(open(META, encoding="utf-8"))
        # hashes.json 已从「单块 index」迁移到多块 blocks 格式（builder 会
        # pop 掉 index）；价目块固定是索引 3，旧格式仍按 index 读。
        self.index = int(self.meta.get("index", bpb.BLOCK_INDEX))
        self.block = (ROOT / "data" / "datablocks"
                      / ("block%d.bin" % self.index)).read_bytes()
        overridden = {int(i) for i in (self.meta.get("blocks") or {})}
        overridden.add(self.index)
        self.indices = sorted(overridden)

    def test_blocks_match_hash(self) -> None:
        hashes = self.meta["hashes"]
        for idx in self.indices:
            data = (ROOT / "data" / "datablocks" / ("block%d.bin" % idx)).read_bytes()
            self.assertEqual(hashlib.sha1(data).hexdigest(), hashes[idx - 1],
                             "块 %d 的哈希必须自洽" % idx)

    def test_only_overridden_blocks_changed(self) -> None:
        hashes = self.meta["hashes"]
        self.assertEqual(len(hashes), len(bpb.ORIGINAL_HASHES))
        for i, (new, old) in enumerate(zip(hashes, bpb.ORIGINAL_HASHES)):
            if i + 1 in self.indices:
                self.assertNotEqual(new, old, "块 %d 哈希应当变化" % (i + 1))
            else:
                self.assertEqual(new, old, "其余块必须保持官服原哈希")

    def test_catalog_block_restores_liquor(self) -> None:
        """块2（商品目录）里被下架的酒必须被改回 flag=0。"""
        idx = datablocks.CATALOG_BLOCK
        if idx not in self.indices:
            self.skipTest("未生成块2")
        sys.path.insert(0, str(ROOT))
        from tools import build_catalog_block as bcb
        plain = bpb.unpack_stream(
            (ROOT / "data" / "datablocks" / "block2.bin").read_bytes())
        rows = {sid: off for _off, sid, off in bcb.scan(plain)}
        for sid in ("AV_shamp_1l", "rd_red_vine", "zdn_bottle_vdka", "kala_vodka"):
            self.assertIn(sid, rows, sid)
            self.assertEqual(plain[rows[sid]], 0, "%s 应当恢复在售" % sid)

    def test_price_block_decodes_with_all_liquor(self) -> None:
        plain = bpb.unpack_stream(self.block)
        name, rows = bpb.parse_table(plain)
        self.assertEqual(name, "140")
        # 多块格式的条数在 blocks[idx].count；旧单块格式在顶层 count。
        expected = (self.meta.get("blocks") or {}).get(
            str(self.index), {}).get("count", self.meta.get("count"))
        self.assertEqual(len(rows), expected)
        by_id = {r[0]: r for r in rows}
        # 官服删掉的酒必须回来
        for sid, silver, gold in [
            ("AV_shamp_1l", 50320, 69),
            ("zdn_bottle_vdka", 2380, 5),
            ("rd_ice_vine", 32400, 45),   # 2026-11-11 补等价银币价（官服只收金币）
            ("vodka_glass", 980, 2),
            ("kala_vodka", 16970, 26),
            ("pm_medovuha", None, None),
        ]:
            self.assertIn(sid, by_id, sid)
            if silver is not None:
                self.assertEqual(by_id[sid][1], silver, sid)
                self.assertEqual(by_id[sid][2], gold, sid)
        # 盒装档也在
        self.assertIn("box_AV_shamp_1l_10", by_id)
        # 官服原有商品不能被删
        self.assertIn("ag_omotor_t60", by_id)

    def test_client_cache_roundtrip(self) -> None:
        """模拟客户端：1/4 拿块 -> 校验哈希 -> 写缓存 -> 下次启动解回来。"""
        hashes = datablocks.hashes()
        self.assertIsNotNone(hashes)
        digest = hashlib.sha1(self.block).hexdigest()
        self.assertEqual(hashes[self.index - 1], digest)
        # 客户端写缓存：用 1/5 的哈希作种子做正向置换
        cached = _shuffle(self.block, hashes[self.index - 1])
        # 下次启动：读缓存 -> 逆置换 -> 应当与块完全一致
        restored = bpb.unshuffle(cached, hashes[self.index - 1])
        self.assertEqual(restored, self.block)
        # 官服原缓存（旧哈希）在新哈希下解出来的哈希必然不匹配 -> 触发重下
        if META.exists():
            self.assertNotEqual(
                hashlib.sha1(bpb.unshuffle(cached, bpb.ORIGINAL_HASHES[2])).hexdigest(),
                bpb.ORIGINAL_HASHES[2],
            )

    def test_hashes_payload_replaces_overridden(self) -> None:
        tpl = _string_array_payload(list(bpb.ORIGINAL_HASHES))
        out = datablocks.hashes_payload(tpl)
        items = _decode(out)
        self.assertEqual(len(items), 9)
        # 所有已覆盖的块（价目块/目录块/商店配置/块6/物品定义块1）都要换成
        # 各自的 SHA1；其余保持官服原哈希。
        for i, (new, old) in enumerate(zip(items, bpb.ORIGINAL_HASHES)):
            if i + 1 in self.indices:
                self.assertEqual(new, self.meta["hashes"][i])
            else:
                self.assertEqual(new, old)

    def test_block_payload_is_blob(self) -> None:
        for idx in self.indices:
            data = (ROOT / "data" / "datablocks" / ("block%d.bin" % idx)).read_bytes()
            body = datablocks.block_payload(idx)
            self.assertIsNotNone(body, "块 %d 应当能下发" % idx)
            self.assertEqual(body[0], px.T_BLOB)
            size = struct.unpack_from("<I", body, 1)[0]
            self.assertEqual(size, len(data))
            self.assertEqual(body[5:], data)

    def test_fresh_client_can_download_all_nine_advertised_blocks(self):
        advertised = _decode(datablocks.hashes_payload(_string_array_payload(bpb.ORIGINAL_HASHES)))
        self.assertEqual(len(advertised), 9)
        for index, digest in enumerate(advertised, 1):
            with self.subTest(index=index):
                payload = datablocks.block_payload(index)
                self.assertIsNotNone(payload)
                self.assertEqual(payload[0], px.T_BLOB)
                self.assertEqual(struct.unpack_from("<I", payload, 1)[0], len(payload)-5)
                self.assertEqual(hashlib.sha1(payload[5:]).hexdigest(), digest)
                self.assertTrue(bpb.unpack_stream(payload[5:]))
                if index not in datablocks.OVERRIDE_INDICES:
                    self.assertEqual(digest, datablocks.ORIGINAL_DIGESTS[index])
                    self.assertEqual(payload[5:], (ROOT / f"data/datablocks/block{index}_orig.bin").read_bytes())

    def test_unknown_index_returns_none(self) -> None:
        self.assertIsNone(datablocks.block_payload(99))

    def test_arg_index_parses_int(self) -> None:
        args = bytes([1, 0, px.T_INT32]) + struct.pack("<i", 3) + b"\x00"
        self.assertEqual(datablocks.arg_index(args), 3)
        self.assertIsNone(datablocks.arg_index(b""))

    def test_arg_index_parses_live_uint32(self) -> None:
        # 实机抓到的 1/4 参数：01 00 10 03 00 00 00 00
        args = bytes.fromhex("0100100300000000")
        self.assertEqual(datablocks.arg_index(args), 3)


class DataBlockFallbackTests(unittest.TestCase):
    """覆盖数据缺失时回落到官服原块，避免客户端「新缓存 + 旧哈希」卡载入。"""

    def test_missing_meta_falls_back_to_original(self) -> None:
        from unittest.mock import patch
        datablocks.reset_cache()
        with patch.object(datablocks, "META_PATH", str(ROOT / "data" / "datablocks" / "nope.json")):
            self.assertIsNone(datablocks.hashes())
            body = datablocks.block_payload(datablocks.BLOCK_INDEX)
        self.assertIsNotNone(body, "应回落到官服原块")
        size = struct.unpack_from("<I", body, 1)[0]
        self.assertEqual(size, 16384)
        self.assertEqual(body[5:], (ROOT / "data" / "datablocks" / "block3_orig.bin").read_bytes())
        datablocks.reset_cache()


class DataBlockIntegrityTests(unittest.TestCase):
    """Small isolated files exercise failure paths without rewriting game data."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-block-integrity-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.originals = {2: b"original-catalog", 3: b"original-price"}
        digests = dict(datablocks.ORIGINAL_DIGESTS)
        for index, raw in self.originals.items():
            (self.root / f"block{index}_orig.bin").write_bytes(raw)
            digests[index] = hashlib.sha1(raw).hexdigest()
        self.original_hashes = [digests[index] for index in range(1, 10)]
        self.overlays = {index: f"overlay-{index}".encode() for index in (1, 2, 3, 5, 6)}
        self.meta = {"hashes": self.original_hashes.copy(), "blocks": {}}
        for index, raw in self.overlays.items():
            (self.root / f"block{index}.bin").write_bytes(raw)
            self.meta["hashes"][index-1] = hashlib.sha1(raw).hexdigest()
            self.meta["blocks"][str(index)] = {"count": 1}
        self.write_meta()
        for name, value in (("DATA_DIR", str(self.root)),
                            ("META_PATH", str(self.root / "hashes.json")),
                            ("ORIGINAL_DIGESTS", digests)):
            patcher = patch.object(datablocks, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        datablocks.reset_cache()
        self.addCleanup(datablocks.reset_cache)

    def write_meta(self, meta=None):
        (self.root / "hashes.json").write_text(
            json.dumps(self.meta if meta is None else meta), encoding="utf-8")

    def advertised(self):
        return _decode(datablocks.hashes_payload(_string_array_payload(self.original_hashes)))

    def assert_pair(self, index, raw):
        self.assertEqual(datablocks.block_payload(index), px.enc_blob(raw))
        self.assertEqual(self.advertised()[index-1], hashlib.sha1(raw).hexdigest())

    def test_current_overlays_include_new_blocks_1_5_6(self):
        for index, raw in self.overlays.items():
            with self.subTest(index=index):
                self.assert_pair(index, raw)

    def test_missing_single_override_falls_back_with_matching_hash(self):
        (self.root / "block3.bin").unlink()
        self.assert_pair(3, self.originals[3])
        self.assert_pair(2, self.overlays[2])
        self.assertEqual(datablocks.hashes()[2], self.original_hashes[2])

    def test_corrupt_override_falls_back_with_matching_hash(self):
        (self.root / "block2.bin").write_bytes(b"damaged")
        self.assert_pair(2, self.originals[2])
        self.assert_pair(5, self.overlays[5])

    def test_missing_original_never_serves_corrupt_new_block(self):
        # The current package intentionally has no block5_orig.bin.
        (self.root / "block5.bin").write_bytes(b"damaged")
        self.assertIsNone(datablocks.block_payload(5))
        self.assertEqual(self.advertised()[4], self.original_hashes[4])
        self.assertEqual(datablocks.hashes()[4], self.original_hashes[4])

    def test_corrupt_original_is_not_used_as_fallback(self):
        (self.root / "block3.bin").unlink()
        (self.root / "block3_orig.bin").write_bytes(b"damaged-original")
        self.assertIsNone(datablocks.block_payload(3))
        self.assertEqual(self.advertised()[2], self.original_hashes[2])

    def test_malformed_metadata_keeps_verified_originals_only(self):
        for meta in ([], "wrong", {"hashes": []}, {"hashes": [None]*9},
                     {"hashes": ["z"*40]*9}, {"hashes": self.original_hashes[:8]}):
            with self.subTest(meta=meta):
                self.write_meta(meta)
                datablocks.reset_cache()
                self.assertIsNone(datablocks.hashes())
                self.assert_pair(2, self.originals[2])
                self.assertIsNone(datablocks.block(5))

    def test_undeclared_and_unsupported_overlays_are_not_advertised(self):
        del self.meta["blocks"]["2"]
        raw = b"unsupported-4"
        (self.root / "block4.bin").write_bytes(raw)
        self.meta["blocks"]["4"] = {"count": 1}
        self.meta["hashes"][3] = hashlib.sha1(raw).hexdigest()
        self.write_meta()
        self.assert_pair(2, self.originals[2])
        self.assertIsNone(datablocks.block(4))
        self.assertEqual(datablocks.hashes()[3], self.original_hashes[3])
        self.assertEqual(self.advertised()[3], self.original_hashes[3])

    def test_original_only_indices_serve_verified_bytes_and_ignore_overlays(self):
        for index in (4, 7, 8, 9):
            with self.subTest(index=index):
                original = f"verified-original-{index}".encode()
                digest = hashlib.sha1(original).hexdigest()
                datablocks.ORIGINAL_DIGESTS[index] = digest
                (self.root / f"block{index}_orig.bin").write_bytes(original)
                # Even a self-consistent metadata entry cannot override these indices.
                overlay = f"unapproved-overlay-{index}".encode()
                (self.root / f"block{index}.bin").write_bytes(overlay)
                self.meta["blocks"][str(index)] = {"count": 1}
                self.meta["hashes"][index-1] = hashlib.sha1(overlay).hexdigest()
                self.write_meta()
                self.assert_pair(index, original)
                self.assertEqual(datablocks.hashes()[index-1], digest)
                (self.root / f"block{index}_orig.bin").write_bytes(b"corrupt")
                self.assertIsNone(datablocks.block_payload(index))
                (self.root / f"block{index}_orig.bin").unlink()
                self.assertIsNone(datablocks.block_payload(index))

    def test_hot_reload_verifies_replacement_before_advertising_it(self):
        self.assert_pair(3, self.overlays[3])
        replacement = b"updated-price-overlay-longer"
        (self.root / "block3.bin").write_bytes(replacement)
        # Until metadata catches up, serve only the verified original pair.
        self.assert_pair(3, self.originals[3])
        self.meta["hashes"][2] = hashlib.sha1(replacement).hexdigest()
        self.write_meta()
        self.assert_pair(3, replacement)

    def test_missing_metadata_uses_original_digest_even_with_stale_template(self):
        (self.root / "hashes.json").unlink()
        template = _string_array_payload(self.meta["hashes"])
        hashes = _decode(datablocks.hashes_payload(template))
        self.assertEqual(hashes[1:3], self.original_hashes[1:3])
        self.assert_pair(3, self.originals[3])

    def test_rejects_invalid_request_framing(self):
        valid = bytes.fromhex("01001003000000")
        for raw in (valid[:6], b"\x02" + valid[1:], b"\x01\x01" + valid[2:],
                    valid + b"\x01", valid + b"\0\0", b"\0" + valid):
            with self.subTest(raw=raw.hex()):
                self.assertIsNone(datablocks.arg_index(raw))
        self.assertEqual(datablocks.arg_index(valid), 3)
        self.assertEqual(datablocks.arg_index(valid + b"\0"), 3)

    def test_malformed_hash_template_is_left_untouched(self):
        valid = _string_array_payload(self.original_hashes)
        for template in (valid + b"\0", valid[:-1], _string_array_payload(["short"])):
            with self.subTest(length=len(template)):
                self.assertEqual(datablocks.hashes_payload(template), template)


def _shuffle(buf: bytes, name: str) -> bytes:
    """客户端写缓存用的正向置换（与 unshuffle 互为逆操作）。"""
    rnd = bpb._Random(bpb._name_hash(name))
    n = len(buf)
    a = [rnd.next(256) for _ in range(256)]
    b = [rnd.next(n) // 256 for _ in range(256)]
    data = bytearray(buf)
    for i in range(n):
        k = (a[i & 255] + b[(i >> 8) & 255]) % n
        if i != k:
            data[i], data[k] = data[k], data[i]
    return bytes(data)


def _string_array_payload(items: list[str]) -> bytes:
    out = bytearray((px.T_STRING_ARRAY,))
    out += px.u16(len(items))
    for s in items:
        raw = s.encode()
        out += px.u32(len(raw)) + raw
    return bytes(out)


def _decode(payload: bytes | None) -> list[str]:
    assert payload is not None
    count = struct.unpack_from("<H", payload, 1)[0]
    pos = 3
    out = []
    for _ in range(count):
        ln = struct.unpack_from("<I", payload, pos)[0]
        pos += 4
        out.append(payload[pos:pos + ln].decode())
        pos += ln
    return out


if __name__ == "__main__":
    unittest.main()
