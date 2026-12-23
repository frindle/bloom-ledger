"""Sandbox write guard (stdlib only). Off unless control.json next to the client says {"sandbox_write_guard": true}.
Called once per bloom-now run as step(home, client_dir); it works with the ledger server down.

Keeps this Mac's internal SSD under a daily write budget: when the last 24 h of internal-SSD writes reach PAUSE_GB it runs
`darkbloom-sandbox pause`; when the total is back at RESUME_GB it runs `resume`, but only for a pause it made itself.
Writes come from bloom_ssd's "Bytes (Write)" counter (since boot): one sample per 5 min goes in a small state file, and the
24 h total is the sum of the growth between consecutive samples of the same boot (after a reboot the counter itself counts,
when the boot is inside the window). Writes before the first sample are unknown: window_h says how many hours are covered."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import bloom_power_lib as P
import bloom_restore as R
import bloom_ssd as SSD

CONFIG_NAME = "control.json"
STATE_NAME = "sandbox-guard.json"
GB = 10 ** 9
PAUSE_GB = 400            # Penn's alert fires at 500 GB in 24 h
RESUME_GB = 300
WINDOW_S = 24 * 3600
KEEP_S = 25 * 3600
SAMPLE_GAP_S = 300
ACTION_GAP_S = 600        # at most one pause/resume command per 10 min
SETTLE_S = 120            # status.json can lag our own command by a few writes: do not read that as "someone resumed it"
CMD_TIMEOUT_S = 60
MAX_SAMPLES = 400
BOOT_TOLERANCE_S = 120    # kern.boottime moves by a few seconds when the clock is corrected: not a reboot (as bloom_ssd_store)


def enabled(client_dir):
    """True only when control.json next to the client says {"sandbox_write_guard": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("sandbox_write_guard") is True


def read_counter(run=SSD._run):
    """(boot epoch, bytes written since boot) of the internal SSD, or None."""
    rc, dl = run(["/usr/sbin/diskutil", "list", "-plist", "internal", "physical"])
    internal = SSD.internal_disks(dl) if rc == 0 else []
    rc, io = run(["/usr/sbin/ioreg", "-r", "-l", "-c", "IOBlockStorageDriver", "-k", "Statistics", "-a"]) if internal else (1, b"")
    total, _ = SSD.write_counter(io, internal) if rc == 0 else (None, 0)
    rc, bt = run(["/usr/sbin/sysctl", "-n", "kern.boottime"])
    boot = SSD.boot_epoch(bt) if rc == 0 else None
    return None if total is None or boot is None else (boot, total)


def written(samples, now):
    """(bytes written in the last 24 h, hours of that window the samples cover). samples: [[t, boot, bytes]] in the order taken."""
    lo = now - WINDOW_S
    total, prev, start = 0, None, None
    for t, boot, b in samples:
        if prev is not None and abs(boot - prev[1]) <= BOOT_TOLERANCE_S:
            if t >= lo:
                total += max(0, b - prev[2])
        elif boot >= lo:   # first sample of a boot inside the window: all its writes since boot are ours to count
            total += b
        if start is None:
            start = min(t, boot) if boot >= lo else t
        prev = (t, boot, b)
    covered = 0 if start is None else min(WINDOW_S, max(0, now - start))
    return total, covered / 3600.0


def _load(path):
    try:
        d = json.loads(Path(path).read_text())
        rows = [[float(t), int(boot), int(b)] for t, boot, b in d.get("samples", [])]
        # Kept in the order taken, not sorted by time: after the clock steps back, sorting interleaves the counters and counts writes again.
        return {"samples": rows, "flag": d.get("paused_by_guard") is True, "last_action": d.get("last_action"),
                "last_action_at": float(d["last_action_at"]) if d.get("last_action_at") is not None else None,
                "error": d.get("error")}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"samples": [], "flag": False, "last_action": None, "last_action_at": None, "error": None}


def _body(st):
    return json.dumps({"samples": st["samples"][-MAX_SAMPLES:], "paused_by_guard": st["flag"], "last_action": st["last_action"],
                       "last_action_at": st["last_action_at"], "error": st["error"]}) + "\n"


def _save(path, text):
    tmp = Path(path).with_name(Path(path).name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _status(plist, now):
    """(mode, CLI path) from a fresh status.json of an installed add-on, else (None, None). Read-only."""
    path, _ = P.resolve_sandbox_status(None, plist)
    if path is None:
        return None, None
    try:
        d = json.loads(path.read_text())
        at = d.get("updated_at")
        at = at if isinstance(at, (int, float)) and not isinstance(at, bool) and 1 <= at <= 1e11 else path.stat().st_mtime
    except (OSError, ValueError, AttributeError):
        return None, None
    if now - at > P.SANDBOX_STALE_S:
        return None, None
    binary = path.parent.parent / R.SANDBOX_REL   # <root>/agent/status.json -> <root>/app/...
    return d.get("mode"), (str(binary) if os.access(binary, os.X_OK) else None)


def _command(run, binary, verb):
    """None on success, else a short error text (never a path)."""
    try:
        rc, _ = run([binary, verb], CMD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return "timeout"
    except (OSError, subprocess.SubprocessError):
        return "could not run"
    return None if rc == 0 else "exit %d" % rc


def step(home, client_dir, now=None, read=read_counter, run=R._run_out, plist=P.SANDBOX_PLIST, dry=False):
    """The "sandbox_guard" status part (None when the guard is off). dry (--print) reads the state only: no sample, no command."""
    if not enabled(client_dir):
        return None
    now = time.time() if now is None else now
    path = Path(home) / STATE_NAME
    st = _load(path)
    old = _body(st)   # bloom-now can run every 30 s: write the file only when something changed
    s = st["samples"]
    if not dry and (not s or not 0 <= now - s[-1][0] < SAMPLE_GAP_S):
        got = read()
        if got:
            s.append([now, got[0], got[1]])
    st["samples"] = s = [r for r in s if now - r[0] <= KEEP_S]
    total, hours = written(s, now)
    gb = total / GB
    if not dry:
        mode, binary = _status(plist, now)
        paused = mode == "paused"
        at = st["last_action_at"]
        if binary:
            # Only "accepting" says someone resumed it: an agent restart, update or drain shows other modes and the pause comes back.
            if st["flag"] and mode == "accepting" and (at is None or now - at >= SETTLE_S):
                st["flag"] = False   # the pause rule below runs again when it is still over the limit
            if at is None or not 0 <= now - at < ACTION_GAP_S:
                verb = "pause" if gb >= PAUSE_GB and not paused else "resume" if st["flag"] and paused and gb <= RESUME_GB else None
                if verb:
                    if verb == "pause":   # recorded first: a pause that fails, times out or outlives this run may still take effect
                        st["flag"], st["last_action_at"] = True, now
                        _save(path, _body(st))
                    err = _command(run, binary, verb)
                    st["last_action"], st["last_action_at"], st["error"] = (verb, now, None) if err is None else ("error", now, err)
                    if err is None:
                        st["flag"] = verb == "pause"
        if _body(st) != old:
            _save(path, _body(st))
    part = {"on": True, "gb_24h": round(gb, 1), "window_h": round(hours, 1), "paused_by_guard": st["flag"],
            "pause_gb": PAUSE_GB, "resume_gb": RESUME_GB}
    if st["last_action"]:
        part["last_action"], part["last_action_at"] = st["last_action"], P.utc_iso(st["last_action_at"])
    return part


def safe_step(home, client_dir, dry=False):
    """step() that never raises: a failure is logged (type name only) and gives no part."""
    try:
        return step(home, client_dir, dry=dry)
    except Exception as e:  # noqa: BLE001 - the guard must never stop bloom-now
        print("bloom-now: sandbox guard skipped (%s)" % type(e).__name__, file=sys.stderr)
        return None
