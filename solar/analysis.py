"""发电分析：发电损失估算、清洗 / 故障提醒、发电量预测。

1. 积灰 / 故障判断（见 analyze() 说明）
   电站倾角、朝向不同，冬夏相对表现差异大，所以每座电站优先“和自己往年同期比”：
   相对效率 = 电站单位容量发电量 ÷ 当天参照电站的中位数（排除天气影响），
   对比今年最近 7 天与往年同期（前后 15 天，最多 3 年）。下降 ≥ 8% 建议清洗，≥ 25% 或一周内突降 20% 疑似故障。
   没有往年数据的电站与最近 30 天比较（阈值 12%），标记为参考性较低。

2. 系统效率 PR = 发电量 ÷（装机容量 × 当天水平面辐照量），用于发现所有电站一起积灰 / 积雪，以及预测发电量。

3. 发电量预测 = 电站近 30 天 PR 中位数 × 装机容量 × 预报辐照量（只预测几天，季节和倾角影响可以忽略）。
"""
import statistics
from datetime import date, timedelta

from . import clock, db, weather

CURRENT_DAYS = 7
SHORT_BASE_DAYS = 30   # 没有往年数据时，与最近 30 天比较
YOY_HALF = 15          # 往年同期：前后各 15 天
MAX_YEARS = 3
CLEAN_DROP = 0.08      # 与往年同期相比下降 8% 以上：建议清洗
CLEAN_DROP_LOW_CONF = 0.12   # 只能与最近 30 天比较时，阈值放宽，减少季节变化造成的误报
FAULT_DROP = 0.25
SUDDEN_DROP = 0.20     # 本周比上周突降 20%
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
    """每座电站的效率变化、清洗 / 故障建议和损失估算。

    组件倾角、朝向不同的电站，冬夏的相对表现差别很大，所以优先“和自己往年同期比”：
      相对效率 = 电站单位容量发电量 ÷ 当天参照电站的中位数（阴天、下雪对所有电站同时生效，比值不变）
      基准     = 往年同期（前后各 15 天，最多 3 年）的相对效率中位数 —— 同一时节太阳高度相同，倾角影响抵消
      当前     = 最近 7 天的相对效率中位数
      参照电站只取“今年最近和往年同期都有数据”的电站，避免新增电站改变参照水平。
    没有往年数据的电站，退回与最近 30 天比较，阈值放宽，并标记为“参考性较低”。
    突发故障用“本周 vs 上周”判断，一周内季节变化可忽略。
    """
    today = today or clock.today()
    end = today - timedelta(days=1)                 # 今天还没发完，不参与分析
    recent = list(_days(end - timedelta(days=CURRENT_DAYS - 1), end))
    prev_week = list(_days(end - timedelta(days=2 * CURRENT_DAYS - 1), end - timedelta(days=CURRENT_DAYS)))
    short_base = list(_days(end - timedelta(days=CURRENT_DAYS + SHORT_BASE_DAYS - 1), end - timedelta(days=CURRENT_DAYS)))
    last30 = list(_days(end - timedelta(days=29), end))
    r0 = date.fromisoformat(recent[0])
    yoy = {k: list(_days(r0 - timedelta(days=365 * k + YOY_HALF), end - timedelta(days=365 * k) + timedelta(days=YOY_HALF)))
           for k in range(1, MAX_YEARS + 1)}
    yoy_days = sorted({d for v in yoy.values() for d in v})
    earliest = min([short_base[0], last30[0], prev_week[0]] + yoy_days)
    wanted = sorted(set(recent + prev_week + short_base + last30 + yoy_days))

    stations = [dict(r) for r in conn.execute(
        "SELECT id, name, capacity_kwp AS cap, price FROM stations WHERE capacity_kwp > 0 ORDER BY id")]
    gen = {(sid, day): kwh for sid, day, kwh in conn.execute(
        "SELECT station_id, day, kwh FROM generation WHERE day >= ? AND day <= ?", (earliest, end.isoformat()))}
    cleaned = {r[0]: r[1] for r in conn.execute(
        "SELECT station_id, MAX(day) FROM maintenance WHERE kind = '清洗' GROUP BY station_id")}
    locs = weather.station_locations(conn)
    ghi = {(r["loc"], r["day"]): r["ghi"] for r in conn.execute(
        "SELECT loc, day, ghi FROM weather WHERE day >= ? AND day <= ? AND forecast = 0", (earliest, end.isoformat()))}

    def yld(s, d):
        k = gen.get((s["id"], d))
        return None if k is None else k / s["cap"]

    def ref_for(group):
        out = {}
        for d in wanted:
            ys = [y for y in (yld(s, d) for s in group) if y is not None]
            m = statistics.median(ys) if len(ys) >= MIN_FLEET else None
            out[d] = m if m and m > 0.2 else None
        return out

    def cover(s, dl):
        return sum(1 for d in dl if (s["id"], d) in gen)

    # 参照电站：最近和往年同期都有数据
    common = [s for s in stations if cover(s, recent) >= 5 and any(cover(s, v) >= 20 for v in yoy.values())]
    ref_c = ref_for(common) if len(common) >= MIN_FLEET else {}
    ref_a = ref_for(stations)
    fleet_ok = sum(1 for d in short_base + recent if ref_a.get(d)) >= 14

    def pr(s, d):
        g, k = ghi.get((locs.get(s["id"]), d)), gen.get((s["id"], d))
        return None if g is None or k is None or g < LOW_GHI else k / (s["cap"] * g)

    def rel(ref):
        def f(s, d):
            r, y = ref.get(d), yld(s, d)
            return None if r is None or y is None else y / r
        return f

    rows, methods = [], set()
    common_ids = {s["id"] for s in common}
    for s in stations:
        r = {"id": s["id"], "name": s["name"], "capacity_kwp": s["cap"], "price": s["price"] or 0,
             "last_clean": cleaned.get(s["id"]), "base": None, "current": None, "drop": None, "method": None,
             "low_confidence": False, "advice": "insufficient", "advice_label": "数据不足",
             "loss_kwh_30": 0.0, "loss_yuan_30": 0.0, "loss_kwh_day": 0.0, "pr": None, "clean_gain": None}
        lc = cleaned.get(s["id"])
        cur_days = [d for d in recent if not lc or d > lc]

        # 选择对比方式
        choice = None
        if s["id"] in common_ids and ref_c:
            idx, ref = rel(ref_c), ref_c
            base_vals = [idx(s, d) for d in yoy_days]
            if sum(v is not None for v in base_vals) >= 15:
                choice = ("yoy", idx, ref, _median(base_vals))
        if not choice and fleet_ok:
            idx, ref = rel(ref_a), ref_a
            base_vals = [idx(s, d) for d in short_base if not lc or d > lc]
            if sum(v is not None for v in base_vals) < 10:   # 刚清洗过：用清洗前作基准，观察清洗效果
                base_vals = [idx(s, d) for d in short_base]
            if sum(v is not None for v in base_vals) >= 10:
                choice = ("recent", idx, ref, _median(base_vals))
        if not choice and ghi:
            base_vals = [pr(s, d) for d in yoy_days]
            if sum(v is not None for v in base_vals) >= 15:
                choice = ("pr_yoy", pr, None, _median(base_vals))
            else:
                base_vals = [pr(s, d) for d in short_base if not lc or d > lc]
                if sum(v is not None for v in base_vals) >= 10:
                    choice = ("pr_recent", pr, None, _median(base_vals))

        if choice:
            method, idx, ref, base = choice
            methods.add(method)
            r["method"] = method
            r["low_confidence"] = method in ("recent", "pr_recent")
            cur_vals = [idx(s, d) for d in cur_days]
            cur = _median(cur_vals)
            prev = _median([idx(s, d) for d in prev_week if not lc or d > lc])
            # 清洗效果：清洗前后各最多 14 天
            if lc:
                before = _median([idx(s, d) for d in wanted if d < lc][-14:])
                after_vals = [idx(s, d) for d in wanted if d > lc][:14]
                after = _median(after_vals)
                if before and after and sum(v is not None for v in after_vals) >= 3:
                    r["clean_gain"] = round(after / before - 1, 3)
            if lc and sum(v is not None for v in cur_vals) < 4:
                r["advice"], r["advice_label"] = "observe", "清洗后观察中"
            elif base and cur is not None and sum(v is not None for v in cur_vals) >= 4:
                drop = 1 - cur / base
                r.update(base=round(base, 3), current=round(cur, 3), drop=round(drop, 3))
                sudden = prev is not None and prev > 0 and 1 - cur / prev >= SUDDEN_DROP
                clean_th = CLEAN_DROP_LOW_CONF if r["low_confidence"] else CLEAN_DROP
                if drop >= FAULT_DROP or sudden:
                    r["advice"], r["advice_label"] = "fault", "疑似故障"
                elif drop >= clean_th:
                    r["advice"], r["advice_label"] = "clean", "建议清洗"
                else:
                    r["advice"], r["advice_label"] = "ok", "正常"
                if r["advice"] in ("fault", "clean"):
                    exp = act = 0.0
                    for d in last30:
                        k = gen.get((s["id"], d))
                        if k is None:
                            continue
                        if ref is not None:
                            if ref.get(d):
                                exp += base * ref[d] * s["cap"]
                                act += k
                        else:
                            g = ghi.get((locs.get(s["id"]), d))
                            if g and g >= LOW_GHI:
                                exp += base * s["cap"] * g
                                act += k
                    loss = max(0.0, exp - act)
                    r["loss_kwh_30"] = round(loss, 1)
                    r["loss_yuan_30"] = round(loss * r["price"], 2)
                    unit = _median([ref.get(d) for d in recent]) if ref is not None else \
                        _median([ghi.get((locs.get(s["id"]), d)) for d in recent])
                    if unit:
                        r["loss_kwh_day"] = round(max(0.0, base - cur) * unit * s["cap"], 1)
        p = _median([pr(s, d) for d in last30])
        r["pr"] = round(p, 3) if p is not None else None
        rows.append(r)

    # 整体系统效率：最近一周 vs 往年同期（发现全部电站一起积灰 / 积雪）
    fleet_pr = None
    pr_cur = _median([_median([pr(s, d) for s in stations]) for d in recent])
    pr_base = _median([_median([pr(s, d) for s in stations]) for d in yoy_days])
    basis = "yoy"
    if pr_base is None:
        pr_base = _median([_median([pr(s, d) for s in stations]) for d in short_base])
        basis = "recent"
    if pr_base and pr_cur:
        fleet_pr = {"base": round(pr_base, 3), "current": round(pr_cur, 3),
                    "drop": round(1 - pr_cur / pr_base, 3), "basis": basis}

    order = {"fault": 0, "clean": 1, "observe": 2, "ok": 3, "insufficient": 4}
    rows.sort(key=lambda r: (order[r["advice"]], -r["loss_kwh_30"]))
    method = "yoy" if "yoy" in methods else ("fleet" if "recent" in methods else
                                             ("pr" if methods else None))
    return {
        "date": today.isoformat(), "method": method, "methods": sorted(methods), "fleet_pr": fleet_pr,
        "stations": rows,
        "summary": {
            "loss_kwh_30": round(sum(r["loss_kwh_30"] for r in rows), 1),
            "loss_yuan_30": round(sum(r["loss_yuan_30"] for r in rows), 2),
            "loss_kwh_day": round(sum(r["loss_kwh_day"] for r in rows), 1),
            "clean": sum(1 for r in rows if r["advice"] == "clean"),
            "fault": sum(1 for r in rows if r["advice"] == "fault"),
            "yoy": sum(1 for r in rows if r["method"] in ("yoy", "pr_yoy")),
            "low_confidence": sum(1 for r in rows if r["low_confidence"]),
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
