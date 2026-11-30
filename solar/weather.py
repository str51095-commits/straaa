"""天气与太阳辐照数据（Open-Meteo，免费、无需注册和 API Key）。

  预报（含最近几天的实况）：https://api.open-meteo.com/v1/forecast
  历史（再分析数据，约有 5 天延迟）：https://archive-api.open-meteo.com/v1/archive
  地名搜索：https://geocoding-api.open-meteo.com/v1/search

每天的 shortwave_radiation_sum（水平面总辐照，MJ/m²）换算为 kWh/m²（÷3.6），
用于计算电站的系统效率（PR）和预测发电量。
"""
import contextlib
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

from . import clock, db

FORECAST_URL = os.environ.get("OPEN_METEO_FORECAST_URL") or "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = os.environ.get("OPEN_METEO_ARCHIVE_URL") or "https://archive-api.open-meteo.com/v1/archive"
GEOCODE_URL = os.environ.get("OPEN_METEO_GEOCODE_URL") or "https://geocoding-api.open-meteo.com/v1/search"
DAILY_VARS = "shortwave_radiation_sum,weather_code,temperature_2m_max,temperature_2m_min"
REFRESH_HOURS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather (
    loc TEXT NOT NULL,           -- "纬度,经度"（保留 2 位小数）
    day TEXT NOT NULL,
    ghi REAL,                    -- 水平面日辐照量 kWh/m²
    code INTEGER,                -- WMO 天气代码
    tmax REAL, tmin REAL,
    forecast INTEGER NOT NULL DEFAULT 0,   -- 1 = 预报值
    updated TEXT,
    PRIMARY KEY (loc, day)
);
CREATE TABLE IF NOT EXISTS forecast_log (
    day TEXT PRIMARY KEY,        -- 被预测的日期
    kwh REAL NOT NULL,           -- 全部电站预测发电量（当天之前最后一次预测）
    made TEXT
);
"""


class WeatherError(Exception):
    pass


def http_get(url, timeout=20):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "solar-ems"}),
                                    timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise WeatherError(f"天气服务返回 HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise WeatherError(f"无法连接天气服务 Open-Meteo: {e}") from e
    except json.JSONDecodeError as e:
        raise WeatherError("天气服务返回的不是 JSON") from e


def ensure_schema(conn):
    conn.executescript(SCHEMA)


def loc_key(lat, lon):
    return f"{float(lat):.2f},{float(lon):.2f}"


# ---------- WMO 天气代码 ----------
def weather_text(code):
    if code is None:
        return ""
    c = int(code)
    if c == 0:
        return "晴"
    if c in (1, 2):
        return "多云"
    if c == 3:
        return "阴"
    if c in (45, 48):
        return "雾"
    if 51 <= c <= 57:
        return "毛毛雨"
    if 61 <= c <= 67:
        return "雨"
    if 71 <= c <= 77:
        return "雪"
    if 80 <= c <= 82:
        return "阵雨"
    if c in (85, 86):
        return "阵雪"
    if c >= 95:
        return "雷暴"
    return "—"


# ---------- 位置 ----------
def default_location(conn):
    lat, lon = db.get_setting(conn, "weather_lat"), db.get_setting(conn, "weather_lon")
    if not lat or not lon:
        return None
    return {"lat": float(lat), "lon": float(lon), "name": db.get_setting(conn, "weather_name", "")}


def set_default_location(conn, lat, lon, name=""):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise db.ValidationError("经纬度必须是数字")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise db.ValidationError("经纬度超出范围")
    db.set_setting(conn, "weather_lat", f"{lat:.4f}")
    db.set_setting(conn, "weather_lon", f"{lon:.4f}")
    db.set_setting(conn, "weather_name", str(name or "")[:60])
    db.set_setting(conn, "weather_history_done", "")  # 新位置需要重新拉取历史
    return default_location(conn)


def station_locations(conn):
    """每座电站使用的坐标：电站自己填写的经纬度，否则用默认位置。返回 {station_id: loc_key}。"""
    default = default_location(conn)
    out = {}
    for s in conn.execute("SELECT id, lat, lon FROM stations"):
        if s["lat"] is not None and s["lon"] is not None:
            out[s["id"]] = loc_key(s["lat"], s["lon"])
        elif default:
            out[s["id"]] = loc_key(default["lat"], default["lon"])
    return out


def geocode(q, get=http_get):
    q = (q or "").strip()
    if not q:
        raise db.ValidationError("请输入地名")
    url = GEOCODE_URL + "?" + urllib.parse.urlencode({"name": q, "count": 8, "language": "zh", "format": "json"})
    res = get(url).get("results") or []
    return [{"name": r.get("name"), "admin": " ".join(x for x in (r.get("admin1"), r.get("admin2"), r.get("admin3")) if x),
             "country": r.get("country"), "lat": r.get("latitude"), "lon": r.get("longitude")} for r in res]


# ---------- 拉取与保存 ----------
def _store(conn, loc, daily, forecast_from):
    days = daily.get("time") or []
    ghi = daily.get("shortwave_radiation_sum") or []
    code = daily.get("weather_code") or daily.get("weathercode") or []
    tmax = daily.get("temperature_2m_max") or []
    tmin = daily.get("temperature_2m_min") or []
    now = clock.now_iso()
    rows = []
    for i, d in enumerate(days):
        g = ghi[i] if i < len(ghi) else None
        rows.append((loc, d, None if g is None else round(g / 3.6, 3),
                     code[i] if i < len(code) else None,
                     tmax[i] if i < len(tmax) else None, tmin[i] if i < len(tmin) else None,
                     1 if d >= forecast_from else 0, now))
    with conn:
        # 实况（非预报）数据不被后来的预报覆盖
        conn.executemany(
            """INSERT INTO weather (loc, day, ghi, code, tmax, tmin, forecast, updated) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(loc, day) DO UPDATE SET ghi = COALESCE(excluded.ghi, ghi), code = excluded.code,
                   tmax = excluded.tmax, tmin = excluded.tmin, forecast = excluded.forecast, updated = excluded.updated
               WHERE weather.forecast = 1 OR excluded.forecast = 0""", rows)
    return len(rows)


def fetch_forecast(conn, lat, lon, get=http_get, past_days=14, forecast_days=4, lock=None):
    """网络请求在锁外进行，只有写库时持锁，避免天气服务慢时卡住网页。"""
    url = FORECAST_URL + "?" + urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "daily": DAILY_VARS, "timezone": "Asia/Shanghai",
        "past_days": past_days, "forecast_days": forecast_days})
    data = get(url)
    if "daily" not in data:
        raise WeatherError(f"天气预报数据格式异常: {str(data)[:120]}")
    with lock or contextlib.nullcontext():
        return _store(conn, loc_key(lat, lon), data["daily"], forecast_from=clock.today().isoformat())


def fetch_history(conn, lat, lon, start, end, get=http_get, lock=None):
    """按年分段拉取历史辐照（用于计算历史系统效率）。"""
    n, cur = 0, start
    while cur <= end:
        seg_end = min(date(cur.year, 12, 31), end)
        url = ARCHIVE_URL + "?" + urllib.parse.urlencode({
            "latitude": lat, "longitude": lon, "daily": DAILY_VARS, "timezone": "Asia/Shanghai",
            "start_date": cur.isoformat(), "end_date": seg_end.isoformat()})
        data = get(url)
        if "daily" in data:
            with lock or contextlib.nullcontext():
                n += _store(conn, loc_key(lat, lon), data["daily"], forecast_from="9999-12-31")
        cur = seg_end + timedelta(days=1)
    return n


def all_locations(conn):
    locs = {}
    d = default_location(conn)
    if d:
        locs[loc_key(d["lat"], d["lon"])] = (d["lat"], d["lon"])
    for s in conn.execute("SELECT lat, lon FROM stations WHERE lat IS NOT NULL AND lon IS NOT NULL"):
        locs[loc_key(s["lat"], s["lon"])] = (s["lat"], s["lon"])
    return locs


def refresh(conn, lock, get=http_get, history=True):
    """刷新所有位置的预报；首次或位置变更后补齐历史辐照（与电站发电数据同一时间范围，最多 3 年）。"""
    with lock:
        locs = all_locations(conn)
        first = conn.execute("SELECT MIN(day) FROM generation").fetchone()[0]
        hist_done = db.get_setting(conn, "weather_history_done", "")
    if not locs:
        return {"ok": False, "message": "未设置电站位置"}
    today = clock.today()
    for key, (lat, lon) in locs.items():
        fetch_forecast(conn, lat, lon, get=get, lock=lock)
        if history and first and key not in hist_done.split(";"):
            start = max(date.fromisoformat(first), today - timedelta(days=3 * 365))
            end = today - timedelta(days=6)
            if start <= end:
                fetch_history(conn, lat, lon, start, end, get=get, lock=lock)
            with lock:
                hist_done = ";".join(x for x in (db.get_setting(conn, "weather_history_done", ""), key) if x)
                db.set_setting(conn, "weather_history_done", hist_done)
    with lock:
        db.set_setting(conn, "weather_updated", clock.now_iso())
        db.set_setting(conn, "weather_error", "")
    return {"ok": True, "message": f"已更新 {len(locs)} 个位置的天气"}


class WeatherService:
    """后台每 3 小时刷新一次天气预报。"""

    def __init__(self, conn, lock, get=http_get):
        self.conn, self.lock, self.get = conn, lock, get
        self._stop = threading.Event()
        self._wake = threading.Event()

    def refresh_now(self):
        try:
            return refresh(self.conn, self.lock, get=self.get)
        except WeatherError as e:
            with self.lock:
                db.set_setting(self.conn, "weather_error", f"{clock.now_iso()} {e}")
            return {"ok": False, "message": str(e)}

    def start(self):
        def loop():
            while not self._stop.is_set():
                self.refresh_now()
                self._wake.wait(REFRESH_HOURS * 3600)
                self._wake.clear()
        threading.Thread(target=loop, name="weather", daemon=True).start()

    def poke(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()


def get_day(conn, loc, day):
    r = conn.execute("SELECT * FROM weather WHERE loc = ? AND day = ?", (loc, day)).fetchone()
    return dict(r) if r else None
