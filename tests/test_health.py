import time


def _add_client(cmid, name, age_days, status="Activated", count=5):
    import sqlite3
    from kmsconsole import config
    con = sqlite3.connect(config.KMS_DB)
    con.execute("INSERT OR REPLACE INTO clients VALUES(?,?,?,?,?,?,NULL,?,?)",
                (cmid, name, "Windows", "Windows 10/11 Professional", status, int(time.time() - age_days * 86400), count, "10.0.0.9"))
    con.commit()
    con.close()


def test_activity_records_renewals_and_firsts(env):
    from kmsconsole import activity, store
    activity.record()                       # bootstrap: the two fixture clients are recent, so they are logged
    _add_client("c3", "PC-3", 0, count=1)   # new client
    activity.record()
    _add_client("a1", "PC-1", 0, count=4)   # PC-1 renews
    activity.record()
    activity.record()                       # nothing changed: no new rows
    with store.connect() as con:
        kinds = [r["kind"] for r in con.execute("SELECT kind FROM activity ORDER BY id")]
    assert kinds.count("first") >= 1 and kinds.count("renew") >= 1
    assert len(kinds) == 4
    ov = activity.overview(30)
    assert ov["has_history"] and sum(d["renew"] + d["first"] + d["fail"] for d in ov["series"]) == 4


def test_overview_classifies_overdue_and_risk(env):
    from kmsconsole import activity
    _add_client("o1", "LATE", 20)
    _add_client("r1", "OLD", 150)
    ov = activity.overview(7)
    assert ov["counts"]["overdue"] == 1 and ov["counts"]["risk"] == 1
    assert [r["machineName"] for r in ov["attention"]][:2] == ["OLD", "LATE"]
    assert ov["attention"][0]["left"] == 30
    activity.set_ignored(ov["attention"][0]["key"])
    assert [r["machineName"] for r in activity.overview(7)["attention"]][0] == "LATE"
    ch = activity.chart(ov["series"])
    assert ch["ticks"][0]["v"] == 0 and len(ch["labels"]) >= 1


def test_health_alert_opens_after_two_runs_and_recovers(env, monkeypatch):
    from kmsconsole import health, kms, mailer, store
    sent = []
    monkeypatch.setattr(mailer, "send", lambda subject, lines, **kw: sent.append((subject, lines)))
    store.set("mail.enabled", True)
    alive = {"v": False}
    monkeypatch.setattr(kms, "server_alive", lambda timeout=1.0: alive["v"])
    monkeypatch.setattr(health, "check_dns_srv", lambda: health._r("off", "x"))
    monkeypatch.setitem(health.FUNCS, "dns_srv", lambda: health._r("off", "x"))
    monkeypatch.setitem(health.FUNCS, "https", lambda: health._r("off", "x"))
    store.set("backup.last", {"ts": int(time.time()), "ok": True})
    health.run(now=1000)
    assert not [s for s in sent if "problem" in s[0]]            # one failure is not enough
    res = health.run(now=1300)
    port = [r for r in res if r["id"] == "kms_port"][0]
    assert port["status"] == "err"
    assert any("problem found" in s[0] and any("1688" in line for line in s[1]) for s in sent)
    n = len(sent)
    health.run(now=1600)                                         # still failing: no repeat within 24 h
    assert len(sent) == n
    alive["v"] = True
    health.run(now=1900)
    assert any("solved" in s[0] for s in sent)
    assert [a["kind"] for a in health.alerts()] == ["solved", "opened"]


def test_health_mail_toggle_off(env, monkeypatch):
    from kmsconsole import health, kms, mailer, store
    sent = []
    monkeypatch.setattr(mailer, "send", lambda subject, lines, **kw: sent.append(subject))
    monkeypatch.setattr(kms, "server_alive", lambda timeout=1.0: False)
    monkeypatch.setitem(health.FUNCS, "dns_srv", lambda: health._r("off", "x"))
    store.set("mail.enabled", True)
    store.set("health.mail", {"kms_port": False, "backup_age": False, "clients": False})
    store.set("health.alert_after", 1)
    health.run(now=1000)
    assert sent == []
    assert health.problems() >= 1


def test_health_page_settings(client):
    from kmsconsole import store
    data = {"interval": "10", "alert_after": "3", "overdue_days": "20", "risk_days": "100", "backup_max_days": "3",
            "disk_pct": "90", "repeat_hours": "0", "mail_kms_port": "on", "notify_update": "on"}
    r = client.post("/health", data=data)
    assert r.status_code == 302
    assert store.get("health.interval") == 10 and store.get("health.risk_days") == 100
    assert store.get("health.mail")["kms_port"] is True and store.get("health.mail")["dns_srv"] is False
    assert store.get("mail.notify_update") is True and store.get("mail.notify_backup_fail") is False
    client.post("/health", data=dict(data, risk_days="15"))     # risk must be later than overdue
    assert store.get("health.risk_days") == 100


def test_activations_ignore_and_weekly(client):
    from kmsconsole import store
    client.post("/activations/ignore", data={"key": "a1|Windows"})
    assert store.get("activity.ignored") == ["a1|Windows"]
    client.post("/activations/ignore", data={"key": "__reset__"})
    assert store.get("activity.ignored") == []
    client.post("/activations/weekly")
    assert store.get("health.weekly_summary") is True


def test_universal_script_download(client):
    r = client.get("/activation/download/auto-ps1?auto=1&dns=1")
    body = r.data.decode()
    assert r.status_code == 200 and "$UseDns    = $true" in body and "$DoOffice  = $false" in body
    assert "activate-any.ps1" in r.headers["Content-Disposition"]
