r"""Serve verified data blocks through bootstrap 1/4 and 1/5.

Blocks 1/2/3/5/6 support the current item, catalogue, price, store and rule
overlays. All nine indices can serve verified original files, so a fresh client
can download every bootstrap block. Missing/corrupt overlays use the same check.
Each hot-reloaded snapshot pairs immutable bytes with their checked SHA1;
unsupported or unavailable blocks never advertise an unverified overlay hash.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import threading

from rf4proto import phoenix as px

log = logging.getLogger("realtime")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data", "datablocks")
META_PATH = os.path.join(DATA_DIR, "hashes.json")

# Preserve all current overlays, including the new blocks 1/5/6.
PRICE_BLOCK = 3
CATALOG_BLOCK = 2
BLOCK_INDEX = PRICE_BLOCK
OVERRIDE_INDICES = frozenset((1, 2, 3, 5, 6))

_state: dict | None = None
_state_key: tuple | None = None
_state_lock = threading.RLock()
# Captured official 1/5 hashes. An original file is never trusted by name alone.
ORIGINAL_DIGESTS = {
    1: "662ea7cba05450b6da0fee1e1f4bf92237843730",
    2: "60079f48100e3f6aa1315c3943e3682c4be69507",
    3: "4db62e4a468881950bf182bcc049e13072c4b73c",
    4: "de676d719ae70bb619b050094b7ac10ee7c51bd4",
    5: "7b30b5295d285b92a0e1ff6db8b631afc64c37b0",
    6: "f97cf4bbe7baa002293c9e6e5c20c691fc1a3ec1",
    7: "d00aece675c34614a4927a1cddbeb8d11d3a3704",
    8: "e21cbd4578e23b18a1172309c6a4b2be13d218c8",
    9: "5c64a1480e64d453c29e5d821468f8b8863098dd",
}


def _files_key() -> tuple:
    """hashes.json 与全部 block*.bin 的（路径, mtime, size）。

    构建器重写块后服务端无需重启就能下发新块（调试/验收时省一次重启）。
    """
    paths = [META_PATH]
    try:
        paths += sorted(os.path.join(DATA_DIR, name)
                        for name in os.listdir(DATA_DIR)
                        if name.startswith("block") and name.endswith(".bin"))
    except OSError:
        pass
    key = []
    for path in paths:
        try:
            st = os.stat(path)
            key.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            key.append((path, 0, 0))
    return tuple(key)


def _verified_file(index: int, digest: str, *, original: bool = False) -> bytes | None:
    suffix = "_orig" if original else ""
    path = os.path.join(DATA_DIR, "block%d%s.bin" % (index, suffix))
    try:
        with open(path, "rb") as source:
            raw = source.read()
    except OSError:
        return None
    if hashlib.sha1(raw).hexdigest() != digest:
        log.warning("数据块 %d%s 哈希校验失败，未启用该文件", index, suffix)
        return None
    return raw


def _load() -> dict | None:
    global _state, _state_key
    with _state_lock:
        key = _files_key()
        if _state is None or _state_key != key:
            # Publish a complete verified pair, never partially loaded globals.
            _state = _read_state() or {}
            _state_key = key
        return _state or None


def _read_state() -> dict | None:
    try:
        with open(META_PATH, encoding="utf-8") as source:
            meta = json.load(source)
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    advertised = meta.get("hashes")
    if (not isinstance(advertised, list) or len(advertised) != 9
            or not all(isinstance(h, str) and len(h) == 40
                       and all(c in "0123456789abcdef" for c in h) for h in advertised)):
        advertised = None
    declared = set()
    if isinstance(meta.get("blocks"), dict):
        declared.update(str(key) for key in meta["blocks"])
    declared.add(str(meta.get("index")))
    blocks, digests = {}, {}
    for index in sorted(ORIGINAL_DIGESTS):
        original_digest = ORIGINAL_DIGESTS[index]
        raw = None
        digest = original_digest
        if (index in OVERRIDE_INDICES and advertised is not None
                and str(index) in declared):
            digest = advertised[index - 1]
            raw = _verified_file(index, digest)
        if raw is None:
            digest = original_digest
            raw = _verified_file(index, digest, original=True)
        if raw is not None:
            blocks[index], digests[index] = raw, digest
    if not blocks:
        return None
    # The same immutable bytes feed 1/4 and their verified hashes feed 1/5.
    # A missing single override must never retain its new hash over old bytes.
    if advertised is not None:
        advertised = list(advertised)
        for index, digest in ORIGINAL_DIGESTS.items():
            advertised[index - 1] = digests.get(index, digest)
    return {"blocks": blocks, "digests": digests, "hashes": advertised}


def hashes() -> list[str] | None:
    state = _load()
    if not state or not state.get("hashes"):
        return None
    return list(state["hashes"])


def block(index: int) -> bytes | None:
    state = _load()
    if not state:
        return None
    return state.get("blocks", {}).get(index)


def block_payload(index: int) -> bytes | None:
    """1/4 响应体：T_BLOB + u32 长度 + 明文流。"""
    data = block(index)
    if data is None:
        return None
    return px.enc_blob(data)


def _decode_string_array(payload: bytes) -> list[str] | None:
    if not payload or payload[0] != px.T_STRING_ARRAY or len(payload) < 3:
        return None
    count = struct.unpack_from("<H", payload, 1)[0]
    pos = 3
    out = []
    for _ in range(count):
        if pos + 4 > len(payload):
            return None
        length = struct.unpack_from("<I", payload, pos)[0]
        pos += 4
        if pos + length > len(payload):
            return None
        out.append(payload[pos:pos + length].decode("utf-8", "replace"))
        pos += length
    return out if pos == len(payload) else None


def hashes_payload(template: bytes | None) -> bytes | None:
    """按实际已校验的数据块替换 1/5 模板中的对应 SHA1。"""
    state = _load()
    if not state:
        return template
    items = _decode_string_array(template or b"")
    if items is None or len(items) != 9:
        log.warning("1/5 模板结构异常，无法替换价目块哈希")
        return template
    items = list(items)
    replaced = []
    for idx in sorted(state.get("blocks", {})):
        pos = idx - 1
        if 0 <= pos < len(items):
            if items[pos] != state["digests"][idx]:
                replaced.append(idx)
            items[pos] = state["digests"][idx]
    if replaced:
        log.info("1/5 替换数据块哈希：%s", replaced)
    out = bytearray((px.T_STRING_ARRAY,))
    out += px.u16(len(items))
    for s in items:
        raw = s.encode("utf-8")
        out += px.u32(len(raw)) + raw
    return bytes(out)


def arg_index(args: bytes) -> int | None:
    """1/4 参数：count, flag, type(uint32 0x10 / int32 0x0d), 值。

    实测客户端发的是 01 00 10 03 00 00 00（uint32=3），不是 int32。
    """
    if (len(args) in (7, 8) and args[:2] == b"\x01\x00"
            and (len(args) == 7 or args[-1] == 0)
            and args[2] in (px.T_UINT32, px.T_INT32)):
        fmt = "<I" if args[2] == px.T_UINT32 else "<i"
        return struct.unpack_from(fmt, args, 3)[0]
    return None


def reset_cache() -> None:
    """测试用：清掉已加载的块。"""
    global _state, _state_key
    with _state_lock:
        _state = None
        _state_key = None
