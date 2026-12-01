"""1/12 地图对象的天气计划：时间对齐、随机生成与水温周期。

模板来自 2026-10-25 官服抓包，计划里的天编号写死为 98482；客户端按当前
天编号（2026-11-06 实测 98767）查询时永远找不到
``current & next weather info not found``，天气不再变化。现在改为按
``data/weather_rules.json`` 程序化生成。
"""

from __future__ import annotations

import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from rf4server import dtomodel, templates, weather

ROOT = Path(__file__).resolve().parents[1]
MAPS = json.loads((ROOT / "data" / "templates" / "maps.json").read_text(encoding="utf-8"))["maps"]
SAMPLE = bytes.fromhex(MAPS["level_001_lake"]["payload"])
NOW = dt.datetime(2026, 11, 6, 7, 30, tzinfo=dt.timezone.utc).timestamp()
AMBER = "level_014_carp_lake"    # 琥珀湖
COPPER = "level_018_moskitnoe"   # 铜湖
MEDVED = "level_007_grass_lake"  # 梅德韦杰湖


def plan_items(payload: bytes) -> list[dict]:
    lay = dtomodel.Layouts()
    obj, _ = dtomodel.decode_body(lay, weather.TYPE_MAP_OBJECT, payload, 5)
    arr = obj[weather.PLAN_FIELD]["fields"][weather.PLAN_ITEMS]
    return arr["items"]


def forecast_items(payload: bytes) -> list[dict]:
    lay = dtomodel.Layouts()
    obj, _ = dtomodel.decode_body(lay, weather.TYPE_MAP_OBJECT, payload, 5)
    arr = obj[weather.FORECAST_FIELD]["fields"][weather.FORECAST_ITEMS]
    return arr["items"]


def climate_baseline(payload: bytes) -> dict[int, tuple[float, float]]:
    out = {}
    for item in plan_items(payload):
        fields = item["fields"]
        out[int(fields["haajpciicbp"])] = (float(fields["bbhikbamime"]),
                                           float(fields["damibkhkjlm"]))
    return out


class WeatherPlanTest(unittest.TestCase):
    def test_day_number_matches_client_log(self):
        captured = dt.datetime(2026, 10, 25, 10, 26, tzinfo=dt.timezone.utc)
        self.assertEqual(weather.day_number(captured.timestamp()), 98482)
        self.assertEqual(weather.day_number(NOW - 1801), 98766)
        self.assertEqual(weather.day_number(NOW - 1800), 98767)
        self.assertEqual(weather.day_number(NOW), 98767)
        self.assertEqual(weather.day_number(NOW + 1799), 98767)
        self.assertEqual(weather.day_number(NOW + 1800), 98768)

    def test_refresh_rewrites_day_and_keeps_hours(self):
        out = weather.refresh(SAMPLE, now=NOW)
        self.assertEqual(out[:5], SAMPLE[:5])          # DTO205 头不变
        items = plan_items(out)
        self.assertEqual(len(items), 48)
        days = {item["fields"]["beoopenpagb"] for item in items}
        self.assertEqual(days, {98767, 98768})
        hours = [item["fields"]["haajpciicbp"] for item in items]
        self.assertEqual(sorted(hours), sorted(list(range(24)) * 2))

    def test_refresh_moves_forecast_days(self):
        after = forecast_items(weather.refresh(SAMPLE, now=NOW))
        self.assertEqual(len(after), weather.FORECAST_DAYS)
        self.assertEqual([row["fields"][weather.FORECAST_DAY] for row in after],
                         [98767 + i for i in range(weather.FORECAST_DAYS)])

    def test_disabled_weather_rebases_dates_without_changing_forecast_values(self):
        original = [dict(item["fields"]) for item in forecast_items(SAMPLE)]
        with patch.object(weather, "_rules", return_value={"enabled": False}):
            out = weather.refresh(SAMPLE, now=NOW)
        self.assertEqual({item["fields"]["beoopenpagb"] for item in plan_items(out)},
                         {98767, 98768})
        actual = [dict(item["fields"]) for item in forecast_items(out)]
        for i, fields in enumerate(original):
            fields[weather.FORECAST_DAY] = 98767 + i
            del fields["_off"]
        for fields in actual:
            del fields["_off"]
        self.assertEqual(actual, original)

    def test_weather_values_stay_near_climate(self):
        base = climate_baseline(SAMPLE)
        rules = weather._rules()
        air_jitter = float(rules["daily"]["air_jitter"]) + float(rules["hourly"]["air_jitter"])
        wind_hi = float(rules["daily"]["wind_factor"][1]) * (
            1 + float(rules["hourly"]["wind_jitter"]))
        wind_cfg = weather._wind_rules("level_001_lake", rules)
        for item in plan_items(weather.refresh(SAMPLE, now=NOW)):
            fields = item["fields"]
            hour = int(fields["haajpciicbp"])
            air0, wind0 = base[hour]
            self.assertLessEqual(abs(fields["bbhikbamime"] - air0), air_jitter + 0.01)
            wind = fields["damibkhkjlm"]
            if wind_cfg:
                # 独立风速规则的地图不再贴模板气候基线，只看该图的 range
                lo, hi = (float(v) for v in wind_cfg["range"])
                self.assertGreaterEqual(wind, lo - 0.01)
                self.assertLessEqual(wind, hi + 0.01)
            else:
                self.assertGreaterEqual(wind, 0.0)
                self.assertLessEqual(wind, wind0 * wind_hi + 0.01)
            self.assertGreaterEqual(fields["kbjjjifkhmk"], 0.0)
            self.assertLessEqual(fields["kbjjjifkhmk"], 1.0)
            self.assertGreaterEqual(fields["pmfdekaclke"], 0.0)
            self.assertLessEqual(fields["pmfdekaclke"], 1.0)
            self.assertIn(fields["dlaehohkmap"], range(9))

    def test_wind_bands_split_normal_and_storm(self):
        """非挪威海地图：正常日 1~7 m/s、特殊日 8~15 m/s，约 20% 的天特殊。"""
        rules = weather._rules()
        rules = json.loads(json.dumps(rules))  # 深拷贝，避免临时调试权重影响
        rules["daily"]["weather_weights"] = list(weather.WEATHER_WEIGHTS)
        place = "level_001_lake"
        cfg = weather._wind_rules(place, rules)
        self.assertTrue(cfg, "缺少 _default 风速规则")
        typical = [v / 3.6 for v in cfg["typical"]]
        storm = [v / 3.6 for v in cfg["storm"]]
        self.assertAlmostEqual(typical[0], 1.0, places=1)
        self.assertAlmostEqual(typical[1], 7.0, places=1)
        self.assertAlmostEqual(storm[0], 8.0, places=1)
        self.assertAlmostEqual(storm[1], 15.0, places=1)

        days = 500
        special = 0
        for i in range(days):
            day = weather.DAY_NUMBER + i
            daily = weather._daily(place, day, rules)
            band = daily["wind_band"]
            self.assertIsNotNone(band)
            if daily["type"] == "thunderstorm":
                # 雷雨天单独走 7~15 m/s，不计入正常/特殊日比例
                for hour in range(24):
                    _air, wind, _cloud, _rain, _thunder, _fog = weather._hourly(
                        place, day, hour, rules, daily)
                    wind /= 3.6
                    self.assertGreaterEqual(wind, 7.0 - 0.01)
                    self.assertLessEqual(wind, 15.0 + 0.01)
                continue
            is_storm = band[0] >= cfg["storm"][0]
            special += 1 if is_storm else 0
            for hour in range(24):
                _air, wind, _cloud, _rain, _thunder, _fog = weather._hourly(
                    place, day, hour, rules, daily)
                wind /= 3.6
                if is_storm:
                    self.assertGreaterEqual(wind, storm[0] - 0.01)
                    self.assertLessEqual(wind, storm[1] + 0.01)
                else:
                    self.assertGreaterEqual(wind, typical[0] - 0.01)
                    self.assertLessEqual(wind, typical[1] + 0.01)
        self.assertAlmostEqual(special / days, 0.2, delta=0.06)

    def test_north_sea_keeps_its_own_wind_range(self):
        """挪威海不受 15 m/s 上限约束，也不启用分档 clamp。"""
        rules = weather._rules()
        cfg = weather._wind_rules("level_012_north_sea", rules)
        self.assertAlmostEqual(cfg["range"][1] / 3.6, 23.0, places=1)
        self.assertFalse(cfg.get("strict_band"))

    def test_generation_is_deterministic(self):
        once = weather.refresh(SAMPLE, now=NOW)
        self.assertEqual(weather.refresh(SAMPLE, now=NOW), once)
        # 隔天必须换一套天气，否则“随机”没有意义
        self.assertNotEqual(weather.refresh(SAMPLE, now=NOW + 3600), once)

    def test_water_cycle_for_amber_and_copper(self):
        for place in (AMBER, COPPER, MEDVED):
            for cycle in range(-3, 4):
                start = weather.DAY_NUMBER + cycle * weather.CYCLE_DAYS
                states = [weather.water_state(place, start + i)
                          for i in range(weather.CYCLE_DAYS)]
                runs: list[list[int]] = []
                for state in states:
                    if runs and runs[-1][0] == state:
                        runs[-1][1] += 1
                    else:
                        runs.append([state, 1])
                self.assertEqual([run[0] for run in runs], [1, 2, 3], place)
                n_normal, n_rising, n_falling = (run[1] for run in runs)
                self.assertTrue(5 <= n_normal <= 8, (place, n_normal))
                self.assertTrue(2 <= n_rising <= 4, (place, n_rising))
                self.assertTrue(3 <= n_falling <= 6, (place, n_falling))
                self.assertEqual(n_normal + n_rising + n_falling, weather.CYCLE_DAYS)

    def test_other_maps_hide_water_state(self):
        # 原版只有三张湖有水温，其它地图的预报只显示天气和风力（0 = 隐藏）
        for place in ("level_001_lake", "level_012_north_sea", "level_009_ahtuba"):
            for day in range(weather.DAY_NUMBER, weather.DAY_NUMBER + 30):
                self.assertEqual(weather.water_state(place, day), 0, (place, day))

    def test_forecast_and_hourly_share_water_state(self):
        rules = weather._rules()
        for place in (AMBER, COPPER, MEDVED):
            out = weather.refresh(bytes.fromhex(MAPS[place]["payload"]), now=NOW)
            hours = {int(item["fields"]["haajpciicbp"]): item["fields"]["fjokenmhgml"]
                     for item in plan_items(out)}
            for row in forecast_items(out):
                day = int(row["fields"][weather.FORECAST_DAY])
                self.assertEqual(row["fields"]["fjokenmhgml"],
                                 weather.water_state(place, day, rules))
                if day == 98767:
                    self.assertEqual(hours[0], weather.water_state(place, day, rules))

    def test_debug_info(self):
        info = weather.debug_info(AMBER, now=NOW)
        self.assertEqual(info["day"], 98767)
        self.assertEqual(len(info["places"]), 1)
        self.assertEqual(len(info["places"][0]["days"]), weather.FORECAST_DAYS)
        self.assertIn(info["places"][0]["days"][0]["water"], (1, 2, 3))

    def test_non_map_payload_is_untouched(self):
        self.assertEqual(weather.refresh(b"\x01\x64\x00\x00\x00xx"), b"\x01\x64\x00\x00\x00xx")

    def test_map_object_uses_current_day(self):
        tpl = templates.Templates()
        with patch.object(templates.time, "time", return_value=NOW):
            obj = tpl.map_object("level_001_lake")
            self.assertIs(tpl.map_object("level_001_lake"), obj)
        with patch.object(templates.time, "time", return_value=NOW + 1800):
            next_obj = tpl.map_object("level_001_lake")
        self.assertEqual({item["fields"]["beoopenpagb"] for item in plan_items(obj)},
                         {98767, 98768})
        self.assertEqual({item["fields"]["beoopenpagb"] for item in plan_items(next_obj)},
                         {98768, 98769})
        self.assertIsNone(tpl.map_object(None))
        self.assertIsNone(tpl.map_object("level_999_missing"))

    def test_norway_sea_wind_rule(self):
        # 游戏里显示 0~23 米每秒、正常 4~6、极端 23；windSpeed 内部是 km/h
        place = "level_012_north_sea"
        rules = weather._rules()
        rules = json.loads(json.dumps(rules))
        rules["daily"]["weather_weights"] = list(weather.WEATHER_WEIGHTS)
        cfg = rules["wind_overrides"][place]
        lo, hi = cfg["range"]
        self.assertAlmostEqual(hi / 3.6, 23.0, places=3)
        self.assertAlmostEqual(cfg["typical"][0] / 3.6, 4.0, places=3)
        raw = bytes.fromhex(MAPS[place]["payload"])
        out = weather.refresh(raw, now=NOW)
        self.assertTrue(all(lo <= item["fields"]["damibkhkjlm"] <= hi
                            for item in plan_items(out)))
        self.assertTrue(all(lo <= row["fields"]["emhjgbohcij"] <= hi
                            for row in forecast_items(out)))
        bases = [weather._daily(place, weather.DAY_NUMBER + i, rules)["wind_base"]
                 for i in range(200)]
        typical = sum(1 for base in bases if 4 <= base / 3.6 <= 8) / len(bases)
        storm = sum(1 for base in bases if base / 3.6 > 12) / len(bases)
        self.assertGreaterEqual(typical, 0.85)
        self.assertGreaterEqual(storm, 0.005)

    def test_weather_cache_key_tracks_rules(self):
        # 改 weather_rules.json 后旧缓存必须失效，缓存键要带规则版本
        tpl = templates.Templates()
        tpl.map_object("level_001_lake")
        keys = list(tpl._weather_cache)
        self.assertTrue(keys)
        self.assertEqual(keys[0][2], weather.rules_version())

    def test_eight_weather_types_and_thunderstorm_is_rare(self):
        """8 种天气档位都要可能抽到，雷雨保持低概率。"""
        rules = weather._rules()
        rules = json.loads(json.dumps(rules))  # 深拷贝，避免临时调试权重影响
        rules["daily"]["weather_weights"] = list(weather.WEATHER_WEIGHTS)
        place = "level_001_lake"
        counts: dict[str, int] = {}
        days = 2000
        for i in range(days):
            daily = weather._daily(place, weather.DAY_NUMBER + i, rules)
            key = daily["type"]
            counts[key] = counts.get(key, 0) + 1
            self.assertIn(daily["icon"], range(6))
        self.assertEqual(set(counts), set(weather.WEATHER_TYPES))
        self.assertGreater(counts["thunderstorm"] / days, 0.03)
        self.assertLess(counts["thunderstorm"] / days, 0.08)

    def test_thunderstorm_hours_carry_thunder_and_clear_days_do_not(self):
        rules = weather._rules()
        rules = json.loads(json.dumps(rules))
        rules["daily"]["weather_weights"] = list(weather.WEATHER_WEIGHTS)
        place = "level_001_lake"
        day = next(
            weather.DAY_NUMBER + i for i in range(2000)
            if weather._daily(place, weather.DAY_NUMBER + i, rules)["type"] == "thunderstorm")
        daily = weather._daily(place, day, rules)
        for hour in range(24):
            _air, _wind, cloud, rain, thunder, fog = weather._hourly(
                place, day, hour, rules, daily)
            self.assertGreaterEqual(cloud, 0.85)
            self.assertGreaterEqual(rain, 0.75)
            self.assertGreaterEqual(thunder, 0.70)
            self.assertGreater(fog, 0.0)
        clear = next(
            weather.DAY_NUMBER + i for i in range(2000)
            if weather._daily(place, weather.DAY_NUMBER + i, rules)["type"] == "clear")
        daily = weather._daily(place, clear, rules)
        for hour in range(24):
            _air, _wind, _cloud, _rain, thunder, _fog = weather._hourly(
                place, clear, hour, rules, daily)
            self.assertEqual(thunder, 0.0)

    def test_plan_wire_carries_thunderstorm_fields(self):
        rules = weather._rules()
        place = "level_001_lake"
        day = next(
            weather.DAY_NUMBER + i for i in range(2000)
            if weather._daily(place, weather.DAY_NUMBER + i, rules)["type"] == "thunderstorm")
        payload = weather._encode_plan(place, day, rules)
        obj, _ = dtomodel.decode_body(
            weather._layouts(), weather.PLAN_CREATE_TYPE, payload, 5)
        items = obj[weather.PLAN_ITEMS]["items"]
        self.assertEqual(len(items), 48)
        storm_rows = [item["fields"] for item in items
                      if int(item["fields"]["beoopenpagb"]) == day]
        self.assertTrue(storm_rows)
        for fields in storm_rows:
            self.assertGreaterEqual(fields["cfejimakdcm"], 0.70)
            self.assertGreater(fields["ickhcdmdhih"], 0.0)

    def test_thunderstorm_wind_starts_at_7_and_reaches_map_limit(self):
        """雷雨天普通图 7~15 m/s，挪威海 7~23 m/s。"""
        rules = weather._rules()
        rules = json.loads(json.dumps(rules))
        rules["daily"]["weather_weights"] = list(weather.WEATHER_WEIGHTS)
        for place, limit in (("level_001_lake", 15.0), ("level_012_north_sea", 23.0)):
            day = next(
                weather.DAY_NUMBER + i for i in range(4000)
                if weather._daily(place, weather.DAY_NUMBER + i, rules)["type"] == "thunderstorm")
            daily = weather._daily(place, day, rules)
            self.assertGreaterEqual(daily["wind_base"] / 3.6, 7.0 - 0.01)
            self.assertLessEqual(daily["wind_base"] / 3.6, limit + 0.01)
            for hour in range(24):
                _air, wind, _cloud, _rain, _thunder, _fog = weather._hourly(
                    place, day, hour, rules, daily)
                self.assertGreaterEqual(wind / 3.6, 7.0 - 0.01)
                self.assertLessEqual(wind / 3.6, limit + 0.01)

    def test_forecast_icon_comes_from_weather_profile(self):
        rules = weather._rules()
        place = "level_001_lake"
        payload = weather._encode_forecast(place, weather.DAY_NUMBER, rules)
        obj, _ = dtomodel.decode_body(weather._layouts(), 203, payload, 5)
        rows = obj[weather.FORECAST_ITEMS]["items"]
        for index, row in enumerate(rows):
            fields = row["fields"]
            daily = weather._daily(place, weather.DAY_NUMBER + index, rules)
            self.assertEqual(fields["fbmkojollkc"], daily["icon"])
            self.assertIn(fields["fbmkojollkc"], range(6))

    def test_every_map_plan_is_refreshable(self):
        for name, rec in MAPS.items():
            raw = bytes.fromhex(rec["payload"])
            out = weather.refresh(raw, now=NOW)
            self.assertEqual(out[:5], raw[:5], name)
            self.assertEqual(len(plan_items(out)), 48, name)
            self.assertEqual(len(forecast_items(out)), weather.FORECAST_DAYS, name)


if __name__ == "__main__":
    unittest.main()
