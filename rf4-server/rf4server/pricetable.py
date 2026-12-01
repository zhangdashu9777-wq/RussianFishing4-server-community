"""客户端价目表（数据块 3 = bkcgemhagon[]）的服务端只读视图。

为什么要它
----------
客户端商店列表 = **本地价目表**（块 3，5166 条）× 商品目录（块 2）过滤；
22/1 只是「覆盖已有记录的价格与库存」，按 systemId 找不到的记录直接丢弃。
所以只要客户端能点到某件商品，服务端就必须能按它显示的价格成交，否则：

    点购买 -> 22/2/22/3 -> 服务端货架里没这一行 -> 拒单
    -> 不扣款、不发货、回执里没有物品 -> 界面看起来「没反应」

2026-11-11 实测：KALA香草蜜饮礼盒（kala_12pack）客户端显示 298 金币，
发 22/3 total=298；食品店货架（foodstore_volhov）里根本没有这一行，
于是被拒。块 3 里这条记录的 gold 正好是 298——客户端价格就来自这里。

数据来源
--------
data/datablocks/block3.bin 是 1/4 下发给客户端的**明文流**：
5 字节 LZMA props + 8 字节原始长度 + raw LZMA1。解出来就是数组：

    03 03 "140" u16 count + count × (01 + u32 501 + str8 + i64 银币 + i64 金币 + i32 库存)

文件缺失或损坏时返回空表，调用方按「没有价目表」退化为旧行为。
"""

from __future__ import annotations

import logging
import lzma
import os
import struct
import threading

log = logging.getLogger("realtime")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK_PATH = os.path.join(ROOT, "data", "datablocks", "block3.bin")

ARRAY_MARK = 0x03
ITEM_TYPE = 501

_lock = threading.RLock()
_rows: dict[str, tuple[int, int, int]] | None = None
_mtime: float | None = None


def _unpack_stream(stream: bytes) -> bytes:
    """5B props + 8B 原始长度 + raw LZMA1（与客户端 SevenZip 解码器一致）。"""
    props = stream[:5]
    lclppb = props[0]
    lc = lclppb % 9
    rest = lclppb // 9
    lp = rest % 5
    pb = rest // 5
    dict_size = int.from_bytes(props[1:5], "little")
    size = int.from_bytes(stream[5:13], "little")
    dec = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb,
                  "dict_size": max(dict_size, 4096)}],
    )
    return dec.decompress(stream[13:], max_length=size)


def _parse(plain: bytes) -> dict[str, tuple[int, int, int]]:
    if not plain or plain[0] != ARRAY_MARK:
        raise ValueError("价目表数组标记异常: %#x" % (plain[0] if plain else -1))
    off = 1
    nlen = plain[off]
    off += 1 + nlen
    count = struct.unpack_from("<H", plain, off)[0]
    off += 2
    rows: dict[str, tuple[int, int, int]] = {}
    for _ in range(count):
        if off + 1 > len(plain) or plain[off] != 0x01:
            raise ValueError("价目表元素标记异常 @%d" % off)
        off += 5                                # 01 + u32 元素类型
        slen = plain[off]
        off += 1
        sid = plain[off:off + slen].decode("utf-8")
        off += slen
        silver, gold, stock = struct.unpack_from("<qqi", plain, off)
        off += 20
        rows.setdefault(sid, (int(silver), int(gold), int(stock)))
    if off != len(plain):
        log.warning("价目表尾部多余 %d 字节（已忽略）", len(plain) - off)
    return rows


def _load() -> dict[str, tuple[int, int, int]]:
    global _rows, _mtime
    try:
        mtime = os.path.getmtime(BLOCK_PATH)
    except OSError:
        if _rows is None:
            _rows = {}
        return _rows
    if _rows is not None and mtime == _mtime:
        return _rows
    try:
        with open(BLOCK_PATH, "rb") as fh:
            _rows = _parse(_unpack_stream(fh.read()))
        log.info("价目表已载入：%d 条（%s）", len(_rows), os.path.basename(BLOCK_PATH))
    except (OSError, ValueError, lzma.LZMAError) as exc:
        _rows = {}
        log.warning("价目表载入失败（%s），购买只认 22/1 货架价", exc)
    _mtime = mtime
    return _rows


def rows() -> dict[str, tuple[int, int, int]]:
    """systemId -> (银币价[分], 金币价, 库存)。只读副本。"""
    with _lock:
        return dict(_load())


def row(system_id: str) -> tuple[int, int, int] | None:
    with _lock:
        return _load().get(system_id)


def reset_cache() -> None:
    """测试/热重载用。"""
    global _rows, _mtime
    with _lock:
        _rows = None
        _mtime = None
