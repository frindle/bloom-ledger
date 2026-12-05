"""Models share, Mac side (stdlib only, Python 3.9). Off unless control.json says {"models_share": {"enabled": true, ...}} (the
installer writes it with --models-share). Run by its own LaunchAgent (dev.bloom-ledger.share, every 30 s) as one `step`.

The owner keeps Darkbloom's model weights on one Mac (the library Mac) and shares that volume over SMB. Each Mac has its own
subfolder on the share; this Mac's `darkbloom models location` points at <mount_point>/<weights_subdir>. This module keeps the
share mounted, finds the library Mac again by itself when it comes back, and stops Darkbloom Autopilot (and its downloads) while
the share is gone.

Config (control.json "models_share"): enabled, server (the library Mac's Bonjour name), share (SMB share name), mount_point
(the folder the share is mounted at), weights_subdir (the folder under it that Darkbloom's weights location points at),
marker_id (the id written by the library Mac's installer step into <share>/.bloom-ledger-share-id), user (the share account),
read_only (optional, default false: mount read-only), addresses (optional list, at most 4: extra IPv4 addresses or host names to
try, e.g. a Thunderbolt point-to-point address that Bonjour never returns).

Mounting is /sbin/mount_smbfs (macOS's own NetFS login path does not work against every library Mac). The password is read from
the login Keychain (an internet-password item) with /usr/bin/security, in this process, only for the host about to be mounted,
and is put in the mount_smbfs URL (percent-encoded). That is the one known trade-off: for under a second the password is in
mount_smbfs's argument list, visible to other local processes. It is never in a log line, the state file, the status post, an
alert, an exception message, or the argv of any other command. Use a share-only account.

Healthy = mount_point is an smbfs mount of the configured share, the marker file there holds marker_id, and the weights folder
can be listed. Every probe of the share runs in a child process with a hard timeout (a dead SMB mount can hang stat() forever).

When the share is not healthy:
  - a hold marker (the maintenance marker file, owner bl-share) is claimed and renewed at the top of every run, so other modules
    (provider recovery, the Sandbox healer) hold off; it expires by itself within minutes if this job dies
  - `darkbloom autopilot pause`, only when Autopilot is enrolled and not already paused, and we remember that we did it (a pending
    flag is saved first); a pause the owner made is never touched
  - `darkbloom autopilot downloads disable`, only when downloads were on; their limits are recorded first and restored exactly
  - a dead mount of ours that stays dead DEAD_UNMOUNT_S is unmounted (plain umount, then umount -f; only an smbfs mount of the
    configured share at our own mount point), so it can be mounted again
  - the library Mac is looked up through the system resolver (<server>.local) plus the configured addresses; the address reached
    over a Thunderbolt port (route's interface, matched to `networksetup -listallhardwareports`) comes first, then any other
  - the mount point folder is kept at mode 0555 while nothing is mounted on it, so nothing can land on this Mac's own disk
  - a missing Keychain item is needs_password; a locked or unreadable one (or a hung read, i.e. an access prompt nobody can
    answer) is keychain_denied; a mount the library Mac refuses is denied. All of them retry only every AUTH_RETRY_S.
When it is healthy again: `darkbloom autopilot resume` and `autopilot downloads enable` (same limits) only for what we turned off,
one plain `darkbloom restart` only if the provider restarted while the share was down and has nothing loaded (and no other owner's
hold marker is present; recorded in restore.restarts of ledger-control.json), then the hold is cleared.

Never run: darkbloom start / switch / --model / --force, `models location <PATH>`, a write to provider.toml, anything as root.
State: <home>/ledger-share.json. The status post carries only enums, a path kind, counts, ages."""
import fcntl
import json
import os
import plistlib
import re
import secrets
import signal
import socket
import stat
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
LOCK_NAME = "ledger-share.lock"
OWNER = W.OWNER_SHARE                    # "bl-share"
HOLD_REASON = "models share is down"
MARKER_FILE = ".bloom-ledger-share-id"
MOUNT_SMBFS = "/sbin/mount_smbfs"
SECURITY = "/usr/bin/security"
LOG_BIN = "/usr/bin/log"

STATES = ("up", "down", "remounting", "needs_password", "keychain_denied", "denied", "wrong_marker", "disabled")
PATHS = ("thunderbolt", "ethernet", "other")
WHYS = ("timeout", "locked", "error")

JOB_INTERVAL_S = 30
TICK_BUDGET_S = 100             # no new command starts after this much of one run
PROBE_TIMEOUT_S = 15
MOUNT_TIMEOUT_S = 20
KEYCHAIN_TIMEOUT_S = 10
UMOUNT_TIMEOUT_S = 30
CMD_TIMEOUT_S = 60
OUT_CAP = 262144                # _run keeps at most this many bytes of a command's output
DL_EXIT_TICKS = 3               # a failing `autopilot status` is reported as downloads: unknown only after this many runs in a row
LOG_TIMEOUT_S = 30
RESET_WAIT_S = 30               # --reset-keychain-hold waits this long for a run in progress to finish
LOOKUP_TIMEOUT_S = 5
CONNECT_TIMEOUT_S = 2
# worst-case tick: the budget, plus the one command that may start just inside it, plus two missed runs. The hold is renewed at
# the top of every run, so it outlives any tick and still goes away by itself within minutes when this job dies.
HOLD_S = TICK_BUDGET_S + CMD_TIMEOUT_S + 2 * JOB_INTERVAL_S
DEAD_UNMOUNT_S = 180            # a dead mount of ours stays dead this long, then it is unmounted
AUTH_RETRY_S = 900
TIMEOUT_RETRY_S = 300           # after a mount_smbfs that timed out: no mount attempt for this long
WRONG_MARKER_RETRY_S = 300
RESUME_TRIES = 5
RESTART_PENDING_S = 1800
RESTART_GAP_S = 3600            # the same one-restart-per-hour rule bloom_restore uses
RESTART_TIMEOUT_S = W.RESTART_TIMEOUT_S
PROMPT_CHECK_S = 120
MAX_CANDIDATES = 6
MAX_ADDRESSES = 4
STALE_S = 180                   # a state file older than this: the job is not running
DAY_S = 24 * 3600
KEYCHAIN_MISSING_RC = 44        # security: the item could not be found
KEYCHAIN_LOCKED_RCS = (36, 51)  # security: the keychain is locked / user interaction not allowed
TRANSIENT_RCS = (2, 16, 17, 51, 60, 61, 64, 65)   # mount_smbfs errno-style results worth a plain retry; 77, 13, 1, 80, 81 and the rest = refused

SERVER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}\Z")
SHARE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}\Z")
USER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
ID_RE = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
SUBDIR_RE = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,3}\Z")
IPV4_RE = re.compile(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\Z")
MSGID_RE = re.compile(r"msgID=([A-Za-z0-9._-]+)")

SETUP_HINT = ("the Keychain item's access list must allow /usr/bin/security (the setup command is in the README, Models share, "
              "Keychain item)")
LOCATION_HINT = "run these two by hand: `darkbloom models location %s` then `darkbloom restart`"
PROMPT_TEXT = ("Darkbloom is waiting on a macOS privacy prompt (network volume access): open Screen Sharing and click Allow once")


class TickOver(Exception):
    """The run used up its time budget: stop starting commands (the state is saved, the next run goes on)."""


def _ipv4(v):
    m = IPV4_RE.match(v) if isinstance(v, str) else None
    return bool(m) and all(int(g) <= 255 for g in m.groups())


# ---------------------------------------------------------------- config
def clean_config(raw):
    """The normalized models_share config, or None when it is off or invalid (a wrong value never turns the module on)."""
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    server, share, mount, user = raw.get("server"), raw.get("share"), raw.get("mount_point"), raw.get("user")
    sub, mid = raw.get("weights_subdir"), raw.get("marker_id")
    if not (isinstance(server, str) and SERVER_RE.match(server) and isinstance(share, str) and SHARE_RE.match(share)):
        return None
    if not (isinstance(mid, str) and ID_RE.match(mid) and isinstance(user, str) and USER_RE.match(user)):
        return None
    if not (isinstance(sub, str) and SUBDIR_RE.match(sub) and ".." not in sub.split("/")):
        return None
    if not isinstance(mount, str) or not mount:
        return None
    ro = raw.get("read_only", False)
    if not isinstance(ro, bool):
        return None
    addrs = raw.get("addresses", [])
    if addrs is None:
        addrs = []
    if not isinstance(addrs, list) or len(addrs) > MAX_ADDRESSES:
        return None
    clean_addrs = []
    for a in addrs:
        if not (isinstance(a, str) and (_ipv4(a) or (SERVER_RE.match(a) and not IPV4_RE.match(a)))):
            return None
        if a not in clean_addrs:
            clean_addrs.append(a)
    mount = os.path.normpath(os.path.expanduser(mount))
    if not os.path.isabs(mount) or mount == "/" or ".." in mount.split("/") or "\x00" in mount:
        return None
    mount = os.path.join(os.path.realpath(os.path.dirname(mount)), os.path.basename(mount))   # the mount table shows the real path
    host = server[:-6] if server.lower().endswith(".local") else server
    return {"server": host, "share": share, "mount_point": mount, "weights_subdir": sub, "marker_id": mid, "user": user,
            "read_only": ro, "addresses": clean_addrs}


def config(client_dir):
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return None
    return clean_config(cfg.get(CONFIG_KEY)) if isinstance(cfg, dict) else None


def enabled(client_dir):
    return config(client_dir) is not None


def weights_path(cfg):
    return os.path.join(cfg["mount_point"], cfg["weights_subdir"])


# ---------------------------------------------------------------- running things (argv lists, hard timeouts)
def _run(argv, timeout):
    """(exit code or None on a timeout, stdout). One argv list, no shell, no stdin, its own process group. A process that outlives
    its timeout has its whole group killed and is abandoned: nothing here ever waits on it (it can sit in the kernel on a dead
    share). No exception leaves this function, so no argv (which can hold a password) reaches a traceback."""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError):
        return 127, ""
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            try:
                p.kill()
            except OSError:
                pass
        return None, ""
    except Exception:  # noqa: BLE001 - never let an argv-bearing exception out
        return 127, ""
    return p.returncode, (out or b"")[:OUT_CAP].decode("utf-8", "replace")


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
    st["mounts"] = [x for x in st.get("mounts", []) if isinstance(x, (int, float))] if isinstance(st.get("mounts"), list) else []
    return st


def save_state(home, st):
    p = _state_path(home)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    os.replace(tmp, p)


def _lock(home, wait_s=0.0):
    """Exclusive flock on <home>/ledger-share.lock, shared by one run and --reset-keychain-hold so neither overwrites the other's
    state. ("ok", fd), ("busy", None) when it stays locked for wait_s, or ("error", None) when the lock file cannot be opened."""
    try:
        fd = os.open(str(Path(home) / LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return "error", None
    end = time.time() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "ok", fd
        except OSError:
            if time.time() >= end:
                os.close(fd)
                return "busy", None
            time.sleep(0.2)


def _unlock(fd):
    if fd is not None:
        try:
            os.close(fd)                     # closing the descriptor drops the lock
        except OSError:
            pass


# ---------------------------------------------------------------- the hold marker (the file main already uses)
def _paths(home):
    return SimpleNamespace(marker=Path(home) / W.MARKER_NAME)


def hold(home, now, seconds=HOLD_S):
    """Claim or renew our hold marker, atomically (bloom_sandbox_watch.claim_marker). False when another owner's live marker is
    there or the lock/write failed: the caller must not act on the hold."""
    return W.claim_marker(_paths(home), seconds, HOLD_REASON, OWNER, now)


def release(home):
    W.clear_marker(_paths(home), OWNER)          # locked, and only our own marker; a foreign one stays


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
    """("none"|"ours"|"foreign"): what is mounted at our mount point (the full path, never just the folder name). ours = an smbfs
    mount of the configured share; anything else at that path is foreign and never touched."""
    for fstype, share, path in reversed(table):
        if _same_path(path, cfg["mount_point"]):
            if fstype == "smbfs" and share.lower() == cfg["share"].lower():
                return "ours"
            return "foreign"
    return "none"


def read_mounts(run):
    rc, out = run(["/sbin/mount"], LOOKUP_TIMEOUT_S)
    return parse_mounts(out) if rc == 0 else None


# ---------------------------------------------------------------- the mount point folder (kept 0555 while nothing is mounted)
def _parent_dev(path):
    return os.stat(os.path.dirname(path)).st_dev


def guard_mount_point(path):
    """Create the mount point folder with mode 0555 when it is missing; chmod an existing one to 0555 only when it is a real folder
    (not a symlink) that this user owns. The caller calls this only while nothing is mounted there. While unmounted, the folder
    stays unwritable, so nothing can land on this Mac's own disk under it."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError:
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        try:
            os.mkdir(path, 0o555)
            os.chmod(path, 0o555)
        except OSError:
            pass
        return
    except OSError:                                  # a symlink (ELOOP), not a folder, or unreadable: leave it alone
        return
    try:
        st = os.fstat(fd)
        # a different device than the parent's means something is mounted here: never chmod it
        if (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and st.st_dev == _parent_dev(path)
                and stat.S_IMODE(st.st_mode) != 0o555):
            os.fchmod(fd, 0o555)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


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
def resolve(server, run, suffix=".local"):
    """IPv4 addresses the system resolver gives for <server><suffix>, in the order returned, without loopback or 0.0.0.0."""
    rc, out = run(["/usr/bin/dscacheutil", "-q", "host", "-a", "name", server + suffix], LOOKUP_TIMEOUT_S)
    ips = []
    for line in (out if rc == 0 else "").splitlines():
        k, _, v = line.partition(":")
        v = v.strip()
        if k.strip() == "ip_address" and _ipv4(v) and not v.startswith(("0.", "127.")) and v not in ips:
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
    """[(host text, kind)] of the library Mac's reachable addresses, Thunderbolt first, then Ethernet, then any other. The resolver's
    addresses and the configured extra ones (IPv4 literals, or names that resolve) are joined and deduped; every one must answer on
    the SMB port. The host text is what the Keychain item and the mount use: the address itself, or the configured name."""
    pairs = [(ip, ip) for ip in resolve(cfg["server"], run)]
    for a in cfg.get("addresses", []):
        if _ipv4(a):
            pairs.append((a, a))
        else:
            ips = resolve(a, run, suffix="")
            if ips:
                pairs.append((a, ips[0]))
    seen, uniq = set(), []
    for host, ip in pairs:
        if ip not in seen:
            seen.add(ip)
            uniq.append((host, ip))
    live = [(host, ip) for host, ip in uniq if connect(ip)]
    if not live:
        return []
    ports = hardware_ports(run)
    rows = []
    for i, (host, ip) in enumerate(live):
        kind = path_kind(ports.get(route_interface(ip, run) or ""))
        rows.append((RANK[kind], i, host, kind))
    return [(host, kind) for _, _, host, kind in sorted(rows)][:MAX_CANDIDATES]


# ---------------------------------------------------------------- mounting
def _item_argv(cfg, host):
    return [SECURITY, "find-internet-password", "-a", cfg["user"], "-s", host, "-r", "smb "]


def has_saved_item(cfg, host, run):
    """True when the login Keychain holds an SMB item for this account and server string. Attributes only: no -w, no -g, so the secret
    is never read here. A hung check is not an item. The Keychain matches on the host text used in the URL, so each address needs
    its own item."""
    rc, _ = run(_item_argv(cfg, host), KEYCHAIN_TIMEOUT_S)
    return rc == 0


def mount_options(cfg):
    return "rdonly,nobrowse" if cfg.get("read_only") else "nobrowse"


def mount_once(cfg, host, run):
    """Read the share password from the Keychain (only for this host), mount with mount_smbfs, drop the password. Returns
    (class, why): class is "mounted", "failed" (transient; why "timeout" when mount_smbfs itself hung), "denied" (refused), "auth"
    (no item) or "keychain"; why is timeout|locked|error for "keychain". No exception, output or argv of this function can carry the password out: the one command
    that holds it is mount_smbfs itself."""
    pw = url = argv = None
    try:
        rc, out = run(_item_argv(cfg, host) + ["-w"], KEYCHAIN_TIMEOUT_S)
        if rc is None:
            return "keychain", "timeout"
        if rc == KEYCHAIN_MISSING_RC:
            return "auth", None
        if rc != 0:
            return "keychain", ("locked" if rc in KEYCHAIN_LOCKED_RCS else "error")
        pw = out[:-1] if out.endswith("\n") else out
        out = ""
        if not pw:
            return "auth", None
        url = "//%s:%s@%s/%s" % (quote(cfg["user"], safe=""), quote(pw, safe=""), host, quote(cfg["share"], safe=""))
        pw = None
        argv = [MOUNT_SMBFS, "-o", mount_options(cfg), url, cfg["mount_point"]]
        rc, _ = run(argv, MOUNT_TIMEOUT_S)
        if rc == 0:
            return "mounted", None
        if rc is None:
            return "failed", "timeout"          # a hung mount_smbfs: the caller stops mounting and backs off
        if rc in TRANSIENT_RCS:
            return "failed", None
        return "denied", None
    except Exception:  # noqa: BLE001 - nothing from here may reach a traceback: argv holds the password
        return "failed", None
    finally:
        pw = url = argv = out = None


def try_mount(cfg, run, connect=_connect):
    """(outcome, path kind, why): outcome is "mounted", "auth" (no address has a saved item), "keychain" (an item exists but could not
    be read: locked, error, or a hung read), "denied" (the library Mac refused the account), "unreachable" (nothing found or
    answering) or "failed" (transient). Only addresses with a saved item are tried, Thunderbolt first; <server>.local last, only
    when it has its own item. A hung Keychain read stops the run (no second prompt)."""
    cands = candidates(cfg, run, connect)
    if not cands:
        return "unreachable", None, None
    cands = cands + [(cfg["server"] + ".local", "other")]
    with_item = [(h, k) for h, k in cands if has_saved_item(cfg, h, run)]
    if not with_item:
        return "auth", None, None
    seen = []
    why = None
    for host, kind in with_item:
        cls, w = mount_once(cfg, host, run)
        if cls == "mounted":
            return "mounted", kind, None
        if cls == "keychain" and w == "timeout":
            return "keychain", None, "timeout"
        if cls == "failed" and w == "timeout":
            return "failed", None, "timeout"       # no second address after a hung mount: it may still be stuck in the kernel
        if cls == "keychain":
            why = why or w
        seen.append(cls)
    for cls in ("keychain", "denied", "failed"):
        if cls in seen:
            return cls, None, why if cls == "keychain" else None
    return "auth", None, None


# ---------------------------------------------------------------- Darkbloom side
def _snap(home, now):
    import bloom_now as N
    dbk, _ = N.darkbloom_part(home, now)
    try:
        settings = N._settings_safe(home)
    except Exception:  # noqa: BLE001
        settings = {}
    return {"darkbloom": dbk, "settings": settings}


def autopilot_view(snap):
    """(enrolled, paused): from provider.toml's settings and the daemon state; either one saying so is enough. paused is None when
    neither source has the key (unknown: never read as "not paused")."""
    prov = (snap.get("settings") or {}).get("provider") or {}
    live = (snap.get("darkbloom") or {}).get("autopilot") or {}
    enrolled = prov.get("backend.model_autopilot.enabled") is True or live.get("enabled") is True
    said = [v for v in (prov.get("backend.model_autopilot.paused"), live.get("paused")) if isinstance(v, bool)]
    return enrolled, (any(said) if said else None)


def client_python(agents_dir=None):
    """The Python this Mac's share LaunchAgent runs (read from its plist), else the one running this code. Hints that tell the owner
    to run a command use it, never a bare /usr/bin/python3 (without the Command Line Tools that opens an install dialog)."""
    plist = Path(agents_dir or (Path.home() / "Library" / "LaunchAgents")) / "dev.bloom-ledger.share.plist"
    try:
        with open(str(plist), "rb") as f:
            exe = plistlib.load(f).get("ProgramArguments", [None])[0]
        if isinstance(exe, str) and os.path.isabs(exe) and os.access(exe, os.X_OK):
            return exe
    except Exception:  # noqa: BLE001 - no plist, or an odd one: fall back
        pass
    return sys.executable


def _bin(binary):
    return binary or C.darkbloom_bin()


def autopilot_cmd(binary, action):
    return [binary, "autopilot", action]


def _limit(d, key):
    """(ok, value): a limit absent from the downloads object means unlimited (None); present, it must be a non-negative int (a bool is
    not one). Anything else makes the whole status unreadable."""
    if key not in d:
        return True, None
    v = d[key]
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return True, v
    return False, None


def parse_downloads(text):
    """{"on": bool, "max_storage_gb": int|None, "max_models": int|None} from `darkbloom autopilot status --json`, or None when the
    shape is not exactly what Darkbloom 0.10 prints: top level `downloads` is an object, `enabled` a real bool, and `max_storage_gb`
    / `max_models` each absent (no limit) or a non-negative int. No searching for look-alike keys."""
    try:
        d = json.loads(text)
    except ValueError:
        return None
    node = d.get("downloads") if isinstance(d, dict) else None
    if not isinstance(node, dict) or not isinstance(node.get("enabled"), bool):
        return None
    ok1, store = _limit(node, "max_storage_gb")
    ok2, models = _limit(node, "max_models")
    if not (ok1 and ok2):
        return None
    return {"on": node["enabled"], "max_storage_gb": store, "max_models": models}


def read_downloads_ex(run, bin_):
    """(downloads or None, "ok"|"shape"|"exit"): "exit" is a status command that failed or timed out, "shape" one that ran but printed
    something other than the expected object."""
    rc, out = run([bin_, "autopilot", "status", "--json"], CMD_TIMEOUT_S)
    if rc != 0:
        return None, "exit"
    dl = parse_downloads(out)
    return dl, ("ok" if dl is not None else "shape")


def read_downloads(run, bin_):
    return read_downloads_ex(run, bin_)[0]


def downloads_cmd(bin_, action, limits=None):
    argv = [bin_, "autopilot", "downloads", action]
    if action == "enable" and limits:
        if limits.get("max_storage_gb") is not None:
            argv += ["--max-storage-gb", str(int(limits["max_storage_gb"]))]
        if limits.get("max_models") is not None:
            argv += ["--max-models", str(int(limits["max_models"]))]
    return argv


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


# ---------------------------------------------------------------- the macOS privacy prompt (read-only detection)
# AUTHREQ_RESULT lines carry only the msgID and the answer, not the app id, so they are fetched too and matched to prompts by msgID
PROMPT_PREDICATE = ('process == "tccd" AND ((eventMessage CONTAINS "AUTHREQ_PROMPTING" AND eventMessage CONTAINS "io.darkbloom.provider") '
                    'OR eventMessage CONTAINS "AUTHREQ_RESULT")')


def prompt_argv():
    return [LOG_BIN, "show", "--last", "15m", "--predicate", PROMPT_PREDICATE,
            "--style", "compact"]


def prompt_pending(text):
    """True when the unified log shows a network-volume access prompt for the Darkbloom provider with no result yet (tccd
    AUTHREQ_PROMPTING without a later AUTHREQ_RESULT for the same msgID)."""
    prompting, results = [], set()
    for line in text.splitlines():
        m = MSGID_RE.search(line)
        mid = m.group(1) if m else None
        if "AUTHREQ_PROMPTING" in line and "kTCCServiceSystemPolicyNetworkVolumes" in line and "io.darkbloom.provider" in line:
            prompting.append(mid or ("?%d" % len(prompting)))
        elif "AUTHREQ_RESULT" in line and mid:
            results.add(mid)
    return any(mid not in results for mid in prompting)


def check_prompt(run):
    """True (an unanswered prompt), False, or None when the read hit the output cap: the result line of a prompt may be in the part that
    was cut off, so a truncated read says nothing."""
    rc, out = run(prompt_argv(), LOG_TIMEOUT_S)
    if rc == 0 and len(out.encode("utf-8", "replace")) >= OUT_CAP:
        return None
    return rc == 0 and prompt_pending(out)


# ---------------------------------------------------------------- the effective models location (doctor, read-only)
def parse_location(text):
    for line in text.splitlines():
        k, _, v = line.partition(":")
        if k.strip().lower() == "effective location" and v.strip():
            return v.strip()
    return None


def location_status(cfg, run, binary=None):
    """("ok"|"different"|"unknown", effective path). Runs `darkbloom models location` with no arguments and no tty, which only prints
    status; it never sets, resets or reads anything from the environment."""
    bin_ = _bin(binary)
    if not bin_:
        return "unknown", None
    rc, out = run([bin_, "models", "location"], CMD_TIMEOUT_S)
    eff = parse_location(out) if rc == 0 else None
    if not eff:
        return "unknown", None
    got, want = os.path.normpath(os.path.expanduser(eff)), weights_path(cfg)
    if _same_path(got, want):
        return "ok", eff
    rg, rw = _realpath(got, run), _realpath(want, run)     # a symlinked parent still names the same folder
    if rg is None or rw is None:
        return "unknown", eff
    return ("ok" if _same_path(rg, rw) else "different"), eff


def _realpath(path, run):
    """os.path.realpath of `path`, resolved in a child process with a hard timeout (the path may be under a dead share); None when
    that failed."""
    rc, out = run([sys.executable, CHILD, "realpath", path], LOOKUP_TIMEOUT_S)
    lines = out.splitlines() if rc == 0 else []
    return os.path.normpath(lines[-1]) if lines and lines[-1].startswith("/") else None


# ---------------------------------------------------------------- one run
def _note(st, state, now, kind=None):
    if st.get("state") != state:
        st["state"], st["since"] = state, now
    if kind:
        st["path"] = kind


def step(home, client_dir, now=None, run=_run, connect=_connect, binary=None, snap_fn=None, clock=None):
    """One run of the watch. Returns the status block (also what bloom-now posts), or None when the module is off. `clock` is the
    wall clock for renewing the hold and the tick deadline (tests pass one); `now` is the tick's start."""
    cur = clock or ((lambda: now) if now is not None else time.time)
    now = cur() if now is None else now
    cfg = config(client_dir)
    if cfg is None:
        return wind_down(home, cur(), run, binary, snap_fn or (lambda: _snap(home, now)))
    how, lock_fd = _lock(home)
    if how == "busy":                           # --reset-keychain-hold is editing the state: this run is skipped, the next one goes on
        return status_block(home, client_dir, now)
    try:
        return _step_locked(home, client_dir, cfg, now, cur, run, connect, binary, snap_fn)
    finally:
        _unlock(lock_fd)


def _step_locked(home, client_dir, cfg, now, cur, run, connect, binary, snap_fn):
    st = load_state(home)
    if st.get("down_since") is not None:        # renew the hold first, with the current time: a slow tick cannot outlive it
        st["hold"] = "ours" if hold(home, cur()) else "other"
    deadline = cur() + TICK_BUDGET_S

    def guarded(argv, timeout):
        if cur() > deadline:
            raise TickOver()
        return run(argv, timeout)

    guarded.raw = run
    guarded.check = lambda: _over(cur, deadline)

    def guarded_connect(ip):
        if cur() > deadline:
            raise TickOver()
        return connect(ip)

    snap_fn = snap_fn or (lambda: _snap(home, now))
    try:
        _tick(home, cfg, st, now, cur, guarded, guarded_connect, binary, snap_fn)
    except TickOver:
        st["updated"] = now
    save_state(home, st)
    return status_block(home, client_dir, now)


def _over(cur, deadline):
    if cur() > deadline:
        raise TickOver()


def _tick(home, cfg, st, now, cur, run, connect, binary, snap_fn):
    table = read_mounts(run)
    if table is None:                       # cannot read the mount table: change nothing this run
        st["updated"] = now
        return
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
    if where == "none":
        guard_mount_point(cfg["mount_point"])    # nothing is mounted here: keep the folder unwritable
    if where == "none" and st.get("kc_hold"):
        result = "keychain_denied"           # a Keychain read hung: no -w read again (a dialog may be on the screen) until reset
        st["why"] = "timeout"
    elif where == "none" and now >= st.get("next_try", 0):
        outcome, kind, why = try_mount(cfg, run, connect)
        if outcome == "mounted":
            mounted_now = True
            st["mounts"] = [t for t in st["mounts"] if now - t < DAY_S] + [now]
            health = probe(cfg, run)
            if health == "ok":
                result = "ok"
                _note(st, "up", now, kind)
                st.pop("next_try", None)
                st.pop("why", None)
            else:
                if unmount(cfg, run):        # our own mount just made: leave nothing wrong mounted
                    guard_mount_point(cfg["mount_point"])      # only when it is really gone: never chmod under a mount
                result = "wrong_marker" if health == "wrong_marker" else "dead"
                st["next_try"] = now + WRONG_MARKER_RETRY_S
        elif outcome == "auth":
            result = "no_saved_item"
            st["next_try"] = now + AUTH_RETRY_S
        elif outcome == "keychain":
            result = "keychain_denied"
            st["why"] = why
            st["next_try"] = now + AUTH_RETRY_S
            if why == "timeout":
                st["kc_hold"] = True
        elif outcome == "denied":
            result = "denied"
            st["next_try"] = now + AUTH_RETRY_S
        elif outcome == "failed":
            result = "remounting"
            if why == "timeout":
                st["next_try"] = now + TIMEOUT_RETRY_S      # a hung mount_smbfs: stop mounting for a few minutes
        else:
            result = "missing"
    elif where == "none" and st.get("state") in ("no_saved_item", "keychain_denied", "denied", "wrong_marker",
                                                                      "remounting"):
        result = st["state"]                 # waiting for the next try: keep saying why
    if result == "ok" and not mounted_now:
        _note(st, "up", now, st.get("path"))
    st["updated"] = now

    if result == "ok":
        st.pop("kc_hold", None)
        st["last_up"] = now
        _up(home, st, now, cur, run, binary, snap_fn)
        _prompt_watch(st, now, run, snap_fn)
    else:
        state = {"wrong_marker": "wrong_marker", "no_saved_item": "no_saved_item", "keychain_denied": "keychain_denied",
                 "denied": "denied", "remounting": "remounting"}.get(result)
        if state is None:
            state = "remounting" if where == "ours" and health == "dead" and st.get("dead_since") else "down"
        _note(st, state, now)
        if state != "keychain_denied":
            st.pop("why", None)
        st.pop("privacy_prompt", None)
        _down(home, st, now, cur, run, binary, snap_fn)


def _prompt_watch(st, now, run, snap_fn):
    """The share is mounted but Darkbloom's daemon is not running: look (read-only, at most every PROMPT_CHECK_S) for the unanswered
    macOS network-volume privacy prompt. Nothing here answers, dismisses or scripts it."""
    try:
        running = (snap_fn().get("darkbloom") or {}).get("state_file") == "ok"
    except Exception:  # noqa: BLE001
        return
    if running:
        st.pop("privacy_prompt", None)
        st.pop("prompt_checked", None)
        return
    if now - st.get("prompt_checked", -10 ** 9) >= PROMPT_CHECK_S:
        st["prompt_checked"] = now
        seen = check_prompt(run)
        if seen is not None:                 # a truncated read leaves what was known
            st["privacy_prompt"] = seen


def _settle_pending(st, enrolled_paused):
    """A crash between running a command and saving its result left a pending flag: decide from what Darkbloom says now. An unknown
    read keeps the flag for a run that can tell (dropping it would turn our pause into the owner's on the next run)."""
    if enrolled_paused is None:
        return
    if st.pop("pause_pending", None) and not st.get("paused_by_us") and enrolled_paused:
        st["paused_by_us"] = True


def _down(home, st, now, cur, run, binary, snap_fn):
    if st.get("down_since") is None:
        st["down_since"] = now
        st["resume_fail"] = 0
        st["dl_fail"] = 0
    st["hold"] = "ours" if hold(home, cur()) else "other"
    bin_ = _bin(binary)
    if not bin_:
        return
    try:
        enrolled, paused = autopilot_view(snap_fn())
    except Exception:  # noqa: BLE001 - not knowing Autopilot's state means leaving it alone
        return
    if st.get("pause_pending"):
        _settle_pending(st, paused)
    if not enrolled:
        return
    if not st.get("paused_by_us"):
        if paused:
            st["owner_pause"] = True         # the owner's pause: never ours to resume
        elif paused is None:
            pass                             # unknown: not "not paused", so no pause from us (tried again next run)
        elif not st.get("owner_pause"):
            st["pause_pending"] = True       # saved before the command: a crash between the pause and the state save is still ours
            save_state(home, st)
            rc, _ = run(autopilot_cmd(bin_, "pause"), CMD_TIMEOUT_S)
            if rc == 0:
                st.pop("pause_pending", None)
                st["paused_by_us"] = True
            # else the flag stays: a pause that timed out or failed may still have taken effect; the next run settles it from
            # what Darkbloom says (paused -> ours, not paused -> dropped and tried again)
    _down_downloads(home, st, run, bin_)


def _down_downloads(home, st, run, bin_):
    """Autopilot downloads are off while the share is gone: record whether they were on and their limits, then disable. Already off
    stays off (never ours to re-enable)."""
    if st.get("dl_by_us") or st.get("dl_off_before"):
        return
    dl, kind = read_downloads_ex(run, bin_)
    if kind == "exit":                       # the command failed: reported as unknown only once it has failed DL_EXIT_TICKS runs in a row
        st["dl_exit_fails"] = st.get("dl_exit_fails", 0) + 1
        st["dl_unknown"] = st["dl_exit_fails"] >= DL_EXIT_TICKS
    else:
        st.pop("dl_exit_fails", None)
        st["dl_unknown"] = dl is None        # reported as downloads: unknown (the status shape was not the expected one)
    if st.get("dl_pending"):                 # a crash between the disable and the state save
        if dl is None:
            return
        if dl["on"]:
            st.pop("dl_pending", None)       # the disable never happened
            st.pop("dl_limits", None)
        else:
            st["dl_by_us"] = True
            st.pop("dl_pending", None)
            return
    if dl is None:
        return                               # unknown: touch nothing, try again next run
    if not dl["on"]:
        st["dl_off_before"] = True
        return
    st["dl_limits"] = {"max_storage_gb": dl["max_storage_gb"], "max_models": dl["max_models"]}
    st["dl_pending"] = True
    save_state(home, st)
    rc, _ = run(downloads_cmd(bin_, "disable"), CMD_TIMEOUT_S)
    if rc == 0:
        st.pop("dl_pending", None)
        st["dl_by_us"] = True
    # else the pending flag and the limits stay: a disable that timed out or failed may still have taken effect (likely when the
    # share is dead); the next run settles it from what Darkbloom says (off -> ours, on -> dropped and tried again)


def _baseline(st, snap_fn):
    """Remember the provider's start time while the share is healthy: the reference for "it restarted while the share was down"."""
    try:
        dbk = snap_fn()["darkbloom"]
    except Exception:  # noqa: BLE001
        return
    if dbk.get("state_file") == "ok" and isinstance(dbk.get("started_at"), str):
        st["provider_started"] = dbk["started_at"]


def _ours_pending(st):
    return any(st.get(k) for k in ("paused_by_us", "pause_pending", "dl_by_us", "dl_pending", "restart_pending"))


def _resume_pause(st, run, bin_, snap_fn, once=False):
    """Resume Autopilot only if the pause is ours. True when nothing is left to do. An unreadable or unknown state is never "the
    owner resumed it": our record stays and the next run tries again (up to RESUME_TRIES). Giving up, and the one-shot paths (the
    feature turned off), send exactly one `autopilot resume` for a pause that is ours (or may be, when its command was pending)."""
    pending = bool(st.get("pause_pending")) and not st.get("paused_by_us")
    if not (st.get("paused_by_us") or st.get("pause_pending")):
        return True
    try:
        paused_now = autopilot_view(snap_fn())[1]
    except Exception:  # noqa: BLE001
        paused_now = None
    unknown = paused_now is None
    if unknown:
        if not once:
            st["resume_fail"] = st.get("resume_fail", 0) + 1
            if st["resume_fail"] < RESUME_TRIES:
                return False
    elif pending:
        st.pop("pause_pending", None)
        if not paused_now:
            return True                      # the pause never happened
        st["paused_by_us"] = True
    if paused_now is False:
        st["paused_by_us"] = False           # the owner already resumed it
        return True
    if not bin_:
        return False
    rc, _ = run(autopilot_cmd(bin_, "resume"), CMD_TIMEOUT_S)
    if rc == 0:
        st.pop("pause_pending", None)
        st["paused_by_us"] = False
        return True
    st["resume_fail"] = st.get("resume_fail", 0) + 1
    if once or st["resume_fail"] >= RESUME_TRIES:      # give up after a few runs; the owner can resume it
        st.pop("pause_pending", None)
        st["paused_by_us"] = False
        return True
    return False


def _restore_downloads(st, run, bin_, once=False):
    """Enable downloads again with the limits recorded when we turned them off. True when nothing is left to do."""
    if not (st.get("dl_by_us") or st.get("dl_pending")):
        return True
    if not bin_:
        return False
    dl = read_downloads(run, bin_)
    if st.get("dl_pending") and not st.get("dl_by_us"):
        st.pop("dl_pending", None)
        if dl is not None and dl["on"]:
            st.pop("dl_limits", None)
            return True                      # the disable never happened
        st["dl_by_us"] = True
    if dl is not None and dl["on"]:
        st["dl_by_us"] = False               # already back on (the owner did it)
        st.pop("dl_limits", None)
        return True
    rc, _ = run(downloads_cmd(bin_, "enable", st.get("dl_limits")), CMD_TIMEOUT_S)
    if rc == 0:
        st["dl_by_us"] = False
        st.pop("dl_limits", None)
        return True
    st["dl_fail"] = st.get("dl_fail", 0) + 1
    if once or st["dl_fail"] >= RESUME_TRIES:
        st["dl_by_us"] = False
        st.pop("dl_limits", None)
        return True
    return False


def _clear_down_state(st):
    for k in ("down_since", "restart_checked", "resume_fail", "dl_fail", "owner_pause", "dl_off_before", "hold", "dl_limits", "dl_unknown", "dl_exit_fails"):
        st.pop(k, None)


def _up(home, st, now, cur, run, binary, snap_fn):
    if st.get("down_since") is None and not _ours_pending(st):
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
        was, now_started = st.get("provider_started"), dbk.get("started_at")
        if dbk.get("state_file") == "ok" and was and now_started and now_started != was and _nothing_loaded(dbk):
            st["restart_pending"] = now
    done = _resume_pause(st, run, bin_, snap_fn)
    done = _restore_downloads(st, run, bin_) and done
    if done and st.get("restart_pending"):
        if now - st["restart_pending"] > RESTART_PENDING_S:
            st.pop("restart_pending", None)
        elif recent_restart(home, now):
            st.pop("restart_pending", None)
        elif bin_ and not foreign_hold(home, now):
            try:
                ok = _quiet(snap_fn(), home, now)
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                getattr(run, "check", lambda: None)()       # past the tick deadline: do nothing now, retry next run (no claim, no record)
                claimed = W.claim_marker(_paths(home), W.RESTART_MARKER_S, "models share restart", OWNER, cur())
                if ok and claimed:
                    record_restart(home, now)
                    getattr(run, "raw", run)([bin_] + RB.RESTART_ARGV, RESTART_TIMEOUT_S)    # recorded, so it runs
                    st.pop("restart_pending", None)
                else:
                    st["hold"] = "other"     # another owner holds the marker: no restart from us this run
    if done and not st.get("restart_pending"):
        release(home)
        _clear_down_state(st)
        _baseline(st, snap_fn)
    else:
        st["hold"] = "ours" if hold(home, cur()) else "other"


def wind_down(home, now, run, binary, snap_fn):
    """The feature is off (or its config is invalid). If a pause, a downloads switch-off or a hold of ours is still in place from
    when it was on, undo them once (one try each) and clear our state; otherwise do nothing and run nothing. Returns None."""
    st = load_state(home)
    if not (_ours_pending(st) or st.get("down_since") is not None or st.get("hold")):
        return None
    bin_ = _bin(binary)
    _resume_pause(st, run, bin_, snap_fn, once=True)
    _restore_downloads(st, run, bin_, once=True)
    release(home)
    for k in ("paused_by_us", "pause_pending", "dl_by_us", "dl_pending", "restart_pending", "next_try", "privacy_prompt", "kc_hold"):
        st.pop(k, None)
    _clear_down_state(st)
    st["state"], st["updated"] = "disabled", now
    save_state(home, st)
    return None


# ---------------------------------------------------------------- what the status post carries
def status_block(home, client_dir, now=None):
    """{"state", "path", "since", "down_s", "mounts_24h", "last_up", "paused_autopilot", "downloads_off", "privacy_prompt", "why",
    "age_s"}: enums, booleans, a path kind, counts and timestamps. No address, name, path or key. Reads only the state file."""
    now = time.time() if now is None else now
    if not enabled(client_dir):
        return {"state": "disabled"}
    st = load_state(home)
    state = {"no_saved_item": "needs_password"}.get(st.get("state"), st.get("state"))   # the stored name avoids the word password
    state = state if state in STATES else "down"
    out = {"state": state, "path": st.get("path") if st.get("path") in PATHS else None,
           "mounts_24h": len([t for t in st["mounts"] if now - t < DAY_S]),
           "paused_autopilot": bool(st.get("paused_by_us")), "downloads_off": bool(st.get("dl_by_us"))}
    if st.get("dl_unknown") is True and st.get("down_since") is not None:
        out["downloads"] = "unknown"
    if state == "keychain_denied" and st.get("why") in WHYS:
        out["why"] = st["why"]
    if st.get("privacy_prompt") is True:
        out["privacy_prompt"] = True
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


def reset_keychain_hold(home, wait_s=None, out=print):
    """Clear the Keychain hold under the same lock a run holds, then read the state back: the message says what really happened
    (a run still in progress is waited for, up to RESET_WAIT_S, and never overwrites this). Returns the exit code."""
    how, fd = _lock(home, RESET_WAIT_S if wait_s is None else wait_s)
    if how != "ok":
        out("a run is in progress (or the lock file cannot be opened): the keychain hold was NOT cleared; run this again in a minute"
            if how == "busy" else "cannot open the lock file in the ledger folder: the keychain hold was NOT cleared")
        return 1
    try:
        st = load_state(home)
        had = st.get("kc_hold") is not None
        for k in ("kc_hold", "next_try", "why"):
            st.pop(k, None)
        save_state(home, st)
        left = load_state(home)
    except OSError:
        out("the state file could not be written: the keychain hold was NOT cleared")
        return 1
    finally:
        _unlock(fd)
    if left.get("kc_hold") is not None:
        out("the keychain hold is still set: NOT cleared; run this again")
        return 1
    out("keychain hold cleared; the next run reads the Keychain again" if had else "there was no keychain hold; nothing to clear")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "--write-marker":
        print(write_marker(argv[1]))
        return 0
    if len(argv) >= 2 and argv[0] == "--write-config":
        keys = ("server", "share", "mount_point", "weights_subdir", "marker_id", "user")
        vals = dict(zip(keys, argv[2:8]))
        if len(argv) > 8 and argv[8]:
            vals["read_only"] = argv[8] == "true"
        if len(argv) > 9 and argv[9]:
            vals["addresses"] = [a for a in argv[9].split(",") if a]
        return 0 if write_config(argv[1], vals) else 1
    import bloom_ledger as LG
    home = LG.home_dir()
    if argv[:1] == ["--wind-down"]:
        wind_down(home, time.time(), _run, None, lambda: _snap(home, time.time()))
        return 0
    if argv[:1] == ["--reset-keychain-hold"]:
        return reset_keychain_hold(home)
    block = step(home, HERE)
    if "--print" in argv:
        print(json.dumps(block, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
