"""Automatic restore of pinned settings, Mac side (stdlib only). Off unless control.json says {"auto_restore": true}
(the installer writes it with --auto-restore).

The ledger can put a list of drifted pinned settings in the reply to a status post ({"restore": [{"key", "expected"}]}).
This module remembers it and, only when every guard passes, puts each setting back with the one Darkbloom CLI command the
table in bloom_restorable.py names for it (an argv list, never a shell string, with timeouts). It never runs anything that
is not in that table, never edits provider.toml or a Sandbox file, and never listens on a port.

Guards (all must hold):
  - auto_restore is on in control.json
  - the key is in the table and its value passes the table's check here too (the reply is never trusted)
  - for a key that needs a restart: the daemon is idle (the same test bloom_control uses) and no Sandbox job is running
    (sandbox.jobs_running is 0, or the add-on is absent), and at most one provider restart per hour
  - at most one attempt per key per 6 h, and 1 h of back-off for every key after a failed attempt
  - not within 30 min of a model switch made by bloom_control (its history is in the same state file)
  - Sandbox direct-egress rows only when `darkbloom-sandbox` with no arguments prints a usage text that mentions direct-egress
State lives in <home>/ledger-control.json under "restore", shared with bloom_control. Config is control.json next to the client."""
import json
import os
import plistlib
import shlex
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import bloom_control as C
import bloom_power_lib as P
import bloom_restorable as RB
import bloom_sandbox_watch as W

KEY_GAP_S = 6 * 3600           # one attempt per key
BACKOFF_S = 3600               # after a failed attempt, for every key
RESTART_GAP_S = 3600           # one provider restart per hour
OLD_RETRY_S = 6 * 3600         # a Sandbox without direct-egress is asked again after this
USAGE_KEEP_S = 3600            # a Sandbox that has it is asked again after this
STATUS_KEEP_S = 600            # `direct-egress status --json` is read at most this often
CMD_TIMEOUT_S = 60
SANDBOX_TIMEOUT_S = 30
RESTART_TIMEOUT_S = W.RESTART_TIMEOUT_S      # shared with auto-recover
OWNER = "bl-restore"
SETTLE_MARKER_S = 180          # after a successful restart the hold shrinks to this (recover uses the same)
PROBE_TIMEOUT_S = 5
MAX_ITEMS = 16
SANDBOX_REL = "app/DarkbloomSandbox.app/Contents/MacOS/darkbloom-sandbox"
CONFIG_NAME = "control.json"


def enabled(client_dir):
    """True only when control.json next to the client says {"auto_restore": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("auto_restore") is True


def _rs(st):
    rs = st.get("restore")
    rs = rs if isinstance(rs, dict) else {}
    for k in ("keys", "probe", "egress"):
        rs[k] = rs[k] if isinstance(rs.get(k), dict) else {}
    rs["restarts"] = [x for x in rs.get("restarts", []) if isinstance(x, (int, float))]
    return rs


def clean_items(items):
    """The reply's list kept only for table keys whose value passes the table's check; else dropped."""
    out = []
    for it in items[:MAX_ITEMS] if isinstance(items, list) else []:
        if isinstance(it, dict) and isinstance(it.get("key"), str) and RB.valid(it["key"], it.get("expected")):
            out.append({"key": it["key"], "expected": it["expected"]})
    return out


def remember_target(home, items):
    """Store (or clear, when the ledger sent none) the list for the next minute's check."""
    st = C._load(home)
    rs = _rs(st)
    clean = clean_items(items)
    if clean != rs.get("target", []):
        rs["target"] = clean
        st["restore"] = rs
        C._save(home, st)


def _same(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b


def _already(snap, items):
    """Items of a table row whose values this Mac already reports as wanted are dropped (fixed since the reply). A row that
    sets several keys together (the egress caps) is kept whole while any one of its keys still differs, so it can be built."""
    cur = snap.get("settings") if isinstance(snap.get("settings"), dict) else {}
    differs = set()
    for it in items:
        a = RB.RESTORABLE[it["key"]]
        have = cur.get(a["scope"]) if isinstance(cur.get(a["scope"]), dict) else {}
        if not (it["key"] in have and _same(have[it["key"]], it["expected"])):
            differs.add(a["id"])
    return [it for it in items if RB.RESTORABLE[it["key"]]["id"] in differs]


# ---- the Sandbox command line tool (usage check and read-only status) ----

def sandbox_binary(plist=P.SANDBOX_PLIST):
    """<add-on root>/app/DarkbloomSandbox.app/Contents/MacOS/darkbloom-sandbox, with the root taken from the Sandbox
    LaunchAgent plist's ProgramArguments (the same plist the status.json lookup reads). None when it is not found or not
    executable."""
    marker = "/app/DarkbloomSandbox.app"
    try:
        with open(os.path.expanduser(plist), "rb") as fh:
            args = [a for a in (plistlib.load(fh).get("ProgramArguments") or []) if isinstance(a, str)]
    except Exception:  # noqa: BLE001 - no plist, no add-on
        return None
    seen = []
    for a in args:
        seen.append(a)
        if marker in a and (" " in a or "'" in a or '"' in a):
            try:
                seen += shlex.split(a)       # a `sh -c '...'` script names its paths inside quotes
            except ValueError:
                pass
    for a in seen:
        i = a.find(marker)
        if i > 0:
            root = os.path.expanduser(a[:i])
            cand = os.path.join(root, SANDBOX_REL)
            if os.path.isabs(cand) and os.access(cand, os.X_OK):
                return cand
    return None


def _run_out(cmd, timeout):
    """(exit code, stdout + stderr, capped). One argv list, no shell, no stdin."""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return r.returncode, ((r.stdout or "") + "\n" + (r.stderr or ""))[:65536]


def has_direct_egress(home, now, binary, run=_run_out):
    """True when `darkbloom-sandbox` with no arguments prints a usage text that mentions direct-egress. Cached: 6 h when it
    does not, 1 h when it does. False without running anything when there is no binary."""
    if not binary:
        return False
    st = C._load(home)
    rs = _rs(st)
    pr = rs["probe"]
    at, has = pr.get("at"), pr.get("has")
    if isinstance(at, (int, float)) and isinstance(has, bool) and 0 <= now - at < (USAGE_KEEP_S if has else OLD_RETRY_S):
        return has
    try:
        _, text = run([binary], PROBE_TIMEOUT_S)
        has = RB.EGRESS_GATE in text
    except (OSError, subprocess.SubprocessError):
        has = False
    rs["probe"] = {"at": now, "has": has}
    st["restore"] = rs
    C._save(home, st)
    return has


def egress_fields(home, now, plist=P.SANDBOX_PLIST, run=_run_out, binary=None):
    """{"egress.<name>": bool or number} from `direct-egress status --json`, read only when the usage check found
    direct-egress, at most once per 10 min (cached, failures too). Empty when the command fails or is not JSON."""
    binary = binary or sandbox_binary(plist)
    if not has_direct_egress(home, now, binary, run):
        return {}
    st = C._load(home)
    rs = _rs(st)
    ev = rs["egress"]
    if isinstance(ev.get("at"), (int, float)) and 0 <= now - ev["at"] < STATUS_KEEP_S and isinstance(ev.get("fields"), dict):
        return ev["fields"]
    fields = {}
    try:
        rc, text = run([binary, "direct-egress", "status", "--json"], PROBE_TIMEOUT_S)
        data = json.loads(text) if rc == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        data = None
    for name, v in (data.items() if isinstance(data, dict) else ()):
        if (isinstance(name, str) and len(name) <= 40 and name.replace("_", "").isalnum() and name.islower()
                and (isinstance(v, bool) or (isinstance(v, (int, float)) and v == v and abs(v) < 1e15))):
            fields["egress." + name] = v
        if len(fields) >= 12:
            break
    rs["egress"] = {"at": now, "fields": fields}
    st["restore"] = rs
    C._save(home, st)
    return fields


# ---- the restore step ----

def _stamp(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def _sandbox_quiet(snap):
    sb = snap.get("sandbox")
    if sb is None:
        return True                      # no add-on on this Mac
    return isinstance(sb, dict) and sb.get("jobs_running") == 0


def _record(st, rs, last):
    """Keep `last` unless it repeats the same skip, so a guard that holds for an hour does not rewrite it every minute."""
    old = rs.get("last")
    if (isinstance(old, dict) and str(last["outcome"]).startswith("skipped:")
            and old.get("key") == last["key"] and old.get("outcome") == last["outcome"]):
        return old
    rs["last"] = last
    return last


def step(home, client_dir, snap, now=None, run=_run_out, binary=None, sandbox_bin=None, plist=P.SANDBOX_PLIST):
    """Run the guards once and apply at most one round: the first eligible non-restart setting, or else every eligible
    restart setting followed by one `darkbloom restart`. Returns the `restore` block for the status post (the last attempt),
    or None when auto-restore is off or nothing was ever tried."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return None
    st = C._load(home)
    rs = _rs(st)
    last = rs.get("last") if isinstance(rs.get("last"), dict) else None
    acts = RB.build(_already(snap, clean_items(rs.get("target"))))
    if not acts:
        return last

    def skip(a, why):
        out = _record(st, rs, {"at": _stamp(now), "key": a["keys"][0], "outcome": "skipped:" + why, "seconds": 0})
        st["restore"] = rs
        C._save(home, st)
        return out

    sw = [t for t in st.get("switches", []) if now - t < C.MIN_GAP_S]
    if sw:
        return skip(acts[0], "model-switch")
    fail = rs.get("failed_at")
    if isinstance(fail, (int, float)) and now - fail < BACKOFF_S:
        return skip(acts[0], "backoff")
    db_bin = binary or C.darkbloom_bin()
    sb_bin = sandbox_bin or sandbox_binary(plist)
    eligible, first = [], None
    ap_on = C.enrolled(home, snap)
    hold = W.read_marker(SimpleNamespace(marker=Path(home) / W.MARKER_NAME), now)
    for a in acts:
        why = None
        if ap_on and any(k in RB.AUTOPILOT_OWNED for k in a["keys"]):
            why = "autopilot"
        elif a["tool"] == "darkbloom" and not db_bin:
            why = "no-binary"
        elif a["gate"] and not sb_bin:
            why = "sandbox-not-found"
        elif a["gate"] and not has_direct_egress(home, now, sb_bin, run):
            why = "sandbox-too-old"
        elif any(now - rs["keys"].get(k, 0) < KEY_GAP_S for k in a["keys"] if isinstance(rs["keys"].get(k), (int, float))):
            why = "rate-limit"
        elif a["restart"]:
            if hold:
                why = "hold"
            elif not C.idle(snap)[0]:
                why = "not-idle"
            elif not _sandbox_quiet(snap):
                why = "sandbox-busy"
            elif any(now - t < RESTART_GAP_S for t in rs["restarts"]):
                why = "restart-limit"
        if why:
            first = first or (a, why)
        else:
            eligible.append(a)
    if not eligible:
        return skip(*first) if first else last
    plain = [a for a in eligible if not a["restart"]]
    chosen = plain[:1] or eligible
    need_restart = any(a["restart"] for a in chosen)
    mark = SimpleNamespace(marker=Path(home) / W.MARKER_NAME)
    if need_restart and not W.claim_marker(mark, W.RESTART_MARKER_S, "settings restore", OWNER, now):
        return skip(chosen[0], "hold")               # another owner holds the marker: change and restart nothing
    t0 = time.time()
    ok, tried = True, None
    for a in chosen:
        exe = db_bin if a["tool"] == "darkbloom" else sb_bin
        timeout = CMD_TIMEOUT_S if a["tool"] == "darkbloom" else SANDBOX_TIMEOUT_S
        tried = a
        for k in a["keys"]:
            rs["keys"][k] = now
        try:
            rc, _ = run([exe] + a["argv"], timeout)
        except (OSError, subprocess.SubprocessError):
            rc = 1
        if rc != 0:
            ok = False
            break
    if ok and any(a["restart"] for a in chosen):
        rs["restarts"] = [t for t in rs["restarts"] if now - t < 24 * 3600] + [now]
        try:
            rc, _ = run([db_bin] + RB.RESTART_ARGV, RESTART_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            rc = 1
        ok = rc == 0
    if need_restart:
        if ok:       # a restarted provider is still settling: keep a short hold (our own marker, one locked step), as recover does
            W.claim_marker(mark, SETTLE_MARKER_S, "settings restore settling", OWNER, time.time(), shrink=True)
        else:
            W.clear_marker(mark, OWNER)
    rs["failed_at"] = None if ok else now
    done = {"at": _stamp(now), "key": tried["keys"][0], "outcome": "ok" if ok else "failed", "seconds": int(time.time() - t0)}
    rs["last"] = done
    st["restore"] = rs
    C._save(home, st)
    return done
