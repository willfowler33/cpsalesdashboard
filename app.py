"""TCP Sales Dashboard - salesdashboard.theconcreteprotector.com

Joins Meta spend (Marketing HUD SQLite archive) with HubSpot DEAL 1 / DEAL 2 /
contact data, aggregated per rep and per lead source, for any date range.

Results are cached on disk in ./cache. warm.py (run every 15 min by
salesdashboard-warm.timer) rebuilds the preset ranges so pages load instantly.

Env (/etc/salesdashboard.env):
  HUBSPOT_TOKEN   private app token (crm.objects.contacts.read,
                  crm.objects.deals.read, crm.objects.owners.read)
"""
import os, time, json, sqlite3, statistics, re, fcntl
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, request, send_from_directory

TZ = ZoneInfo(os.environ.get("PORTAL_TZ", "America/New_York"))
ADS_DB = os.environ.get("ADS_DB", "/opt/ads-visibility/ads_visibility.db")
META_ACCOUNT = os.environ.get("META_ACCOUNT", "meta:act_144305066")
HS_TOKEN = os.environ.get("HUBSPOT_TOKEN", "").strip()
HS = "https://api.hubapi.com"
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
os.makedirs(CACHE, exist_ok=True)

DEAL1 = "865558597"   # DEAL 1: Discovery Recruit
DEAL2 = "869553580"   # DEAL 2: Training Class
ST_SUBSCRIBER, ST_EXITED, ST_TI = "1295214968", "1295465102", "1294734621"
FRESH = 20 * 60       # a cached range is served for 20 minutes
MAX_DAYS = 400

app = Flask(__name__, static_folder=None)


def today():
    return datetime.now(TZ).date()


def presets():
    t = today(); y = t - timedelta(days=1)
    first = t.replace(day=1)
    last_end = first - timedelta(days=1)
    return {
        "yesterday": (y, y),
        "7": (t - timedelta(days=7), y),
        "14": (t - timedelta(days=14), y),
        "30": (t - timedelta(days=30), y),
        "mtd": (first, t),
        "lastmonth": (last_end.replace(day=1), last_end),
        "90": (t - timedelta(days=90), y),
    }


# ---------------- Meta spend ----------------
def meta_spend(start, end):
    con = sqlite3.connect(f"file:{ADS_DB}?mode=ro", uri=True)
    try:
        latest = con.execute("SELECT MAX(date) FROM metrics WHERE account=?", (META_ACCOUNT,)).fetchone()[0]
        rows = con.execute(
            "SELECT campaign, ROUND(SUM(spend),2), ROUND(SUM(leads),0) FROM metrics "
            "WHERE account=? AND date>=? AND date<=? GROUP BY campaign HAVING SUM(spend)>0 "
            "ORDER BY SUM(spend) DESC", (META_ACCOUNT, start.isoformat(), end.isoformat())).fetchall()
    finally:
        con.close()
    return latest, [[r[0] or "(unnamed)", r[1] or 0, int(r[2] or 0)] for r in rows]


# ---------------- HubSpot ----------------
def _hs(method, path, **kw):
    for attempt in range(6):
        r = requests.request(method, HS + path, timeout=40,
                             headers={"Authorization": f"Bearer {HS_TOKEN}"}, **kw)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(1.5 * (attempt + 1)); continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def _ms(dt):
    return str(int(dt.timestamp() * 1000))


def search_range(obj, start, end, extra, props):
    """All records created between start and end (portal-local days, inclusive).
    Split into <=15-day slices so no slice hits HubSpot's 10k search cap."""
    out, s = [], start
    while s <= end:
        e = min(end, s + timedelta(days=14))
        lo = datetime(s.year, s.month, s.day, tzinfo=TZ)
        hi = datetime(e.year, e.month, e.day, tzinfo=TZ) + timedelta(days=1) - timedelta(milliseconds=1)
        filters = [{"propertyName": "createdate", "operator": "GTE", "value": _ms(lo)},
                   {"propertyName": "createdate", "operator": "LTE", "value": _ms(hi)}] + extra
        after = None
        while True:
            body = {"filterGroups": [{"filters": filters}], "properties": props, "limit": 200,
                    "sorts": [{"propertyName": "createdate", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            d = _hs("POST", f"/crm/v3/objects/{obj}/search", json=body)
            out += [x["properties"] for x in d.get("results", [])]
            after = d.get("paging", {}).get("next", {}).get("after")
            time.sleep(0.22)  # search API: 5 req/s
            if not after:
                break
        s = e + timedelta(days=1)
    return out


def owners():
    names = {}
    for archived in ("false", "true"):
        after = None
        while True:
            q = {"limit": 500, "archived": archived}
            if after:
                q["after"] = after
            d = _hs("GET", "/crm/v3/owners", params=q)
            for o in d.get("results", []):
                nm = f'{o.get("firstName") or ""} {o.get("lastName") or ""}'.strip() or o.get("email") or str(o["id"])
                names.setdefault(str(o["id"]), nm)
            after = d.get("paging", {}).get("next", {}).get("after")
            if not after:
                break
    return names


D2_STAGES = ["1301977206", "1301977207", "1329927085", "1301977209", "1301977210", "1301977212",
             "1302232339", "1329928825", "1329928869", "1329928870", "1302232340"]


def _when(v):
    """HubSpot datetime (ISO string or epoch ms) -> portal-local date."""
    if v in (None, ""):
        return None
    try:
        if str(v).isdigit():
            dt = datetime.fromtimestamp(int(v) / 1000, tz=TZ)
        else:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(TZ)
        return dt.date()
    except ValueError:
        return None


def deal2_signups(start, end):
    """DEAL 2 deals whose first entry into DEAL 2 falls in the range.
    Reps often move a DEAL 1 deal into DEAL 2, which keeps the old create date,
    so the signup date is the earliest 'date entered' across DEAL 2 stages."""
    lo = datetime(start.year, start.month, start.day, tzinfo=TZ)
    filters = [{"propertyName": "pipeline", "operator": "EQ", "value": DEAL2},
               {"propertyName": "hs_lastmodifieddate", "operator": "GTE", "value": _ms(lo)}]
    props = ["dealstage", "lead_source_first_sync", "hubspot_owner_id", "createdate"] + \
            ["hs_v2_date_entered_" + s for s in D2_STAGES]
    out, after = [], None
    while True:
        body = {"filterGroups": [{"filters": filters}], "properties": props, "limit": 200}
        if after:
            body["after"] = after
        d = _hs("POST", "/crm/v3/objects/deals/search", json=body)
        out += [x["properties"] for x in d.get("results", [])]
        after = d.get("paging", {}).get("next", {}).get("after")
        time.sleep(0.22)
        if not after:
            break
    keep = []
    for p in out:
        dates = [x for x in (_when(p.get("hs_v2_date_entered_" + s)) for s in D2_STAGES) if x]
        signup = min(dates) if dates else _when(p.get("createdate"))
        if signup and start <= signup <= end:
            keep.append(p)
    return keep


def hubspot(start, end):
    d1 = search_range("deals", start, end, [{"propertyName": "pipeline", "operator": "EQ", "value": DEAL1}],
                      ["dealstage", "lead_source_first_sync", "hubspot_owner_id",
                       "hs_v2_date_entered_" + ST_TI, "notes_last_contacted", "num_contacted_notes"])
    d2 = deal2_signups(start, end)
    cs = search_range("contacts", start, end, [], ["lead_source_first", "hubspot_owner_id", "hs_time_to_first_engagement"])

    src, own = {}, {}
    total = {"contacts": len(cs), "d1": len(d1), "ti": 0, "dep": len(d2), "never": 0, "inPlay": 0}
    S = lambda k: src.setdefault(k or "Unassigned", {"contacts": 0, "stage": {}, "ti": 0, "dep": 0, "d2": {}})
    O = lambda k: own.setdefault(k or "Unassigned", {"stage": {}, "inPlay": 0, "touch": None, "never": 0,
                                                     "ti": 0, "dep": 0, "d2": {}, "resp": None, "respN": 0, "leads": 0})
    for c in cs:
        S(c.get("lead_source_first"))["contacts"] += 1
    touches, resp = {}, {}
    for d in d1:
        st, s, o = d.get("dealstage"), S(d.get("lead_source_first_sync")), O(d.get("hubspot_owner_id"))
        s["stage"][st] = s["stage"].get(st, 0) + 1
        o["stage"][st] = o["stage"].get(st, 0) + 1
        if d.get("hs_v2_date_entered_" + ST_TI):
            s["ti"] += 1; o["ti"] += 1; total["ti"] += 1
        if st not in (ST_SUBSCRIBER, ST_EXITED):
            o["inPlay"] += 1; total["inPlay"] += 1
            n = d.get("num_contacted_notes")
            if n not in (None, ""):
                touches.setdefault(d.get("hubspot_owner_id") or "Unassigned", []).append(float(n))
            if not d.get("notes_last_contacted"):
                o["never"] += 1; total["never"] += 1
    for d in d2:
        st, s, o = d.get("dealstage"), S(d.get("lead_source_first_sync")), O(d.get("hubspot_owner_id"))
        s["dep"] += 1; o["dep"] += 1
        s["d2"][st] = s["d2"].get(st, 0) + 1
        o["d2"][st] = o["d2"].get(st, 0) + 1
    for c in cs:
        O(c.get("hubspot_owner_id"))["leads"] += 1
        v = c.get("hs_time_to_first_engagement")
        if v not in (None, ""):
            resp.setdefault(c.get("hubspot_owner_id") or "Unassigned", []).append(float(v))
    allresp = []
    for k, v in touches.items():
        O(k)["touch"] = sum(v) / len(v)
    for k, v in resp.items():
        O(k)["resp"] = statistics.median(v) / 3_600_000
        O(k)["respN"] = len(v)
        if k != "Unassigned":
            allresp += v
    total["resp"] = statistics.median(allresp) / 3_600_000 if allresp else None
    return {"src": src, "own": own, "total": total}


def compute(start, end):
    latest, rows = meta_spend(start, end)
    hs = hubspot(start, end)
    return {"start": start.isoformat(), "end": end.isoformat(), "metaLatest": latest,
            "generated": datetime.now(TZ).strftime("%Y-%m-%d %H:%M %Z"), "builtAt": time.time(),
            "spend": rows, "owners": owners(), **hs}


def cache_path(start, end):
    return os.path.join(CACHE, f"{start.isoformat()}_{end.isoformat()}.json")


def _cached(p, force):
    if os.path.exists(p):
        try:
            with open(p) as f:
                d = json.load(f)
            age = time.time() - d.get("builtAt", 0)
            if age < (60 if force else FRESH):
                return d
        except (OSError, ValueError):
            pass
    return None


def get(start, end, force=False):
    p = cache_path(start, end)
    d = _cached(p, force)
    if d is not None:
        return d
    # One build per range at a time: a second request for the same uncached
    # range waits for the first and then reads its result instead of pulling
    # everything from HubSpot again. A file lock works across processes too.
    with open(p + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            d = _cached(p, force)
            if d is not None:
                return d
            d = compute(start, end)
            tmp = p + ".tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, p)
            return d
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def parse_range(args):
    pre = presets()
    if args.get("preset") in pre:
        return pre[args["preset"]]
    iso = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    s, e = args.get("start", ""), args.get("end", "")
    if iso.match(s) and iso.match(e):
        try:
            s, e = date.fromisoformat(s), date.fromisoformat(e)
        except ValueError:
            # Well-formed but impossible (e.g. 2026-13-40): same default as other bad input.
            return pre["30"]
        e = min(e, today())
        if s > e:
            s, e = e, s
        if (e - s).days > MAX_DAYS:
            s = e - timedelta(days=MAX_DAYS)
        return s, e
    return pre["30"]


@app.get("/api/data")
def api_data():
    if not HS_TOKEN:
        return jsonify(error="HubSpot token missing. Add HUBSPOT_TOKEN to /etc/salesdashboard.env and restart salesdashboard."), 503
    start, end = parse_range(request.args)
    try:
        return jsonify(get(start, end, request.args.get("refresh") == "1"))
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else 0
        msg = "HubSpot rejected the token. Check it and its scopes." if code in (401, 403) else f"HubSpot error {code}."
        return jsonify(error=msg), 502
    except Exception as e:
        app.logger.exception("build failed")
        return jsonify(error=f"Couldn't build the dashboard: {type(e).__name__}."), 500


@app.get("/api/presets")
def api_presets():
    return jsonify({k: [a.isoformat(), b.isoformat()] for k, (a, b) in presets().items()})


@app.get("/")
def index():
    return send_from_directory(HERE, "index.html")


@app.get("/healthz")
def health():
    return "ok"


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8092)), threaded=True)
