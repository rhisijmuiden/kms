"""Activation history and renewal health.

py-kms only keeps the last request per client, so every minute the console compares the
clients table with what it saw before and writes an event per change: a first activation,
a renewal, or a failed request (status not activated / grace). Events are kept 90 days.
"""
import time

from . import kms, store

KEEP_DAYS = 90
LICENSE_DAYS = 180   # a KMS activation expires after 180 days without contact


def record(now=None):
    now = int(now or time.time())
    rows = kms.clients()
    with store.connect() as con:
        seen = {(r["cmid"], r["app"]): r for r in con.execute("SELECT * FROM client_seen")}
        bootstrap = not seen
        for r in rows:
            key = (r.get("clientMachineId") or "", r.get("applicationId") or "")
            last = int(r.get("lastRequestTime") or 0)
            count = int(r.get("requestCount") or 0)
            prev = seen.get(key)
            if prev and prev["last"] >= last and prev["count"] >= count:
                continue
            if r["state"] == "attention":
                kind = "fail"
            elif prev is None and count <= 1:
                kind = "first"
            else:
                kind = "renew"
            # The very first run would see every existing client as new: only log the recent ones then.
            if not (bootstrap and last < now - 3600):
                con.execute("INSERT INTO activity(ts, kind, cmid, app, machine, sku) VALUES(?, ?, ?, ?, ?, ?)",
                            (last or now, kind, key[0], key[1], r.get("machineName") or "", r.get("skuId") or ""))
            con.execute("INSERT INTO client_seen(cmid, app, last, count) VALUES(?, ?, ?, ?) "
                        "ON CONFLICT(cmid, app) DO UPDATE SET last=excluded.last, count=excluded.count",
                        (key[0], key[1], last, count))
        con.execute("DELETE FROM activity WHERE ts < ?", (now - KEEP_DAYS * 86400,))


def limits():
    return int(store.get("health.overdue_days")), int(store.get("health.risk_days"))


def classify(r, now=None, lim=None):
    """on_time / overdue / risk, from the age of the last request."""
    now = now or time.time()
    overdue, risk = lim or limits()
    age = (now - float(r.get("lastRequestTime") or 0)) / 86400
    if age > risk:
        return "risk", age
    if age > overdue:
        return "overdue", age
    return "on_time", age


def _key(r):
    return f"{r.get('clientMachineId')}|{r.get('applicationId')}"


def overview(days=30, now=None):
    now = now or time.time()
    rows = kms.clients()
    ignored = set(store.get("activity.ignored") or [])
    counts = {"on_time": 0, "overdue": 0, "risk": 0}
    products = {}
    attention = []
    lim = limits()
    for r in rows:
        state, age = classify(r, now, lim)
        counts[state] += 1
        p = products.setdefault(r.get("skuId") or "-", {"name": r.get("skuId") or "-", "total": 0, "on_time": 0, "overdue": 0, "risk": 0})
        p["total"] += 1
        p[state] += 1
        if (state != "on_time" or r["state"] == "attention") and _key(r) not in ignored:
            attention.append(dict(r, health=state, age=int(age), left=max(0, LICENSE_DAYS - int(age)), key=_key(r)))
    order = {"risk": 0, "overdue": 1, "on_time": 2}
    attention.sort(key=lambda r: (order[r["health"]], -r["age"]))

    start_day = int((now // 86400) - days + 1)
    series = [{"day": (start_day + i) * 86400, "renew": 0, "first": 0, "fail": 0} for i in range(days)]
    with store.connect() as con:
        for ev in con.execute("SELECT ts, kind FROM activity WHERE ts >= ?", (start_day * 86400,)):
            i = int(ev["ts"] // 86400) - start_day
            if 0 <= i < days and ev["kind"] in ("renew", "first", "fail"):
                series[i][ev["kind"]] += 1
        month = now - 30 * 86400
        act = con.execute("SELECT SUM(kind IN ('first','renew')) a, SUM(kind='first') f FROM activity WHERE ts >= ?",
                          (month,)).fetchone()
    return {
        "counts": counts,
        "total": len(rows),
        "month_activations": act["a"] or 0,
        "month_first": act["f"] or 0,
        "products": sorted(products.values(), key=lambda p: -p["total"]),
        "attention": attention,
        "ignored": len(ignored),
        "series": series,
        "has_history": any(d["renew"] or d["first"] or d["fail"] for d in series),
    }


def chart(series, width=620, height=200):
    """Bars for the template: list of rects in SVG coordinates plus y-axis ticks and x labels."""
    x0, x1, y0, y1 = 34, width - 8, height - 30, 14
    peak = max([d["renew"] + d["first"] + d["fail"] for d in series] + [4])
    step = max(1, -(-peak // 4))
    top = step * 4
    y = lambda v: y0 - v / top * (y0 - y1)  # noqa: E731
    bw = (x1 - x0) / len(series)
    bars, labels = [], []
    every = 7 if len(series) <= 31 else 15
    for i, d in enumerate(series):
        x = x0 + i * bw + bw * 0.15
        w = bw * 0.7
        base = y0
        for k in ("renew", "first", "fail"):
            if d[k]:
                h = d[k] / top * (y0 - y1)
                bars.append({"x": round(x, 1), "y": round(base - h, 1), "w": round(w, 1), "h": round(h, 1), "kind": k,
                             "title": f"{time.strftime('%d-%m', time.localtime(d['day']))}: {d[k]} {k}"})
                base -= h
        if (len(series) - 1 - i) % every == 0:
            labels.append({"x": round(x + w / 2, 1), "day": d["day"]})
    ticks = [{"y": round(y(v), 1), "v": v} for v in range(0, top + 1, step)]
    return {"bars": bars, "ticks": ticks, "labels": labels, "x0": x0, "x1": x1, "width": width, "height": height}


def set_ignored(key, ignore=True):
    items = set(store.get("activity.ignored") or [])
    (items.add if ignore else items.discard)(key)
    store.set("activity.ignored", sorted(items))
