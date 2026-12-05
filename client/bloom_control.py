"""Automatic model switching, Mac side (stdlib only). Off unless the installer was run with --auto-switch.

The ledger can put a target in the reply to a status post ({"id", "models", "why", "need_gb"}). This module remembers it
and, only when every guard passes, applies it with `darkbloom switch --model ...`. Nothing else: it never runs
`darkbloom start`, never passes --force, never edits provider.toml and never listens on a port.

Guards (all must hold):
  - the daemon state is fresh, no request is running or waiting, no model is loading
  - the Mac serves at most one model (`darkbloom switch` replaces everything it serves, and the target is one model)
  - Darkbloom's own autopilot is off or paused, and BloomGauge's Manager is known to be off: its automatic mode says
    "off", or nothing is listening on BloomGauge's port. No clear answer counts as on (two programs never switch one Mac)
  - the target is on disk and fits in memory
  - at least MIN_GAP_S since the last switch (there is no daily cap)
  - BACKOFF_S since the last failed switch
Building a status snapshot takes a while, so once the guards pass they are run a second time on a fresh reading (the
state file, BloomGauge's answer and a new `darkbloom models list`) immediately before the switch command.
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


def models_on_disk(home, snap=None):
    """Model names on this Mac's disk: what `darkbloom models list` reported in this snapshot (bloom_now.local_models_part),
    else the folders in <home>/models (older Darkbloom). Empty when neither is there."""
    rows = (snap or {}).get("local_models") if isinstance(snap, dict) else None
    listed = sorted(r["model"] for r in rows or [] if isinstance(r, dict) and isinstance(r.get("model"), str))
    if listed:
        return listed
    try:
        return sorted(p.name for p in (Path(home) / "models").iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []


# keep these reasons and the three tests below in step with ingest/bloom_advice.py (the tests compare the two)
OTHER_MANAGER = "BloomGauge is choosing this Mac's model"
MANAGER_UNKNOWN = "BloomGauge did not say whether it is choosing"
SEVERAL = "serving more than one model"
AUTOPILOT = "Darkbloom autopilot on"
RECHECK_FAILED = "could not re-check this Mac"
DRY = "print only, nothing is switched"
BLOCKING = ("model not on disk", "does not fit in memory", "memory fit unknown", "backing off after a failed switch",
            OTHER_MANAGER, MANAGER_UNKNOWN, SEVERAL, AUTOPILOT)   # the rest are a wait: they clear on their own


def other_manager(snap):
    """Why BloomGauge rules a switch out, or None. Only a clear "Manager off" (host.bloomgauge_auto is False: it said
    "off", or nothing is listening on its port) lets one through; "on" and no clear answer both stop it."""
    auto = (snap.get("host") or {}).get("bloomgauge_auto")
    if auto is False:
        return None
    return OTHER_MANAGER if auto is True else MANAGER_UNKNOWN


def serving(snap):
    """The models this Mac serves now: Darkbloom's serving selection, else what it advertises."""
    dbk = snap.get("darkbloom") or {}
    for key in ("serving", "advertised"):
        got = [m for m in dbk.get(key) or [] if isinstance(m, str)] if isinstance(dbk.get(key), list) else []
        if got:
            return got
    return []


def autopilot_on(snap):
    """True when Darkbloom's own autopilot is choosing this Mac's models: enabled and not paused, by provider.toml
    (settings.provider) or by the daemon's state (darkbloom.autopilot). Either one saying so is enough."""
    prov = (snap.get("settings") or {}).get("provider") or {}
    live = (snap.get("darkbloom") or {}).get("autopilot") or {}
    said = ((prov.get("backend.model_autopilot.enabled"), prov.get("backend.model_autopilot.paused")),
            (live.get("enabled"), live.get("paused")))
    return any(on is True and paused is not True for on, paused in said)


def enrolled(home, snap=None):
    """True when this Mac is enrolled in Darkbloom Autopilot (any phase but off, paused included), by the daemon state file or
    the status snapshot. Used by the guards that keep the ledger from fighting Autopilot."""
    live = ((snap or {}).get("darkbloom") or {}).get("autopilot") or {}
    prov = ((snap or {}).get("settings") or {}).get("provider") or {}
    if live.get("enabled") is True or prov.get("backend.model_autopilot.enabled") is True:
        return True
    try:
        d = json.loads((Path(home) / "daemon-state.json").read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict):
        return False
    ap = d.get("autopilot_state") if isinstance(d.get("autopilot_state"), dict) else {}
    ph = d.get("autopilot_phase")
    return ap.get("enabled") is True or (isinstance(ph, str) and ph not in ("", "off"))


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
    if len(set(serving(snap))) > 1:
        return False, SEVERAL
    if autopilot_on(snap):
        return False, AUTOPILOT
    gauge = other_manager(snap)
    if gauge:
        return False, gauge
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


def fresh(home, snap):
    """The snapshot with what a switch depends on read again now: the models on disk (a new `darkbloom models list`, not
    the kept copy), BloomGauge's answer and, last because it changes fastest, Darkbloom's state file."""
    import bloom_now as N   # here, not at the top: only a real switch needs it
    out = dict(snap)
    out["local_models"] = N.local_models_part(home, time.time(), serving=serving(snap), fresh=True)
    out["host"] = dict(snap.get("host") or {}, bloomgauge_auto=N.gauge_auto())
    out["darkbloom"], out["memory"] = N.darkbloom_part(home, time.time())
    return out


def step(home, client_dir, snap, now=None, run=_run, binary=None, on_disk=None, recheck=None, dry=False):
    """Run the guards and, if they pass twice (on `snap`, then on a fresh reading right before the command), switch.
    Returns the `control` block for the status post. `recheck`: a callable returning the fresh reading; by default
    fresh() on a real run, and `snap` again when a test passes its own `run`. `dry`: report what would happen and run
    nothing (bloom-now.py --print)."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return {"enabled": False, "state": "off"}
    st = _load(home)
    disk = models_on_disk(home, snap) if on_disk is None else on_disk
    target = clean_target(st.get("target"))
    last = st.get("last")
    out = {"enabled": True, "state": "idle", "waiting_for": None, "target": target["models"] if target else [],
           "last": last if isinstance(last, dict) else None, "on_disk": disk[:16],
           "slots": len((snap.get("darkbloom") or {}).get("slots") or [])}
    if target is None:
        return out
    ok, why = check(now, snap, target, st, disk)
    if not ok:
        out["state"], out["waiting_for"] = "blocked" if why in BLOCKING else "waiting", why
        return out
    binary = binary or darkbloom_bin()
    if not binary:
        out["state"], out["waiting_for"] = "blocked", "darkbloom command not found"
        return out
    if dry:
        out["state"], out["waiting_for"] = "waiting", DRY
        return out
    if recheck is None:   # the real reading only on a real run; a test's stand-in `run` reads no file and opens no socket
        recheck = (lambda: fresh(home, snap)) if run is _run else (lambda: snap)
    try:   # the snapshot is seconds to a minute old by now: every guard again, on what is true this instant
        again = recheck()
        ok, why = check(now, again, target, st, models_on_disk(home, again) if on_disk is None else on_disk)
    except Exception:  # noqa: BLE001 - not being able to look again is a reason not to switch
        ok, why = False, RECHECK_FAILED
    if not ok:
        out["state"], out["waiting_for"] = "blocked" if why in BLOCKING else "waiting", why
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
