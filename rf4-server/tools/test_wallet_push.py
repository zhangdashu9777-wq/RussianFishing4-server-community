"""2/3 余额推送（网络类型 324 = ljmjfhcebbe）的离线回归（2026-10-31）。

背景：官服在购买回执（22/2 → 804）之前先推一条 2/3，客户端
`RF4.Client.UI.HUD.RHUDPlayerCoinsWidget.ekpoeaelhio(hljfpolpjeg, pkdlooielib)`
把它写进 HUD 的银币/金币文本，这是购买后数字实时刷新的唯一通道。

本脚本做三件事：
1. 用 `rf4proto.phoenix` 编码两条合成的 2/3 余额样本，要求逐字节一致；
2. 用 `dtomodel` 按 324 的布局解回来，确认字段顺序是
   「+0x18 pkdlooielib 银币(分) → +0x10 hljfpolpjeg 金币」；
3. 直接调用 `Handlers._push_wallet`，用假连接捕获它发出的 payload，
   验证推送内容与账号余额一致。

用法：
    python tools/test_wallet_push.py
"""
from __future__ import annotations

import os
import struct
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rf4proto import phoenix as px  # noqa: E402
from rf4server import dtomodel, handlers, items  # noqa: E402

# 合成的两条钱包 2/3 消息，模拟一笔 1100 分的消费。
SYNTHETIC = [
    bytes.fromhex(
        "030335323401000144010000c422000000000000190000000000000001"),
    bytes.fromhex(
        "030335323401000144010000781e000000000000190000000000000001"),
]
SYNTHETIC_SILVER = [8_900, 7_800]
SYNTHETIC_GOLD = [25, 25]


def build(silver: int, gold: int) -> bytes:
    """按 324 的写序（银币在前、金币在后）构造 2/3 payload。"""
    body = struct.pack("<qq", int(silver), int(gold))
    return px.REQUEST_PREFIX + px.encode_args(
        [px.enc_object(324, body)], tail=1)


def check_synthetic_bytes() -> None:
    for i, want in enumerate(SYNTHETIC):
        got = build(SYNTHETIC_SILVER[i], SYNTHETIC_GOLD[i])
        assert got == want, (
            f"第 {i + 1} 条与合成样本不一致\n样本 {want.hex()}\n重建 {got.hex()}")
    print(f"[通过] 两条合成 2/3 逐字节比对（{len(SYNTHETIC)} 条）")


def check_layout() -> None:
    lay = items.layouts()
    rec = lay.get(324)
    assert rec is not None, "dto_layouts 缺 324"
    assert rec["dto"] == "ljmjfhcebbe", rec["dto"]
    names = [f["name"] for f in rec["fields"]]
    assert names == ["pkdlooielib", "hljfpolpjeg"], names
    silver, gold = SYNTHETIC_SILVER[0], SYNTHETIC_GOLD[0]
    # 12 = 5 字节签名 + count/flag 2 + typed 标记 1 + 类型号 4
    fields, end = dtomodel.decode_body(lay, 324, SYNTHETIC[0], 12)
    assert end == len(SYNTHETIC[0]) - 1, (end, len(SYNTHETIC[0]))
    assert fields["pkdlooielib"] == silver, fields["pkdlooielib"]
    assert fields["hljfpolpjeg"] == gold, fields["hljfpolpjeg"]
    print(f"[通过] 324 布局：银币(分)={fields['pkdlooielib']} "
          f"金币={fields['hljfpolpjeg']}，尾部 1 字节标记={SYNTHETIC[0][-1]}")


class FakeConn:
    """只记录 push 的假连接。"""

    def __init__(self) -> None:
        self.sent: list[tuple[int, int, bytes]] = []

    def push(self, main: int, sub: int, payload: bytes) -> None:
        self.sent.append((main, sub, payload))


def check_handler_push() -> None:
    old_money, old_gold = handlers.accounts.get_money, handlers.accounts.get_gold
    handlers.accounts.get_money = lambda uid: SYNTHETIC_SILVER[0]
    handlers.accounts.get_gold = lambda uid: SYNTHETIC_GOLD[0]
    try:
        h = object.__new__(handlers.Handlers)
        conn = FakeConn()
        h._conn = conn
        sess = SimpleNamespace(userid=5_350_331)
        handlers.Handlers._push_wallet(h, sess)
    finally:
        handlers.accounts.get_money = old_money
        handlers.accounts.get_gold = old_gold
    assert len(conn.sent) == 1, conn.sent
    main, sub, payload = conn.sent[0]
    assert (main, sub) == (2, 3), (main, sub)
    assert payload == SYNTHETIC[0], payload.hex()
    print("[通过] _push_wallet 发出的 2/3 与合成样例一致")


def main() -> None:
    check_synthetic_bytes()
    check_layout()
    check_handler_push()
    print("全部通过")


if __name__ == "__main__":
    main()
