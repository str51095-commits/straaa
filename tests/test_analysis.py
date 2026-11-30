import math
import random
import unittest
from datetime import date, timedelta

from solar import analysis, db, weather

TODAY = date(2026, 11, 30)
LOC = (40.76, 107.39)


def build(dirty_days=20, dirt=0.15, fault_days=5, clean_day=None):
    """6 座电站 70 天数据：站4 逐渐积灰，站5 最近突发故障，其余正常。"""
    rnd = random.Random(1)
    conn = db.connect(":memory:")
    weather.set_default_location(conn, *LOC, "临河")
    key = weather.loc_key(*LOC)
    caps = [128, 50, 120, 66, 100, 96]
    ids = [db.create_station(conn, {"name": f"站{i}", "capacity_kwp": c, "price": 0.2829})["id"]
           for i, c in enumerate(caps)]
    for back in range(70, 0, -1):
        d = TODAY - timedelta(days=back)
        ghi = 2.5 + 1.5 * math.sin(back / 3.0) + rnd.uniform(-0.3, 0.3)   # 阴晴变化
        conn.execute("INSERT INTO weather (loc, day, ghi, code, forecast) VALUES (?, ?, ?, 0, 0)",
                     (key, d.isoformat(), round(ghi, 3)))
        for i, (sid, cap) in enumerate(zip(ids, caps)):
            pr = 0.82 * rnd.uniform(0.97, 1.03)
            if i == 4 and back <= dirty_days:
                pr *= 1 - dirt * (dirty_days - back + 1) / dirty_days
                if clean_day is not None and back <= clean_day:
                    pr = 0.82 * rnd.uniform(0.97, 1.03)   # 清洗后恢复
            if i == 5 and back <= fault_days:
                pr *= 0.5
            db.upsert_record(conn, sid, d.isoformat(), round(cap * ghi * pr, 1))
    for i in range(0, 4):  # 预报：今天起 4 天
        d = TODAY + timedelta(days=i)
        conn.execute("INSERT INTO weather (loc, day, ghi, code, tmax, tmin, forecast) VALUES (?, ?, ?, 0, 5, -8, 1)",
                     (key, d.isoformat(), 3.0))
    conn.commit()
    return conn, ids, caps


class AnalysisTest(unittest.TestCase):
    def test_detects_dirt_and_fault(self):
        conn, ids, caps = build()
        perf = analysis.analyze(conn, TODAY)
        self.assertEqual(perf["method"], "fleet")
        by = {r["name"]: r for r in perf["stations"]}
        self.assertEqual(by["站5"]["advice"], "fault", by["站5"])
        self.assertEqual(by["站4"]["advice"], "clean", by["站4"])
        for n in ("站0", "站1", "站2", "站3"):
            self.assertEqual(by[n]["advice"], "ok", (n, by[n]))
            self.assertEqual(by[n]["loss_kwh_30"], 0)
        self.assertGreater(by["站4"]["loss_kwh_30"], 0)
        self.assertGreater(by["站5"]["loss_kwh_30"], by["站4"]["loss_kwh_30"])
        self.assertAlmostEqual(by["站5"]["loss_yuan_30"], by["站5"]["loss_kwh_30"] * 0.2829, places=0)
        self.assertEqual(perf["stations"][0]["name"], "站5")  # 故障排最前
        self.assertEqual((perf["summary"]["clean"], perf["summary"]["fault"]), (1, 1))
        self.assertAlmostEqual(by["站0"]["pr"], 0.82, delta=0.03)

    def test_whole_fleet_cloudy_is_not_dirt(self):
        # 所有电站同时变低（阴天/下雪）：效率指数不变，不提醒
        conn, ids, caps = build(dirty_days=0, fault_days=0)
        with conn:
            for back in range(1, 8):
                d = (TODAY - timedelta(days=back)).isoformat()
                conn.execute("UPDATE generation SET kwh = kwh * 0.3 WHERE day = ?", (d,))
        db.rebuild_rollups(conn)
        perf = analysis.analyze(conn, TODAY)
        self.assertTrue(all(r["advice"] == "ok" for r in perf["stations"]), perf["stations"])

    def test_cleaning_record_shows_effect(self):
        conn, ids, caps = build(clean_day=4, fault_days=0)
        analysis.add_maintenance(conn, [ids[4]], (TODAY - timedelta(days=4)).isoformat(), "清洗", "人工清洗")
        perf = analysis.analyze(conn, TODAY)
        r = [x for x in perf["stations"] if x["name"] == "站4"][0]
        self.assertEqual(r["advice"], "observe")
        self.assertGreater(r["clean_gain"], 0.05)
        self.assertEqual(r["last_clean"], (TODAY - timedelta(days=4)).isoformat())
        self.assertEqual(len(analysis.list_maintenance(conn, ids[4])), 1)

    def test_forecast_and_accuracy(self):
        conn, ids, caps = build(dirty_days=0, fault_days=0)
        fc = analysis.forecast(conn, TODAY)
        tmr = fc["days"][1]
        self.assertEqual(tmr["stations"], 6)
        self.assertAlmostEqual(tmr["kwh"], 0.82 * sum(caps) * 3.0, delta=0.82 * sum(caps) * 3.0 * 0.04)
        self.assertEqual(tmr["text"], "晴")
        # 预测被记录；第二天可与实际对比
        logged = conn.execute("SELECT kwh FROM forecast_log WHERE day = ?",
                              ((TODAY + timedelta(days=1)).isoformat(),)).fetchone()[0]
        self.assertEqual(logged, tmr["kwh"])
        for sid in ids:
            db.upsert_record(conn, sid, (TODAY + timedelta(days=1)).isoformat(), 0.8 * caps[ids.index(sid)] * 3.0)
        acc = analysis.accuracy(conn, TODAY + timedelta(days=2))
        self.assertEqual(len(acc["days"]), 1)
        self.assertAlmostEqual(acc["days"][0]["error"], 0.82 / 0.8 - 1, delta=0.04)

    def test_no_weather_no_forecast_but_fleet_analysis_works(self):
        conn, ids, caps = build()
        with conn:
            conn.execute("DELETE FROM weather")
        perf = analysis.analyze(conn, TODAY)
        self.assertEqual(perf["method"], "fleet")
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
        self.assertEqual((w["ghi"], w["forecast"]), (3.0, 0))          # MJ → kWh
        self.assertEqual(weather.get_day(conn, weather.loc_key(*LOC), "2026-12-01")["forecast"], 1)
        self.assertEqual(weather.weather_text(71), "雪")


if __name__ == "__main__":
    unittest.main()
