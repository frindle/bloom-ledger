"""Automatic model switching, Mac side (stdlib only). Off unless the installer was run with --auto-switch.

The ledger can put a target in the reply to a status post ({"id", "models", "why", "need_gb"}). This module remembers it
and, only when every guard passes, applies it with `darkbloom switch --model ...`. Nothing else: it never runs
`darkbloom start`, never passes --force, never edits provider.toml and never listens on a port.

Guards (all must hold):
  - the daemon state is fresh, no request is running or waiting, no model is loading
  - the target is on disk and fits in memory
  - at least MIN_GAP_S since the last switch (there is no daily cap)
  - BACKOFF_S since the last failed switch
State (switch history, remembered target) lives in <home>/ledger-control.json. Config is control.json next to the client.

This module only switches models. Putting pinned settings back is a separate opt-in (control.json "auto_restore",
bloom_restore.py); it shares this file's idle test and the switch history in ledger-control.json."""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

MIN_GAP_S = 30 * 60
BACKOFF_S = 60 * 60
DAY_S = 24 * 3600
FIT_FRACTION = 0.75           # the target must need no more than this share of the Mac's memory
SWITCH_TIMEOUT_S = 600
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}\Z")
STATE_NAME = "ledger-control.json"
CONFIG_NAME = "control.json"


def enabled(client_dir):
    """True only when control.json next to the client says {"auto_switch": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("auto_switch") is True


def _load(home):
    try:
        st = json.loads((Path(home) / STATE_NAME).read_text())
    except (OSError, ValueError):
        st = {}
    st = st if isinstance(st, dict) else {}
    st["switches"] = [x for x in st.get("switches", []) if isinstance(x, (int, float))]
    return st


def _save(home, st):
    p = Path(home) / STATE_NAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    os.replace(tmp, p)


def clean_target(t):
    """The target from a status reply, kept only if it is well formed; else None."""
    if not isinstance(t, dict) or not isinstance(t.get("id"), str):
        return None
    models = [m for m in t.get("models", []) if isinstance(m, str) and MODEL_RE.match(m)] if isinstance(t.get("models"), list) else []
    if not models or len(models) > 4:
        return None
    need = t.get("need_gb")
    need = float(need) if isinstance(need, (int, float)) and not isinstance(need, bool) and 0 < need < 1e5 else None
    return {"id": t["id"][:64], "models": models, "why": str(t.get("why") or "")[:200], "need_gb": need}


def remember_target(home, target):
    """Store (or clear, when the ledger sent none) the target for the next minute's check."""
    st = _load(home)
    t = clean_target(target)
    if t != st.get("target"):
        st["target"] = t
        _save(home, st)


def models_on_disk(home):
    """Model names found in <home>/models (one folder per model). Empty when the folder is missing."""
    try:
        return sorted(p.name for p in (Path(home) / "models").iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []


def idle(snap):
    """(ok, why): the daemon state is fresh, no request is running or waiting and no model is loading. bloom_restore uses it too."""
    dbk = snap.get("darkbloom") or {}
    if dbk.get("state_file") != "ok":
        return False, "Darkbloom state is not fresh"
    if dbk.get("load_transition_active") or dbk.get("state") == "loading":
        return False, "a model is loading"
    if dbk.get("inference_active") or any((m.get("running") or 0) + (m.get("waiting") or 0) > 0 for m in dbk.get("models") or []):
        return False, "requests in flight"
    return True, None


def check(now, snap, target, st, on_disk):
    """(ok, waiting_for): the first guard that does not hold, or (True, None)."""
    dbk, mem = snap.get("darkbloom") or {}, snap.get("memory") or {}
    ok, why = idle(snap)
    if not ok:
        return False, why
    if set(target["models"]) == set(dbk.get("serving") or []):
        return False, "already serving the target"
    missing = [m for m in target["models"] if m not in on_disk]
    if missing:
        return False, "model not on disk"
    total, need = mem.get("total_gb"), target.get("need_gb")
    if not total or not need:
        return False, "memory fit unknown"
    if need > total * FIT_FRACTION:
        return False, "does not fit in memory"
    fail = st.get("last_failed_at")
    if isinstance(fail, (int, float)) and now - fail < BACKOFF_S:
        return False, "backing off after a failed switch"
    sw = [t for t in st.get("switches", []) if now - t < DAY_S]
    if sw and now - max(sw) < MIN_GAP_S:
        return False, "less than 30 minutes since the last switch"
    return True, None


def darkbloom_bin():
    for p in (shutil.which("darkbloom"), os.path.expanduser("~/.darkbloom/bin/darkbloom")):
        if p and os.access(p, os.X_OK):
            return p
    return None


def switch_cmd(binary, models):
    """The one command this module ever runs."""
    cmd = [binary, "switch"]
    for m in models:
        cmd += ["--model", m]
    return cmd


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=SWITCH_TIMEOUT_S, stdin=subprocess.DEVNULL)
    return r.returncode


def step(home, client_dir, snap, now=None, run=_run, binary=None, on_disk=None):
    """Run the guards once and, if they pass, switch. Returns the `control` block for the status post."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return {"enabled": False, "state": "off"}
    st = _load(home)
    disk = models_on_disk(home) if on_disk is None else on_disk
    target = clean_target(st.get("target"))
    last = st.get("last")
    out = {"enabled": True, "state": "idle", "waiting_for": None, "target": target["models"] if target else [],
           "last": last if isinstance(last, dict) else None, "on_disk": disk[:16],
           "slots": len((snap.get("darkbloom") or {}).get("slots") or [])}
    if target is None:
        return out
    ok, why = check(now, snap, target, st, disk)
    if not ok:
        out["state"] = "blocked" if why in ("model not on disk", "does not fit in memory", "memory fit unknown",
                                           "backing off after a failed switch") else "waiting"
        out["waiting_for"] = why
        return out
    binary = binary or darkbloom_bin()
    if not binary:
        out["state"], out["waiting_for"] = "blocked", "darkbloom command not found"
        return out
    t0 = time.time()
    try:
        rc = run(switch_cmd(binary, target["models"]))
    except (OSError, subprocess.SubprocessError):
        rc = 1
    done = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "models": target["models"],
            "seconds": int(time.time() - t0)}
    if rc == 0:
        st["switches"] = [t for t in st["switches"] if now - t < DAY_S] + [now]
        st["last_failed_at"] = None
        done["outcome"] = "switched"
        out["state"] = "switching"
    else:
        st["last_failed_at"] = now
        done["outcome"] = "failed"
        out["state"], out["waiting_for"] = "blocked", "the last switch failed"
    st["last"] = out["last"] = done
    st["target"] = None if rc == 0 else st.get("target")
    _save(home, st)
    return out
