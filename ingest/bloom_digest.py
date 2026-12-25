"""Yesterday's Darkbloom figures as a few count lines for a daily digest email (optional, stdlib only).

Off unless BLOOM_DIGEST_URL and a token are set. The receiver is a small LAN service that takes
POST <url> {"app": "bloom", "day": "YYYY-MM-DD", "lines": [...], "needs_you": bool} with "Authorization: Bearer <token>",
keeps the last post per app and day, and turns down any line that looks private: an "@", a currency sign or word, an
amount with cents (12.99), or a run of 6+ digits. So lines carry hours, kWh, request, token and Sandbox run counts, and
earnings only as a share of the 7-day average (and, per model, as a multiple of its power cost), never an amount. Every line is checked here first, with the same rule.

Days are local: BLOOM_DIGEST_TZ, else the ledger's time zone (BLOOM_TIMEZONE, else TZ), else UTC. It should match the
receiver's clock, which takes a day only up to two days back. The lines for a day are sent at PASSES (local times) on
the day after, so late uploads are still counted; the last pass sent is kept in <data>/digest-lines.json, so a restart
never sends a pass twice. A pass that fails is tried again on the next scheduler tick.

Token: BLOOM_DIGEST_TOKEN, else the file BLOOM_DIGEST_TOKEN_FILE (default /run/secrets/digest_token). It is never
logged."""
import datetime as dt
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import bloom_accounting_config as ACF
import bloom_accounting_models as MD
import bloom_accounting_report as RP
import bloom_machine_profiles as MPR
import bloom_ssd_health as SSDH

APP = "bloom"
ROUTE = "/api/digest-lines"
PASSES = ((0, 20), (4, 40))     # local (hour, minute) on the day after; a digest built at 05:07 sees the second pass
BASELINE_DAYS = 7
BASELINE_MIN_DAYS = 3           # fewer days with readings than this: no "Earned" line
LOW_SHARE = 0.5                 # logged under half the day while it usually logs over half: needs you
MAX_LINES = 10
MAX_LINE = 190                  # the receiver allows 200
COVER_LOW = 2.0                 # a model whose earnings are under this many times its running power is flagged
CHECK_MIN_WH = 100.0            # under 2x but covering its power: flagged only past this much energy (a few jobs say little)
PRIVATE_RE = re.compile(r"[@$¢-¥€]|\d{6,}|\b\d+[.,]\d{2}\b|\b(?:usd|eur|gbp|dollars?)\b", re.I)


def config(env=None):
    """{url, token, tz, missing} when BLOOM_DIGEST_URL is set, else None."""
    env = os.environ if env is None else env
    url = (env.get("BLOOM_DIGEST_URL") or "").strip().rstrip("/")
    if not url:
        return None
    if not url.endswith(ROUTE):
        url += ROUTE
    token = (env.get("BLOOM_DIGEST_TOKEN") or "").strip()
    if not token:
        try:
            with open(env.get("BLOOM_DIGEST_TOKEN_FILE") or "/run/secrets/digest_token", encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            token = ""
    tz = (env.get("BLOOM_DIGEST_TZ") or "").strip()
    missing = []
    if not url.startswith(("http://", "https://")):
        missing.append("url (must start with http:// or https://)")
    if not token:
        missing.append("token")
    try:
        ZoneInfo(tz or ACF.default_timezone())
    except Exception:  # noqa: BLE001 - a bad zone name is reported, not raised
        missing.append("tz (BLOOM_DIGEST_TZ is not a time zone)")
    return {"url": url, "token": token, "tz": tz or ACF.default_timezone(), "missing": missing}


def due(state, now_local):
    """(day, pass number) to send now, or None. `day` is the local day before `now_local`; a pass is due once its time
    has come and a later one was not sent yet. Starting late sends only the latest pass due."""
    day = (now_local.date() - dt.timedelta(days=1)).isoformat()
    sent = state.get("pass", -1) if state.get("day") == day else -1
    hm = (now_local.hour, now_local.minute)
    ready = [i for i, p in enumerate(PASSES) if hm >= p]
    if not ready or ready[-1] <= sent:
        return None
    return day, ready[-1]


def compact(n):
    """A count short enough to never look like a long number: 950, 12.3k, 4.5M."""
    n = int(n or 0)
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (10_000, "k")):
        if n >= size:
            v = n / (size if suffix != "k" else 1000)
            return ("%.1f" % v).rstrip("0").rstrip(".") + suffix
    return str(n)


def hours(minutes):
    return ("%.1f" % (minutes / 60)).rstrip("0").rstrip(".") or "0"


def kwh(wh):
    return ("%.1f" % (wh / 1000)).rstrip("0").rstrip(".") or "0"


def _figures(rows, day, day_minutes):
    """The reported day's totals plus its 7-day baselines, from day_rows over [day - 7, day]."""
    by_day = {r["date"]: r for r in rows}
    cur = RP.totals([by_day[day]] if day in by_day else [])
    prior = [r for d, r in by_day.items() if d < day and r["minutes"] > 0]
    out = {"day": cur, "day_minutes": day_minutes, "base_days": len(prior), "base_earned": None, "base_minutes": None}
    if prior:
        out["base_earned"] = sum(r["earned_micro"] for r in prior) / len(prior)
        out["base_minutes"] = sum(r["minutes"] for r in prior) / len(prior)
    return out


def _vs_avg(f):
    if f["base_days"] < BASELINE_MIN_DAYS or not f["base_earned"]:
        return None
    return int(round(100 * f["day"]["earned_micro"] / f["base_earned"]))


def figures(db, tz, day):
    """{"fleet": figures, "machines": [(machine id, display name, figures)], "counts": {...}} for one local day."""
    start = (dt.date.fromisoformat(day) - dt.timedelta(days=BASELINE_DAYS)).isoformat()
    lo, hi = RP.ts_bounds(tz, start, day)
    dlo, dhi = RP.ts_bounds(tz, day, day)
    day_minutes = (dhi - dlo) // 60   # 1380 or 1500 on a clock-change day
    profiles = MPR.list_profiles(db)
    seen = [r[0] for r in db.execute("SELECT DISTINCT machine_id FROM power_minutes WHERE ts >= ? AND ts < ?", (lo, hi))]
    ids = sorted({m for m in seen if profiles.get(m, {}).get("active", True)}
                 | {m for m, p in profiles.items() if p["active"]})
    fleet = _figures(RP.day_rows(db, tz, start, day), day, day_minutes)
    machines = []
    for mid in ids:
        name = (profiles.get(mid) or {}).get("display_name") or mid
        machines.append((mid, name, _figures(RP.day_rows(db, tz, start, day, machine=mid), day, day_minutes)))
    ssd = {}
    for mid, _name, _f in machines:
        try:
            o = SSDH.overview(db, mid, time.time())
        except sqlite3.OperationalError:
            o = None
        if o and o["warnings"]:
            ssd[mid] = o["warnings"]
    models = None
    try:
        models = MD.model_net(db, day, day, settings=ACF.effective_settings(db, day)["values"], tz=tz)
    except sqlite3.Error:
        pass
    return {"fleet": fleet, "machines": machines, "ssd": ssd, "models": models}


def ratio_text(r):
    """Earnings as a multiple of power: 0.4x, 3.5x, 35x, 12.3kx (one decimal below 10, counts compacted, so a line never shows cents-like or long digit runs)."""
    return ("%.1f" % r if r < 10 else compact(r)) + "x"


def _model_rows(models):
    """[(row, earned / power)] for the model rows with power and energy, largest earners first."""
    rows = []
    for r in models["rows"]:
        if r["bucket"] is not None or not r["power_micro"] or r["wh"] <= 0:
            continue
        rows.append((r, r["earned_micro"] / r["power_micro"]))
    rows.sort(key=lambda x: (-x[0]["earned_micro"], x[0]["machine_id"] or "", x[0]["model"]))
    return rows


def check_line(models, names=None):
    """[the one "Check:" line] for models not covering their power or under COVER_LOW, else []."""
    if not models or not models.get("power_known"):
        return []
    names = names or {}
    low = [(r, x) for r, x in _model_rows(models) if x < 1 or (x < COVER_LOW and r["wh"] >= CHECK_MIN_WH)]
    if not low:
        return []
    return ["Check: " + "; ".join("%s on %s %s" % (r["model"], names.get(r["machine_id"]) or r.get("display_name") or r["machine_id"] or "no Mac",
                                                   "does not cover its power (%s)" % ratio_text(x) if x < 1 else "earns under 2x its power (%s)" % ratio_text(x))
                                   for r, x in low)]


def lines(fig):
    """(lines, needs_you) for figures(): what is wrong, then one fact per line: earnings, paid hours per Mac, volume."""
    needs = []
    t = fig["fleet"]["day"]
    pct = _vs_avg(fig["fleet"])
    macs = []
    for mid, name, f in fig["machines"]:
        d = f["day"]
        macs.append("%s %d of %d" % (name, round(d["paid_minutes"] / 60), round(d["minutes"] / 60)))
        usual = f["base_minutes"] or 0
        if d["minutes"] < LOW_SHARE * f["day_minutes"] and usual >= LOW_SHARE * f["day_minutes"]:
            needs.append("%s logged only %s h (usually %s h): check it is on and uploading" % (
                name, hours(d["minutes"]), hours(usual)))
        elif d["minutes"] >= LOW_SHARE * f["day_minutes"] and d["paid_minutes"] == 0 and (f["base_earned"] or 0) > 0:
            needs.append("%s logged %s h but did no paid work: check Darkbloom is serving" % (name, hours(d["minutes"])))
    for mid, name, _f in fig["machines"]:
        if mid in (fig.get("ssd") or {}):
            needs.append("%s: %s (check AppleCare)" % (name, "; ".join(fig["ssd"][mid])))
    mnames = {mid: name for mid, name, _f in fig["machines"]}
    check = check_line(fig.get("models"), mnames)
    out = needs + (["Earned %.1fx a normal day" % (pct / 100)] if pct is not None else [])
    out.append("Paid work %d of %d hours on%s" % (
        round(t["paid_minutes"] / 60), round(t["minutes"] / 60), ": " + ", ".join(macs) if macs else ""))
    out.append("%s tokens, %s kWh" % (compact(t["tokens"]), kwh(t["wh"])))
    # the Check line has the first claim on a slot under the receiver's limit
    out = [ln if len(ln) <= MAX_LINE else ln[:MAX_LINE - 3] + "..." for ln in out][:MAX_LINES - len(check)] + check
    return [ln for ln in out if not PRIVATE_RE.search(ln)], bool(needs)


def send(cfg, day, body_lines, needs_you, opener=urllib.request.urlopen):
    """The receiver's HTTP status (0 when it could not be reached)."""
    body = json.dumps({"app": APP, "day": day, "lines": body_lines, "needs_you": needs_you}).encode()
    req = urllib.request.Request(cfg["url"], data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg["token"]})
    try:
        with opener(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return 0


def health(path, env=None):
    """{"state": ok | waiting | error, "detail"} for the doctor, or None when the digest is off."""
    cfg = config(env)
    if cfg is None:
        return None
    if cfg["missing"]:
        return {"state": "error", "detail": "not set: " + ", ".join(cfg["missing"])}
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"state": "waiting", "detail": "on (%s days); nothing sent yet" % cfg["tz"]}
    return {"state": "ok", "detail": "on (%s days); last sent %s, pass %d of %d" % (
        cfg["tz"], state.get("day"), int(state.get("pass", 0)) + 1, len(PASSES))}


def run(db, path, now_utc, lock, env=None, opener=urllib.request.urlopen):
    """Send the pass that is due, if any. Figures are read under `lock`; the post is made outside it.
    Returns {"day", "pass", "status", "lines", "needs_you"} when a post was tried, else None."""
    cfg = config(env)
    if cfg is None or cfg["missing"]:
        return None
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        state = {}
    got = due(state, now_utc.astimezone(ZoneInfo(cfg["tz"])))
    if got is None:
        return None
    day, n = got
    with lock:
        body, needs = lines(figures(db, cfg["tz"], day))
    status = send(cfg, day, body, needs, opener)
    if status == 200:
        path.write_text(json.dumps({"day": day, "pass": n}))
    return {"day": day, "pass": n, "status": status, "lines": len(body), "needs_you": needs}
