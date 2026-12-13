"""Control-panel actions, Mac side (stdlib only). Off unless control.json says {"remote_actions": true} (the installer writes it
with --remote-actions).

The owner queues an action on the ledger; the ledger puts it in the reply to this Mac's status post ({"action": {"id", "name",
"arg"}}). This module remembers it and, on the next run, runs it only if the name and number pass the table in
lib/bloom_actions.py (the reply is never trusted): one argv list per step, never a shell string, 60 s timeout each, no stdin.
The two bloomgauge-* actions run no command: they ask BloomGauge's own agent tool (bloom_gauge.py) to turn its Manager on or off.
It never runs anything that is not in that table, never edits a file of Darkbloom's and never listens on a port.

Guards: remote_actions is on in control.json; an action restarts Darkbloom (restart, cache-limit) at most once per hour,
counted together with auto-restore (the history is `restore.restarts` in ledger-control.json); an action older than 10 minutes
when it comes up is dropped; each id runs once. The next status post carries {"id", "name", "outcome", "at", "seconds"}
where outcome is ok, failed, rejected or skipped:<guard>. Command output is never kept or sent.
State lives in <home>/ledger-control.json under "remote". Config is control.json next to the client."""
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import bloom_actions as AC
import bloom_control as C
import bloom_gauge as G
import bloom_power_lib as P
import bloom_restore as R
import bloom_sandbox_watch as W

CONFIG_NAME = "control.json"
OWNER = "bl-action"                      # the maintenance marker's owner while an action restarts Darkbloom


def enabled(client_dir):
    """True only when control.json next to the client says {"remote_actions": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("remote_actions") is True


def _ra(st):
    ra = st.get("remote")
    ra = ra if isinstance(ra, dict) else {}
    ra["pending"] = ra["pending"] if isinstance(ra.get("pending"), dict) else None
    ra["last"] = ra["last"] if isinstance(ra.get("last"), dict) else None
    return ra


def clean_action(a, now):
    """The reply's action kept as {"id", "name", "arg", "at"} when it has a well-formed id; the name and number are checked
    again when it runs (an invalid one is reported as rejected). None when there is no usable action."""
    if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not AC.ID_RE.match(a["id"]):
        return None
    name, arg = a.get("name"), a.get("arg")
    return {"id": a["id"], "name": name[:40] if isinstance(name, str) else "",
            "arg": arg if isinstance(arg, int) and not isinstance(arg, bool) else None, "at": now}


def remember(home, action, now=None):
    """Store (or clear, when the ledger sent none) the action for the next run."""
    now = time.time() if now is None else now
    st = C._load(home)
    ra = _ra(st)
    new = clean_action(action, now)
    old = ra["pending"]
    if new is None and old is not None:
        ra["pending"] = None
    elif new is not None and (old is None or old.get("id") != new["id"]):
        ra["pending"] = new
    else:
        return
    st["remote"] = ra
    C._save(home, st)


def _stamp(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def _outcome(home, st, now, p, run, binary, sandbox_bin, plist, client_dir=None, gauge=None):
    """ok, failed, rejected or skipped:<guard> for one pending action (it may run commands)."""
    steps = AC.build(p.get("name"), p.get("arg"))
    if steps is None:
        return "rejected"
    if p["name"] in AC.AUTOPILOT_OWNED and C.enrolled(home):
        return "skipped:autopilot"
    mode = AC.ACTIONS[p["name"]]["gauge"]
    if mode:     # BloomGauge's Manager, through its own agent tool: no command is run
        return G.apply(mode, client_dir, home, now, gauge)
    rs = R._rs(st)
    if AC.ACTIONS[p["name"]]["restart"] and any(now - t < R.RESTART_GAP_S for t in rs["restarts"]):
        return "skipped:restart-limit"
    bins = {AC.DB: binary or C.darkbloom_bin()}
    if any(tool == AC.SB for tool, _ in steps):
        bins[AC.SB] = sandbox_bin or R.sandbox_binary(plist)
    for tool, _ in steps:
        if not bins.get(tool):
            return "skipped:no-binary" if tool == AC.DB else "skipped:sandbox-not-found"
    mark = None
    if AC.ACTIONS[p["name"]]["restart"]:
        mark = SimpleNamespace(marker=Path(home) / W.MARKER_NAME)
        if not W.claim_marker(mark, W.RESTART_MARKER_S, "remote action restart", OWNER, now):
            return "skipped:hold"        # another owner holds the marker (or its lock is unusable): restart nothing
    out = "failed"
    try:
        out = _run_steps(home, st, rs, now, steps, bins, run)
        return out
    finally:
        if mark is not None:
            if out == "ok":      # a restarted provider is still settling: a short hold, not a gap
                W.claim_marker(mark, R.SETTLE_MARKER_S, "remote action settling", OWNER, time.time(), shrink=True)
            else:
                W.clear_marker(mark, OWNER)


def _run_steps(home, st, rs, now, steps, bins, run):
    for tool, argv in steps:
        if argv == ["restart"]:      # counted before it runs, so a restart that fails still uses up the hour
            rs["restarts"] = [t for t in rs["restarts"] if now - t < 24 * 3600] + [now]
            st["restore"] = rs
            C._save(home, st)
        try:
            rc, _ = run([bins[tool]] + argv, W.RESTART_TIMEOUT_S if argv == ["restart"] else AC.TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            rc = 1
        if rc != 0:
            return "failed"
    return "ok"


def step(home, client_dir, now=None, run=R._run_out, binary=None, sandbox_bin=None, plist=P.SANDBOX_PLIST, gauge=None):
    """Run the waiting action once, if every guard holds. Returns the `action` block for the status post (the last one run),
    or None when remote actions are off or nothing was ever run."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return None
    st = C._load(home)
    ra = _ra(st)
    p, last = ra["pending"], ra["last"]
    if p is None or not isinstance(p.get("id"), str) or not AC.ID_RE.match(p["id"]) or (last and last.get("id") == p["id"]):
        return last
    if not isinstance(p.get("at"), (int, float)) or not 0 <= now - p["at"] <= AC.EXPIRE_S:
        ra["pending"] = None             # too old (this Mac was asleep or off): the ledger has dropped it too
        st["remote"] = ra
        C._save(home, st)
        return last
    name = p["name"] if isinstance(p.get("name"), str) and p["name"] in AC.ACTIONS else ""
    ra["last"] = {"id": p["id"], "name": name, "outcome": "failed", "at": _stamp(now), "seconds": 0}   # so a crash cannot repeat it
    st["remote"] = ra
    C._save(home, st)
    t0 = time.time()
    out = _outcome(home, st, now, p, run, binary, sandbox_bin, plist, client_dir, gauge)
    ra["last"] = {"id": p["id"], "name": name, "outcome": out, "at": _stamp(now), "seconds": int(time.time() - t0)}
    ra["pending"] = None
    st["remote"] = ra
    C._save(home, st)
    return ra["last"]
