"""摩擦片只在出线打滑时磨损（口径同开源 rf4server 的 reel_fight_wear）。

用户口径：摩擦片是线杯转动才减耐久。服务端能看到客户端 17/9 里的
实测线载（`epfoccjnimj`）与泄力（`cdjnfjinpom`）：
  * 搏鱼中且线载 > 泄力 × 1.05 -> 打滑，按真实间隔累计秒数磨损；
  * 没超泄力（线杯被泄力器锁住）、挂底（不是搏鱼）、锁轮（泄力 +∞）
    都不磨。
"""
import importlib
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rf4server import handlers, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, dbutil, rigs, wear


class BrakeSlipMathTests(unittest.TestCase):
    """档位曲线与磨损点折算（不碰数据库）。"""

    def test_ratio_curve_matches_open_source(self) -> None:
        # ≤24 档：0.0001% / 41.7s；25~29 档按官方曲线递增。
        self.assertAlmostEqual(wear.brake_slip_ratio(None), 1e-6)
        self.assertAlmostEqual(wear.brake_slip_ratio(0), 1e-6)
        self.assertAlmostEqual(wear.brake_slip_ratio(24), 1e-6)
        self.assertAlmostEqual(wear.brake_slip_ratio(25), 0.000025)
        self.assertAlmostEqual(wear.brake_slip_ratio(27), 0.000075)
        self.assertAlmostEqual(wear.brake_slip_ratio(29), 0.0001)
        # 越界档位贴边界，不抛错。
        self.assertAlmostEqual(wear.brake_slip_ratio(-3), 1e-6)
        self.assertAlmostEqual(wear.brake_slip_ratio(99), 0.0001)

    def test_points_for_slip_seconds(self) -> None:
        # 29 档 41.7 秒 = 0.01% 寿命 = 25 点（总量 250000 点）。
        self.assertAlmostEqual(wear.brake_wear_points(41.7, 29), 25.0)
        self.assertAlmostEqual(wear.brake_wear_points(83.4, 29), 50.0)
        self.assertAlmostEqual(wear.brake_wear_points(41.7, 10), 0.25)
        self.assertEqual(wear.brake_wear_points(0, 29), 0.0)
        self.assertEqual(wear.brake_wear_points(-1.0, 29), 0.0)


class BrakeMigrationTests(unittest.TestCase):
    """旧库里的摩擦片记录是线杯圈数，连接时必须一次性换成磨损点。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-brake-migrate-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)

    def tearDown(self) -> None:
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def test_legacy_turns_are_converted_once(self) -> None:
        guid = b"B" * 16
        c = sqlite3.connect(self.db)
        c.execute(
            """CREATE TABLE item_wear(
                userid INTEGER NOT NULL,
                owner_guid BLOB NOT NULL,
                part TEXT NOT NULL,
                used REAL NOT NULL DEFAULT 0,
                broken INTEGER NOT NULL DEFAULT 0,
                at INTEGER NOT NULL,
                PRIMARY KEY(userid, owner_guid, part)
            )"""
        )
        # 旧口径：12,500,000 圈 = 50%（上限 25,000,000 圈）。
        c.execute("INSERT INTO item_wear VALUES(?,?,?,?,?,?)",
                  (7, guid, "reel.brake", 12_500_000.0, 0, 0))
        c.commit()
        c.close()

        self.assertAlmostEqual(wear.cond(7, guid, "reel.brake"), 0.5)
        self.assertAlmostEqual(wear.used(7, guid, "reel.brake"), 125_000.0)
        # 重新连接（新线程本地连接）不能把已经换成点的记录再乘一次。
        dbutil.close_cached()
        self.assertAlmostEqual(wear.used(7, guid, "reel.brake"), 125_000.0)
        self.assertAlmostEqual(wear.cond(7, guid, "reel.brake"), 0.5)


class BrakeSlipHandlerTests(unittest.TestCase):
    """17/9 打滑 -> 摩擦片磨损的实际结算路径。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rf4-brake-slip-")
        self.db = str(Path(self.temp.name) / "accounts.db")
        self.patches = []
        for path in (Path(__file__).resolve().parents[1] / "rf4state").glob("*.py"):
            module = importlib.import_module("rf4state." + path.stem)
            if hasattr(module, "DB"):
                redirect = patch.object(module, "DB", self.db)
                redirect.start()
                self.patches.append(redirect)
        self.uid = accounts.create("Brake slip angler")
        self.sess = PlayerSession("brake-slip", self.uid, "Brake slip angler", 2)
        self.h = self.handler()
        by_class = {}
        for guid in self.h._backpack_template_map():
            definition = items.item_definition(
                self.h._system_id_of(self.sess, guid) or "")
            if definition:
                by_class.setdefault(definition[1], guid)
        self.rod = by_class[3]
        self.reel = by_class[6]
        rigs.save(self.uid, self.rod, {
            "type": 1, "name": "brake-slip", "line": None,
            "reel": self.reel, "comps": [], "tip": None,
            "settings": {"cneblbfjidi": 29},
        })
        self.st = self.h._rig_state(self.uid, self.rod)
        self.st["in_water"] = True

    def tearDown(self) -> None:
        dbutil.close_cached()
        for redirect in reversed(self.patches):
            redirect.stop()
        self.temp.cleanup()

    def handler(self) -> Handlers:
        handler = Handlers(Templates())
        handler._maintain_tours = Mock()
        handler._schedule_rig_push = Mock()
        handler._push_element_refresh = Mock()
        handler._push_removed_guids = Mock()
        return handler

    @staticmethod
    def report(*, load: float, drag: float, fighting: bool = True) -> dict:
        return {
            "epfoccjnimj": load,
            "cdjnfjinpom": drag,
            "gilhgpedkhc": fighting,
        }

    def test_template_reel_has_friction_washer(self) -> None:
        self.assertIn("reel.brake", self.h._wear_parts(self.sess, self.reel))

    def test_slip_wears_and_interval_is_used(self) -> None:
        before = wear.cond(self.uid, self.reel, "reel.brake")
        # 首条打滑没有上一条间隔：按 BRAKE_SLIP_FIRST_TICK 兜底。
        self.h._wear_brake_slip(
            self.sess, self.rod, self.st,
            self.report(load=10.0, drag=5.0), 1000.0)
        first = wear.cond(self.uid, self.reel, "reel.brake")
        expect = wear.brake_wear_points(wear.BRAKE_SLIP_FIRST_TICK, 29) / 250000.0
        self.assertAlmostEqual(before - first, expect, places=12)
        # 1 秒后的第二条按真实间隔 1.0 秒记账。
        self.h._wear_brake_slip(
            self.sess, self.rod, self.st,
            self.report(load=10.0, drag=5.0), 1001.0)
        second = wear.cond(self.uid, self.reel, "reel.brake")
        self.assertAlmostEqual(first - second, wear.brake_wear_points(1.0, 29) / 250000.0,
                               places=12)

    def test_no_wear_without_exceeding_drag(self) -> None:
        before = wear.cond(self.uid, self.reel, "reel.brake")
        # 线载等于泄力：线杯被锁住，不磨。
        self.h._wear_brake_slip(
            self.sess, self.rod, self.st,
            self.report(load=5.0, drag=5.0), 1000.0)
        # 1.05 倍死区内也不磨（官服 1.04× 零磨损）。
        self.h._wear_brake_slip(
            self.sess, self.rod, self.st,
            self.report(load=5.2, drag=5.0), 1001.0)
        self.assertAlmostEqual(before, wear.cond(self.uid, self.reel, "reel.brake"))

    def test_snag_does_not_wear(self) -> None:
        before = wear.cond(self.uid, self.reel, "reel.brake")
        # 挂底：线载远超泄力，但不是搏鱼（线杯被地形卡住不转）。
        self.h._wear_brake_slip(
            self.sess, self.rod, self.st,
            self.report(load=50.0, drag=5.0, fighting=False), 1000.0)
        self.assertAlmostEqual(before, wear.cond(self.uid, self.reel, "reel.brake"))

    def test_locked_drag_infinite_does_not_wear(self) -> None:
        before = wear.cond(self.uid, self.reel, "reel.brake")
        # 锁轮档客户端泄力是 +∞：不出线，不磨。
        self.h._wear_brake_slip(
            self.sess, self.rod, self.st,
            self.report(load=50.0, drag=math.inf), 1000.0)
        self.assertAlmostEqual(before, wear.cond(self.uid, self.reel, "reel.brake"))

    def test_worn_out_ends_the_cast(self) -> None:
        # 只剩 0.05 点：首条兜底 0.3 秒按 29 档要磨 0.18 点，必定磨穿。
        wear.tick(self.uid, self.reel, "reel.brake", wear.LIMITS["reel.brake"] - 0.05)
        with patch.object(self.h, "_end_broken_cast") as ended:
            self.h._wear_brake_slip(
                self.sess, self.rod, self.st,
                self.report(load=10.0, drag=5.0), 1000.0)
        self.assertEqual(wear.cond(self.uid, self.reel, "reel.brake"), 0.0)
        ended.assert_called_once()

    def test_brake_wear_scaled_by_oil_durability(self) -> None:
        # 轮油耐久加成 200%：摩擦片打滑磨损量减半。
        before = wear.cond(self.uid, self.reel, "reel.brake")
        with patch.object(self.h, "_reel_oil_state",
                          return_value=("sb_e_reel_oil", 2.0)):
            self.h._wear_brake_slip(
                self.sess, self.rod, self.st,
                self.report(load=10.0, drag=5.0), 1000.0)
        after = wear.cond(self.uid, self.reel, "reel.brake")
        expect = wear.brake_wear_points(wear.BRAKE_SLIP_FIRST_TICK, 29) / 2.0 / 250000.0
        self.assertAlmostEqual(before - after, expect, places=12)

    def test_on_tension_settles_slip_even_if_break_disabled(self) -> None:
        with patch.object(handlers, "PULL_BREAK_ENABLED", False), \
                patch.object(self.h, "_tension_guids", return_value=(self.rod, None)), \
                patch.object(self.h, "_decode_tension_report",
                             return_value=self.report(load=10.0, drag=5.0)), \
                patch.object(self.h, "_wear_brake_slip") as slip:
            self.h._on_tension(self.sess, b"")
        slip.assert_called_once()


if __name__ == "__main__":
    unittest.main()
