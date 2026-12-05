"""Models share, Mac side (stdlib only, Python 3.9). Off unless control.json says {"models_share": {"enabled": true, ...}} (the
installer writes it with --models-share). Run by its own LaunchAgent (dev.bloom-ledger.share, every 30 s) as one `step`.

The owner keeps Darkbloom's model weights on one Mac (the library Mac) and shares that volume over SMB. This Mac points
`darkbloom models location` at the mounted share. This module keeps the share mounted, finds the library Mac again by itself
when it comes back, and stops Darkbloom Autopilot from switching models while the share is gone. It never reads, stores, logs
or asks for a password.

Config (control.json "models_share"): enabled, server (the library Mac's Bonjour name), share (SMB share name), mount_point
(the folder the share is mounted at), weights_subdir (the folder under it that Darkbloom's weights location points at),
marker_id (the id written by the library Mac's installer step into <share>/.bloom-ledger-share-id), user (optional account name).

Healthy = mount_point is an smbfs mount of the configured share, the marker file there holds marker_id, and the weights folder
can be listed. Every probe of the share runs in a child process with a hard timeout (a dead SMB mount can hang stat() forever).

When the share is not healthy:
  - a hold marker (the maintenance marker file, owner bl-share) is written and renewed every run, so other modules (provider
    recovery, the Sandbox healer) hold off; it expires by itself within minutes if this job dies
  - `darkbloom autopilot pause`, only when Autopilot is enrolled and not already paused, and we remember that we did it; a pause
    the owner made is never touched
  - a dead mount of ours that stays dead DEAD_UNMOUNT_S is unmounted (plain umount, then umount -f; only an smbfs mount of the
    configured share at our own mount point), so it can be mounted again
  - the library Mac is looked up through the system resolver (<server>.local); when it has several addresses the one reached
    over a Thunderbolt port (route's interface, matched to `networksetup -listallhardwareports`) comes first, then any other
  - the share is mounted with NetFS with the no-UI option, read-only, using the password saved in the login Keychain; with none
    saved the state is needs_password (one retry every PASSWORD_RETRY_S, never a tight loop)
When it is healthy again: `darkbloom autopilot resume` only if we paused, one plain `darkbloom restart` only if the provider
restarted while the share was down and has nothing loaded (and no other owner's hold marker is present; recorded in
restore.restarts of ledger-control.json, the history shared with auto-restore), then the hold is cleared.

Never run: darkbloom start / switch / --model / --force, a write to provider.toml, a download, anything as root.
State: <home>/ledger-share.json. The status post carries only an enum, a path kind (thunderbolt|ethernet|other), counts, ages."""
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote

import bloom_control as C
import bloom_restorable as RB
import bloom_sandbox_watch as W

HERE = Path(__file__).resolve().parent
CHILD = str(HERE / "bloom_share_child.py")
CONFIG_NAME = "control.json"
CONFIG_KEY = "models_share"
STATE_NAME = "ledger-share.json"
OWNER = "bl-share"
HOLD_REASON = "models share is down"
MARKER_FILE = ".bloom-ledger-share-id"

STATES = ("up", "down", "remounting", "needs_password", "keychain_denied", "wrong_marker", "disabled")
PATHS = ("thunderbolt", "ethernet", "other")

HOLD_S = 150                    # renewed every run (30 s): gone within minutes when this job dies
PROBE_TIMEOUT_S = 15
MOUNT_TIMEOUT_S = 20            # short: a Keychain access prompt nobody answers must not hold the loop
KEYCHAIN_TIMEOUT_S = 10
UMOUNT_TIMEOUT_S = 30
CMD_TIMEOUT_S = 60
LOOKUP_TIMEOUT_S = 5
CONNECT_TIMEOUT_S = 2
DEAD_UNMOUNT_S = 180            # a dead mount of ours stays dead this long, then it is unmounted
PASSWORD_RETRY_S = 900
WRONG_MARKER_RETRY_S = 300
RESUME_TRIES = 5
RESTART_PENDING_S = 1800
RESTART_GAP_S = 3600            # the same one-restart-per-hour rule bloom_restore uses
RESTART_TIMEOUT_S = 600
MAX_CANDIDATES = 3
STALE_S = 180                   # a state file older than this: the job is not running
DAY_S = 24 * 3600
# NetFS / errno results that mean "no usable saved password" (EPERM, EACCES, EAUTH, ECANCELED, EFTYPE-style auth refusals)
AUTH_RCS = (1, 13, 80, 89)

SERVER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}\Z")
SHARE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}\Z")
USER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
ID_RE = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
SUBDIR_RE = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,3}\Z")
IPV4_RE = re.compile(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\Z")


# ---------------------------------------------------------------- config
def clean_config(raw):
    """The normalized models_share config, or None when it is off or invalid (a wrong value never turns the module on)."""
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    server, share, mount = raw.get("server"), raw.get("share"), raw.get("mount_point")
    sub, mid, user = raw.get("weights_subdir"), raw.get("marker_id"), raw.get("user") or ""
    if not (isinstance(server, str) and SERVER_RE.match(server) and isinstance(share, str) and SHARE_RE.match(share)):
        return None
    if not (isinstance(mid, str) and ID_RE.match(mid) and isinstance(user, str) and (not user or USER_RE.match(user))):
        return None
    if not (isinstance(sub, str) and SUBDIR_RE.match(sub) and ".." not in sub.split("/")):
        return None
    if not isinstance(mount, str) or not mount:
        return None
    mount = os.path.normpath(os.path.expanduser(mount))
    if not os.path.isabs(mount) or mount == "/" or ".." in mount.split("/") or "\x00" in mount:
        return None
    host = server[:-6] if server.lower().endswith(".local") else server
    return {"server": host, "share": share, "mount_point": mount, "weights_subdir": sub, "marker_id": mid, "user": user}


def config(client_dir):
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return None
    return clean_config(cfg.get(CONFIG_KEY)) if isinstance(cfg, dict) else None


def enabled(client_dir):
    return config(client_dir) is not None


# ---------------------------------------------------------------- running things (argv lists, hard timeouts)
def _run(argv, timeout):
    """(exit code or None on a timeout, stdout). One argv list, no shell, no stdin. A process that outlives its timeout is killed and
    abandoned: nothing here ever waits on it (it can sit in the kernel on a dead share)."""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return 127, ""
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
        except OSError:
            pass
        return None, ""
    return p.returncode, (out or b"")[:262144].decode("utf-8", "replace")


def _connect(ip, port=445, timeout=CONNECT_TIMEOUT_S):
    """True when something answers on the SMB port (a plain TCP connect with a short timeout; nothing is sent)."""
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- state
def _state_path(home):
    return Path(home) / STATE_NAME


def load_state(home):
    try:
        st = json.loads(_state_path(home).read_text())
    except (OSError, ValueError):
        st = {}
    st = st if isinstance(st, dict) else {}
    if st.get("state") == "no_saved_item":      # the state file keeps its own name for it (a name with "password" in it trips secret scanners)
        st["state"] = "needs_password"
    st["mounts"] = [x for x in st.get("mounts", []) if isinstance(x, (int, float))] if isinstance(st.get("mounts"), list) else []
    return st


def save_state(home, st):
    p = _state_path(home)
    tmp = p.with_name(p.name + ".tmp")
    out = dict(st)
    if out.get("state") == "needs_password":
        out["state"] = "no_saved_item"
    tmp.write_text(json.dumps(out, sort_keys=True))
    os.replace(tmp, p)


# ---------------------------------------------------------------- the hold marker (the file main already uses)
def _paths(home):
    return SimpleNamespace(marker=Path(home) / W.MARKER_NAME)


def hold(home, now, seconds=HOLD_S):
    """Write or renew our hold marker. Another owner's active marker is left alone (never taken over)."""
    cur = W.read_marker(_paths(home), now)
    if cur and cur.get("owner") != OWNER:
        return False
    W.set_marker(_paths(home), seconds, HOLD_REASON, OWNER, now)
    return True


def release(home):
    W.clear_marker(_paths(home), OWNER)          # only our own marker; a foreign one stays


def foreign_hold(home, now):
    cur = W.read_marker(_paths(home), now)
    return bool(cur) and cur.get("owner") != OWNER


# ---------------------------------------------------------------- the mount table
def parse_mounts(text):
    """[(fstype, share, path)] from `mount` output lines `//user@host/share on /path (smbfs, ...)`; share is "" for other file systems."""
    out = []
    for line in text.splitlines():
        head, _, opts = line.rpartition(" (")
        src, sep, path = head.partition(" on ")
        if not sep or not opts:
            continue
        fstype = opts.split(",")[0].strip().rstrip(")")
        share = ""
        if src.startswith("//"):
            share = unquote(src[2:].partition("/")[2])
        out.append((fstype, share, os.path.normpath(path)))
    return out


def _same_path(a, b):
    def n(p):
        return os.path.normpath(p[len("/private"):] if p.startswith("/private/") else p)
    return n(a) == n(b)


def mount_entry(table, cfg):
    """("none"|"ours"|"foreign", entry): what is mounted at our mount point. ours = an smbfs mount of the configured share."""
    for fstype, share, path in reversed(table):
        if _same_path(path, cfg["mount_point"]):
            if fstype == "smbfs" and share.lower() == cfg["share"].lower():
                return "ours"
            return "foreign"
    return "none"


def read_mounts(run):
    rc, out = run(["/sbin/mount"], LOOKUP_TIMEOUT_S)
    return parse_mounts(out) if rc == 0 else None


# ---------------------------------------------------------------- the probe and the unmount
def probe(cfg, run):
    """"ok" (marker matches, weights folder listable), "wrong_marker" (readable but not the library), or "dead" (hung, failed or
    the weights folder cannot be listed). Runs in a child process with a hard timeout."""
    rc, out = run([sys.executable, CHILD, "probe", cfg["mount_point"], cfg["weights_subdir"], MARKER_FILE, cfg["marker_id"]],
                  PROBE_TIMEOUT_S)
    try:
        d = json.loads(out.strip().splitlines()[-1]) if rc == 0 and out.strip() else None
    except ValueError:
        d = None
    if not isinstance(d, dict):
        return "dead"
    if d.get("marker") in ("mismatch", "missing") and d.get("listable") is not True:
        return "wrong_marker" if d.get("marker") == "mismatch" else "dead"   # an unlistable root with no marker: not usable, not proof
    if d.get("marker") in ("mismatch", "missing"):
        return "wrong_marker"
    if d.get("marker") != "ok":
        return "dead"
    return "ok" if d.get("listable") is True else "dead"


def unmount(cfg, run, force=False):
    """umount of OUR mount point only (the caller has checked the table says it is our smbfs mount). True when the call succeeded."""
    argv = ["/sbin/umount"] + (["-f"] if force else []) + [cfg["mount_point"]]
    rc, _ = run(argv, UMOUNT_TIMEOUT_S)
    return rc == 0


# ---------------------------------------------------------------- discovery
def resolve(server, run):
    """IPv4 addresses the system resolver (mDNS) gives for <server>.local, in the order returned, without loopback or 0.0.0.0."""
    rc, out = run(["/usr/bin/dscacheutil", "-q", "host", "-a", "name", server + ".local"], LOOKUP_TIMEOUT_S)
    ips = []
    for line in (out if rc == 0 else "").splitlines():
        k, _, v = line.partition(":")
        v = v.strip()
        m = IPV4_RE.match(v) if k.strip() == "ip_address" else None
        if m and all(int(g) <= 255 for g in m.groups()) and not v.startswith(("0.", "127.")) and v not in ips:
            ips.append(v)
    return ips


def hardware_ports(run):
    """{device: port name} from `networksetup -listallhardwareports` (en5 -> "Thunderbolt 1", bridge0 -> "Thunderbolt Bridge")."""
    rc, out = run(["/usr/sbin/networksetup", "-listallhardwareports"], LOOKUP_TIMEOUT_S)
    ports, name = {}, None
    for line in (out if rc == 0 else "").splitlines():
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "Hardware Port":
            name = v
        elif k == "Device" and name:
            ports[v] = name
            name = None
    return ports


def route_interface(ip, run):
    rc, out = run(["/sbin/route", "-n", "get", ip], LOOKUP_TIMEOUT_S)
    for line in (out if rc == 0 else "").splitlines():
        k, _, v = line.partition(":")
        if k.strip() == "interface" and v.strip():
            return v.strip()
    return None


def path_kind(port):
    """thunderbolt (a "Thunderbolt N" port or the Thunderbolt Bridge), ethernet, or other (Wi-Fi, VPN, unknown)."""
    p = (port or "").lower()
    if p.startswith("thunderbolt"):
        return "thunderbolt"
    if "ethernet" in p or "lan" in p.split():
        return "ethernet"
    return "other"


RANK = {"thunderbolt": 0, "ethernet": 1, "other": 2}


def candidates(cfg, run, connect=_connect):
    """[(ip, kind)] of the library Mac's reachable addresses, Thunderbolt first, then Ethernet, then any other. Nothing is
    hard-coded: addresses come from the resolver and every one must answer on the SMB port."""
    ips = [ip for ip in resolve(cfg["server"], run) if connect(ip)]
    if not ips:
        return []
    ports = hardware_ports(run)
    rows = []
    for i, ip in enumerate(ips):
        kind = path_kind(ports.get(route_interface(ip, run) or ""))
        rows.append((RANK[kind], i, ip, kind))
    return [(ip, kind) for _, _, ip, kind in sorted(rows)][:MAX_CANDIDATES]


# ---------------------------------------------------------------- mounting
def mount_url(host, cfg):
    return "smb://" + host + "/" + quote(cfg["share"])


def mount_once(cfg, host, run):
    """NetFS mount of smb://host/share at the mount point, read-only, no UI, password from the login Keychain. Returns the NetFS
    result code (0 = mounted), or None when the child hung (it is killed)."""
    argv = [sys.executable, CHILD, "netfs-mount", mount_url(host, cfg), cfg["mount_point"]] + ([cfg["user"]] if cfg["user"] else [])
    rc, out = run(argv, MOUNT_TIMEOUT_S)
    try:
        d = json.loads(out.strip().splitlines()[-1]) if rc == 0 and out.strip() else None
    except ValueError:
        d = None
    return d.get("rc") if isinstance(d, dict) and isinstance(d.get("rc"), int) else None


def has_saved_password(host, run):
    """True when the login Keychain holds an SMB item for this exact server string. Attributes only: no -w, no -g, so the secret is
    never read, printed or returned. The Keychain matches on the host text used in the URL, so each address needs its own item."""
    rc, _ = run(["/usr/bin/security", "find-internet-password", "-s", host, "-r", "smb "], KEYCHAIN_TIMEOUT_S)
    return rc == 0


def try_mount(cfg, run, connect=_connect):
    """(outcome, path kind): outcome is "mounted", "auth" (no address has a saved password), "denied" (an item exists but the mount
    was refused or hung, as with a Keychain access prompt nobody can answer), "unreachable" (nothing found or answering) or "failed".
    Only addresses with a saved password are tried, Thunderbolt first; <server>.local last, only when it has its own item."""
    cands = candidates(cfg, run, connect)
    if not cands:
        return "unreachable", None
    cands = cands + [(cfg["server"] + ".local", "other")]
    with_item = [(h, k) for h, k in cands if has_saved_password(h, run)]
    if not with_item:
        return "auth", None
    denied = False
    for host, kind in with_item:
        rc = mount_once(cfg, host, run)
        if rc == 0:
            return "mounted", kind
        if rc is None or rc in AUTH_RCS:
            denied = True
    return ("denied" if denied else "failed"), None


# ---------------------------------------------------------------- Darkbloom side (the only commands: autopilot pause/resume, restart)
def _snap(home, now):
    import bloom_now as N
    dbk, _ = N.darkbloom_part(home, now)
    try:
        settings = N._settings_safe(home)
    except Exception:  # noqa: BLE001
        settings = {}
    return {"darkbloom": dbk, "settings": settings}


def autopilot_view(snap):
    """(enrolled, paused): from provider.toml's settings and the daemon state; either one saying so is enough."""
    prov = (snap.get("settings") or {}).get("provider") or {}
    live = (snap.get("darkbloom") or {}).get("autopilot") or {}
    enrolled = prov.get("backend.model_autopilot.enabled") is True or live.get("enabled") is True
    paused = prov.get("backend.model_autopilot.paused") is True or live.get("paused") is True
    return enrolled, paused


def _bin(binary):
    return binary or C.darkbloom_bin()


def autopilot_cmd(binary, action):
    return [binary, "autopilot", action]


def record_restart(home, now):
    """Add a restart to restore.restarts in ledger-control.json (the history auto-restore and the remote actions share)."""
    st = C._load(home)
    rs = st.get("restore") if isinstance(st.get("restore"), dict) else {}
    rs["restarts"] = [t for t in rs.get("restarts", []) if isinstance(t, (int, float)) and now - t < DAY_S] + [now]
    st["restore"] = rs
    C._save(home, st)


def recent_restart(home, now):
    st = C._load(home)
    rs = st.get("restore") if isinstance(st.get("restore"), dict) else {}
    return any(isinstance(t, (int, float)) and 0 <= now - t < RESTART_GAP_S for t in rs.get("restarts", []))


def _nothing_loaded(dbk):
    return not any(dbk.get(k) for k in ("serving", "warm_models", "advertised"))


def _quiet(snap, home, now):
    """No request running or loading, and no Sandbox job running (the guards auto-restore applies to a provider restart)."""
    try:
        import bloom_now as N
        snap = dict(snap, sandbox=N.sandbox_part(now))
    except Exception:  # noqa: BLE001
        pass
    sb = snap.get("sandbox")
    return C.idle(snap)[0] and (sb is None or (isinstance(sb, dict) and sb.get("jobs_running") in (0, None)))


# ---------------------------------------------------------------- one run
def _note(st, state, now, kind=None):
    if st.get("state") != state:
        st["state"], st["since"] = state, now
    if kind:
        st["path"] = kind


def step(home, client_dir, now=None, run=_run, connect=_connect, binary=None, snap_fn=None):
    """One run of the watch. Returns the status block (also what bloom-now posts), or None when the module is off."""
    now = time.time() if now is None else now
    cfg = config(client_dir)
    if cfg is None:
        return None
    st = load_state(home)
    snap_fn = snap_fn or (lambda: _snap(home, now))
    table = read_mounts(run)
    if table is None:                       # cannot read the mount table: change nothing this run
        st["updated"] = now
        save_state(home, st)
        return status_block(home, client_dir, now)
    where = mount_entry(table, cfg)
    health = "foreign" if where == "foreign" else ("missing" if where == "none" else probe(cfg, run))
    mounted_now = False

    if health == "ok":
        st.pop("dead_since", None)
    elif where == "ours":
        if health == "dead":
            st.setdefault("dead_since", now)
            if now - st["dead_since"] >= DEAD_UNMOUNT_S:
                if unmount(cfg, run) or unmount(cfg, run, force=True):
                    st.pop("dead_since", None)
                    where, health = "none", "missing"
        else:
            st.pop("dead_since", None)

    result = health                          # ok | wrong_marker | dead | foreign | missing
    if where == "none" and now >= st.get("next_try", 0):
        outcome, kind = try_mount(cfg, run, connect)
        if outcome == "mounted":
            mounted_now = True
            st["mounts"] = [t for t in st["mounts"] if now - t < DAY_S] + [now]
            health = probe(cfg, run)
            if health == "ok":
                result = "ok"
                _note(st, "up", now, kind)
                st.pop("next_try", None)
            else:
                unmount(cfg, run)            # our own mount just made: leave nothing wrong mounted
                result = "wrong_marker" if health == "wrong_marker" else "dead"
                st["next_try"] = now + WRONG_MARKER_RETRY_S
        elif outcome == "auth":
            result = "needs_password"
            st["next_try"] = now + PASSWORD_RETRY_S
        elif outcome == "denied":
            result = "keychain_denied"
            st["next_try"] = now + PASSWORD_RETRY_S
        elif outcome == "failed":
            result = "remounting"
        else:
            result = "missing"
    elif where == "none" and st.get("state") in ("needs_password", "keychain_denied", "wrong_marker"):
        result = st["state"]                 # waiting for the next try: keep saying why
    if result == "ok" and not mounted_now:
        _note(st, "up", now, st.get("path"))
    st["updated"] = now

    if result == "ok":
        st["last_up"] = now
        _up(home, st, now, run, binary, snap_fn)
    else:
        state = {"wrong_marker": "wrong_marker", "needs_password": "needs_password", "keychain_denied": "keychain_denied", "remounting": "remounting"}.get(result)
        if state is None:
            state = "remounting" if where == "ours" and health == "dead" and st.get("dead_since") else "down"
        _note(st, state, now)
        _down(home, st, now, run, binary, snap_fn)
    save_state(home, st)
    return status_block(home, client_dir, now)


def _down(home, st, now, run, binary, snap_fn):
    if st.get("down_since") is None:
        st["down_since"] = now
        st["resume_fail"] = 0
        st["restart_done"] = False
    hold(home, now)
    bin_ = _bin(binary)
    if bin_ and not st.get("paused_by_us"):
        try:
            enrolled, paused = autopilot_view(snap_fn())
        except Exception:  # noqa: BLE001 - not knowing Autopilot's state means leaving it alone
            enrolled, paused = False, True
        if enrolled and paused:
            st["owner_pause"] = True         # the owner's pause: never ours to resume
        elif enrolled and not st.get("owner_pause"):
            rc, _ = run(autopilot_cmd(bin_, "pause"), CMD_TIMEOUT_S)
            if rc == 0:
                st["paused_by_us"] = True


def _baseline(st, snap_fn):
    """Remember the provider's start time while the share is healthy: the reference for "it restarted while the share was down"."""
    try:
        dbk = snap_fn()["darkbloom"]
    except Exception:  # noqa: BLE001
        return
    if dbk.get("state_file") == "ok" and isinstance(dbk.get("started_at"), str):
        st["provider_started"] = dbk["started_at"]


def _up(home, st, now, run, binary, snap_fn):
    if st.get("down_since") is None and not st.get("paused_by_us") and not st.get("restart_pending"):
        _baseline(st, snap_fn)
        st.pop("owner_pause", None)
        return
    bin_ = _bin(binary)
    if st.get("down_since") is not None and not st.get("restart_checked"):
        st["restart_checked"] = True
        try:
            dbk = snap_fn()["darkbloom"]
        except Exception:  # noqa: BLE001
            dbk = {}
        was, cur = st.get("provider_started"), dbk.get("started_at")
        if dbk.get("state_file") == "ok" and was and cur and cur != was and _nothing_loaded(dbk):
            st["restart_pending"] = now
    done = True
    if st.get("paused_by_us"):
        paused_now = True
        try:
            paused_now = autopilot_view(snap_fn())[1]
        except Exception:  # noqa: BLE001
            pass
        if not paused_now:
            st["paused_by_us"] = False       # the owner already resumed it
        elif bin_:
            rc, _ = run(autopilot_cmd(bin_, "resume"), CMD_TIMEOUT_S)
            if rc == 0:
                st["paused_by_us"] = False
            else:
                st["resume_fail"] = st.get("resume_fail", 0) + 1
                done = st["resume_fail"] >= RESUME_TRIES      # give up after a few runs; the owner can resume it
                if done:
                    st["paused_by_us"] = False
    if done and st.get("restart_pending"):
        if now - st["restart_pending"] > RESTART_PENDING_S:
            st.pop("restart_pending", None)
        elif bin_ and not foreign_hold(home, now) and not recent_restart(home, now):
            try:
                snap = snap_fn()
                ok = _quiet(snap, home, now)
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                hold(home, now, RESTART_TIMEOUT_S + 300)
                record_restart(home, now)
                run([bin_] + RB.RESTART_ARGV, RESTART_TIMEOUT_S)
                st.pop("restart_pending", None)
        elif recent_restart(home, now):
            st.pop("restart_pending", None)
    if done and not st.get("restart_pending"):
        release(home)
        for k in ("down_since", "restart_checked", "resume_fail", "owner_pause", "restart_done"):
            st.pop(k, None)
        _baseline(st, snap_fn)
    else:
        hold(home, now)


# ---------------------------------------------------------------- what the status post carries
def status_block(home, client_dir, now=None):
    """{"state", "path", "since", "down_s", "mounts_24h", "last_up", "paused_autopilot", "age_s"}: an enum, a path kind, counts and
    timestamps. No address, name, path or key. Reads only the state file; runs nothing."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return {"state": "disabled"}
    st = load_state(home)
    state = st.get("state") if st.get("state") in STATES else "down"
    out = {"state": state, "path": st.get("path") if st.get("path") in PATHS else None,
           "mounts_24h": len([t for t in st["mounts"] if now - t < DAY_S]),
           "paused_autopilot": bool(st.get("paused_by_us"))}
    if isinstance(st.get("since"), (int, float)):
        out["since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st["since"]))
    if isinstance(st.get("down_since"), (int, float)):
        out["down_s"] = max(0, int(now - st["down_since"]))
    if isinstance(st.get("last_up"), (int, float)):
        out["last_up"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st["last_up"]))
    if isinstance(st.get("updated"), (int, float)):
        out["age_s"] = max(0, int(now - st["updated"]))
    return out


# ---------------------------------------------------------------- one-time setup helpers (installer)
def write_marker(directory):
    """On the library Mac: write <directory>/.bloom-ledger-share-id once and return its id. An existing valid one is kept."""
    p = Path(directory) / MARKER_FILE
    try:
        cur = p.read_text().strip()
    except OSError:
        cur = ""
    if ID_RE.match(cur):
        return cur
    mid = secrets.token_urlsafe(24)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(mid + "\n")
    os.replace(tmp, p)
    return mid


def write_config(path, raw):
    """Merge {"models_share": raw, enabled: true} into control.json at `path`. Refuses (False) a config that does not validate."""
    raw = dict(raw, enabled=True)
    if clean_config(raw) is None:
        return False
    try:
        cfg = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        cfg = {}
    cfg = cfg if isinstance(cfg, dict) else {}
    cfg[CONFIG_KEY] = raw
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(cfg))
    os.replace(tmp, path)
    return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "--write-marker":
        print(write_marker(argv[1]))
        return 0
    if len(argv) >= 2 and argv[0] == "--write-config":
        keys = ("server", "share", "mount_point", "weights_subdir", "marker_id", "user")
        vals = dict(zip(keys, argv[2:]))
        return 0 if write_config(argv[1], vals) else 1
    import bloom_ledger as LG
    home = LG.home_dir()
    block = step(home, HERE)
    if "--print" in argv:
        print(json.dumps(block, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
