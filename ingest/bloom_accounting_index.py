"""Accounting index for the bloom-ledger ingest (stdlib only): derived, rebuildable sqlite tables parsed from the
write-once log objects. Money is integer micro-USD or cents. Bookkeeping estimates, not tax advice."""
from pathlib import Path
import csv
import datetime as dt
import os
import json
import math
import re
import sqlite3
import sys
import time

import bloom_accounting_owner as OWN
import bloom_escalate as ESC
import bloom_accounting_localwork as LW

TABLES = ("power_minutes", "dbk_machines", "sandbox_bridge", "sandbox_attempts", "net_bridge", "usage_bridge", "request_energy", "earnings", "account_totals", "acct_cursor", "acct_parse_errors", "local_work")

_DDL = (
    "CREATE TABLE IF NOT EXISTS power_minutes (machine_id TEXT NOT NULL, ts INTEGER NOT NULL, wh REAL, interval_s REAL,"
    " power_ok INTEGER, dbk_state TEXT, other_work INTEGER, tokens_delta INTEGER, sandbox_jobs INTEGER NOT NULL DEFAULT 0,"
    " gpu_bytes_in INTEGER, gpu_bytes_out INTEGER, sandbox_bytes_in INTEGER, sandbox_bytes_out INTEGER,"
    " total_bytes_in INTEGER, total_bytes_out INTEGER, net_scope TEXT, active_frac REAL,"
    " usage_s REAL, dbk_cpu_ms INTEGER, dbk_cpu_mj INTEGER, dbk_gpu_ms INTEGER, sbx_cpu_ms INTEGER, sbx_cpu_mj INTEGER,"
    " sbx_gpu_ms INTEGER, own_cpu_ms INTEGER, own_cpu_mj INTEGER, own_gpu_ms INTEGER, sys_gpu_ms INTEGER, cpu_mj INTEGER,"
    " gpu_mj INTEGER, dbk_local INTEGER, heavy_procs TEXT, PRIMARY KEY (machine_id, ts))",
    "CREATE INDEX IF NOT EXISTS power_minutes_ts ON power_minutes (ts)",   # day/month reads span every machine; the key leads with machine_id
    "CREATE TABLE IF NOT EXISTS sandbox_bridge (machine_id TEXT NOT NULL, ts INTEGER NOT NULL, jobs INTEGER NOT NULL,"
    " PRIMARY KEY (machine_id, ts))",
    "CREATE TABLE IF NOT EXISTS net_bridge (machine_id TEXT NOT NULL, ts INTEGER NOT NULL, gpu_bytes_in INTEGER,"
    " gpu_bytes_out INTEGER, sandbox_bytes_in INTEGER, sandbox_bytes_out INTEGER, total_bytes_in INTEGER,"
    " total_bytes_out INTEGER, net_scope TEXT, PRIMARY KEY (machine_id, ts))",
    "CREATE TABLE IF NOT EXISTS usage_bridge (machine_id TEXT NOT NULL, ts INTEGER NOT NULL, usage_s REAL,"
    " dbk_cpu_ms INTEGER, dbk_cpu_mj INTEGER, dbk_gpu_ms INTEGER, sbx_cpu_ms INTEGER, sbx_cpu_mj INTEGER,"
    " sbx_gpu_ms INTEGER, own_cpu_ms INTEGER, own_cpu_mj INTEGER, own_gpu_ms INTEGER, sys_gpu_ms INTEGER,"
    " cpu_mj INTEGER, gpu_mj INTEGER, dbk_local INTEGER, PRIMARY KEY (machine_id, ts))",
    "CREATE TABLE IF NOT EXISTS request_energy (machine_id TEXT NOT NULL, ref TEXT NOT NULL, model TEXT, start_ts REAL NOT NULL,"
    " end_ts REAL NOT NULL, output_tokens INTEGER, energy_j REAL, incr_j REAL, gpu_j REAL, samples INTEGER, max_concurrency INTEGER,"
    " flags TEXT, job_id TEXT, match_note TEXT, PRIMARY KEY (machine_id, ref, start_ts))",
    "CREATE INDEX IF NOT EXISTS request_energy_end ON request_energy (machine_id, end_ts)",
    "CREATE INDEX IF NOT EXISTS request_energy_job ON request_energy (job_id)",
    # a day's or a period's requests by overlap (bloom_accounting_models): walks one Mac's end_ts range; the query also reads job_id
    # (the other-model rule), which this index lacks, so each row in range is read from the table
    "CREATE INDEX IF NOT EXISTS request_energy_span ON request_energy (machine_id, end_ts, start_ts, model, energy_j, flags)",
    # covers the by-model tie of a payment to its request (bloom_accounting_models): job id, then the request's Mac, model and start
    "CREATE INDEX IF NOT EXISTS request_energy_job2 ON request_energy (job_id, machine_id, model, start_ts)",
    "CREATE INDEX IF NOT EXISTS request_energy_open ON request_energy (end_ts) WHERE job_id IS NULL AND match_note IS NULL",
    "CREATE INDEX IF NOT EXISTS request_energy_gaveup ON request_energy (end_ts) WHERE job_id IS NULL AND match_note IS NOT NULL",
    "CREATE TABLE IF NOT EXISTS earnings (ledger_id TEXT PRIMARY KEY, ts INTEGER NOT NULL, micro_usd INTEGER NOT NULL,"
    " kind TEXT, model TEXT, job_id TEXT, completion_tokens INTEGER, source_machine TEXT, provider_id TEXT, provider_key TEXT, owner_machine TEXT, owner_method TEXT,"
    " prompt_tokens INTEGER)",
    "CREATE TABLE IF NOT EXISTS sandbox_attempts (machine_id TEXT NOT NULL, attempt_id TEXT NOT NULL, seen_ts INTEGER, bytes INTEGER,"
    " PRIMARY KEY (machine_id, attempt_id))",
    "CREATE INDEX IF NOT EXISTS sandbox_attempts_id ON sandbox_attempts (attempt_id)",
    "CREATE INDEX IF NOT EXISTS earnings_provider ON earnings (provider_id)",
    "CREATE INDEX IF NOT EXISTS earnings_ts ON earnings (ts)",
    "CREATE INDEX IF NOT EXISTS earnings_model_ts ON earnings (model, ts)",   # the Autopilot journal's per-model credit
    # The Autopilot journal's per-Mac reads (owner, else uploader): covering, so a Mac's windows are summed from the index alone
    "CREATE INDEX IF NOT EXISTS earnings_mac_ts ON earnings (COALESCE(owner_machine, source_machine), ts, kind, micro_usd)",
    "CREATE INDEX IF NOT EXISTS earnings_job ON earnings (job_id)",
    # covers the walk over one Mac's job payments by time that finds each payment's request (bloom_accounting_models)
    "CREATE INDEX IF NOT EXISTS earnings_tie ON earnings (COALESCE(owner_machine, source_machine), ts, job_id, kind, model, completion_tokens)",
    # covers the by-model query (bloom_accounting_models) so it reads the index, not the table rows
    "CREATE INDEX IF NOT EXISTS earnings_models ON earnings (ts, kind, owner_machine, source_machine, model, completion_tokens, micro_usd)",
    # Each Mac's Darkbloom machine id (power CSV column machine_id), for base rewards keyed "machine:<id>"
    "CREATE TABLE IF NOT EXISTS dbk_machines (dbk_id TEXT PRIMARY KEY, machine_id TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS account_totals (at TEXT PRIMARY KEY, count INTEGER, total_micro_usd INTEGER,"
    " available_micro_usd INTEGER, withdrawable_micro_usd INTEGER)",
    "CREATE TABLE IF NOT EXISTS acct_cursor (machine_id TEXT NOT NULL, sha256 TEXT NOT NULL,"
    " PRIMARY KEY (machine_id, sha256))",
    "CREATE TABLE IF NOT EXISTS acct_parse_errors (machine_id TEXT NOT NULL, sha256 TEXT NOT NULL, n INTEGER NOT NULL,"
    " PRIMARY KEY (machine_id, sha256))",
)


INDEX_VERSION = "8"  # bump to rebuild every derived table from the stored raw objects on next start

# The machine an earnings row belongs to: who earned it (bloom_accounting_owner) when known, else who uploaded it.
EARN_MACHINE_SQL = "COALESCE(earnings.owner_machine, earnings.source_machine)"


def create_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS acct_meta (k TEXT PRIMARY KEY, v TEXT)")
    row = db.execute("SELECT v FROM acct_meta WHERE k = 'index_version'").fetchone()
    if row is None or row[0] != INDEX_VERSION:
        for t in TABLES:
            db.execute("DROP TABLE IF EXISTS " + t)
        db.execute("INSERT OR REPLACE INTO acct_meta (k, v) VALUES ('index_version', ?)", (INDEX_VERSION,))
    cols = [r[1] for r in db.execute("PRAGMA table_info(request_energy)")]
    if cols and "match_note" not in cols:       # why a row was given up on (before the index that uses it)
        db.execute("ALTER TABLE request_energy ADD COLUMN match_note TEXT")
    for ddl in tuple(_DDL) + LW.DDL:
        db.execute(ddl)
    if "sandbox_jobs" not in [r[1] for r in db.execute("PRAGMA table_info(power_minutes)")]:
        db.execute("ALTER TABLE power_minutes ADD COLUMN sandbox_jobs INTEGER NOT NULL DEFAULT 0")
    if "heavy_procs" not in [r[1] for r in db.execute("PRAGMA table_info(power_minutes)")]:
        db.execute("ALTER TABLE power_minutes ADD COLUMN heavy_procs TEXT")
    if "owner_method" not in [r[1] for r in db.execute("PRAGMA table_info(earnings)")]:   # how a Sandbox payment was placed
        db.execute("ALTER TABLE earnings ADD COLUMN owner_method TEXT")
    if "prompt_tokens" not in [r[1] for r in db.execute("PRAGMA table_info(earnings)")]:   # new rows only (2026-12-04)
        db.execute("ALTER TABLE earnings ADD COLUMN prompt_tokens INTEGER")
    for t in ("power_minutes", "net_bridge"):      # net_scope (2026-11-19): NULL on rows stored before = all traffic incl. LAN
        if "net_scope" not in [r[1] for r in db.execute(f"PRAGMA table_info({t})")]:
            db.execute(f"ALTER TABLE {t} ADD COLUMN net_scope TEXT")
    db.commit()


def reset(db):
    for t in TABLES:
        db.execute("DROP TABLE IF EXISTS " + t)
    create_schema(db)


_ROUTES = (
    (re.compile(r"^power/power-log-\d{4}-\d{2}\.csv\Z"), "power"),
    (re.compile(r"^power/sandbox-jobs-[a-z]*-?\d{4}-\d{2}\.csv\Z"), "sandbox"),
    (re.compile(r"^sandbox-attempts/receipts\.csv\Z"), "attempts"),
    (re.compile(r"^power/net-bytes-\d{4}-\d{2}\.csv\Z"), "net"),
    (re.compile(r"^power/usage-\d{4}-\d{2}\.csv\Z"), "usage"),
    (re.compile(r"^power/requests-\d{4}-\d{2}\.csv\Z"), "requests"),
    (re.compile(r"^local-work/log\.jsonl\Z"), "localwork"),
    (re.compile(r"^earnings-archive/totals\.jsonl\Z"), "totals"),
    (re.compile(r"^earnings-archive/[^/]+\.jsonl\Z"), "earnings"),
)


def route(path):
    if not isinstance(path, str):
        return None
    for rx, name in _ROUTES:
        if rx.match(path):
            return name
    return None


def is_parsed(db, machine_id, sha):
    return db.execute("SELECT 1 FROM acct_cursor WHERE machine_id = ? AND sha256 = ?", (machine_id, sha)).fetchone() is not None


def mark_parsed(db, machine_id, sha):
    db.execute("INSERT OR IGNORE INTO acct_cursor (machine_id, sha256) VALUES (?, ?)", (machine_id, sha))
    db.commit()


def parse_earnings_line(line):
    """One archived earnings JSONL line -> dict(ledger_id, ts, micro_usd, kind, model, job_id, completion_tokens, prompt_tokens), or None."""
    try:
        e = json.loads(line)
        ts = int(dt.datetime.fromisoformat(str(e.get("created_at")).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError, AttributeError):
        return None
    lid = e.get("_id") or e.get("id")
    amt = e.get("amount_micro_usd")
    if not isinstance(lid, str) or not lid or isinstance(amt, bool) or not isinstance(amt, int) or amt < 0:
        return None
    jid = e.get("job_id")
    kind = "base" if e.get("model") == "base_reward" or str(jid).startswith("floor:") else ("sandbox" if (isinstance(e.get("model"), str) and e.get("model").startswith("sandbox:")) or str(jid).startswith("sandbox:") else "job")
    ctok = e.get("completion_tokens")
    ptok = e.get("prompt_tokens")
    ids = {k: (e.get(k)[:128] if isinstance(e.get(k), str) and e.get(k) else None) for k in ("provider_id", "provider_key")}
    return {"ledger_id": lid, "ts": ts, "micro_usd": amt, "kind": kind, "model": e.get("model"), "job_id": jid,
            "completion_tokens": ctok if isinstance(ctok, int) and not isinstance(ctok, bool) else 0,
            "prompt_tokens": ptok if isinstance(ptok, int) and not isinstance(ptok, bool) and ptok >= 0 else None, **ids}


def ingest_from_ts():
    """Earliest timestamp to ingest. 0 (everything) by default. INGEST_FROM_TS (epoch seconds, the old name) or BLOOM_INGEST_FROM
    (YYYY-MM-DD, UTC) set a start. A bad value is ignored."""
    raw = os.environ.get("INGEST_FROM_TS", "").strip()
    if raw.isdigit():
        return int(raw)
    d = os.environ.get("BLOOM_INGEST_FROM", "").strip()
    try:
        return int(dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()) if d else 0
    except ValueError:
        return 0


INGEST_FROM_TS = ingest_from_ts()


def resolve_since(db, since_ts=None):
    """The ingest cut-off: an explicit value, else the environment, else the `ingest_from` setting, else 0 (keep everything)."""
    if since_ts is not None:
        return since_ts
    if os.environ.get("INGEST_FROM_TS", "").strip().isdigit() or os.environ.get("BLOOM_INGEST_FROM", "").strip():
        return ingest_from_ts()
    try:
        import bloom_accounting_config as CF
        d = CF.effective_settings(db, "9999-12-31")["values"].get("ingest_from")
        return int(dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()) if d else 0
    except Exception:
        return 0


_reporter = None


def _bad_line_signal(line):
    """(signal, shape) for an earnings line parse_earnings_line rejected. Shape = keys and value types only, never a value."""
    try:
        e = json.loads(line)
    except ValueError:
        return "line-not-json", "not json\n"
    if not isinstance(e, dict):
        return "line-not-object", ESC.shape_json(e)
    try:
        dt.datetime.fromisoformat(str(e.get("created_at")).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return "created-at-unparseable", ESC.shape_json(e)
    amt = e.get("amount_micro_usd")
    if isinstance(amt, bool) or not isinstance(amt, int) or amt < 0:
        return "amount-invalid", ESC.shape_json(e)
    return "id-missing", ESC.shape_json(e)


def report_bad_earnings_line(line):
    """Report one rejected line to the escalation queue (off unless ESCALATION_* is set). Never raises."""
    global _reporter
    try:
        if _reporter is None:
            _reporter = ESC.from_env("darkbloom-ingest") or False
        if _reporter:
            signal, shape = _bad_line_signal(line)
            _reporter.note("parse", signal, shape)
    except Exception:
        pass


def store_earnings(db, machine_id, sha, payload, since_ts=None, span=None):
    """Parse an earnings JSONL payload into the earnings table; returns (stored, bad)."""
    since_ts = resolve_since(db, since_ts)
    stored = bad = 0
    first_bad = None
    for line in payload.splitlines():
        if not line.strip():
            continue
        row = parse_earnings_line(line)
        if row is None:
            bad += 1
            if first_bad is None:
                first_bad = line
        elif row["ts"] >= since_ts:
            cur = db.execute("INSERT OR IGNORE INTO earnings (ledger_id, ts, micro_usd, kind, model, job_id, completion_tokens,"
                             " source_machine, provider_id, provider_key, prompt_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (row["ledger_id"], row["ts"], row["micro_usd"], row["kind"], row["model"], row["job_id"],
                              row["completion_tokens"], machine_id, row["provider_id"], row["provider_key"], row["prompt_tokens"]))
            stored += cur.rowcount
            _widen(span, row["ts"])
    if bad:
        report_bad_earnings_line(first_bad)
        db.execute("INSERT OR REPLACE INTO acct_parse_errors (machine_id, sha256, n) VALUES (?, ?, ?)", (machine_id, sha, bad))
    db.commit()
    return stored, bad


def parse_totals_line(line):
    """One totals.jsonl snapshot -> dict(at, count, total_micro_usd, available_micro_usd, withdrawable_micro_usd) or None."""
    try:
        e = json.loads(line)
        at = e.get("at")
    except (ValueError, AttributeError):
        return None
    if not isinstance(at, str) or not at:
        return None

    def num(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None
    return {"at": at, "count": num(e.get("count")), "total_micro_usd": num(e.get("total_micro_usd")),
            "available_micro_usd": num(e.get("available_balance_micro_usd")),
            "withdrawable_micro_usd": num(e.get("withdrawable_balance_micro_usd"))}


def store_totals(db, payload):
    """Parse a totals.jsonl payload into account_totals (one row per `at`, last one wins); returns rows stored."""
    n = 0
    for line in payload.splitlines():
        row = parse_totals_line(line) if line.strip() else None
        if row:
            db.execute("INSERT OR REPLACE INTO account_totals (at, count, total_micro_usd, available_micro_usd,"
                       " withdrawable_micro_usd) VALUES (?, ?, ?, ?, ?)", (row["at"], row["count"], row["total_micro_usd"],
                                                                         row["available_micro_usd"], row["withdrawable_micro_usd"]))
            n += 1
    db.commit()
    return n


LEGACY_POWER_COLUMNS = ["ts_utc", "interval_s", "samples", "power_ok", "avg_w", "max_w", "wh", "dbk_up", "dbk_state",
                        "inference_active_frac", "requests_delta", "tokens_delta", "warm_models", "load_transition_active",
                        "gpu_pct", "other_work", "other_procs", "note"]


def power_columns(first_line):
    """Header columns when `first_line` is a power CSV header (has ts_utc and wh), else None."""
    cols = next(csv.reader([first_line.strip()]), [])
    return cols if "ts_utc" in cols and "wh" in cols else None


# Until the sampler fix at this time, every minute was flagged other_work because agent shell wrappers
# (`zsh -c "...pipeline-canary.py..."`) only MENTIONED pipeline-canary.py in their command line. For those rows the
# flag is recomputed from other_procs without that name; later rows are trusted as written.
WRAPPER_FIX_TS = 1793688120  # 2026-11-03T06:42:00Z
WRAPPER_FALSE_POSITIVES = {"pipeline-canary.py"}


# macOS housekeeping daemons that spike CPU on their own schedule. They are not the owner's work, so a minute they
# alone flagged is not other work (the sampler ignores them from 2026-11-03; older rows are recomputed here).
SYSTEM_DAEMONS = LW.SYSTEM_DAEMON_SUBSTRINGS
VM_ENTRY = "cpu>150%:com.apple.Virtualization.VirtualMachine"
VM_ONLY = 2  # other_work value: only a busy VM flagged it; cleared once the minute is known to run a Sandbox job


def _benign(ts, proc):
    if ts < WRAPPER_FIX_TS and proc in WRAPPER_FALSE_POSITIVES:
        return True
    if proc.startswith("sys="):     # the sampler saw a macOS process (by path or owner): never the owner's work
        return True
    return proc.startswith("cpu>") and LW.is_system_daemon(proc.split(":", 1)[-1])


def heavy_procs(r):
    """The busy-process entries of a row as "sys:name=pct" / "cpu:name" (what the problem, runaway and not-wanted rules read), or None when the
    row has no other_procs column (an old sampler: which process caused a flagged minute is unknown)."""
    if "other_procs" not in r:
        return None
    out = []
    for p in (r.get("other_procs") or "").split(";"):
        p = p.strip()
        if p.startswith("sys="):
            pct, _, name = p[4:].partition(":")
            if pct.isdigit() and name:
                out.append(f"sys:{name[:60]}={int(pct)}")
        elif p.startswith("cpu>"):
            name = p.split(":", 1)[-1][:60]
            out.append(("sys:" if LW.is_system_daemon(name) else "cpu:") + name + ("=150" if LW.is_system_daemon(name) else ""))
    return ";".join(sorted(set(out)))


def other_work_flag(ts, r):
    """0 = not other work, 1 = other work, VM_ONLY = only the Virtualization VM (the Sandbox's own VM when a job ran)."""
    flagged = float(r.get("other_work") or 0) > 0
    if not flagged or "other_procs" not in r:
        return 1 if flagged else 0
    procs = {p.strip() for p in (r.get("other_procs") or "").split(";") if p.strip()}
    if not procs:
        return 1
    left = {p for p in procs if not _benign(ts, p)}
    if not left:
        return 0
    return VM_ONLY if left == {VM_ENTRY} else 1


# Network bytes moved in each minute (in = received, out = sent), from the sampler. None = not measured, 0 = nothing moved.
NET_COLUMNS = ("gpu_bytes_in", "gpu_bytes_out", "sandbox_bytes_in", "sandbox_bytes_out", "total_bytes_in", "total_bytes_out")


NET_SCOPE_INTERNET = "internet"


def net_scope(r):
    """'internet' for a sidecar row marked net_scope=internet (written since 2026-11-19), else 'all': an older row,
    whose figures include LAN traffic (Time Machine, file shares)."""
    return NET_SCOPE_INTERNET if (r.get("net_scope") or "").strip() == NET_SCOPE_INTERNET else "all"


def net_bytes(r, col):
    """A byte count from a sampler row: None when the column is absent, blank (not measured) or not a whole number >= 0."""
    try:
        n = int((r.get(col) or "").strip())
    except ValueError:
        return None
    return n if n >= 0 else None


# Per-minute CPU/GPU use by bucket, from the sampler's usage sidecar (bloom_power_lib.USAGE_COLUMNS): ms of CPU or GPU
# time, mJ of energy, dbk_local 0/1. None = not measured.
USAGE_COLUMNS = ("usage_s", "dbk_cpu_ms", "dbk_cpu_mj", "dbk_gpu_ms", "sbx_cpu_ms", "sbx_cpu_mj", "sbx_gpu_ms",
                 "own_cpu_ms", "own_cpu_mj", "own_gpu_ms", "sys_gpu_ms", "cpu_mj", "gpu_mj", "dbk_local")


def usage_value(r, col):
    """A usage sidecar value: None when absent, blank or not a number >= 0; usage_s stays a float, the rest are ints
    (dbk_local is 1 for any value above 0)."""
    try:
        v = float((r.get(col) or "").strip())
    except ValueError:
        return None
    if v != v or v < 0 or v == float("inf"):
        return None
    if col == "usage_s":
        return v
    return (1 if v > 0 else 0) if col == "dbk_local" else int(round(v))


def active_frac(r):
    """The sampler's inference_active_frac clamped to 0..1, or None when the column is absent, blank or not a number."""
    try:
        f = float((r.get("inference_active_frac") or "").strip())
    except ValueError:
        return None
    return None if f != f else min(1.0, max(0.0, f))


def parse_power_line(line, columns):
    """One power CSV row -> dict(ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta, sandbox_jobs), or None."""
    vals = next(csv.reader([line.strip()]), [])
    if len(vals) < len(columns) or not line.strip():
        return None
    r = dict(zip(columns, vals))
    try:
        ts = int(dt.datetime.fromisoformat(r["ts_utc"].replace("Z", "+00:00")).timestamp())
        ok = 1 if r["power_ok"].strip().lower() in ("1", "true") else 0
        wh = float(r["wh"] or 0) if ok else 0.0
        return {"ts": ts, "wh": wh, "interval_s": float(r["interval_s"] or 0), "power_ok": ok,
                "dbk_state": r.get("dbk_state", ""), "other_work": other_work_flag(ts, r), "heavy_procs": heavy_procs(r),
                "tokens_delta": int(float(r.get("tokens_delta") or 0)),
                "sandbox_jobs": max(0, int(float(r.get("sandbox_jobs") or 0))), "active_frac": active_frac(r),
                "dbk_id": (r.get("machine_id") or "").strip()[:64] or None,
                **{c: net_bytes(r, c) for c in NET_COLUMNS}}
    except (KeyError, ValueError):
        return None


def _widen(span, ts):
    """Grow span [lo, hi] (a list, or None to skip) to cover ts."""
    if span is not None:
        span[0] = ts if span[0] is None else min(span[0], ts)
        span[1] = ts if span[1] is None else max(span[1], ts)


def store_power(db, machine_id, sha, path, offset, payload, since_ts=None, span=None):
    """Parse a power CSV increment into power_minutes; returns (stored, bad). Header comes from the offset-0 object."""
    db.execute("CREATE TABLE IF NOT EXISTS acct_headers (machine_id TEXT NOT NULL, path TEXT NOT NULL, header TEXT NOT NULL,"
               " PRIMARY KEY (machine_id, path))")
    since_ts = resolve_since(db, since_ts)
    lines = [ln for ln in payload.splitlines() if ln.strip()]
    if offset == 0 and lines and power_columns(lines[0]):
        db.execute("INSERT OR REPLACE INTO acct_headers (machine_id, path, header) VALUES (?, ?, ?)",
                   (machine_id, path, lines[0]))
        lines = lines[1:]
    hdr = db.execute("SELECT header FROM acct_headers WHERE machine_id = ? AND path = ?", (machine_id, path)).fetchone()
    cols = power_columns(hdr[0]) if hdr else LEGACY_POWER_COLUMNS
    stored = bad = 0
    dbk_ids = set()
    for ln in lines:
        r = parse_power_line(ln, cols)
        if r is None:
            bad += 1
        elif r["ts"] >= since_ts:
            cur = db.execute("INSERT OR IGNORE INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state,"
                             " other_work, tokens_delta, sandbox_jobs, active_frac, heavy_procs, " + ", ".join(NET_COLUMNS) + ") VALUES ("
                             + ", ".join("?" * (11 + len(NET_COLUMNS))) + ")",
                             (machine_id, r["ts"], r["wh"], r["interval_s"], r["power_ok"], r["dbk_state"],
                              r["other_work"], r["tokens_delta"], r["sandbox_jobs"], r["active_frac"], r["heavy_procs"], *[r[c] for c in NET_COLUMNS]))
            stored += cur.rowcount
            _widen(span, r["ts"])
            if r["dbk_id"] and r["dbk_id"] not in dbk_ids:
                dbk_ids.add(r["dbk_id"])
                db.execute("INSERT OR REPLACE INTO dbk_machines (dbk_id, machine_id) VALUES (?, ?)", (r["dbk_id"], machine_id))
    if bad:
        db.execute("INSERT OR REPLACE INTO acct_parse_errors (machine_id, sha256, n) VALUES (?, ?, ?)", (machine_id, sha, bad))
    db.commit()
    return stored, bad


def _scope_sql(scope):
    """(" AND machine_id = ? AND ts BETWEEN ? AND ?", args) for scope (machine_id, lo, hi); ("", ()) for None (every row).
    A bridge only has to look at the minutes that just arrived on either side: power rows just stored, or sidecar rows just
    stored. Scoping keeps each upload to an index range instead of a scan of every minute ever recorded."""
    if scope is None:
        return "", ()
    return " AND machine_id = ? AND ts BETWEEN ? AND ?", tuple(scope)


def store_sandbox(db, machine_id, payload):
    """Sandbox-jobs sidecar rows (ts_utc,sandbox_jobs) -> sandbox_bridge, then copy onto the matching power_minutes rows.
    The sampler writes the sidecar while a month's power CSV header predates the sandbox_jobs column."""
    span = [None, None]
    for ln in payload.splitlines():
        a = ln.strip().split(",")
        if len(a) != 2 or a[0] == "ts_utc":
            continue
        try:
            ts = int(dt.datetime.fromisoformat(a[0].replace("Z", "+00:00")).timestamp())
            jobs = max(0, int(float(a[1])))
        except ValueError:
            continue
        db.execute("INSERT OR REPLACE INTO sandbox_bridge (machine_id, ts, jobs) VALUES (?, ?, ?)", (machine_id, ts, jobs))
        _widen(span, ts)
    if span[0] is not None:
        apply_sandbox_bridge(db, (machine_id, span[0], span[1]))
    db.commit()
    return span


SANDBOX_JOB_PREFIX = "sandbox:sbx_"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def store_attempts(db, machine_id, payload):
    """Receipt rows (seen_utc,attempt_id,bytes) from a Mac's Sandbox agent log -> sandbox_attempts (this Mac served the run).
    Returns the span (lo, hi) of the Sandbox payments those runs were paid by, or (None, None): the caller places them."""
    span = [None, None]
    for ln in payload.splitlines():
        a = ln.strip().split(",")
        if len(a) != 3 or not _UUID.match(a[1].lower()):
            continue
        try:
            seen = int(dt.datetime.fromisoformat(a[0].replace("Z", "+00:00")).timestamp())
        except ValueError:
            seen = None
        nbytes = int(a[2]) if a[2].isdigit() else None
        db.execute("INSERT OR IGNORE INTO sandbox_attempts (machine_id, attempt_id, seen_ts, bytes) VALUES (?, ?, ?, ?)",
                   (machine_id, a[1].lower(), seen, nbytes))
        r = db.execute("SELECT ts FROM earnings WHERE job_id = ?", (SANDBOX_JOB_PREFIX + a[1].lower(),)).fetchone()
        if r:
            _widen(span, r[0])
    db.commit()
    return span


def apply_sandbox_bridge(db, scope=None):
    where, args = _scope_sql(scope)
    db.execute("UPDATE power_minutes SET sandbox_jobs = (SELECT b.jobs FROM sandbox_bridge b WHERE b.machine_id = power_minutes.machine_id"
               " AND b.ts = power_minutes.ts) WHERE sandbox_jobs = 0" + where + " AND EXISTS (SELECT 1 FROM sandbox_bridge b"
               " WHERE b.machine_id = power_minutes.machine_id AND b.ts = power_minutes.ts AND b.jobs > 0)", args)
    db.execute("UPDATE power_minutes SET other_work = 0 WHERE other_work = ? AND sandbox_jobs > 0" + where, (VM_ONLY, *args))
    db.commit()


def store_net(db, machine_id, payload):
    """Net-bytes sidecar rows -> net_bridge (by header name; a headerless increment uses the sidecar order), then power_minutes."""
    cols = ["ts_utc", *NET_COLUMNS, "net_scope"]     # a headerless increment: the current layout; older rows are shorter
    span = [None, None]
    for vals in csv.reader(payload.splitlines()):
        if vals and vals[0] == "ts_utc":
            cols = vals
            continue
        r = dict(zip(cols, vals))
        try:
            ts = int(dt.datetime.fromisoformat((r.get("ts_utc") or "").replace("Z", "+00:00")).timestamp())
        except ValueError:
            continue
        db.execute("INSERT OR REPLACE INTO net_bridge (machine_id, ts, " + ", ".join(NET_COLUMNS) + ", net_scope) VALUES (?, ?"
                   + ", ?" * (len(NET_COLUMNS) + 1) + ")", (machine_id, ts, *[net_bytes(r, c) for c in NET_COLUMNS], net_scope(r)))
        _widen(span, ts)
    if span[0] is not None:
        apply_net_bridge(db, (machine_id, span[0], span[1]))
    db.commit()
    return span


def apply_net_bridge(db, scope=None):
    """Fill power_minutes byte columns that are still NULL from net_bridge (same machine and minute)."""
    where, args = _scope_sql(scope)
    for c in NET_COLUMNS:
        db.execute(f"UPDATE power_minutes SET {c} = (SELECT b.{c} FROM net_bridge b WHERE b.machine_id = power_minutes.machine_id"
                   f" AND b.ts = power_minutes.ts) WHERE {c} IS NULL" + where, args)
    db.execute("UPDATE power_minutes SET net_scope = (SELECT b.net_scope FROM net_bridge b WHERE b.machine_id = power_minutes.machine_id"
               " AND b.ts = power_minutes.ts) WHERE net_scope IS NULL" + where, args)
    db.commit()


def store_usage(db, machine_id, payload):
    """Usage sidecar rows -> usage_bridge (by header name; a headerless increment uses the sidecar order), then
    power_minutes."""
    cols = ["ts_utc", *USAGE_COLUMNS]
    span = [None, None]
    for vals in csv.reader(payload.splitlines()):
        if vals and vals[0] == "ts_utc":
            cols = vals
            continue
        r = dict(zip(cols, vals))
        try:
            ts = int(dt.datetime.fromisoformat((r.get("ts_utc") or "").replace("Z", "+00:00")).timestamp())
        except ValueError:
            continue
        db.execute("INSERT OR REPLACE INTO usage_bridge (machine_id, ts, " + ", ".join(USAGE_COLUMNS) + ") VALUES (?, ?"
                   + ", ?" * len(USAGE_COLUMNS) + ")", (machine_id, ts, *[usage_value(r, c) for c in USAGE_COLUMNS]))
        _widen(span, ts)
    if span[0] is not None:
        apply_usage_bridge(db, (machine_id, span[0], span[1]))
    db.commit()
    return span


def apply_usage_bridge(db, scope=None):
    """Fill power_minutes usage columns that are still NULL from usage_bridge (same machine and minute)."""
    where, args = _scope_sql(scope)
    for c in USAGE_COLUMNS:
        db.execute(f"UPDATE power_minutes SET {c} = (SELECT b.{c} FROM usage_bridge b WHERE b.machine_id = power_minutes.machine_id"
                   f" AND b.ts = power_minutes.ts) WHERE {c} IS NULL" + where, args)
    db.commit()


# Per-request energy from the sampler's power/requests-YYYY-MM.csv (bloom_power_lib.REQUEST_COLUMNS), one row per Darkbloom
# request. job_id is filled in by match_requests once the paid entry for it is known.
REQUEST_COLUMNS = ("ref", "model", "start_ts", "end_ts", "output_tokens", "energy_j", "incr_j", "gpu_j", "samples",
                   "max_concurrency", "flags")
REQUEST_FLAGS = ("partial", "short", "contended", "sandbox", "estimated")
MATCH_PREFIX_S = 3600          # a request and its paid entry whose job_id starts with the request's ref: within this
MATCH_BEFORE_S, MATCH_AFTER_S = 5, 60   # failing that: the entry was created this long before / after the request ended
MATCH_TOKEN_CONST = 2          # fallback token slack: this plus the request's tokens per second x MATCH_SAMPLE_S
MATCH_SAMPLE_S = 1.0           # the sampler reads the daemon state every 0.5 s and the daemon writes it about as often
MATCH_CHUNK = 500              # rows matched between two commits and pauses
GAVE_UP_NONE, GAVE_UP_AMBIGUOUS = "no_entry", "ambiguous"   # request_energy.match_note: the row is not looked at again


def _num(r, col, kind=float, lo=0.0):
    """A request sidecar number: None when absent, blank, not a number or below lo."""
    try:
        v = float((r.get(col) or "").strip())
    except ValueError:
        return None
    if v != v or v < lo or v == float("inf"):
        return None
    return int(v) if kind is int else v


def store_requests(db, machine_id, payload):
    """Request-energy sidecar rows -> request_energy (by header name; a headerless increment uses the sidecar order).
    Re-reading a row updates it and keeps its job_id. Returns the span [lo, hi] of end_ts stored (ints), or [None, None]."""
    cols = list(REQUEST_COLUMNS)
    span = [None, None]
    for vals in csv.reader(payload.splitlines()):
        if vals and vals[0] == "ref":
            cols = vals
            continue
        r = dict(zip(cols, vals))
        ref = (r.get("ref") or "").strip()[:64]
        start, end = _num(r, "start_ts"), _num(r, "end_ts")
        if not ref or start is None or end is None or end < start:
            continue
        flags = ",".join(f for f in REQUEST_FLAGS if f in (r.get("flags") or "").split(","))
        db.execute("INSERT INTO request_energy (machine_id, ref, model, start_ts, end_ts, output_tokens, energy_j, incr_j, gpu_j,"
                   " samples, max_concurrency, flags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                   " ON CONFLICT (machine_id, ref, start_ts) DO UPDATE SET model = excluded.model, end_ts = excluded.end_ts,"
                   " output_tokens = excluded.output_tokens, energy_j = excluded.energy_j, incr_j = excluded.incr_j,"
                   " gpu_j = excluded.gpu_j, samples = excluded.samples, max_concurrency = excluded.max_concurrency,"
                   " flags = excluded.flags",
                   (machine_id, ref, (r.get("model") or "")[:200] or None, start, end, _num(r, "output_tokens", int),
                    _num(r, "energy_j"), _num(r, "incr_j"), _num(r, "gpu_j"), _num(r, "samples", int),
                    _num(r, "max_concurrency", int), flags))
        _widen(span, int(end))
    db.commit()
    return span


def _prefix_ranges(ref):
    """[(lo, hi)] job_id ranges holding every id that starts with ref, in the spellings a ref can have (hi = ref with its last
    character incremented), so the lookup uses the job_id index instead of LIKE on an expression."""
    out = []
    for p in dict.fromkeys((ref, ref.lower(), ref.upper())):
        if ord(p[-1]) < 0x10FFFF:
            out.append((p, p[:-1] + chr(ord(p[-1]) + 1)))
    return out


def _token_ceiling(otok, start, end):
    """The highest completion_tokens a paid entry may hold for a request whose last seen count was otok. output_tokens trails
    the final count by about what the request generates in one sample interval (tokens per second x MATCH_SAMPLE_S), taken
    over the whole request (daemon-state.json has no first-token time to take the generation time from)."""
    span = end - start
    return otok + math.ceil(otok / max(span, 1.0) * MATCH_SAMPLE_S) + MATCH_TOKEN_CONST


_OPEN_BETWEEN = ("SELECT machine_id, ref, start_ts, model, end_ts, output_tokens FROM request_energy INDEXED BY request_energy_open"
                 " WHERE job_id IS NULL AND match_note IS NULL AND end_ts BETWEEN ? AND ? ORDER BY end_ts, machine_id, ref, start_ts")
_OPEN_GAP = ("SELECT machine_id, ref, start_ts, model, end_ts, output_tokens FROM request_energy INDEXED BY request_energy_open"
             " WHERE job_id IS NULL AND match_note IS NULL AND end_ts > ? AND end_ts < ? ORDER BY end_ts, machine_id, ref, start_ts")
_GAVEUP_BETWEEN = ("SELECT machine_id, ref, start_ts, model, end_ts, output_tokens FROM request_energy INDEXED BY request_energy_gaveup"
                   " WHERE job_id IS NULL AND match_note IS NOT NULL AND end_ts BETWEEN ? AND ? ORDER BY end_ts, machine_id, ref, start_ts")


def match_requests(db, windows=None, pause=None, now=None):
    """Set request_energy.job_id on rows that have none, never one paid entry on two rows.
    Rule 1 (prefix): an entry whose job_id starts with the row's ref, created within MATCH_PREFIX_S of its end, owned by the
    row's Mac or by nobody yet (owner_machine NULL); a ref that fits two entries is left alone. Rule 2 (fallback), for what
    rule 1 left, and only on the pass that would otherwise give the row up (so it cannot take an entry whose own row or a
    competing row has not come in yet): an entry owned by the row's Mac (owner_machine = the Mac, never the uploader: the
    archive is account-wide), of its model, created from MATCH_BEFORE_S before to MATCH_AFTER_S after the row's end, with
    completion_tokens from the row's output_tokens up to _token_ceiling; it counts only when it is the row's one candidate
    and no other unmatched row has it as a candidate.
    Rows looked at: the open ones (no job_id, no match_note) and the given-up ones whose end_ts lies in one of `windows`
    ([(lo, hi)] of the earnings and request rows that just came in; None = every row), and every open row that is due.
    A row is due, and given up (match_note) when still unmatched, once earnings up to its end + MATCH_PREFIX_S are in:
    "now" for that is the newest job entry's time, but never later than the wall clock `now`, so one future-dated entry
    cannot end every row's wait. A given-up row is tried again when entries arrive near it, so a late entry or a late
    owner still matches. Work runs in chunks, calling pause() between them. -> (prefix matches, fallback matches)."""
    seen, rows = set(), []
    def take(sql, args):
        for r in db.execute(sql, args):
            if r[:3] not in seen:
                seen.add(r[:3])
                rows.append(r)
    newest = db.execute("SELECT MAX(ts) FROM earnings WHERE kind = 'job'").fetchone()[0]
    if newest is not None:
        newest = min(newest, time.time() if now is None else now)
    due = None if newest is None else newest - MATCH_PREFIX_S      # rows ending at or before this are due
    for lo, hi in (windows if windows is not None else [(-1e18, 1e18)]):
        take(_OPEN_BETWEEN, (lo - MATCH_PREFIX_S, hi + MATCH_PREFIX_S))
        take(_GAVEUP_BETWEEN, (lo - MATCH_PREFIX_S, hi + MATCH_PREFIX_S))
    if due is not None:         # open rows that are due and lie outside every window (the windows' own rows are already in)
        top = -1e18
        for lo, hi in sorted(windows if windows is not None else []):
            if lo - MATCH_PREFIX_S > top:
                take(_OPEN_GAP, (top, min(lo - MATCH_PREFIX_S, due + 1)))
            top = max(top, hi + MATCH_PREFIX_S)
        if windows is not None and top < due:
            take(_OPEN_GAP, (top, due + 1))
    rows.sort(key=lambda r: (r[4], r[0], r[1], r[2]))
    n_prefix = n_fallback = 0
    left = []
    for i, (mid, ref, start, model, end, otok) in enumerate(rows):
        if i and i % MATCH_CHUNK == 0:
            db.commit()
            if pause:
                pause()
        hits = set()
        for lo_id, hi_id in _prefix_ranges(ref):
            hits.update(j for (j,) in db.execute(
                "SELECT e.job_id FROM earnings e INDEXED BY earnings_job WHERE e.job_id >= ? AND e.job_id < ? AND e.ts BETWEEN ? AND ?"
                " AND (e.owner_machine = ? OR e.owner_machine IS NULL)"
                " AND NOT EXISTS (SELECT 1 FROM request_energy r WHERE r.job_id = e.job_id)",
                (lo_id, hi_id, int(end) - MATCH_PREFIX_S, int(end) + MATCH_PREFIX_S, mid)))
        if len(hits) == 1:
            db.execute("UPDATE request_energy SET job_id = ?, match_note = NULL WHERE machine_id = ? AND ref = ? AND start_ts = ?",
                       (hits.pop(), mid, ref, start))
            n_prefix += 1
        elif due is not None and end <= due:        # the fallback runs only when the row would be given up now
            left.append((mid, ref, start, model, end, otok, bool(hits)))
    db.commit()
    for i, (mid, ref, start, model, end, otok, had) in enumerate(left):
        if i and i % MATCH_CHUNK == 0:
            db.commit()
            if pause:
                pause()
        cands = []
        if model and otok is not None:
            cands = _fallback_candidates(db, mid, model, end, otok, _token_ceiling(otok, start, end), ref, start)
            had = had or bool(cands)
        j = None
        if len(cands) == 1 and not _rival_rows(db, mid, model, cands[0], ref, start):
            j = cands[0][0]
        if j is not None:
            db.execute("UPDATE request_energy SET job_id = ?, match_note = NULL WHERE machine_id = ? AND ref = ? AND start_ts = ?",
                       (j, mid, ref, start))
            n_fallback += 1
        else:
            note = GAVE_UP_AMBIGUOUS if had else GAVE_UP_NONE
            db.execute("UPDATE request_energy SET match_note = ? WHERE machine_id = ? AND ref = ? AND start_ts = ? AND job_id IS NULL"
                       " AND match_note IS NOT ?", (note, mid, ref, start, note))
    db.commit()
    return n_prefix, n_fallback


def _fallback_candidates(db, mid, model, end, otok, ceiling, ref, start):
    """[(job_id, ts, completion_tokens)] unused entries the Mac mid earned that fit a request's end, model and tokens."""
    return [(j, t, c) for j, t, c in db.execute(
        "SELECT e.job_id, e.ts, e.completion_tokens FROM earnings e WHERE e.ts BETWEEN ? AND ? AND e.owner_machine = ?"
        " AND e.model = ? AND e.job_id IS NOT NULL AND e.completion_tokens BETWEEN ? AND ?"
        " AND NOT EXISTS (SELECT 1 FROM request_energy r WHERE r.job_id = e.job_id)",
        (int(end - MATCH_BEFORE_S) - 1, int(end + MATCH_AFTER_S) + 1, mid, model, otok, ceiling))
        if end - MATCH_BEFORE_S <= t <= end + MATCH_AFTER_S]


def _rival_rows(db, mid, model, cand, ref, start):
    """True when another unmatched row of the Mac could take the entry cand = (job_id, ts, completion_tokens) by the fallback."""
    _j, t, c = cand
    for r_ref, r_start, r_end, r_tok in db.execute(
            "SELECT ref, start_ts, end_ts, output_tokens FROM request_energy WHERE machine_id = ? AND job_id IS NULL"
            " AND model = ? AND end_ts BETWEEN ? AND ?", (mid, model, t - MATCH_AFTER_S - 1, t + MATCH_BEFORE_S + 1)):
        if (r_ref, r_start) != (ref, start) and r_tok is not None and r_tok <= c <= _token_ceiling(r_tok, r_start, r_end) \
                and r_end - MATCH_BEFORE_S <= t <= r_end + MATCH_AFTER_S:
            return True
    return False


def request_energy_health(db, now):
    """[(machine_id, rows in the last 24 h, matched rows, rule)] per Mac with request rows, rule "prefix" (the paid entry's
    job_id starts with the ref), "fallback" (matched by model, time and tokens), "both" or "" (nothing matched)."""
    out = []
    for mid, n, m in db.execute("SELECT machine_id, COUNT(*), COUNT(job_id) FROM request_energy WHERE end_ts >= ?"
                                " GROUP BY machine_id ORDER BY machine_id", (now - 86400,)).fetchall():
        kinds = {("prefix" if j.lower().startswith(ref.lower()) else "fallback") for ref, j in db.execute(
            "SELECT ref, job_id FROM request_energy WHERE machine_id = ? AND end_ts >= ? AND job_id IS NOT NULL", (mid, now - 86400))}
        out.append((mid, n, m, "both" if len(kinds) == 2 else (kinds.pop() if kinds else "")))
    return out


def request_energy_gave_up(db, now):
    """{reason: rows} of request rows given up on (no entry found, or ambiguous) that ended in the last 7 days."""
    return dict(db.execute("SELECT match_note, COUNT(*) FROM request_energy INDEXED BY request_energy_gaveup"
                           " WHERE job_id IS NULL AND match_note IS NOT NULL AND end_ts >= ? GROUP BY match_note ORDER BY match_note",
                           (now - 7 * 86400,)))


class _Turns:
    """Hold `lock` in short turns. `pause()` lets it go for a moment once the current turn has lasted `turn_s`, so the
    HTTP handlers waiting on the same lock get in between objects. With lock None it does nothing."""

    def __init__(self, lock, turn_s):
        self.lock, self.turn_s, self.since = lock, turn_s, 0.0

    def __enter__(self):
        if self.lock is not None:
            self.lock.acquire()
        self.since = time.monotonic()
        return self

    def pause(self):
        if self.lock is not None and time.monotonic() - self.since >= self.turn_s:
            self.lock.release()
            time.sleep(0.05)   # threading.Lock is not fair: give a waiting handler the chance to take it
            self.lock.acquire()
            self.since = time.monotonic()

    def __exit__(self, *exc):
        if self.lock is not None:
            self.lock.release()


def index_new(db, root, lock=None, turn_s=0.5, on_change=None):
    """Parse every not-yet-parsed `log` object into the derived tables; returns the number of objects handled.

    With `lock` (the server's database lock, NOT held by the caller), the work runs in turns of about `turn_s` under it,
    so a rebuild after an INDEX_VERSION bump, which re-reads every stored object, never stops the pages from loading.
    Each object is committed with its parsed mark, so a restart mid-rebuild carries on where it stopped.

    `on_change(what, machine_id, lo, hi)`, when given, hears which minutes changed: ("power", Mac, ...) for a Mac's
    power minutes and sidecars, ("earned", "", ...) for the earnings window whose owners were decided again. It is
    called under the lock (the Influx copy uses it)."""
    with _Turns(lock, turn_s) as turns:
        return _index_new(db, root, turns, on_change or (lambda *a: None))


def _index_new(db, root, turns, on_change):
    n = 0
    span = [None, None]
    req_span = [None, None]
    rows = db.execute("SELECT o.machine_id, o.sha256 FROM objects o LEFT JOIN acct_cursor c ON c.machine_id = o.machine_id"
                      " AND c.sha256 = o.sha256 WHERE o.kind = 'log' AND c.sha256 IS NULL ORDER BY o.received_at, o.rowid").fetchall()
    for machine_id, sha in rows:
        turns.pause()
        if is_parsed(db, machine_id, sha):
            continue
        try:
            raw = (Path(root) / "objects" / machine_id / "log" / (sha + ".obj")).read_bytes()
            head, _, body = raw.partition(b"\n")
            meta = json.loads(head)
            path = meta["path"]
            offset = int(meta.get("offset") or 0)
        except (OSError, ValueError, KeyError, TypeError):
            mark_parsed(db, machine_id, sha)
            continue
        text = body.decode("utf-8", "replace")
        kind = route(path)
        if kind == "earnings":
            store_earnings(db, machine_id, sha, text, span=span)
        elif kind == "totals":
            store_totals(db, text)
        elif kind == "power":
            got = [None, None]
            store_power(db, machine_id, sha, path, offset, text, span=got)
            if got[0] is not None:
                _widen(span, got[0])
                _widen(span, got[1])
                scope = (machine_id, got[0], got[1])
                apply_sandbox_bridge(db, scope)
                apply_net_bridge(db, scope)
                apply_usage_bridge(db, scope)
                on_change("power", machine_id, got[0], got[1])
        elif kind == "localwork":
            LW.store(db, machine_id, text)
        elif kind == "attempts":
            got = store_attempts(db, machine_id, text)
            if got[0] is not None:   # the payments these runs earned are placed (exactly) below, whatever placed them before
                _widen(span, got[0])
                _widen(span, got[1])
        elif kind == "requests":
            got = store_requests(db, machine_id, text)
            if got[0] is not None:
                _widen(req_span, got[0])
                _widen(req_span, got[1])
        elif kind in ("sandbox", "net", "usage"):
            got = {"sandbox": store_sandbox, "net": store_net, "usage": store_usage}[kind](db, machine_id, text)
            if got[0] is not None:
                on_change("power", machine_id, got[0], got[1])
                if kind == "sandbox":   # Sandbox job counts decide who earned Sandbox payments
                    _widen(span, got[0])
                    _widen(span, got[1])
        mark_parsed(db, machine_id, sha)
        n += 1
    if span[0] is not None:
        # New jobs or new busy minutes can change who earned anything near them; a connection spans hours, so re-decide
        # every connection with an entry within a day of what came in.
        OWN.attribute(db, span[0] - 86400, span[1] + 86400, pause=turns.pause)
        on_change("earned", "", span[0] - 86400, span[1] + 86400)
    windows = [(span[0] - 86400, span[1] + 86400)] if span[0] is not None else []   # owners were decided that far around
    if req_span[0] is not None:
        windows.append(tuple(req_span))
    if windows:     # only rows near what came in; after the owners are decided: a paid entry belongs to the Mac that earned it
        try:
            match_requests(db, windows, turns.pause)
        except (sqlite3.Error, ValueError, TypeError, ArithmeticError, LookupError) as e:
            # Matching is a convenience: a failure there must not stop the rest of the pass (alerts, spend, pushes).
            print("request matching failed: %s: %s" % (type(e).__name__, e), file=sys.stderr, flush=True)
    if db.execute("SELECT 1 FROM acct_meta WHERE k = 'sandbox_owners'").fetchone() is None:
        # Once per ledger: place the Sandbox payments indexed before Sandbox attribution existed (no full rebuild needed).
        OWN.attribute_sandbox(db, pause=turns.pause)
        db.execute("INSERT OR REPLACE INTO acct_meta (k, v) VALUES ('sandbox_owners', '1')")
        db.commit()
        lo, hi = db.execute("SELECT MIN(ts), MAX(ts) FROM earnings WHERE kind = 'sandbox'").fetchone()
        if lo is not None:
            on_change("earned", "", lo, hi)
    return n
