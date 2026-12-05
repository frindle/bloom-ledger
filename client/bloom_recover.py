"""Automatic recovery of a stalled or stopped Darkbloom provider, Mac side (stdlib only). Off unless control.json says
{"auto_recover": true} (the installer writes it with --auto-recover).

Once a Mac is enrolled in Darkbloom Autopilot, a plain provider restart is the one thing nobody else does for it. This module
looks at the provider's own state file once a minute and, only when a guard-free condition has held long enough, runs one plain
`darkbloom restart` (an argv list with a timeout; never `start`, never --force, never --model).

When it may act, by Autopilot phase (daemon-state.json autopilot_phase):
  active, paused             always
  waiting, shadow            only on a Mac where BloomGauge is not installed (BloomGauge restarts a stalled provider itself in
                             those two phases and holds back in the other two, so the ledger takes over exactly where it stops)
  transitioning, recovering  never (an Autopilot operation or its settling is under way)
  off, anything else         never (not enrolled, or a phase this client does not know)
What it treats as broken, each held HOLD_S (5 min; BloomGauge's first stall step waits the same 5 min of silence) with no guard
in the way during all of it:
  not-running   the provider process is gone but its LaunchAgent is loaded and enabled. `darkbloom stop` disables the agent: that
                is the owner's choice and is never undone
  stalled       daemon-state.json has not been written for STATE_STALE_S (2 min) while the process is alive
  disconnected  the process is alive and writing but reports no coordinator connection (not within START_GRACE_S of its start,
                not while a model is loading)
BloomGauge's own stall signal (work stops while the model's network demand holds) needs the coordinator's demand counters, which
a Mac does not have, so it is not used here.
Never, whatever the condition: an Autopilot, update, restart or switch command running; Darkbloom's update lock held; a drain under
way; any hold marker (the Sandbox healer's, ours, anyone's); a restart within RECENT_RESTART_S (any module's, from the shared
`restore.restarts` history).
Ladder, no hard cap: the first restart once the condition has held, then at least 15, 30 and 60 min (then 60 again) between tries
while it stays broken. A try whose condition holds again afterwards counts as failed; two failed tries raise an alert on the ledger
(`provider-recover-failed`). From the second failed try the state stays "failing" (whatever the guards or the ladder wait say)
until the provider is healthy again, so one outage is one alert, never a flapping one. A marker lock that can never be taken
counts as a failed try like a failed restart. The ladder starts over once the provider has been healthy for HEALTHY_RESET_S.
A restart in flight writes the maintenance marker (owner bl-recover) that the Sandbox healer and auto-restore wait on, and leaves a
short tail marker when it ends. Every restart is added to `restore.restarts`, shared with auto-restore and the remote actions.
State is `recover` in <home>/ledger-control.json. The status post carries counts, enums and timestamps only. Its fixed enums:
  state        idle, healthy, watching, waiting, blocked, stopped, restarted, failing
  phase        active, paused, waiting, shadow, transitioning, recovering, off, unknown (any other value in the state file)
  condition    not-running, stalled, disconnected
  waiting_for  no-state, no-autopilot, owner-stop, not-loaded, bloomgauge, phase, autopilot-transitioning, autopilot-recovering,
               hold, own-hold, draining, recent-restart, update-lock, operation, ladder, no-binary, dry-run, marker-lock, agent-unknown"""
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import bloom_control as C
import bloom_now as N
import bloom_restore as R
import bloom_sandbox_watch as W

CONFIG_NAME = "control.json"
OWNER = "bl-recover"
PROVIDER_JOB = "io.darkbloom.provider"
HOLD_S = 300                       # a condition must hold this long
STATE_STALE_S = N.STATE_STALE_S    # daemon-state.json older than this is not being written
START_GRACE_S = 600                # a provider younger than this may still be connecting
RECENT_RESTART_S = 600             # after any restart, give the provider this long before judging it
LADDER_S = (15 * 60, 30 * 60, 60 * 60)   # minimum time from a try to the next one; the last step repeats
HEALTHY_RESET_S = 30 * 60
ALERT_AFTER = 2                    # failed tries before the ledger is told
RESTART_TIMEOUT_S = W.RESTART_TIMEOUT_S   # shared with auto-restore
MARKER_S = W.RESTART_MARKER_S
TAIL_MARKER_S = 180
PS_TIMEOUT_S = 5

ACT_ALWAYS = ("active", "paused")
ACT_WITHOUT_GAUGE = ("waiting", "shadow")
NEVER_PHASES = ("transitioning", "recovering")
CONDITIONS = ("not-running", "stalled", "disconnected")
PHASES = ACT_ALWAYS + ACT_WITHOUT_GAUGE + NEVER_PHASES + ("off", "unknown")
OPS_PATTERN = r"[d]arkbloom (autopilot|update|restart|switch|stop|start)( |$)"
GAUGE_APP_GLOBS = ("/Applications", "~/Applications")


def enabled(client_dir):
    """True only when control.json next to the client says {"auto_recover": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("auto_recover") is True


def _stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _rc(st):
    rc = st.get("recover")
    rc = rc if isinstance(rc, dict) else {}
    since = rc.get("since")
    rc["since"] = {k: v for k, v in since.items() if k in CONDITIONS and isinstance(v, (int, float))} if isinstance(since, dict) else {}
    for k in ("tries", "failed", "judged"):
        v = rc.get(k)
        rc[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    for k in ("last_try", "healthy_since"):
        rc[k] = rc[k] if isinstance(rc.get(k), (int, float)) and not isinstance(rc.get(k), bool) else None
    rc["last"] = rc["last"] if isinstance(rc.get("last"), dict) else None
    return rc


# ---- reading the Mac (every one of these is replaceable in a test) ----

def observe(home, now):
    """What daemon-state.json says about the provider, or None when it is missing or unreadable."""
    try:
        d = json.loads((Path(home) / "daemon-state.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    written = N._num(d.get("written_at"), 1, 1e11)
    started = N._epoch(d.get("started_at"))
    pid = d.get("pid")
    cc = d.get("coordinator_connection") if isinstance(d.get("coordinator_connection"), dict) else {}
    life = d.get("lifecycle") if isinstance(d.get("lifecycle"), dict) else {}
    outcome = life.get("outcome") if isinstance(life.get("outcome"), str) else ""
    return {"phase": d.get("autopilot_phase") if isinstance(d.get("autopilot_phase"), str) else None,
            "age": None if written is None else max(0.0, now - written),
            "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 else None,
            "uptime": None if started is None else max(0.0, now - started),
            "connected": cc.get("connected") if isinstance(cc.get("connected"), bool) else None,
            "loading": d.get("load_transition_active") is True,
            "draining": "drain" in outcome.lower() or "stopp" in outcome.lower()}


def proc_alive(pid, run=R._run_out):
    """True when `pid` is a live Darkbloom process (the number alone could belong to something else by now)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, ValueError, OverflowError):
        return False
    try:
        rc, out = run(["/bin/ps", "-p", str(pid), "-o", "command="], PS_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return True
    if rc != 0:
        return False
    return "darkbloom" in out.lower()


def launch_agent(run=R._run_out):
    """(loaded, enabled) for the provider LaunchAgent in this user's GUI domain. A job `darkbloom stop` disabled is not enabled.
    enabled is None when launchctl errored or timed out (the owner's intent is unknown)."""
    dom = "gui/%d" % os.getuid()
    try:
        rc, _ = run(["launchctl", "print", "%s/%s" % (dom, PROVIDER_JOB)], 10)
        loaded = rc == 0
        rc2, out = run(["launchctl", "print-disabled", dom], 10)
    except (OSError, subprocess.SubprocessError):
        return None, None                # launchctl failed or timed out: unknown, not "stopped by the owner"
    if rc2 != 0:
        return loaded, None
    on = True
    head = '"%s" =>' % PROVIDER_JOB
    for line in out.splitlines():
        line = line.strip()
        if line.startswith(head) and line[len(head):].strip().strip(",").strip().lower() in ("disabled", "true"):
            on = False
    return loaded, on


def ops_running(run=R._run_out, own_pid=None):
    """True while an Autopilot, update, restart, switch, stop or start command of Darkbloom's is running (so a plain restart would
    collide or undo the owner). The provider itself runs as `darkbloom start --foreground ...`, so pgrep's matches are filtered
    here: a `start --foreground` command line and the provider's own pid (`own_pid`) are not an operation. Cannot tell (pgrep
    fails, or prints a match this cannot read): True, do not act."""
    try:
        rc, out = run(["/usr/bin/pgrep", "-fl", OPS_PATTERN], 5)
    except (OSError, subprocess.SubprocessError):
        return True
    if rc != 0:
        return False if rc == 1 else True       # 1 is pgrep's "nothing matched"; anything else is an error
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return True
    for ln in lines:
        pid, _, cmd = ln.partition(" ")
        if own_pid is not None and pid == str(own_pid):
            continue
        if pid.isdigit() and re.search(r" start --foreground( |$)", " " + cmd.strip()):
            continue
        return True
    return False


def update_lock_held(home):
    """True while another process holds Darkbloom's update lock (<home>/recovery/update.lock). Looks, never creates or waits."""
    p = Path(home) / "recovery" / "update.lock"
    try:
        fd = os.open(str(p), os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            return True
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def gauge_installed(snap, apps=GAUGE_APP_GLOBS):
    """True when BloomGauge is on this Mac: running, answering, or an app bundle in /Applications or ~/Applications."""
    host = snap.get("host") if isinstance(snap.get("host"), dict) else {}
    if host.get("bloomgauge") is True or host.get("bloomgauge_auto") is True:
        return True
    for base in apps:
        try:
            if any(Path(os.path.expanduser(base)).glob("BloomGauge*.app")):
                return True
        except OSError:
            continue
    return False


def _marker(home):
    return SimpleNamespace(marker=Path(home) / W.MARKER_NAME)


# ---- the decision ----

def phase_allows(phase, gauge):
    """(ok, why): whether this Autopilot phase lets the ledger restart the provider on this Mac."""
    if phase in ACT_ALWAYS:
        return True, None
    if phase in ACT_WITHOUT_GAUGE:
        return (False, "bloomgauge") if gauge else (True, None)
    if phase in NEVER_PHASES:
        return False, "autopilot-" + phase
    return False, "phase"


def condition(obs, alive):
    """The broken state the provider is in right now, or None. 'not-running' still needs the LaunchAgent check."""
    if obs["pid"] is None or not alive(obs["pid"]):
        return "not-running"
    age = obs["age"]
    if age is not None and age > STATE_STALE_S:
        return "stalled"
    if obs["loading"] or (obs["uptime"] is not None and obs["uptime"] < START_GRACE_S):
        return None
    if obs["connected"] is False:
        return "disconnected"
    return None


def _wait_s(tries):
    return LADDER_S[min(max(tries, 1), len(LADDER_S)) - 1]


def _block(rc, now, state, phase=None, cond=None, why=None, held=None, enabled_=True):
    nxt = None
    if rc["tries"] and rc["last_try"] is not None:
        nxt = _stamp(rc["last_try"] + _wait_s(rc["tries"]))
    if rc["failed"] >= ALERT_AFTER and state in ("watching", "waiting", "blocked", "restarted", "idle") and cond is not None:
        state = "failing"                # one outage, one stable alert: it clears only when the provider is healthy again
    if phase is not None and phase not in PHASES:
        phase = "unknown"
    out = {"enabled": enabled_, "state": state, "tries": rc["tries"], "failed_tries": rc["failed"]}
    for k, v in (("phase", phase), ("condition", cond), ("waiting_for", why), ("held_s", held), ("next_at", nxt)):
        if v is not None:
            out[k] = v
    if rc.get("last"):
        out["last"] = dict(rc["last"])
    return out


def step(home, client_dir, snap, now=None, run=R._run_out, binary=None, dry=False, read=None, alive=None, agent=None,
         ops=None, lock=None, gauge=None):
    """Look once; restart at most once. Returns the `recover` block for the status post, or None when auto-recover is off.
    `dry` (bloom-now.py --print): report what would happen, run nothing and write nothing. The keyword arguments replace the
    readings of the real Mac in a test."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return None
    st = C._load(home)
    rc = _rc(st)

    def save():
        if not dry:
            st["recover"] = rc
            C._save(home, st)

    obs = (read or observe)(home, now)
    if obs is None or obs["phase"] in (None, "off"):
        rc["since"] = {}
        save()
        return _block(rc, now, "idle", obs["phase"] if obs else None, why="no-autopilot" if obs else "no-state")
    phase = obs["phase"]
    alive_fn = alive or (lambda pid: proc_alive(pid, run))
    cond = condition(obs, alive_fn)
    if cond is None:
        rc["since"] = {}
        ok_now = obs["connected"] is True and not obs["loading"] and (obs["age"] is None or obs["age"] <= STATE_STALE_S)
        if ok_now:
            rc["healthy_since"] = rc["healthy_since"] if rc["healthy_since"] is not None else now
            if rc["tries"] and now - rc["healthy_since"] >= HEALTHY_RESET_S:
                rc["tries"] = rc["failed"] = rc["judged"] = 0
                rc["last_try"] = None
        else:
            rc["healthy_since"] = None
        save()
        if not ok_now and rc["failed"] >= ALERT_AFTER:      # a provider just restarted and not yet connected: still the same outage
            return _block(rc, now, "failing", phase)
        return _block(rc, now, "healthy" if ok_now else "idle", phase)
    rc["healthy_since"] = None
    loaded, on = (agent or (lambda: launch_agent(run)))()      # the owner's intent, whatever is wrong with the provider
    if on is None:                                             # launchctl failed: unknown is not an owner stop, and not a reason to act
        rc["since"] = {}
        save()
        return _block(rc, now, "blocked", phase, cond, "agent-unknown")
    if not on or (cond == "not-running" and not loaded):       # `darkbloom stop` disabled the agent, or it is not installed
        rc["since"] = {}
        save()
        return _block(rc, now, "stopped", phase, cond, "owner-stop" if not on else "not-loaded")
    why = None
    ok, why = phase_allows(phase, (gauge or (lambda: gauge_installed(snap)))())
    if ok:
        marker = W.read_marker(_marker(home), now)
        restarts = R._rs(st)["restarts"]
        if marker:
            why = "own-hold" if marker.get("owner") == OWNER else "hold"
        elif obs["draining"]:
            why = "draining"
        elif any(0 <= now - t < RECENT_RESTART_S for t in restarts):
            why = "recent-restart"
        elif (lock or (lambda: update_lock_held(home)))():
            why = "update-lock"
        elif (ops or (lambda: ops_running(run, obs["pid"])))():
            why = "operation"
    if why:                              # a guard in the way: the condition must hold again from the start afterwards
        rc["since"] = {}
        save()
        return _block(rc, now, "blocked", phase, cond, why)
    since = rc["since"].setdefault(cond, now)
    rc["since"] = {cond: since}
    held = int(now - since)
    if held < HOLD_S:
        save()
        return _block(rc, now, "watching", phase, cond, held=held)
    if rc["tries"] > rc["judged"]:       # the condition is back after our last restart: that try did not fix it
        rc["failed"] += 1
        rc["judged"] = rc["tries"]
    if rc["tries"] and rc["last_try"] is not None and now < rc["last_try"] + _wait_s(rc["tries"]):
        save()
        return _block(rc, now, "failing" if rc["failed"] >= ALERT_AFTER else "waiting", phase, cond, "ladder", held)
    bin_ = binary or C.darkbloom_bin()
    if not bin_:
        save()
        return _block(rc, now, "blocked", phase, cond, "no-binary", held)
    if dry:
        return _block(rc, now, "waiting", phase, cond, "dry-run", held)
    # the marker is claimed first, in one locked step: another owner's hold means no restart from us
    if not W.claim_marker(_marker(home), MARKER_S, "provider recovery", OWNER, now):
        rc["since"] = {}
        if W.read_marker(_marker(home), now):
            save()
            return _block(rc, now, "blocked", phase, cond, "hold", held)
        # no live hold, yet the claim failed: the lock file cannot be opened or written. That is a failed try, so a Mac whose
        # lock never works reaches "failing" (and the ledger's alert) instead of waiting for a hold that is not there
        rc["tries"] += 1
        rc["last_try"] = now
        rc["failed"] += 1
        rc["judged"] = rc["tries"]
        save()
        return _block(rc, now, "blocked", phase, cond, "marker-lock", held)
    # a restart: counted (and the Sandbox healer told to wait) before it runs, so a restart that fails still counts
    rs = R._rs(st)
    rs["restarts"] = [t for t in rs["restarts"] if now - t < 24 * 3600] + [now]
    st["restore"] = rs
    rc["tries"] += 1
    rc["last_try"] = now
    rc["since"] = {}
    st["recover"] = rc
    C._save(home, st)
    t0 = time.time()
    try:
        code, _ = run([bin_] + ["restart"], RESTART_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        code = 1
    okr = code == 0
    if not okr:
        rc["failed"] += 1
        rc["judged"] = rc["tries"]
    rc["last"] = {"at": _stamp(now), "outcome": "ok" if okr else "failed", "condition": cond, "seconds": int(time.time() - t0)}
    W.claim_marker(_marker(home), TAIL_MARKER_S, "provider recovery settling", OWNER, time.time(), shrink=True)   # one locked step, no gap
    st["recover"] = rc
    C._save(home, st)
    return _block(rc, now, "failing" if rc["failed"] >= ALERT_AFTER else "restarted", phase, cond, held=held)
