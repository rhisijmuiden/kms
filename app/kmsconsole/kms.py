"""Access to the py-kms activation database and product catalog."""
import csv
import io
import re
import socket
import sqlite3
import time
import xml.etree.ElementTree as ET
from functools import lru_cache

from . import config, store


def _connect_ro():
    if not config.KMS_DB.exists():
        return None
    con = sqlite3.connect(f"file:{config.KMS_DB}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def clients():
    con = _connect_ro()
    if con is None:
        return []
    try:
        rows = [dict(r) for r in con.execute("SELECT * FROM clients ORDER BY lastRequestTime DESC")]
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    for r in rows:
        r.setdefault("machineIp", "")
        r["kind"] = "office" if str(r.get("applicationId", "")).lower().startswith("office") else "windows"
        status = str(r.get("licenseStatus", "")).lower()
        r["state"] = "ok" if status == "activated" else ("pending" if status == "grace period" else "attention")
        r["ok"] = r["state"] != "attention"
    return rows


def delete_client(client_id, app_id):
    if not config.KMS_DB.exists():
        return
    con = sqlite3.connect(config.KMS_DB, timeout=5)
    try:
        con.execute("DELETE FROM clients WHERE clientMachineId=? AND applicationId=?", (client_id, app_id))
        con.commit()
    finally:
        con.close()


def stats(rows=None):
    rows = clients() if rows is None else rows
    now = time.time()
    day = now - 86400
    week = now - 7 * 86400
    return {
        "total": len(rows),
        "windows": sum(1 for r in rows if r["kind"] == "windows"),
        "office": sum(1 for r in rows if r["kind"] == "office"),
        "attention": sum(1 for r in rows if not r["ok"]),
        "seen_today": sum(1 for r in rows if (r.get("lastRequestTime") or 0) >= day),
        "new_week": sum(1 for r in rows if (r.get("lastRequestTime") or 0) >= week and (r.get("requestCount") or 0) <= 1),
        "products": len({r.get("skuId") for r in rows}),
    }


def clients_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["machineName", "machineIp", "applicationId", "skuId", "licenseStatus", "lastRequestTime", "requestCount", "clientMachineId", "kmsEpid"])
    for r in rows:
        w.writerow([r.get("machineName"), r.get("machineIp"), r.get("applicationId"), r.get("skuId"), r.get("licenseStatus"),
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.get("lastRequestTime") or 0)),
                    r.get("requestCount"), r.get("clientMachineId"), r.get("kmsEpid")])
    return buf.getvalue()


@lru_cache(maxsize=1)
def catalog():
    """Products with a public GVLK, grouped. Read from py-kms' KmsDataBase.xml."""
    path = config.PYKMS_DIR / "KmsDataBase.xml"
    groups = []
    if not path.exists():
        return groups
    root = ET.parse(path).getroot()
    for app in root.iter("AppItem"):
        app_name = app.get("DisplayName", "")
        kind = "office" if app_name.lower().startswith("office") else "windows"
        for item in app.iter("KmsItem"):
            if item.get("IsPreview") == "true":
                continue
            skus = [{"name": s.get("DisplayName"), "gvlk": s.get("Gvlk"), "id": s.get("Id")}
                    for s in item.iter("SkuItem") if s.get("Gvlk") and "[" not in s.get("DisplayName", "")]
            if not skus:
                continue
            groups.append({"name": item.get("DisplayName"), "kind": kind, "retail": item.get("IsRetail") == "true",
                           "skus": sorted(skus, key=lambda s: s["name"])})
    return groups


def find_sku(sku_id):
    for g in catalog():
        for s in g["skus"]:
            if s["id"] == sku_id:
                return dict(s, kind=g["kind"], group=g["name"])
    return None


def office_version(group_name):
    """Office folder name used by ospp.vbs for a catalog group."""
    if "2010" in group_name:
        return "Office14"
    if "2013" in group_name:
        return "Office15"
    return "Office16"


def detect_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET, no traffic is sent
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def public_host():
    return (store.get("kms.public_host") or "").strip() or detect_ip()


def server_alive(timeout=1.0):
    port = int(store.get("kms.port"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


# ------------------------------------------------------------------ key library

_LEGACY_RE = re.compile(r"Vista|Windows 7|Windows 8|Server 2008|Server 2012")
_SERVER_RE = re.compile(r"Windows Server (\d{4}(?: R2)?)")
_TITLES = {
    "Windows 10/11 2015 (Volume)": "Windows 10/11",
    "Windows 10 2019 (Volume)": "Windows 10/11 Enterprise LTSC 2019/2021/2024",
    "Windows 10 2016 (Volume)": "Windows 10 Enterprise LTSB 2016",
    "Windows 10/11 (Retail)": "Windows 10/11 Home",
}
# Keys Microsoft published after the py-kms product list was made.
_EXTRA = {
    "windows": [("Windows 10/11 IoT Enterprise LTSC", [("IoT Enterprise LTSC 2024", "KBN8V-HFGQ4-MGXVD-347P6-PDQGT"),
                                                         ("IoT Enterprise LTSC 2021", "QPM6N-7J2WJ-P88HH-P3YRH-YY74H")])],
    "server": [("Windows Server 2025", [("Datacenter: Azure Edition", "XGN3F-F394H-FD2MY-PP6FD-8MCRC")]),
               ("Windows Server 2022", [("Datacenter: Azure Edition", "NTBV8-9K7Q8-V27C6-M2BTV-KHMXV")])],
}
LIBRARY_CATEGORIES = ("windows", "server", "office")


def _year(title):
    m = re.search(r"(20\d\d)", title)
    return int(m.group(1)) if m else 0


_PREFIXES = ("Windows 10/11", "Windows 10", "Windows 8.1", "Windows 8", "Windows 7", "Windows Vista", "Office")


def _short_name(name, title):
    """'Windows Server 2025 Datacenter' in the card 'Windows Server 2025' -> 'Datacenter'."""
    for prefix in sorted({title, re.sub(r" \(.*\)$", "", title), *_PREFIXES}, key=len, reverse=True):
        if name.startswith(prefix + " "):
            return name[len(prefix):].strip(" -/") or name
    return name


_COMMON = ("Professional", "Enterprise", "Education", "Datacenter", "Standard", "LTSC Professional Plus", "LTSC Standard",
           "Professional Plus", "Standard")


def _rank(name):
    """Editions people use most come first; N, G and special editions after them."""
    for i, word in enumerate(_COMMON):
        if name == word or name.startswith(word + " 20"):
            return i
    return len(_COMMON) + (1 if " N" in name or name.endswith(" N") else 0)


def library(category="windows", q=""):
    """The product catalog arranged for the Key library page: one card per version, newest first."""
    q = (q or "").strip().lower()
    groups = {}
    for g in catalog():
        if g["kind"] == "office":
            cat = "office"
        elif "Server" in g["name"] or "MultiPoint" in g["name"]:
            cat = "server"
        else:
            cat = "windows"
        if cat != category:
            continue
        m = _SERVER_RE.search(g["name"])
        title = f"Windows Server {m.group(1)}" if m else _TITLES.get(g["name"], re.sub(r" \(Volume\)$", "", g["name"]))
        grp = groups.setdefault(title, {"title": title, "kind": g["kind"], "retail": g["retail"],
                                        "legacy": bool(_LEGACY_RE.search(title)), "skus": []})
        for s in g["skus"]:
            name = _short_name(s["name"], title)
            grp["skus"].append({"name": name, "full": s["name"], "gvlk": s["gvlk"], "id": s["id"]})
    for title, skus in _EXTRA.get(category, []):
        grp = groups.setdefault(title, {"title": title, "kind": "windows", "retail": False, "legacy": False, "skus": []})
        for name, key in skus:
            if not any(s["gvlk"] == key for s in grp["skus"]):
                grp["skus"].append({"name": name, "full": f"{title} {name}", "gvlk": key, "id": ""})
    out = []
    for grp in groups.values():
        if q:
            grp["skus"] = [s for s in grp["skus"] if q in s["full"].lower() or q in grp["title"].lower() or q in s["gvlk"].lower()]
        if grp["skus"]:
            grp["skus"].sort(key=lambda s: (_rank(s["name"]), s["name"]))
            out.append(grp)
    out.sort(key=lambda g: (g["legacy"], g["retail"], g["title"] != "Windows 10/11", -_year(g["title"]), g["title"]))
    return out
