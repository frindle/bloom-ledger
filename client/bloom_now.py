"""Build and send the small "Now" status snapshot (stdlib only).

The snapshot is built from an explicit allowlist of fields read from Darkbloom's daemon-state.json, the sampler's newest
power-log row and sandbox-jobs sidecar, and a few host facts. Nothing else is copied: no whole files, no keys, no
attestation data. Read-only toward Darkbloom: never runs its CLI and never writes its files (the only commands are the
Sandbox usage check and its read-only direct-egress status, and only when the add-on lists direct-egress, plus three read-only
system lookups for how this Mac can be reached: scutil --get LocalHostName, ifconfig and netstat). Every read tolerates a
missing or partial file. The snapshot is POSTed to <ingest>/v1/status/now with the machine token; the server keeps only the
latest one per machine."""
import csv
import datetime as dt
import ipaddress
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import bloom_power_lib as P
import bloom_fans as FANS
import bloom_ssd as SSD

VERSION = 1
STATE_STALE_S = 120.0          # daemon-state.json older than this: the provider is not writing it (off)
SAMPLER_MAX_AGE_S = 600.0      # a power row older than this is not "now"
TAIL_BYTES = 49152          # 60 power-log rows of ~300 bytes fit with room
TRACE_MINUTES = 60
MAX_MODELS = 16
MAX_NAME = 120
MAX_PROCS = 6
MAX_SLOTS = 8
BYTES_MAX = 10 ** 14           # a byte count in the Sandbox status (the server keeps numbers under 1e15)
TIMEOUT_S = 15
PROVIDER_PLIST = "~/Library/LaunchAgents/io.darkbloom.provider.plist"
METRICS_LIMIT = 65536          # the ledger's body limit for /v1/status/metrics
METRICS_TIMEOUT_S = 3
UNSAFE = re.compile(r"[^\x20-\x7e]")


def _s(v, n=MAX_NAME):
    """A short printable string, or None."""
    if not isinstance(v, str):
        return None
    v = UNSAFE.sub("", v).strip()[:n]
    return v or None


def _num(v, lo=0.0, hi=1e12):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
        return None
    return round(float(v), 2)


def _int(v, hi=10 ** 9):
    n = _num(v, 0, hi)
    return None if n is None else int(n)


def _epoch(v):
    """Seconds since the epoch from a number in seconds or milliseconds, or None."""
    n = _num(v, 1, 1e14)
    if n is None:
        return None
    return n / 1000.0 if n > 1e11 else n


def _iso(v):
    e = _epoch(v)
    return None if e is None else P.utc_iso(e)


def _names(v):
    """Model names from a list of names, a list of {model|name|id}, or {"models": [...]} / {"model": name}."""
    if isinstance(v, dict):
        v = v.get("models") if isinstance(v.get("models"), list) else ([v["model"]] if "model" in v else [])
    out = []
    for x in v if isinstance(v, list) else []:
        if isinstance(x, dict):
            x = x.get("model") or x.get("name") or x.get("id")
        x = _s(x)
        if x and x not in out:
            out.append(x)
    return out[:MAX_MODELS]


def _dict(v):
    return v if isinstance(v, dict) else {}


MAX_AP_MODELS = 16
OP_FROM = ("from", "from_models", "unload_model_ids", "unload", "unloaded", "victims", "unload_models")
OP_TO = ("to", "to_models", "load_model_id", "load", "loaded", "target", "target_model", "load_models")
OP_ID = ("id", "operation_id", "command_id", "op_id")
OP_KIND = ("kind", "type", "operation", "action")
OP_RESULT = ("result", "status", "state", "outcome")
OP_START = ("started_at", "started_at_ms", "start_ms", "start", "started")
OP_END = ("finished_at", "finished_at_ms", "ended_at", "ended_at_ms", "end_ms", "end", "finished", "completed_at")


def _first(d, keys):
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


ISO_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:?\d{2})?")


def _iso_epoch(v):
    """Epoch seconds from an ISO 8601 string that names its zone (Z or an offset), or None. Python 3.9's fromisoformat takes only
    3 or 6 fraction digits, so the fraction is cut or padded to 6 here (Darkbloom writes nanoseconds). A time with no zone is
    not read: it would be taken as this Mac's local time, which is not what Darkbloom meant."""
    m = ISO_TIME.fullmatch(v.strip()[:64]) if isinstance(v, str) else None
    if not m or not m.group(4):
        return None
    zone = "+00:00" if m.group(4) == "Z" else (m.group(4) if ":" in m.group(4) else m.group(4)[:3] + ":" + m.group(4)[3:])
    frac = "." + m.group(3).ljust(6, "0")[:6] if m.group(3) else ""
    try:
        return dt.datetime.fromisoformat(m.group(1) + "T" + m.group(2) + frac + zone).timestamp()
    except ValueError:
        return None


def _when(v):
    """ISO time from epoch seconds or milliseconds or an ISO string with a zone, or None."""
    e = _epoch(v)
    if e is None:
        e = _iso_epoch(v)
    return None if e is None else P.utc_iso(e)


TOKEN = re.compile(r"[a-z0-9_-]{1,40}")


def _token(v):
    """A short lower-case word (reason, result), None when absent, "other" for anything else: no free text, no path, goes out."""
    if not isinstance(v, str) or not v.strip():
        return None
    v = v.strip().lower()
    return v if TOKEN.fullmatch(v) else "other"


def _op_id(v):
    """The operation's own id as a short string; a number is kept (as text) too."""
    if isinstance(v, bool):
        return None
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return None
        v = int(v) if v.is_integer() else v
    return _s(str(v) if isinstance(v, (int, float)) else v, 80)


def _op_names(v):
    return _names([v] if isinstance(v, str) else v)


def _model_ids(v):
    out = []
    for x in v if isinstance(v, list) else []:
        x = _s(x.get("model_id") if isinstance(x, dict) else x)
        if x and x not in out:
            out.append(x)
    return out[:MAX_AP_MODELS]


def autopilot_part(d):
    """Darkbloom's own Autopilot, from daemon-state.json: only the fields named here, never a hash, path or key. Every field
    is None or empty when the file lacks it. phase: autopilot_phase (off, waiting, shadow, active, transitioning, recovering,
    paused); enrolled: consent_enabled; resident: model ids, or None when the file does not say (None is unknown, [] is
    nothing loaded); selected_n: how many models Autopilot may use (the list itself is not sent); operation: the current
    autopilot_operation (id, kind, reason, from, to, result, started_at, finished_at) or None. reason and result are short
    lower-case words ([a-z0-9_-], up to 40) or "other"."""
    ap = _dict(d.get("autopilot_state"))
    flags = {k: ap.get(k) if isinstance(ap.get(k), bool) else None for k in ("enabled", "paused", "active", "observe_only")}
    enrolled = ap.get("consent_enabled")
    sel = ap.get("selected_models")
    op = d.get("autopilot_operation")
    out = dict(flags, enrolled=enrolled if isinstance(enrolled, bool) else None,
               phase=_s(d.get("autopilot_phase"), 40),
               selected_n=len(sel) if isinstance(sel, list) else None,
               resident=_model_ids(ap.get("resident_models")) if isinstance(ap.get("resident_models"), list) else None, operation=None)
    if isinstance(op, dict):
        out["operation"] = {"id": _op_id(_first(op, OP_ID)), "kind": _s(_first(op, OP_KIND), 40), "reason": _token(op.get("reason")),
                            "from": _op_names(_first(op, OP_FROM)), "to": _op_names(_first(op, OP_TO)),
                            "result": _token(_first(op, OP_RESULT)), "started_at": _when(_first(op, OP_START)),
                            "finished_at": _when(_first(op, OP_END))}
    return out


def darkbloom_part(home, now):
    """(darkbloom fields, memory fields) from <home>/daemon-state.json; state "unknown" when it is missing or unreadable."""
    try:
        d = json.loads((Path(home) / "daemon-state.json").read_text())
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return {"state": "unknown", "state_file": "missing"}, {}
    written = _num(d.get("written_at"), 1, 1e11)
    age = None if written is None else max(0.0, now - written)
    fresh = age is not None and age <= STATE_STALE_S
    cap = _dict(d.get("capacity"))
    models = []
    for m in cap.get("model_activity") if isinstance(cap.get("model_activity"), list) else []:
        if isinstance(m, dict) and _s(m.get("model")):
            models.append({"model": _s(m["model"]), "state": _s(m.get("state"), 40),
                           "running": _int(m.get("running"), 10 ** 6), "waiting": _int(m.get("waiting"), 10 ** 6)})
    models = models[:MAX_MODELS]
    busy = bool(d.get("inference_active")) or sum(m["running"] or 0 for m in models) > 0
    if not fresh:
        state = "off"
    elif d.get("load_transition_active") is True:
        state = "loading"
    else:
        state = "serving" if busy else "idle"
    cc = _dict(d.get("coordinator_connection"))
    started = _epoch(d.get("started_at"))
    slots = [{"model": _s(s.get("model")), "state": _s(s.get("state"), 40)}
             for s in (d.get("slots") if isinstance(d.get("slots"), list) else []) if isinstance(s, dict)]
    dbk = {
        "state": state, "state_file": "ok" if fresh else "stale",
        "state_age_s": None if age is None else round(age),
        "inference_active": bool(d.get("inference_active")),
        "load_transition_active": bool(d.get("load_transition_active")),
        "version": _s(d.get("version"), 40),
        "started_at": None if started is None else P.utc_iso(started),
        "uptime_s": None if started is None else max(0, int(now - started)),
        "warm_models": _names(d.get("warm_models")),
        "serving": _names(d.get("serving_selection")),
        "advertised": _names(d.get("advertised_models")),
        "enabled_at_start": _names(d.get("enabled_models_at_start")),
        "models": models,
        "coordinator": {"connected": cc.get("connected") if isinstance(cc.get("connected"), bool) else None,
                        "since": _iso(cc.get("since")), "last_request_at": _iso(cc.get("last_request_at"))},
        "lifecycle": _s(_dict(d.get("lifecycle")).get("outcome"), 60),
        "model_switch": _s(_dict(d.get("model_switch")).get("outcome"), 60),
        "slots": slots[:MAX_SLOTS],
        "autopilot": autopilot_part(d),
    }
    mem = {"total_gb": _num(cap.get("total_memory_gb")), "gpu_active_gb": _num(cap.get("gpu_memory_active_gb")),
           "free_for_load_gb": _num(cap.get("free_for_load_gb"))}
    return dbk, mem


def _tail_rows(path, n, columns=None):
    """The last n data rows of a CSV as dicts (header from its first line, or `columns`); [] when unreadable."""
    try:
        with open(path, "rb") as f:
            head = f.readline().decode("utf-8", "replace").strip()
            size = f.seek(0, 2)
            f.seek(max(0, size - TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = [ln for ln in tail.splitlines() if ln.strip() and ln.strip() != head][-n:]
    try:
        cols = next(csv.reader([head])) if columns is None else columns
        return [dict(zip(cols, next(csv.reader([ln])))) for ln in lines]
    except (csv.Error, StopIteration):
        return []


def _tail_row(path, columns=None):
    rows = _tail_rows(path, 1, columns)
    return rows[-1] if rows else {}


def _fnum(row, k):
    try:
        return _num(float(row.get(k)), -1e6, 1e6)
    except (TypeError, ValueError):
        return None


def trace_part(home, now):
    """The last TRACE_MINUTES sampler minutes, oldest first, as [watts, inference_active_frac, sandbox_jobs] (None = unknown)."""
    month = P.utc_iso(now)[:7]
    base = Path(home) / P.POWER_DIRNAME
    rows = _tail_rows(base / f"power-log-{month}.csv", TRACE_MINUTES)
    side = {r.get("ts_utc"): r.get("sandbox_jobs") for r in
            _tail_rows(base / P.SANDBOX_BRIDGE.format(month=month), TRACE_MINUTES, P.SANDBOX_BRIDGE_COLUMNS)}
    out = []
    for r in rows:
        try:
            if now - P.parse_iso(r["ts_utc"]).timestamp() > TRACE_MINUTES * 60 + 120:
                continue
        except (KeyError, ValueError):
            continue
        jobs = r.get("sandbox_jobs", side.get(r.get("ts_utc")))
        try:
            jobs = int(jobs)
        except (TypeError, ValueError):
            jobs = None
        out.append([_fnum(r, "avg_w"), _fnum(r, "inference_active_frac"), jobs])
    return out


def sampler_part(home, now):
    """The newest per-minute row the sampler wrote (watts, GPU %, state, other processes, Sandbox jobs), or None."""
    month = P.utc_iso(now)[:7]
    base = Path(home) / P.POWER_DIRNAME
    row = _tail_row(base / f"power-log-{month}.csv")
    try:
        ts = P.parse_iso(row["ts_utc"]).timestamp()
    except (KeyError, ValueError):
        return None
    if now - ts > SAMPLER_MAX_AGE_S:
        return None
    jobs = row.get("sandbox_jobs")
    if jobs is None:
        side = _tail_row(base / P.SANDBOX_BRIDGE.format(month=month), P.SANDBOX_BRIDGE_COLUMNS)
        jobs = side.get("sandbox_jobs") if side.get("ts_utc") == row.get("ts_utc") else None
    try:
        jobs = int(jobs)
    except (TypeError, ValueError):
        jobs = None

    procs = [p for p in (_s(x, 60) for x in (row.get("other_procs") or "").split(";")) if p][:MAX_PROCS]
    return {"ts": P.utc_iso(ts), "watts": _fnum(row, "avg_w"), "gpu_pct": _fnum(row, "gpu_pct"), "state": _s(row.get("dbk_state"), 20),
            "other_procs": procs, "sandbox_jobs": jobs}


def _run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def sandbox_part(now, env=None, plist=P.SANDBOX_PLIST):
    """The Darkbloom Sandbox add-on's state from the agent's own status.json, or None on a Mac without the add-on.
    Read-only; only the fields below are copied (no image digests, paths, host id or keys). "state" is off when the
    status file is older than SANDBOX_STALE_S (the agent stopped writing it)."""
    try:
        path, _ = P.resolve_sandbox_status(env, plist)
        if path is None:
            return {"state": "missing"} if os.path.exists(os.path.expanduser(plist)) else None
        d = json.loads(path.read_text())
        if not isinstance(d, dict):
            raise ValueError("not an object")
        at = _num(d.get("updated_at"), 1, 1e11)
        age = max(0.0, now - (at if at is not None else path.stat().st_mtime))
    except (OSError, ValueError):
        return {"state": "unknown"}
    slots = {}
    for kind in ("linux", "macos"):
        s = _dict(_dict(d.get("slots")).get(kind))
        slots[kind] = {"free": _int(s.get("free"), 1000), "total": _int(s.get("total"), 1000)}
    disks = [x.get("state") for x in d.get("disks") if isinstance(x, dict)] if isinstance(d.get("disks"), list) else []
    stale = age > P.SANDBOX_STALE_S
    return {"state": "off" if stale else "on", "status_age_s": round(age), "mode": _s(d.get("mode"), 40),
            "pause_reason": _s(d.get("pause_reason"), 40), "image_fetch": _s(d.get("image_fetch"), 40),
            "session": _s(d.get("session"), 40), "jobs_running": None if stale else _int(d.get("jobs_running"), 10 ** 6),
            "slots": slots, "version": _s(d.get("version"), 40), "updating": d.get("updating") is True,
            "disks_online": None if not disks else all(x == "online" for x in disks),
            "disk": _disk_part(d.get("disks")), "cache": _pick(d.get("cache"), ("used_bytes", "max_bytes", "room_bytes"), "state"),
            "workspaces": _pick(d.get("workspaces"), ("count", "reserved_bytes", "room_bytes", "max_bytes"))}


def _pick(v, ints, state=None):
    v = _dict(v)
    out = {k: _int(v.get(k), BYTES_MAX) for k in ints}
    if state:
        out[state] = _s(v.get(state), 40)
    return out


def _disk_part(disks):
    """The work disks as one block: free, floor and volume bytes and the images' count and bytes summed over every disk,
    root_volume true when any of them is the boot volume. Never a path or an image digest. None without a disk."""
    rows = [x for x in disks if isinstance(x, dict)] if isinstance(disks, list) else []
    if not rows:
        return None
    out = {k: sum(_int(x.get(k), BYTES_MAX) or 0 for x in rows) for k in ("free_bytes", "floor_bytes", "volume_bytes")}
    imgs = [i for x in rows for i in (x.get("images") if isinstance(x.get("images"), list) else []) if isinstance(i, dict)]
    out.update(images=len(imgs), image_bytes=sum(_int(i.get("bytes"), BYTES_MAX) or 0 for i in imgs),
               root_volume=any(x.get("root_volume") is True for x in rows))
    return out


WATCH_SAFE = re.compile(r"^/[A-Za-z0-9 ._/+@~,=-]{1,300}$")   # a path that goes into a plist unescaped
MIN_GAP_S = 5.0                # two runs closer than this post once (WatchPaths plus StartInterval often fire together)
THROTTLE_FILE = "ledger-now-last-run.json"
OLD_THROTTLE_FILE = "now-last-run.json"   # the name before the ledger- prefix; moved once
QUIET_S = 55.0                 # an unchanged status file does not post again until the last unchanged run is this old


def watch_path(env=None, plist=P.SANDBOX_PLIST):
    """The Sandbox agent's status.json to watch with launchd WatchPaths (the file sandbox_part reads), or None on a Mac
    without the add-on or when the path has a character that would need escaping in a plist. The file need not exist yet:
    a path from the agent's own LaunchAgent is returned even before it writes its first status. Read-only."""
    try:
        path, _ = P.resolve_sandbox_status(env, plist)
        if path is None:
            path = P.sandbox_plist_status(plist) if os.path.exists(os.path.expanduser(plist)) else None
        text = str(path) if path is not None else ""
    except Exception:  # noqa: BLE001
        return None
    return text if WATCH_SAFE.match(text) else None


def _signature(path):
    """The fields of the Sandbox agent's status.json that the ledger shows (mode, session, jobs running, slots, updating,
    disks), as one string; None when the file cannot be read. Not the file's mtime or size and not its own timestamps: the
    agent rewrites it about every 30 s, and a rewrite with the same figures is not a change."""
    try:
        d = json.loads(Path(path).read_text())
        if not isinstance(d, dict):
            return None
        slots = _dict(d.get("slots"))
        sl = {k: [_int(_dict(slots.get(k)).get("free"), 1000), _int(_dict(slots.get(k)).get("total"), 1000)] for k in ("linux", "macos")}
        disks = [x.get("state") for x in d.get("disks") if isinstance(x, dict)] if isinstance(d.get("disks"), list) else []
        return json.dumps([_s(d.get("mode"), 40), _s(d.get("session"), 40), _int(d.get("jobs_running"), 10 ** 6), sl,
                           d.get("updating") is True, [x if isinstance(x, str) else None for x in disks]], sort_keys=True)
    except (OSError, ValueError, TypeError):
        return None


def _migrate_throttle_file(home):
    old, new = Path(home) / OLD_THROTTLE_FILE, Path(home) / THROTTLE_FILE
    try:
        if old.exists():
            if not new.exists():
                os.replace(old, new)
            else:
                old.unlink()
    except OSError:
        pass


def changed_since_last_run(home, path):
    """True when the Sandbox status file's signature now differs from the one the last run that went on recorded (a write
    that landed while the run was going on, which launchd may not have reported). False when either is unknown."""
    try:
        _migrate_throttle_file(home)
        was = json.loads((Path(home) / THROTTLE_FILE).read_text()).get("sig")
    except (OSError, ValueError, AttributeError):
        return False
    now = _signature(path) if path else None
    return was is not None and now is not None and now != was


def throttle(home, now=None, path=None, sleep=time.sleep, min_gap=MIN_GAP_S, quiet=QUIET_S):
    """True when this run should go on, False when it should stop. Two rules. A run within min_gap seconds of the last
    run that went on stops, unless the Sandbox status file's signature (the fields the ledger shows, see
    _signature) changed since, in which case it waits out the gap and goes on, so a real change is never lost, only held
    for a few seconds. A run whose signature is unchanged stops when the last UNCHANGED run (the `tick` in the state file;
    a run that went on because the signature changed does not move it) is under `quiet` seconds old, so the agent's
    rewrite every 30 s with the same figures does not post, and a change-triggered run never makes the next 60 s interval
    run skip (posts stay about a minute apart). With no status file
    (no add-on) only the min_gap rule applies. The state is one small file in the client's home dir; a missing or bad one
    means go on. Never raises."""
    now = time.time() if now is None else now
    _migrate_throttle_file(home)
    f = Path(home) / THROTTLE_FILE
    sig = _signature(path) if path else None
    try:
        last = json.loads(f.read_text())
        at, was = float(last["at"]), last.get("sig")
        tick = float(last["tick"]) if last.get("tick") is not None else at   # an old file has no tick: its run was the last
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        at, was, tick = None, None, None
    changed = sig is not None and sig != was
    if at is not None and 0 <= now - at < min_gap:
        if sig is None or sig == was:
            return False
        sleep(min_gap - (now - at))
        now = at + min_gap
    elif tick is not None and 0 <= now - tick < quiet and sig is not None and sig == was:
        return False
    if at is not None and changed:
        pass                                  # a change-triggered run: the quiet time still counts from the last unchanged run
    else:
        tick = now
    try:
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps({"at": now, "tick": tick, "sig": sig}) + "\n")
        os.replace(tmp, f)
    except OSError:
        pass
    return True


PROVIDER_KEYS = {
    "cache.daily_write_gb": "num", "provider.auto_update": "bool", "provider.auto_restart": "bool",
    "provider.memory_reserve_gb": "num", "backend.idle_timeout_mins": "num", "backend.max_model_slots": "num",
    "backend.startup_preload": "bool", "backend.autopilot_downloads.enabled": "bool", "backend.model_autopilot.enabled": "bool", "backend.model_autopilot.paused": "bool",
    "coordinator.private_only": "bool", "local.mode": "str", "local.bind": "bind",
}
AGENT_KEYS = {
    "workers.linux_arm64.slots": "num", "workers.macos_arm64.slots": "num", "storage.max_bytes": "num",
    "provider_hold.mode": "str", "agent_sessions.enabled": "bool",
}
STATUS_KEYS = {"workspaces.max_bytes": "num"}
MAX_EGRESS = 12
LOOPBACK = ("127.0.0.1", "::1", "localhost")
_SECTION = re.compile(r"^\[\s*([A-Za-z0-9_.\- ]+?)\s*\]$")
_KEYLINE = re.compile(r"^([A-Za-z0-9_.\-]+)\s*=\s*(.*)$")
_NUMBER = re.compile(r"[+-]?\d+(_\d+)*(\.\d+(_\d+)*)?([eE][+-]?\d+)?")
_EGRESS_FIELD = re.compile(r"^[a-z0-9_]{1,40}$")


def _toml_value(raw):
    """bool, int, float or str from the text after `=` (a trailing comment is dropped); None for anything else."""
    raw = raw.strip()
    if raw[:1] in ('"', "'"):
        q = raw[0]
        end = raw.find(q, 1)
        if end < 0 or raw[:3] == q * 3 or (q == '"' and "\\" in raw[1:end]):
            return None
        rest = raw[end + 1:].strip()
        return raw[1:end] if rest == "" or rest.startswith("#") else None
    raw = raw.split("#", 1)[0].strip()
    if raw in ("true", "false"):
        return raw == "true"
    if _NUMBER.fullmatch(raw):
        clean = raw.replace("_", "")
        try:
            return float(clean) if re.search(r"[.eE]", clean) else int(clean)
        except ValueError:
            return None
    return None


def parse_toml_flat(text, wanted):
    """{"section.key": value} for the keys in `wanted` only, from a minimal line parser: [a.b] headers and key = scalar
    lines. Arrays, inline tables, multi-line strings and everything else are ignored."""
    out, section, multi = {}, "", None
    for line in text.splitlines():
        line = line.strip()
        if multi:
            if multi in line:
                multi = None
            continue
        if not line or line.startswith("#"):
            continue
        if line.startswith("[["):
            section = None
            continue
        if line.startswith("["):
            m = _SECTION.match(line.split("#", 1)[0].strip())
            section = m.group(1).replace(" ", "") if m else None
            continue
        m = _KEYLINE.match(line)
        if not m:
            continue
        val = m.group(2).strip()
        for q in ('"""', "'''"):
            if val.startswith(q) and q not in val[3:]:
                multi = q
        if section is None or multi:
            continue
        key = (section + "." if section else "") + m.group(1)
        if key in wanted:
            v = _toml_value(val)
            if v is not None:
                out[key] = v
    return out


def _loopback(v):
    """True when a bind address (with or without a port) is this Mac only."""
    h = v.strip().lower()
    if h.startswith("["):
        h = h[1:].split("]", 1)[0]
    elif h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h in LOOPBACK


def _setting(v, kind):
    if kind == "bool":
        return v if isinstance(v, bool) else None
    if kind == "num":
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) >= 1e15:
            return None
        return v
    if kind == "str":
        return _s(v, 40)
    if kind == "bind":
        return None if not isinstance(v, str) else ("loopback" if _loopback(v) else "other")
    return None


def _read_json(path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _dig(d, dotted):
    for part in dotted.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


def _egress(d, out):
    """Bool and number fields, one level deep, of the first top-level object whose key mentions egress."""
    for k, sub in d.items():
        if isinstance(k, str) and "egress" in k.lower() and isinstance(sub, dict):
            for name, v in sub.items():
                if len(out) >= MAX_EGRESS:
                    return
                kind = "bool" if isinstance(v, bool) else "num"
                if isinstance(name, str) and _EGRESS_FIELD.match(name) and _setting(v, kind) is not None:
                    out.setdefault("egress." + name, v)
            return


def settings_part(env=None, plist=P.SANDBOX_PLIST, provider_toml=None, home=None):
    """{"provider": {...}, "sandbox": {...}}: a small allowlist of this Mac's Darkbloom and Sandbox settings as flat dotted
    keys. Reads files (provider.toml, the Sandbox agent.json and status.json); a missing file or field is left out,
    never null. Never raises. Addresses, names, paths, URLs, hashes and model lists are not copied.
    With `home` given, and only when `darkbloom-sandbox` with no arguments lists direct-egress, it also runs the read-only
    `darkbloom-sandbox direct-egress status --json` (5 s timeout, cached 10 min) and copies its bool and number fields.
    provider.toml: `provider_toml`, else $BLOOM_PROVIDER_TOML, else ~/.config/darkbloom/provider.toml."""
    prov, sbx = {}, {}
    env = os.environ if env is None else env
    try:
        path = provider_toml or env.get("BLOOM_PROVIDER_TOML") or Path.home() / ".config" / "darkbloom" / "provider.toml"
        got = parse_toml_flat(Path(path).read_text(errors="replace"), PROVIDER_KEYS)
        for k, kind in PROVIDER_KEYS.items():
            v = _setting(got.get(k), kind) if k in got else None
            if v is not None:
                prov[k] = v
    except Exception:  # noqa: BLE001 - settings must never stop the status post
        pass
    try:
        spath, _ = P.resolve_sandbox_status(env, plist)
        if spath is not None:
            agent, status = _read_json(spath.parent / "agent.json"), _read_json(spath)
            for d, keys in ((agent, AGENT_KEYS), (status, STATUS_KEYS)):
                for k, kind in keys.items():
                    v = _setting(_dig(d, k), kind)
                    if v is not None:
                        sbx[k] = v
            eg = {}
            _egress(agent, eg)
            _egress(status, eg)
            sbx.update(eg)
    except Exception:  # noqa: BLE001
        pass
    if home is not None:   # a newer Sandbox can print its direct-egress settings; only when its usage text lists direct-egress
        try:
            import bloom_restore as R
            for k, v in R.egress_fields(home, time.time(), plist).items():
                if k in sbx or len([x for x in sbx if x.startswith("egress.")]) < MAX_EGRESS:
                    sbx[k] = v
        except Exception:  # noqa: BLE001
            pass
    return {"provider": prov, "sandbox": sbx}


def _settings_safe(home=None):
    try:
        return settings_part(home=home)
    except Exception:  # noqa: BLE001
        return None


REACH_KEEP_S = 600             # how long a reach answer is reused (each run is a new process, so it is kept in a small file)
REACH_NAME = "ledger-reach.json"
HOST_RE = re.compile(r"^[A-Za-z0-9-]{1,63}\Z")
IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\Z")
_PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_CGNAT = ipaddress.ip_network("100.64.0.0/10")        # the address range VPN devices usually get
_IFACE = re.compile(r"^([a-z]+\d+):\s+flags=\d+<([^>]*)>")
_INET = re.compile(r"^\s+inet (\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\s")


def _ipv4(text, nets):
    """The address when it is a plain dotted-quad inside one of `nets`, else None."""
    m = IPV4_RE.match(text or "")
    if not m or any(int(g) > 255 for g in m.groups()):
        return None
    ip = ipaddress.ip_address(text)
    return text if any(ip in n for n in nets) else None


def _interfaces(text):
    """[(name, flags, status, [ipv4 strings])] from `ifconfig` output, in the order printed."""
    out, cur = [], None
    for line in text.splitlines():
        m = _IFACE.match(line)
        if m:
            cur = [m.group(1), m.group(2).split(","), "", []]
            out.append(cur)
        elif cur is not None:
            s = line.strip()
            if s.startswith("status:"):
                cur[2] = s[7:].strip()
            else:
                m = _INET.match(line)
                if m:
                    cur[3].append(m.group(1))
    return out


def _reach_now(run):
    """{"local_name", "lan_ip", "vpn_ip", "screen_sharing"}: only what was found. No root, nothing is changed."""
    out = {}
    rc, name = run(["/usr/sbin/scutil", "--get", "LocalHostName"])
    if rc == 0 and HOST_RE.match(name):
        out["local_name"] = name + ".local"
    rc, text = run(["/sbin/ifconfig"])
    if rc == 0:
        for nm, flags, status, addrs in _interfaces(text):
            if nm.startswith("en") and status == "active" and "lan_ip" not in out:
                ip = next((a for a in (_ipv4(x, _PRIVATE) for x in addrs) if a), None)
                if ip:
                    out["lan_ip"] = ip
            elif nm.startswith("utun") and "UP" in flags and "RUNNING" in flags and "vpn_ip" not in out:
                ip = next((a for a in (_ipv4(x, _PRIVATE + [_CGNAT]) for x in addrs) if a), None)
                if ip:
                    out["vpn_ip"] = ip
    rc, text = run(["/usr/sbin/netstat", "-an", "-p", "tcp"])
    if rc == 0:
        out["screen_sharing"] = any(len(f) >= 6 and f[0].startswith("tcp") and f[-1] == "LISTEN" and f[3].rsplit(".", 1)[-1] == "5900"
                                    for f in (ln.split() for ln in text.splitlines()))
    return out


def reach_part(home, now, run=_run):
    """How this Mac can be reached, so the owner never types an address; cached for REACH_KEEP_S. Never raises. The values
    stay on this Mac and in the ledger snapshot: they are never logged or printed here."""
    path = Path(home) / REACH_NAME
    try:
        c = json.loads(path.read_text())
        if isinstance(c, dict) and isinstance(c.get("at"), (int, float)) and 0 <= now - c["at"] < REACH_KEEP_S and isinstance(c.get("reach"), dict):
            return c["reach"]
    except (OSError, ValueError):
        pass
    try:
        reach = _reach_now(run)
    except Exception:  # noqa: BLE001 - this must never stop the status post
        return {}
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"at": now, "reach": reach}, sort_keys=True))
        os.replace(tmp, path)
    except OSError:
        pass
    return reach


GAUGE_PROC = r"/BloomGauge[^/]*\.app/Contents/"     # any BloomGauge build, whatever its process is called
GAUGE_URL = "http://127.0.0.1:8765/api/optimizer/control"
MODELS_KEEP_S = 6 * 3600       # how long the list of models on disk is reused
MODELS_RETRY_S = 900           # ... unless it is empty or lacks a model this Mac serves: then it is asked again after this
MODELS_TIMEOUT_S = 15
MODELS_NAME = "ledger-models.json"
MAX_LOCAL_MODELS = 32          # rows sent in one post; the kept copy holds up to MAX_KEPT_MODELS
MAX_KEPT_MODELS = 256
MAX_MODEL_NAME = 80            # a longer id is left out, not cut: a cut id is not the model's name
MAX_LOAD_MS = 3600 * 1000
POST_LIMIT = 12000             # bytes in one post. The ledger refuses a post over 16,384 (its MAX_BODY): stay well under


def gauge_auto(url=GAUGE_URL, timeout=3):
    """Whether BloomGauge's Manager picks this Mac's model. True: it says so. False: it says its automatic mode is "off",
    or nothing is listening on its port (the connection is refused: no BloomGauge, so no Manager). None: not known (no
    answer in time, an error page, an answer that does not parse or says neither); bloom_control then leaves the model
    alone. One GET to this Mac's own loopback address, no key: nothing else is read from BloomGauge and nothing is sent
    to it. Asked on every run, whether or not a BloomGauge process is found."""
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=timeout) as r:
            d = json.loads(r.read(1 << 20))
    except urllib.error.HTTPError:
        return None
    except urllib.error.URLError as e:
        return False if isinstance(e.reason, ConnectionRefusedError) else None
    except ConnectionRefusedError:
        return False
    except Exception:  # noqa: BLE001 - a timeout, a reset, bytes that are not JSON: not known
        return None
    auto, mgr = (d.get("automatic"), d.get("manager")) if isinstance(d, dict) else (None, None)
    mode = auto.get("mode") if isinstance(auto, dict) else None
    if mode == "on" or (isinstance(mgr, dict) and mgr.get("active") is True):
        return True
    return False if mode == "off" else None


def host_part(now, run=_run, gauge=None):
    rc, out = run(["/usr/sbin/sysctl", "-n", "kern.boottime"])
    m = re.search(r"sec\s*=\s*(\d+)", out) if rc == 0 else None
    boot = int(m.group(1)) if m else None
    rc, ver = run(["/usr/bin/sw_vers", "-productVersion"])
    running = run(["/usr/bin/pgrep", "-f", GAUGE_PROC])[0] == 0
    rc3, chip = run(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"])
    if gauge is None:   # the real question only on a real run; a test's stand-in `run` never opens a socket
        gauge = gauge_auto if run is _run else (lambda: None)
    return {"uptime_s": None if boot is None else max(0, int(now - boot)),   # asked even when no process was found:
            "macos": _s(ver, 20) if rc == 0 else None, "bloomgauge": running,   # the process list can miss a build
            "bloomgauge_auto": gauge(), "chip": _s(chip, 40) if rc3 == 0 and chip else None}


def load_times(home):
    """{model: seconds} Darkbloom measured the last time it loaded each model on this Mac (daemon-state.json
    autopilot_state.load_history). Read only; {} when the file or the history is not there."""
    try:
        d = json.loads((Path(home) / "daemon-state.json").read_text())
        hist = d["autopilot_state"]["load_history"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    out, at = {}, {}
    for r in hist if isinstance(hist, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("model_id"), str):
            continue
        ms, when = _num(r.get("load_ms"), 1, MAX_LOAD_MS), _num(r.get("measured_at_ms"), 0, 1e14) or 0
        if ms is not None and when >= at.get(r["model_id"], 0):
            out[r["model_id"]], at[r["model_id"]] = round(ms / 1000.0, 1), when
    return out


def _local_models_now(home, run):
    binary = next((b for b in (str(Path(home) / "bin" / "darkbloom"), shutil.which("darkbloom")) if b and os.access(b, os.X_OK)), None)
    if not binary:
        return []
    cmd = [binary, "models", "list", "--json", "--all"]   # read-only: lists what is on disk
    rc, out = run(cmd, timeout=MODELS_TIMEOUT_S) if run is _run else run(cmd)
    rows = json.loads(out).get("models") if rc == 0 else None
    models = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), str) and 0 < len(r["id"]) <= MAX_MODEL_NAME and not UNSAFE.search(r["id"]):
            g = r.get("estimated_memory_gb")
            models.append({"model": r["id"],
                           "need_gb": round(g, 1) if isinstance(g, (int, float)) and not isinstance(g, bool) and g > 0 else None})
    return models[:MAX_KEPT_MODELS]


def _kept_models(path, now, serving):
    """The kept list when it can still be used, else None."""
    try:
        c = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(c, dict) or not isinstance(c.get("at"), (int, float)) or not isinstance(c.get("models"), list):
        return None
    rows = [r for r in c["models"] if isinstance(r, dict) and isinstance(r.get("model"), str)]
    have = {r["model"] for r in rows}
    keep = MODELS_KEEP_S if rows and all(m in have for m in serving) else MODELS_RETRY_S
    return rows if 0 <= now - c["at"] < keep else None


def local_models_part(home, now, run=_run, serving=(), fresh=False):
    """[{"model", "need_gb"}]: the models on this Mac's disk and the memory Darkbloom estimates each needs, from
    `darkbloom models list`; a row also has "load_s" when Darkbloom measured how long the model took to load here (the
    ledger's shadow mode charges that for a switch; read from the state file on every call, so it is never the kept copy).
    The list is kept for MODELS_KEEP_S, so a normal post does not wait for the CLI. It is asked again after
    MODELS_RETRY_S when it came back empty (a CLI that does not answer is not asked every minute) or lacks a model in
    `serving` (the Mac loaded one the list does not know). `fresh`: ask now, whatever is kept (bloom_control does, right
    before a switch). At most MAX_LOCAL_MODELS rows are returned, the models in `serving` first when there are more.
    Never raises."""
    path = Path(home) / MODELS_NAME
    models = None if fresh else _kept_models(path, now, serving)
    if models is None:
        try:
            models = _local_models_now(home, run)
        except Exception:  # noqa: BLE001 - this must never stop the status post
            models = []
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"at": now, "models": models}, sort_keys=True))
            os.replace(tmp, path)
        except OSError:
            pass
    if len(models) > MAX_LOCAL_MODELS:
        models = ([r for r in models if r["model"] in serving] + [r for r in models if r["model"] not in serving])[:MAX_LOCAL_MODELS]
    loads = load_times(home)
    return [dict({"model": r["model"], "need_gb": r.get("need_gb")}, **({"load_s": loads[r["model"]]} if r["model"] in loads else {}))
            for r in models]


ATTR_GAP_S = 200   # the ledger keeps one SSD sample per 240 s; the attribution baseline moves on a little sooner than that


def _ssd_part(ssd, home=None):
    try:
        if ssd is not SSD.sample:
            return ssd()
        return ssd(app_bin=str(Path(__file__).resolve().parent.parent / "bin"),
                   state_file=str(Path(home) / SSD.STATE_FILE) if home else None, min_gap=ATTR_GAP_S)
    except Exception:  # noqa: BLE001 - the SSD counter must never stop the status post
        return None


def _fans_part(fans):
    try:
        return fans()
    except Exception:  # noqa: BLE001 - the fan reading must never stop the status post
        return None


def build(home, now=None, run=_run, ssd=SSD.sample, fans=FANS.sample):
    """The whole snapshot (a few KB at most)."""
    now = time.time() if now is None else now
    dbk, mem = darkbloom_part(home, now)
    return {"v": VERSION, "sent_at": P.utc_iso(now), "darkbloom": dbk, "memory": mem,
            "sampler": sampler_part(home, now), "sandbox": sandbox_part(now), "settings": _settings_safe(home), "reach": reach_part(home, now, run), "trace": trace_part(home, now), "host": host_part(now, run),
            "local_models": local_models_part(home, now, run, serving=dbk.get("serving") or dbk.get("advertised") or []),
            "ssd": _ssd_part(ssd, home), "fans": _fans_part(fans)}


def _encode(snap):
    return json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()


def fit(snap, limit=POST_LIMIT):
    """The snapshot, cut down when it would not fit in one post: rows are dropped from the end of local_models, then
    from the start of the trace (its oldest minutes), until it is at most `limit` bytes. The ledger refuses a post that is
    too large, every minute, so a Mac with a long list would otherwise drop off the page. A model that is left out reads
    as "not on disk" to the ledger, so it is never the switch target. Returns `snap` itself when nothing is cut."""
    if len(_encode(snap)) <= limit:
        return snap
    out = dict(snap)
    for key, end in (("local_models", -1), ("trace", 0)):
        rows = list(out[key]) if isinstance(out.get(key), list) else []
        while rows and len(_encode(dict(out, **{key: rows}))) > limit:
            rows.pop(end)
        if isinstance(out.get(key), list):
            out[key] = rows
    return out


def post(url, token, snap, opener):
    """POST the snapshot. Returns "ok" | "auth" | "retry" | "reject"."""
    return post_reply(url, token, snap, opener)[0]


def post_reply(url, token, snap, opener):
    """Like post, but returns (result, reply object or None): the ledger may answer with a switch target."""
    data = _encode(fit(snap))
    req = urllib.request.Request(url.rstrip("/") + "/v1/status/now", data=data, method="POST",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with opener(req, timeout=TIMEOUT_S) as resp:
            code = resp.status
            try:
                reply = json.loads(resp.read(65536) or b"null")
            except (ValueError, AttributeError, TypeError):
                reply = None
    except urllib.error.HTTPError as e:
        code, reply = e.code, None
    except Exception:  # noqa: BLE001 - a network blip is simply "try next minute"
        return "retry", None
    if code in (200, 201, 204):
        return "ok", reply if isinstance(reply, dict) else None
    if code in (401, 403):
        return "auth", None
    return ("reject" if code in (400, 404, 413, 422) else "retry"), None


def metrics_url(plist=PROVIDER_PLIST):
    """http://<bind>:<port>/metrics from the provider LaunchAgent's --bind and --port (Darkbloom's defaults: 127.0.0.1, 8000;
    an any-address bind means loopback), or None when the plist is missing or says something that is not an address."""
    try:
        with open(os.path.expanduser(plist), "rb") as fh:
            args = [a for a in (plistlib.load(fh).get("ProgramArguments") or []) if isinstance(a, str)]
    except Exception:  # noqa: BLE001 - no plist, no provider
        return None
    opt = {}
    for i, a in enumerate(args):
        k, eq, v = a.partition("=")
        if k in ("--bind", "--port"):
            opt[k] = v if eq else (args[i + 1] if i + 1 < len(args) else "")
    host, port = opt.get("--bind", "127.0.0.1"), opt.get("--port", "8000")
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    try:
        if host != "localhost":
            host = ipaddress.ip_address(host).compressed
        if not 1 <= int(port) <= 65535:
            return None
    except ValueError:
        return None
    return "http://%s:%d/metrics" % ("[%s]" % host if ":" in host else host, int(port))


def send_metrics(home, url, token, opener, plist=PROVIDER_PLIST):
    """After the Now post: read the provider's /metrics with its local token (sent to that one request only) and post the text to
    <ingest>/v1/status/metrics with the machine token. Never raises. The provider being down is normal and silent."""
    try:
        target = metrics_url(plist)
        try:
            local = (Path(home) / "local_token").read_text().strip() if target else ""
        except OSError:   # no token file: nothing to do, and nothing to say every minute
            return False
        if not local:
            return False
        req = urllib.request.Request(target, headers={"Authorization": "Bearer " + local})
        try:
            deadline = time.monotonic() + METRICS_TIMEOUT_S   # the socket timeout is per read; this bounds the whole scrape
            with opener(req, timeout=METRICS_TIMEOUT_S) as resp:
                body = b""
                while resp.status == 200 and len(body) <= METRICS_LIMIT and time.monotonic() < deadline:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    body += chunk
                else:
                    body = b""   # not 200, too big, or too slow
        except (OSError, urllib.error.URLError):   # refused, timed out, 4xx/5xx or a redirect: skip quietly
            return False
        if not body or len(body) > METRICS_LIMIT:
            return False
        req = urllib.request.Request(url.rstrip("/") + "/v1/status/metrics", data=body, method="POST",
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "text/plain; version=0.0.4"})
        try:
            with opener(req, timeout=TIMEOUT_S) as resp:
                return resp.status in (200, 201, 204)
        except OSError:   # the ledger refusing or unreachable: quiet, like the provider side
            return False
    except Exception as e:  # noqa: BLE001 - metrics must never touch the Now job
        print("bloom-now: metrics skipped (%s)" % type(e).__name__, file=sys.stderr)
        return False
