"""Darkbloom's public network numbers, cached in the ledger's database.

Three read-only feeds, no key, no account: what each chip earns on each model this week (/v1/stats), demand right now
(/v1/models/capacity) and model sizes (/v1/models/catalog). Only the small parts the advice needs are kept. The HTTP calls
run outside the database lock. Turn the fetches off with BLOOM_NETWORK_FEEDS=0; the advice then says it has no network data.

A feed is fetched again once its last good copy is older than its refresh period. A failed fetch does not count as a
fetch: the last good copy and its time stay as they were, the error is recorded, and the feed is tried again after
RETRY_S (or its own period, when that is shorter), not a whole period later.
"""
import json
import os
import time
import urllib.request

BASE = os.environ.get("BLOOM_NETWORK_BASE", "https://api.darkbloom.dev").rstrip("/")
UA = "bloom-ledger"
MAX_BYTES = 32 * 1024 * 1024
# fetched_at: the last fetch that worked (0 = none yet); failed_at: the last one that did not, cleared by a good fetch
SCHEMA = ("CREATE TABLE IF NOT EXISTS net_feed (name TEXT PRIMARY KEY, fetched_at REAL NOT NULL, ok_at REAL, body TEXT,"
          " error TEXT, failed_at REAL)")
STALE_AFTER_S = 2 * 3600   # earnings older than this are not used to switch a Mac
RETRY_S = 600              # a failed fetch is tried again after this (or the feed's own period, when that is shorter)


def enabled():
    return os.environ.get("BLOOM_NETWORK_FEEDS", "1").strip().lower() not in ("0", "off", "false", "no")


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def pick_stats(obj):
    """{as_of, window, chip_window, models: {model: {chip: {median, mean, machines}}}} from /v1/stats model_earnings.
    The per-chip medians cover chip_window (Darkbloom's by_chip_window), which is shorter than the feed's own window."""
    me = (obj or {}).get("model_earnings") or {}
    models = {}
    for m in me.get("models") or []:
        mid = m.get("id")
        if not isinstance(mid, str):
            continue
        chips = {}
        for b in m.get("by_chip") or []:
            chip, med, n = b.get("chip"), _int(b.get("median_micro_usd_per_machine_day")), _int(b.get("machines"))
            if isinstance(chip, str) and med is not None and n:
                chips[chip] = {"median": med, "mean": _int(b.get("mean_micro_usd_per_machine_day")), "machines": n}
        models[mid] = chips
    if not models:
        raise ValueError("no model earnings in /v1/stats")
    return {"as_of": me.get("as_of"), "window": me.get("window"), "chip_window": me.get("by_chip_window"), "models": models}


def pick_capacity(obj):
    """{model: {can_accept, warm, routable, queued, active, queue_limit}} from /v1/models/capacity."""
    out = {}
    for m in (obj or {}).get("models") or []:
        mid = m.get("id")
        if isinstance(mid, str):
            out[mid] = {"can_accept": m.get("can_accept"), "warm": _int(m.get("warm_providers")),
                        "routable": _int(m.get("routable_providers")), "queued": _int(m.get("queued_requests")),
                        "active": _int(m.get("active_requests")), "queue_limit": _int(m.get("queue_limit"))}
    if not out:
        raise ValueError("no models in /v1/models/capacity")
    return out


def pick_catalog(obj):
    """{model: {name, size_gb, min_ram_gb, active}} from /v1/models/catalog."""
    out = {}
    for m in (obj or {}).get("models") or []:
        mid = m.get("id")
        size = m.get("total_size_bytes")
        if isinstance(mid, str):
            out[mid] = {"name": m.get("display_name") if isinstance(m.get("display_name"), str) else mid,
                        "size_gb": round(size / 1e9, 2) if isinstance(size, (int, float)) and size > 0 else None,
                        "min_ram_gb": m.get("min_ram_gb") if isinstance(m.get("min_ram_gb"), (int, float)) else None,
                        "active": m.get("active") is not False}
    if not out:
        raise ValueError("no models in /v1/models/catalog")
    return out


FEEDS = {
    "earnings": ("/v1/stats", 900, pick_stats),
    "capacity": ("/v1/models/capacity", 120, pick_capacity),
    "catalog": ("/v1/models/catalog", 6 * 3600, pick_catalog),
}


def fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 - fixed https base, or the operator's override
        raw = r.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("response too large")
    return json.loads(raw)


def _ready(db):
    db.execute(SCHEMA)
    if "failed_at" not in {r[1] for r in db.execute("PRAGMA table_info(net_feed)")}:   # a table from before the column
        db.execute("ALTER TABLE net_feed ADD COLUMN failed_at REAL")


def due(db, now):
    """Feed names to fetch now: the last good copy is older than the feed's refresh period (or there is none), and the
    last failed try, if any, is at least min(period, RETRY_S) old."""
    _ready(db)
    got = {n: (at, failed) for n, at, failed in db.execute("SELECT name, fetched_at, failed_at FROM net_feed")}
    out = []
    for n, (_, every, _) in FEEDS.items():
        at, failed = got.get(n, (0, None))
        if now - (at or 0) >= every and (failed is None or now - failed >= min(every, RETRY_S)):
            out.append(n)
    return out


def refresh(db, lock, now=None, fetch=fetch_json, names=None):
    """Fetch the due feeds (HTTP outside `lock`, writes inside it). Returns {name: "ok" | error text}."""
    if not enabled():
        return {}
    now = time.time() if now is None else now
    with lock:
        names = due(db, now) if names is None else names
    res = {}
    for name in names:
        path, _, pick = FEEDS[name]
        try:
            body, err = json.dumps(pick(fetch(BASE + path)), sort_keys=True), None
        except Exception as e:  # noqa: BLE001 - any failure is recorded and tried again after RETRY_S
            body, err = None, (type(e).__name__ + ": " + str(e))[:200]
        with lock:
            _ready(db)
            if body is None:   # not a fetch: fetched_at stays where the last good one left it
                db.execute("INSERT INTO net_feed (name, fetched_at, error, failed_at) VALUES (?, 0, ?, ?) ON CONFLICT(name)"
                           " DO UPDATE SET error = excluded.error, failed_at = excluded.failed_at", (name, err, now))
            else:
                db.execute("INSERT INTO net_feed (name, fetched_at, ok_at, body, error, failed_at) VALUES (?, ?, ?, ?, NULL, NULL)"
                           " ON CONFLICT(name) DO UPDATE SET fetched_at = excluded.fetched_at, ok_at = excluded.ok_at,"
                           " body = excluded.body, error = NULL, failed_at = NULL", (name, now, now, body))
            db.commit()
        res[name] = "ok" if err is None else err
    return res


def snapshot(db, now=None):
    """What the advice reads: {ok, as_of, error, earnings, capacity, catalog}. `ok` means earnings are fresh enough to
    switch a Mac on; the last good copy of each feed is returned even when a later fetch failed."""
    now = time.time() if now is None else now
    _ready(db)
    out = {"ok": False, "as_of": None, "error": None, "earnings": None, "capacity": None, "catalog": None}
    errors = []
    for name, ok_at, body, err in db.execute("SELECT name, ok_at, body, error FROM net_feed"):
        if name not in FEEDS:
            continue
        if body:
            try:
                out[name] = json.loads(body)
            except ValueError:
                pass
        if err:
            errors.append(name + ": " + err)
        if name == "earnings":
            out["as_of"] = ok_at
    if not enabled():
        out["error"] = "Network numbers are turned off (BLOOM_NETWORK_FEEDS=0)."
    elif out["earnings"] is None:
        out["error"] = "Darkbloom's network numbers have not loaded yet." + (" " + errors[0] if errors else "")
    elif now - (out["as_of"] or 0) > STALE_AFTER_S:
        out["error"] = "Darkbloom's network numbers are more than two hours old." + (" " + errors[0] if errors else "")
    out["ok"] = out["error"] is None and out["catalog"] is not None
    if out["ok"] is False and out["error"] is None:
        out["error"] = "Model sizes have not loaded yet."
    return out
