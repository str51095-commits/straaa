"""发电分析：发电损失估算、清洗 / 故障提醒、发电量预测。

1. 效率指数（判断积灰和故障，不受天气影响）
   每天每座电站的“单位容量发电量”（kWh/kWp）÷ 当天所有电站的中位数。
   阴天、下雪时所有电站同时变低，指数不变；只有某座电站自己变差（积灰、组串故障、遮挡）时指数才下降。
   - 基准：最近 60 天中、7 天以前的指数中位数（有清洗记录时从最近一次清洗开始算）
   - 当前：最近 7 天的指数中位数
   - 下降 ≥ 7%：建议清洗；下降 ≥ 25% 或一周内突降 ≥ 20%：疑似故障
   - 损失电量 = 按基准水平应发电量 − 实际发电量
   电站少于 3 座时，改用系统效率（PR）判断，需要天气数据。

2. 系统效率 PR = 发电量 ÷（装机容量 × 当天水平面辐照量）
   用于发现“所有电站一起变差”（整体积灰、积雪），以及预测发电量。

3. 发电量预测 = 电站近 30 天 PR 中位数 × 装机容量 × 预报辐照量
"""
import statistics
from datetime import date, timedelta

from . import clock, db, weather

WINDOW = 60
CURRENT_DAYS = 7
CLEAN_DROP = 0.07
FAULT_DROP = 0.25
SUDDEN_DROP = 0.20
LOW_GHI = 0.3          # 辐照 < 0.3 kWh/m² 的日子误差太大，不参与 PR 计算
MIN_FLEET = 3


def _median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _days(start, end):
    d = start
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def analyze(conn, today=None):
    today = today or clock.today()
    end = today - timedelta(days=1)                 # 今天还没发完，不参与分析
    start = today - timedelta(days=WINDOW)
    stations = [dict(r) for r in conn.execute(
        "SELECT id, name, capacity_kwp AS cap, price, goodwe_station_id FROM stations WHERE capacity_kwp > 0 ORDER BY id")]
    gen = {}
    for sid, day, kwh in conn.execute("SELECT station_id, day, kwh FROM generation WHERE day >= ? AND day <= ?",
                                      (start.isoformat(), end.isoformat())):
        gen[(sid, day)] = kwh
    cleaned = {r[0]: r[1] for r in conn.execute(
        "SELECT station_id, MAX(day) FROM maintenance WHERE kind = '清洗' GROUP BY station_id")}
    locs = weather.station_locations(conn)
    ghi = {(r["loc"], r["day"]): r["ghi"] for r in conn.execute(
        "SELECT loc, day, ghi FROM weather WHERE day >= ? AND day <= ? AND forecast = 0",
        (start.isoformat(), end.isoformat()))}

    days = list(_days(start, end))
    # 每天全部电站的单位容量发电量中位数
    ref = {}
    for d in days:
        ys = [gen[(s["id"], d)] / s["cap"] for s in stations if (s["id"], d) in gen]
        ref[d] = statistics.median(ys) if len(ys) >= MIN_FLEET and statistics.median(ys) > 0.2 else None
    fleet_ok = sum(1 for v in ref.values() if v) >= 14

    def pr(s, d):
        g = ghi.get((locs.get(s["id"]), d))
        k = gen.get((s["id"], d))
        if g is None or k is None or g < LOW_GHI:
            return None
        return k / (s["cap"] * g)

    def index(s, d):
        if fleet_ok:
            r, k = ref.get(d), gen.get((s["id"], d))
            return None if r is None or k is None else (k / s["cap"]) / r
        return pr(s, d)

    method = "fleet" if fleet_ok else ("pr" if ghi else None)
    recent = list(_days(end - timedelta(days=CURRENT_DAYS - 1), end))
    prev_week = list(_days(end - timedelta(days=2 * CURRENT_DAYS - 1), end - timedelta(days=CURRENT_DAYS)))
    last30 = list(_days(end - timedelta(days=29), end))

    rows = []
    for s in stations:
        r = {"id": s["id"], "name": s["name"], "capacity_kwp": s["cap"], "price": s["price"] or 0,
             "last_clean": cleaned.get(s["id"]), "base": None, "current": None, "drop": None,
             "advice": "insufficient", "advice_label": "数据不足", "loss_kwh_30": 0.0, "loss_yuan_30": 0.0,
             "loss_kwh_day": 0.0, "pr": None, "clean_gain": None}
        if method:
            lc = cleaned.get(s["id"])
            base_days = [d for d in days if d < recent[0] and (not lc or d > lc)]
            base_vals = [index(s, d) for d in base_days]
            cur_vals = [index(s, d) for d in recent if not lc or d > lc]
            base, cur = _median(base_vals), _median(cur_vals)
            prev = _median([index(s, d) for d in prev_week])
            if lc and (base is None or sum(v is not None for v in base_vals) < 10):
                # 清洗后数据还少：以清洗前作为基准，同时看清洗效果
                before = _median([index(s, d) for d in days if d < lc][-14:])
                after = _median([index(s, d) for d in days if d > lc])
                if before and after:
                    r["clean_gain"] = round(after / before - 1, 3)
                r["advice"], r["advice_label"] = "observe", "清洗后观察中"
            elif base and cur is not None and sum(v is not None for v in base_vals) >= 10 \
                    and sum(v is not None for v in cur_vals) >= 4:
                drop = 1 - cur / base
                r.update(base=round(base, 3), current=round(cur, 3), drop=round(drop, 3))
                sudden = prev is not None and prev >= base * 0.95 and drop >= SUDDEN_DROP
                if drop >= FAULT_DROP or sudden:
                    r["advice"], r["advice_label"] = "fault", "疑似故障"
                elif drop >= CLEAN_DROP:
                    r["advice"], r["advice_label"] = "clean", "建议清洗"
                else:
                    r["advice"], r["advice_label"] = "ok", "正常"
                # 损失：按基准水平应发电量 − 实际
                exp = act = 0.0
                for d in last30:
                    k = gen.get((s["id"], d))
                    if k is None:
                        continue
                    if fleet_ok and ref.get(d):
                        exp += base * ref[d] * s["cap"]
                        act += k
                    elif not fleet_ok:
                        g = ghi.get((locs.get(s["id"]), d))
                        if g and g >= LOW_GHI:
                            exp += base * s["cap"] * g
                            act += k
                loss = max(0.0, exp - act) if r["advice"] != "ok" else 0.0
                r["loss_kwh_30"] = round(loss, 1)
                r["loss_yuan_30"] = round(loss * r["price"], 2)
                if r["advice"] != "ok":
                    unit = _median([ref.get(d) for d in recent]) if fleet_ok else \
                        _median([ghi.get((locs.get(s["id"]), d)) for d in recent])
                    if unit:
                        r["loss_kwh_day"] = round(max(0.0, base - cur) * unit * s["cap"], 1)
            if lc and r["clean_gain"] is None:
                before = _median([index(s, d) for d in days if d < lc][-14:])
                after = _median([index(s, d) for d in days if d > lc])
                if before and after and sum(1 for d in days if d > lc and index(s, d) is not None) >= 3:
                    r["clean_gain"] = round(after / before - 1, 3)
        r["pr"] = _median([pr(s, d) for d in last30])
        if r["pr"] is not None:
            r["pr"] = round(r["pr"], 3)
        rows.append(r)

    # 整体效率（PR）变化：发现全部电站一起积灰 / 积雪
    fleet_pr = None
    pr_base = _median([_median([pr(s, d) for s in stations]) for d in days if d < recent[0]])
    pr_cur = _median([_median([pr(s, d) for s in stations]) for d in recent])
    if pr_base and pr_cur:
        fleet_pr = {"base": round(pr_base, 3), "current": round(pr_cur, 3), "drop": round(1 - pr_cur / pr_base, 3)}

    order = {"fault": 0, "clean": 1, "observe": 2, "ok": 3, "insufficient": 4}
    rows.sort(key=lambda r: (order[r["advice"]], -r["loss_kwh_30"]))
    return {
        "date": today.isoformat(), "method": method, "fleet_pr": fleet_pr, "stations": rows,
        "summary": {
            "loss_kwh_30": round(sum(r["loss_kwh_30"] for r in rows), 1),
            "loss_yuan_30": round(sum(r["loss_yuan_30"] for r in rows), 2),
            "loss_kwh_day": round(sum(r["loss_kwh_day"] for r in rows), 1),
            "clean": sum(1 for r in rows if r["advice"] == "clean"),
            "fault": sum(1 for r in rows if r["advice"] == "fault"),
        },
    }


def forecast(conn, today=None, perf=None, horizon=3):
    """未来几天的发电量预测（需要天气数据）。perf：analyze() 的结果，用于取各站 PR。"""
    today = today or clock.today()
    perf = perf or analyze(conn, today)
    locs = weather.station_locations(conn)
    stations = {s["id"]: dict(s) for s in conn.execute("SELECT id, capacity_kwp AS cap FROM stations WHERE capacity_kwp > 0")}
    pr_by = {r["id"]: r["pr"] for r in perf["stations"]}
    fleet_pr = _median(list(pr_by.values()))
    out = []
    for i in range(0, horizon + 1):
        d = (today + timedelta(days=i)).isoformat()
        total, n, wx = 0.0, 0, None
        for sid, s in stations.items():
            loc = locs.get(sid)
            w = weather.get_day(conn, loc, d) if loc else None
            if not w or w["ghi"] is None:
                continue
            p = pr_by.get(sid) or fleet_pr
            if not p:
                continue
            total += p * s["cap"] * w["ghi"]
            n += 1
            wx = wx or w
        out.append({"date": d, "kwh": round(total, 1) if n else None, "stations": n,
                    "ghi": wx["ghi"] if wx else None, "code": wx["code"] if wx else None,
                    "text": weather.weather_text(wx["code"]) if wx else "", "tmax": wx["tmax"] if wx else None,
                    "tmin": wx["tmin"] if wx else None})
    # 记录预测值，之后可以和实际对比
    with conn:
        for f in out[1:]:
            if f["kwh"] is not None:
                conn.execute("""INSERT INTO forecast_log (day, kwh, made) VALUES (?, ?, ?)
                                ON CONFLICT(day) DO UPDATE SET kwh = excluded.kwh, made = excluded.made""",
                             (f["date"], f["kwh"], clock.now_iso()))
    return {"days": out, "accuracy": accuracy(conn, today)}


def accuracy(conn, today=None, days=7):
    """最近几天“提前一天的预测”与实际全部电站发电量对比。"""
    today = today or clock.today()
    rows = []
    for i in range(days, 0, -1):
        d = (today - timedelta(days=i)).isoformat()
        f = conn.execute("SELECT kwh FROM forecast_log WHERE day = ?", (d,)).fetchone()
        a = conn.execute("SELECT SUM(kwh), COUNT(*) FROM generation WHERE day = ?", (d,)).fetchone()
        if f and a[0]:
            rows.append({"date": d, "forecast": f[0], "actual": round(a[0], 1),
                         "error": round((f[0] - a[0]) / a[0], 3)})
    mape = _median([abs(r["error"]) for r in rows])
    return {"days": rows, "median_abs_error": round(mape, 3) if mape is not None else None}


def add_maintenance(conn, station_ids, day, kind="清洗", note=""):
    if kind not in ("清洗", "检修", "其他"):
        raise db.ValidationError("类型应为 清洗 / 检修 / 其他")
    day = db._parse_day(day or clock.today().isoformat())
    ids = [int(x) for x in station_ids or [] if str(x).isdigit()]
    if not ids:
        raise db.ValidationError("请选择电站")
    with conn:
        for sid in ids:
            conn.execute("INSERT INTO maintenance (station_id, day, kind, note, created) VALUES (?, ?, ?, ?, ?)",
                         (sid, day, kind, str(note or "")[:200], clock.now_iso()))
    return len(ids)


def list_maintenance(conn, station_id=None, limit=100):
    sql = """SELECT m.*, s.name AS station FROM maintenance m JOIN stations s ON s.id = m.station_id"""
    args = []
    if station_id:
        sql += " WHERE m.station_id = ?"
        args.append(station_id)
    sql += " ORDER BY m.day DESC, m.id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in conn.execute(sql, args)]


def delete_maintenance(conn, mid):
    with conn:
        return conn.execute("DELETE FROM maintenance WHERE id = ?", (mid,)).rowcount > 0
