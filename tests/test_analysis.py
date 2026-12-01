import math
import random
import unittest
from datetime import date, timedelta

from solar import analysis, db, weather

TODAY = date(2026, 11, 30)
LOC = (40.76, 107.39)


def tilt_factor(tilt, d):
    """不同倾角的季节差异：倾角大的冬天相对更好，倾角小的夏天相对更好（幅度可达 ±25%）。"""
    doy = d.timetuple().tm_yday
    winter = math.cos(2 * math.pi * (doy - 355) / 365)     # 冬至 = 1，夏至 = -1
    return 1 + (tilt - 25) / 25 * 0.25 * winter


def build(days=430, dirty_days=0, dirt=0.15, fault_days=0, clean_day=None, tilts=None, seed=1):
    """6 座电站：倾角各不相同。可选：站4 最近 dirty_days 天逐渐积灰，站5 最近 fault_days 天突发故障。"""
    rnd = random.Random(seed)
    conn = db.connect(":memory:")
    weather.set_default_location(conn, *LOC, "临河")
    key = weather.loc_key(*LOC)
    caps = [128, 50, 120, 66, 100, 96]
    tilts = tilts or [10, 15, 20, 30, 35, 45]
    ids = [db.create_station(conn, {"name": f"站{i}", "capacity_kwp": c, "price": 0.2829})["id"]
           for i, c in enumerate(caps)]
    rows = []
    for back in range(days, 0, -1):
        d = TODAY - timedelta(days=back)
        doy = d.timetuple().tm_yday
        season = 4.0 + 2.6 * math.sin(2 * math.pi * (doy - 80) / 365)
        ghi = season * rnd.choice([1.0, 1.0, 0.9, 0.6, 0.35])            # 阴晴变化
        conn.execute("INSERT INTO weather (loc, day, ghi, code, forecast) VALUES (?, ?, ?, 0, 0)",
                     (key, d.isoformat(), round(ghi, 3)))
        for i, (sid, cap) in enumerate(zip(ids, caps)):
            pr = 0.82 * tilt_factor(tilts[i], d) * rnd.uniform(0.97, 1.03)
            if i == 4 and back <= dirty_days and not (clean_day is not None and back <= clean_day):
                pr *= 1 - dirt * (dirty_days - back + 1) / dirty_days
            if i == 5 and back <= fault_days:
                pr *= 0.5
            rows.append((sid, d.isoformat(), round(cap * ghi * pr, 1)))
    with conn:
        conn.executemany("INSERT INTO generation (station_id, day, kwh) VALUES (?, ?, ?)", rows)
    for i in range(0, 4):  # 预报：今天起 4 天
        d = TODAY + timedelta(days=i)
        conn.execute("INSERT INTO weather (loc, day, ghi, code, tmax, tmin, forecast) VALUES (?, ?, ?, 0, 5, -8, 1)",
                     (key, d.isoformat(), 3.0))
    conn.commit()
    return conn, ids, caps


def by_name(perf):
    return {r["name"]: r for r in perf["stations"]}


class AnalysisTest(unittest.TestCase):
    def test_different_tilts_no_false_alarm_in_winter(self):
        """倾角各异的电站进入冬季：与往年同期比，不应误报。"""
        conn, ids, caps = build()
        perf = analysis.analyze(conn, TODAY)
        self.assertEqual(perf["method"], "yoy")
        bad = [r for r in perf["stations"] if r["advice"] != "ok"]
        self.assertEqual(bad, [])
        self.assertEqual(perf["summary"]["yoy"], 6)

    def test_old_short_baseline_would_have_misfired(self):
        """对照：同样的数据只与最近 30 天比较，倾角差异会让低倾角电站看起来“下降”。"""
        conn, ids, caps = build()
        perf = analysis.analyze(conn, TODAY)
        r = by_name(perf)["站0"]   # 10° 倾角，冬季相对表现变差
        # 往年同期对比几乎没有变化
        self.assertLess(abs(r["drop"]), 0.04)

    def test_detects_dirt_and_fault_with_history(self):
        conn, ids, caps = build(dirty_days=25, dirt=0.18, fault_days=5)
        perf = analysis.analyze(conn, TODAY)
        by = by_name(perf)
        self.assertEqual(by["站5"]["advice"], "fault", by["站5"])
        self.assertEqual(by["站4"]["advice"], "clean", by["站4"])
        for n in ("站0", "站1", "站2", "站3"):
            self.assertEqual(by[n]["advice"], "ok", (n, by[n]))
            self.assertEqual(by[n]["loss_kwh_30"], 0)
        self.assertGreater(by["站4"]["loss_kwh_30"], 0)
        self.assertGreater(by["站5"]["loss_kwh_30"], by["站4"]["loss_kwh_30"])
        self.assertAlmostEqual(by["站5"]["loss_yuan_30"], by["站5"]["loss_kwh_30"] * 0.2829, places=0)
        self.assertEqual(perf["stations"][0]["name"], "站5")
        self.assertFalse(by["站4"]["low_confidence"])

    def test_new_station_low_confidence(self):
        conn, ids, caps = build(days=70, fault_days=5)
        perf = analysis.analyze(conn, TODAY)
        by = by_name(perf)
        self.assertEqual(by["站5"]["advice"], "fault")          # 突发故障照样能发现
        self.assertTrue(all(r["low_confidence"] for r in perf["stations"]))
        self.assertEqual(perf["method"], "fleet")

    def test_whole_fleet_cloudy_is_not_dirt(self):
        conn, ids, caps = build()
        with conn:
            for back in range(1, 8):
                d = (TODAY - timedelta(days=back)).isoformat()
                conn.execute("UPDATE generation SET kwh = kwh * 0.3 WHERE day = ?", (d,))
        perf = analysis.analyze(conn, TODAY)
        self.assertTrue(all(r["advice"] == "ok" for r in perf["stations"]), perf["stations"])

    def test_cleaning_record_shows_effect(self):
        conn, ids, caps = build(days=70, dirty_days=30, dirt=0.25, clean_day=2)
        analysis.add_maintenance(conn, [ids[4]], (TODAY - timedelta(days=3)).isoformat(), "清洗", "人工清洗")
        perf = analysis.analyze(conn, TODAY)
        r = by_name(perf)["站4"]
        self.assertEqual(r["advice"], "observe", r)
        self.assertEqual(r["last_clean"], (TODAY - timedelta(days=3)).isoformat())
        conn2, ids2, _ = build(days=70, dirty_days=30, dirt=0.25, clean_day=6)
        analysis.add_maintenance(conn2, [ids2[4]], (TODAY - timedelta(days=7)).isoformat(), "清洗")
        r2 = by_name(analysis.analyze(conn2, TODAY))["站4"]
        self.assertGreater(r2["clean_gain"], 0.05, r2)
        self.assertEqual(len(analysis.list_maintenance(conn, ids[4])), 1)

    def test_forecast_and_accuracy(self):
        conn, ids, caps = build(days=70, tilts=[25] * 6)
        fc = analysis.forecast(conn, TODAY)
        tmr = fc["days"][1]
        self.assertEqual(tmr["stations"], 6)
        self.assertAlmostEqual(tmr["kwh"], 0.82 * sum(caps) * 3.0, delta=0.82 * sum(caps) * 3.0 * 0.04)
        self.assertEqual(tmr["text"], "晴")
        logged = conn.execute("SELECT kwh FROM forecast_log WHERE day = ?",
                              ((TODAY + timedelta(days=1)).isoformat(),)).fetchone()[0]
        self.assertEqual(logged, tmr["kwh"])
        for sid in ids:
            db.upsert_record(conn, sid, (TODAY + timedelta(days=1)).isoformat(), 0.8 * caps[ids.index(sid)] * 3.0)
        acc = analysis.accuracy(conn, TODAY + timedelta(days=2))
        self.assertEqual(len(acc["days"]), 1)
        self.assertAlmostEqual(acc["days"][0]["error"], 0.82 / 0.8 - 1, delta=0.04)

    def test_no_weather_no_forecast_but_fleet_analysis_works(self):
        conn, ids, caps = build(fault_days=5)
        with conn:
            conn.execute("DELETE FROM weather")
        perf = analysis.analyze(conn, TODAY)
        self.assertEqual(perf["method"], "yoy")
        self.assertEqual(by_name(perf)["站5"]["advice"], "fault")
        self.assertIsNone(analysis.forecast(conn, TODAY, perf=perf)["days"][1]["kwh"])

    def test_weather_store_keeps_actuals(self):
        conn = db.connect(":memory:")

        def fake_get(url):
            return {"daily": {"time": ["2026-11-29", "2026-11-30", "2026-12-01"],
                              "shortwave_radiation_sum": [10.8, 7.2, 3.6], "weather_code": [0, 3, 71],
                              "temperature_2m_max": [1, 2, 3], "temperature_2m_min": [-9, -8, -7]}}
        from solar import clock
        orig = clock.today
        clock.today = lambda: TODAY
        try:
            weather.fetch_forecast(conn, *LOC, get=fake_get)
        finally:
            clock.today = orig
        w = weather.get_day(conn, weather.loc_key(*LOC), "2026-11-29")
        self.assertEqual((w["ghi"], w["forecast"]), (3.0, 0))
        self.assertEqual(weather.get_day(conn, weather.loc_key(*LOC), "2026-12-01")["forecast"], 1)
        self.assertEqual(weather.weather_text(71), "雪")


if __name__ == "__main__":
    unittest.main()
