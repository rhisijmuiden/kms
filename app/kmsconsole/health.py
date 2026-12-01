"""Health checks with mail alerts.

A scheduler job runs every check every few minutes. A check that fails `alert_after` runs in a
row opens an alert (one mail), the alert can repeat every `repeat_hours`, and a recovery mail
goes out when the check passes again. Results are stored for the Health & alerts page.

Statuses: ok, warn, err, off (not applicable, for example no remote backup configured).
"""
import re
import shutil
import threading
import time

from . import activity, config, kms, mailer, network, remote, store

_run_lock = threading.Lock()

# id -> (title, mail on by default)
CHECKS = {
    "kms_port": ("KMS service answers on port {port}", True),
    "dns_srv": ("DNS auto discovery", True),
    "backup_age": ("Last backup", True),
    "backup_remote": ("Remote backup location reachable", True),
    "clients": ("Clients renewing on time", True),
    "disk": ("Disk space", True),
    "https": ("HTTPS certificate", False),
    "updates": ("Updates", False),
}


def _r(status, detail, **params):
    return {"status": status, "detail": detail, "params": params}


def _domain():
    host = (store.get("kms.public_host") or "").strip()
    if not host or re.match(r"^[0-9.]+$", host) or ":" in host:
        return ""
    return host.partition(".")[2]


# ------------------------------------------------------------------ checks

def check_kms_port():
    t0 = time.monotonic()
    if kms.server_alive(timeout=3):
        return _r("ok", "Answered in {ms} ms", ms=max(1, int((time.monotonic() - t0) * 1000)))
    return _r("err", "No answer on port {port}. Restart the KMS service under KMS server.", port=store.get("kms.port"))


def check_dns_srv():
    domain = _domain()
    if not domain:
        return _r("off", "Set a KMS host name with a domain (for example kms.home.lan) to check this.")
    import dns.exception
    import dns.resolver
    name = f"_vlmcs._tcp.{domain}"
    try:
        answers = dns.resolver.resolve(name, "SRV", lifetime=4)
    except dns.resolver.NXDOMAIN:
        return _r("warn", "{name} does not exist. Clients without a fixed KMS server cannot find this server.", name=name)
    except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        return _r("warn", "{name} has no SRV record.", name=name)
    except dns.exception.DNSException as exc:
        return _r("warn", "DNS lookup of {name} failed: {err}", name=name, err=str(exc))
    own = kms.detect_ip()
    port = int(store.get("kms.port"))
    targets = []
    for a in answers:
        target = str(a.target).rstrip(".")
        addrs = network.resolve(target)
        targets.append(f"{target}:{a.port}")
        if own in addrs and int(a.port) == port:
            return _r("ok", "{name} points to {target}", name=name, target=f"{target}:{a.port}")
    return _r("warn", "{name} points to {targets}, not to this server ({ip}:{port})", name=name,
              targets=", ".join(targets), ip=own, port=port)


def check_backup_age(now=None):
    now = now or time.time()
    last = store.get("backup.last") or {}
    max_days = int(store.get("health.backup_max_days"))
    if not last.get("ts"):
        return _r("warn", "No backup made yet.")
    if not last.get("ok"):
        return _r("err", "The last backup failed: {err}", err=str(last.get("error", ""))[:200])
    age = (now - last["ts"]) / 86400
    if age > max_days:
        return _r("warn", "The last backup is {n} days old (limit {max} days).", n=int(age), max=max_days)
    hours = int((now - last["ts"]) // 3600)
    return _r("ok", "{n} hours ago", n=hours)


def check_backup_remote(now=None):
    now = now or time.time()
    s = store.section("backup")
    if not s.get("remote_enabled") or not s.get("host"):
        return _r("off", "No remote backup location configured.")
    cache = store.get("health.remote_cache") or {}
    if cache.get("ts", 0) > now - 3600 and cache.get("host") == s["host"]:
        return cache["result"]
    target = f"{s['protocol'].upper()} {s['host']}:{s['port']}"
    try:
        remote.location(s).test()
        result = _r("ok", "{target}, writing works", target=target)
    except Exception as exc:  # noqa: BLE001 - any remote error means "not reachable"
        result = _r("err", "{target}: {err}", target=target, err=str(exc)[:200])
    store.set("health.remote_cache", {"ts": int(now), "host": s["host"], "result": result})
    return result


def check_clients(now=None):
    counts = {"on_time": 0, "overdue": 0, "risk": 0}
    lim = activity.limits()
    for r in kms.clients():
        state, _ = activity.classify(r, now, lim)
        counts[state] += 1
    if counts["risk"]:
        return _r("err", "{risk} at risk of losing activation, {overdue} overdue", **counts)
    if counts["overdue"]:
        return _r("warn", "{overdue} clients have not renewed for more than {days} days", overdue=counts["overdue"],
                  days=store.get("health.overdue_days"))
    if not sum(counts.values()):
        return _r("ok", "No clients yet")
    return _r("ok", "All {n} clients renew on time", n=counts["on_time"])


def check_disk():
    try:
        du = shutil.disk_usage(config.DATA_DIR)
    except OSError as exc:
        return _r("warn", "Cannot read disk usage: {err}", err=str(exc))
    pct = int(du.used * 100 / du.total) if du.total else 0
    gb = round(du.total / 1024 ** 3, 1)
    limit = int(store.get("health.disk_pct"))
    return _r("err" if pct >= 95 else ("warn" if pct >= limit else "ok"), "{pct} % used of {gb} GB", pct=pct, gb=gb)


def check_https(now=None):
    now = now or time.time()
    domain = store.get("net.domain")
    if store.get("net.mode") != "caddy" or not domain:
        return _r("off", "Not used. HTTPS with Caddy is off under Network & access.")
    res = network.check_https(domain)
    if not res["ok"]:
        return _r("err", "{domain}: {err}", domain=domain, err=res["error"][:200])
    days = int((res["expires"] - now) // 86400)
    return _r("ok" if days >= 14 else "warn", "{domain}, valid for {n} more days", domain=domain, n=days)


def check_updates():
    info = store.get("update.last_result") or {}
    if not info:
        return _r("ok", "Not checked yet")
    if info.get("error"):
        return _r("warn", "Update check failed: {err}", err=str(info["error"])[:200])
    if info.get("available"):
        return _r("warn", "Version {v} is available on the {channel} channel", v=info.get("remote_version", "?"),
                  channel=store.get("update.channel"))
    return _r("ok", "Version {v} is the newest on the {channel} channel", v=config.version(),
              channel=store.get("update.channel"))


FUNCS = {
    "kms_port": check_kms_port, "dns_srv": check_dns_srv, "backup_age": check_backup_age,
    "backup_remote": check_backup_remote, "clients": check_clients, "disk": check_disk,
    "https": check_https, "updates": check_updates,
}


# ------------------------------------------------------------------ running and alerting

def mail_enabled(check_id):
    prefs = store.get("health.mail") or {}
    return bool(prefs.get(check_id, CHECKS[check_id][1]))


def title(check_id):
    return CHECKS[check_id][0]


def _text(template, params):
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError):
        return template


def run(now=None, send=True):
    """Run every check, update alert state, send mails. Returns the list of results."""
    if not _run_lock.acquire(blocking=False):
        return store.get("health.results") or []
    try:
        return _run(now or time.time(), send)
    finally:
        _run_lock.release()


def _run(now, send):
    state = dict(store.get("health.state") or {})
    after = max(1, int(store.get("health.alert_after")))
    repeat = int(store.get("health.repeat_hours")) * 3600
    results = []
    opened, solved = [], []
    for cid, fn in FUNCS.items():
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001 - one broken check must not stop the others
            res = _r("warn", "Check failed: {err}", err=str(exc)[:200])
        st = dict(state.get(cid) or {"status": "ok", "since": int(now), "fails": 0, "alerted": False, "last_alert": 0})
        bad = res["status"] in ("warn", "err")
        if res["status"] != st["status"]:
            st["since"] = int(now)
        st["status"] = res["status"]
        st["fails"] = st["fails"] + 1 if bad else 0
        line = f"{_text(title(cid), {'port': store.get('kms.port')})}: {_text(res['detail'], res['params'])}"
        if bad and st["fails"] >= after:
            due = not st["alerted"] or (repeat and now - st["last_alert"] >= repeat)
            if due:
                if not st["alerted"]:
                    _log_alert(now, cid, "opened", line)
                if mail_enabled(cid):
                    opened.append(line)
                st["alerted"] = True
                st["last_alert"] = int(now)
        elif not bad and st["alerted"]:
            _log_alert(now, cid, "solved", line)
            if mail_enabled(cid) and store.get("health.mail_recovery"):
                solved.append(line)
            st["alerted"] = False
        state[cid] = st
        results.append(dict(res, id=cid, title=title(cid), since=st["since"], checked=int(now)))
    store.set("health.state", state)
    store.set("health.results", results)
    store.set("health.last_run", int(now))
    if send and opened:
        _mail("KMS Console: problem found" if len(opened) == 1 else f"KMS Console: {len(opened)} problems found",
              ["These checks failed on your KMS server:", ""] + opened)
    if send and solved:
        _mail("KMS Console: problem solved", ["These checks pass again:", ""] + solved)
    return results


def _mail(subject, lines):
    if not store.get("mail.enabled"):
        return
    try:
        mailer.send(subject, lines + ["", "Settings: Health & alerts in KMS Console."])
    except mailer.MailError as exc:
        store.log_event("warning", f"Health alert mail failed: {exc}")


def _log_alert(now, cid, kind, message):
    with store.connect() as con:
        con.execute("INSERT INTO alerts(ts, check_id, kind, message) VALUES(?, ?, ?, ?)", (int(now), cid, kind, message[:500]))
        con.execute("DELETE FROM alerts WHERE id NOT IN (SELECT id FROM alerts ORDER BY id DESC LIMIT 200)")
    store.log_event("warning" if kind == "opened" else "info", f"Health: {message}")


def alerts(limit=8):
    with store.connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))]


def problems():
    """Number of failing checks from the last run, for the menu badge."""
    return sum(1 for r in store.get("health.results") or [] if r.get("status") in ("warn", "err"))


def send_test():
    mailer.send("KMS Console: test alert", ["This is a test alert from Health & alerts.",
                                            "When a check fails, the mail looks like this one."])


def weekly_summary():
    """Monday morning mail: renewal health and the checks that need attention."""
    if not store.get("health.weekly_summary") or not store.get("mail.enabled"):
        return
    ov = activity.overview(days=7)
    c = ov["counts"]
    lines = [f"{ov['total']} clients: {c['on_time']} renew on time, {c['overdue']} overdue, {c['risk']} at risk.",
             f"{ov['month_activations']} activations and renewals in the last 30 days ({ov['month_first']} first-time).", ""]
    if ov["attention"]:
        lines.append("Needs attention:")
        lines += [f"{r['machineName']} ({r.get('machineIp') or '-'}), {r['skuId']}: last renewal {r['age']} days ago, "
                  f"{r['left']} days left" for r in ov["attention"][:25]]
        lines.append("")
    bad = [r for r in store.get("health.results") or [] if r.get("status") in ("warn", "err")]
    if bad:
        lines.append("Checks that need attention:")
        lines += [f"{_text(r['title'], {'port': store.get('kms.port')})}: {_text(r['detail'], r['params'])}" for r in bad]
    else:
        lines.append("All health checks pass.")
    try:
        mailer.send("KMS Console: weekly summary", lines)
    except mailer.MailError as exc:
        store.log_event("warning", f"Weekly summary mail failed: {exc}")
