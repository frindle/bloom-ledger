#!/usr/bin/env python3
"""Shared pure helpers for the Darkbloom power + earnings bookkeeping tools (stdlib only).

Used by bloom-power-log.py (sampler), bloom-earnings-archive.py (earnings poller) and
bloom-power-report.py (monthly report). Everything here is pure or takes explicit paths so the
tests can run against temp dirs; nothing here talks to Darkbloom, binds a port or needs sudo.
This is bookkeeping data, not tax advice.
"""
import csv
import datetime as dt
import ipaddress
import json
import os
import plistlib
import re
import statistics
import time
from pathlib import Path

HOME_DIR = Path(os.environ.get("BLOOM_POWER_HOME") or Path.home() / ".darkbloom")
POWER_DIRNAME = "power"
ARCHIVE_DIRNAME = "earnings-archive"

POWER_COLUMNS = [
    "ts_utc", "interval_s", "samples", "power_ok", "avg_w", "max_w", "wh",
    "dbk_up", "dbk_state", "inference_active_frac", "requests_delta", "tokens_delta",
    "warm_models", "load_transition_active", "gpu_pct", "other_work", "other_procs", "note",
] + [
    # daemon-state.json snapshot columns (2026-10-30), APPENDED so older readers keep working. A month file whose
    # header predates them keeps its own header (csv_columns_for); the columns start with the next month's file.
    "machine_id", "daemon_started_at", "coordinator_connected", "coordinator_since",
    "requests_served", "tokens_generated", "prompt_tokens_processed", "cached_input_tokens", "reasoning_tokens",
    "usage_gaps", "cancellations_partial_complete", "resident_seconds",
]
DAEMON_STAT_KEYS = ("requests_served", "tokens_generated", "prompt_tokens_processed", "cached_input_tokens",
                    "reasoning_tokens", "usage_gaps", "cancellations_partial_complete")
DAEMON_COLUMNS = POWER_COLUMNS[POWER_COLUMNS.index("machine_id"):]
# Network bytes and sandbox jobs (2026-11-03). The main power-log header does NOT carry these columns (bloom-ledger
# reads them from the sidecar files below, written every minute by bridge_row), so the power-log CSV is unchanged.
# gpu_* = Darkbloom provider service; sandbox_* = Sandbox agent + workers (carry job VM traffic); total_* = the whole
# machine. Since 2026-11-19 every figure counts INTERNET traffic only (flows whose remote end is a public address).
# Before that, total_* was the en* link counters (LAN included: Time Machine, file shares) and gpu_*/sandbox_* counted
# every non-loopback flow of the process. The net-bytes sidecar's net_scope column marks the rows written since;
# a row without it (or blank) is an older "all traffic incl. LAN" row. Older rows are never rewritten.
NET_COLUMNS = ["gpu_bytes_in", "gpu_bytes_out", "sandbox_bytes_in", "sandbox_bytes_out", "total_bytes_in", "total_bytes_out"]
NET_SCOPE_COLUMN = "net_scope"
NET_SCOPE_INTERNET = "internet"
# The Darkbloom Sandbox agent's status file (rewritten by the agent about every 30 s; READ-ONLY for us).
SANDBOX_STATUS = Path(os.environ.get("BLOOM_SANDBOX_STATUS")
                      or "/Volumes/NVMe-Models/DarkbloomSandbox/agent/status.json")
SANDBOX_PLIST = "~/Library/LaunchAgents/io.darkbloom.sandbox.agent.plist"
SANDBOX_HOME_STATUS = "~/DarkbloomSandbox/agent/status.json"
SANDBOX_LEGACY_STATUS = "/Volumes/NVMe-Models/DarkbloomSandbox/agent/status.json"
SANDBOX_WARN_AGE_S = 900.0     # a status older than this (or no file at all) beside an installed agent is an incident
SANDBOX_PROBLEM_NOTE = "sandbox status problem"
SANDBOX_STALE_S = 300.0        # an older status is a stopped agent's last word: its jobs_running is not counted
SANDBOX_BRIDGE = "sandbox-jobs-{month}.csv"     # power dir: ts_utc,sandbox_jobs while the month file lacks the column
SANDBOX_BRIDGE_COLUMNS = ["ts_utc", "sandbox_jobs"]
# Sandbox processes are Darkbloom business, never the operator's other work: the agent and its worker helpers run from
# DarkbloomSandbox.app; each job's VM runs in a Virtualization.framework XPC service (ppid 1, no link to the job).
SANDBOX_PROCS = ("DarkbloomSandbox", "darkbloom-sandbox", "sandbox-linux-worker", "sandbox-macos-worker")
VM_SERVICE = "com.apple.Virtualization.VirtualMachine"
NET_BRIDGE = "net-bytes-{month}.csv"            # power dir: ts_utc + NET_COLUMNS while the month file lacks them
NET_BRIDGE_COLUMNS = ["ts_utc"] + NET_COLUMNS + [NET_SCOPE_COLUMN]
# Per-process CPU and GPU use (2026-11-06), for splitting a minute between Darkbloom business and the operator's own
# use. Each row says how much CPU time (ms) and CPU energy (mJ, the kernel's per-process energy counter) and GPU time
# (ms, the GPU driver's per-client counter) went to: dbk = the Darkbloom provider (inference runs in it), sbx = the
# Sandbox agent, its workers and its job VMs, own = every other process of the operator's user, sys = GPU clients of
# other users (WindowServer, root daemons) and the sampler's own meters. CPU energy of other users' processes cannot
# be read without root: it is cpu_mj (macmon's whole-CPU energy) minus the three buckets. usage_s = seconds between
# the two counter snapshots (empty columns = not measured, e.g. the first row after a start). dbk_local = 1 when a
# local-endpoint client (the operator's own requests to Darkbloom) was seen: then Darkbloom's use is not all business.
USAGE_COLUMNS = ["usage_s", "dbk_cpu_ms", "dbk_cpu_mj", "dbk_gpu_ms", "sbx_cpu_ms", "sbx_cpu_mj", "sbx_gpu_ms",
                 "own_cpu_ms", "own_cpu_mj", "own_gpu_ms", "sys_gpu_ms", "cpu_mj", "gpu_mj", "dbk_local"]
USAGE_BRIDGE = "usage-{month}.csv"              # power dir: ts_utc + USAGE_COLUMNS (the main header never has them)
USAGE_BRIDGE_COLUMNS = ["ts_utc"] + USAGE_COLUMNS
USAGE_SYS_PROCS = ("macmon", "bloom-power")      # the sampler and its meter: measuring overhead, nobody's work
VM_GPU_SERVICE = "com.apple.gpusw.ParavirtualizedGraphicsGPUTask"   # a VM's GPU work runs in this helper
DARKBLOOM_EXE = re.compile(r"^(?:\S*/)?darkbloom(?:\s|$)")   # the provider binary itself, not a command naming it
BRIDGES = ((SANDBOX_BRIDGE, SANDBOX_BRIDGE_COLUMNS), (NET_BRIDGE, NET_BRIDGE_COLUMNS), (USAGE_BRIDGE, USAGE_BRIDGE_COLUMNS))

# Network bytes (read-only: nettop, no root). A one-shot per-flow nettop snapshot every NETTOP_POLL_S seconds (no -P;
# bloom-power-log.py NettopPoller): each snapshot is a process row followed by that process's connection rows with the
# flow's interface, its two addresses and its byte totals so far; the growth of each flow between two snapshots
# (nettop_snapshot_delta) is one block. Only flows with an INTERNET remote address count (see is_internet_remote); the
# process row's own sum is ignored because it also holds loopback and LAN flows.
# nettop types the Cloudflare WARP tunnel (utun*, where app traffic flows while WARP is on) as "undefined" and the
# physical NICs as "external", so both types are requested. The "whole machine" figure counts a flow only when it
# runs on a physical interface: with WARP on, an app's inner flow is on utun* and WARP's own outer flow to a public
# Cloudflare address is on en*, so the outer flow is counted and the inner one is not (each byte once). The per-process
# gpu/sandbox figures also take a process's utun* flows (the outer flow belongs to the WARP process, not to them) and
# never its outer ones, so they too count each byte once.
# Why snapshots (2026-11-30): on macOS 27 a long-running nettop (delta mode, -s 15) used ~1.4 cores on every Mac,
# mostly kernel time while it waited between blocks, whatever the flags; one snapshot costs ~0.1 s of CPU, so a 5 s
# poll is ~2% of one core. The price: a flow that opens and closes between two snapshots is never seen, and a closed
# flow's bytes since the last snapshot are lost. Measured over 3 min on an M4 Mac against the long-running delta
# reader: darkbloom bytes within 5%, sandbox bytes equal.
NETTOP_POLL_S = 5
NETTOP_CMD = ["/usr/bin/nettop", "-x", "-n", "-L", "1", "-t", "external", "-t", "undefined",
              "-J", "interface,state,bytes_in,bytes_out"]
NETTOP_TIMEOUT_S = 10.0        # a snapshot takes ~0.1 s; one still running after this is killed and the poll skipped
NETTOP_FLOW_MEMORY_S = 120.0   # a flow missing from a snapshot keeps its last totals this long, so a flow that drops
                               # out of one listing and comes back is not counted again from zero
NET_NAME_MAX = 15              # nettop prints at most 15 characters of a process name ("sandbox-macos-w")
NET_SANDBOX_NAMES = tuple(sorted({p[:NET_NAME_MAX] for p in SANDBOX_PROCS + (VM_SERVICE,)}))
DARKBLOOM_SERVICE_CMDS = ("start", "watchdog")     # the `darkbloom <cmd>` processes that are the provider service
NET_MAX_BPS = 5e9              # 40 Gbit/s, above any link here (en0 is 10GbE): more in a block is a glitch, counts 0
# Interfaces that carry another interface's traffic or none off the machine: a flow on one is never "the wire".
# idx-N is what nettop prints when the interface index no longer exists (a socket left on a torn-down tunnel).
NET_TUNNEL_IFACE_RE = re.compile(r"^(?:utun|ipsec|ppp|gif|stf|lo|awdl|llw|bridge|ap|anpi|vmenet|vmnet|feth)\d*$|^idx-\d+$")
# Remote addresses that are not the internet: this host, "this network", RFC1918, CGNAT, link-local, ULA, multicast,
# reserved/broadcast. (Documentation ranges are deliberately NOT here: tests use them as stand-in public addresses.)
NET_NOT_INTERNET = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
    "224.0.0.0/4", "240.0.0.0/4", "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8"))


# the operator's own LLM work shares this Mac. Its power must NOT be attributed to Darkbloom.
# Patterns are matched against the full command line of running processes.
# Generic local-LLM tools are built in. Add your own scripts with BLOOM_OTHER_WORK_PATTERNS (comma-separated regexes).
OTHER_WORK_PATTERNS = [
    r"ollama[ -]runner", r"\bollama runner\b", r"mlx_lm", r"mlx-lm", r"llama-server", r"llama\.cpp", r"comfyui",
] + [p.strip() for p in os.environ.get("BLOOM_OTHER_WORK_PATTERNS", "").split(",") if p.strip()]
HEAVY_CPU_PCT = 150.0          # a non-Darkbloom process this busy also counts as "other work"
IGNORE_HEAVY = ("darkbloom", "macmon", "kernel_task", "WindowServer", "bloom-power")
DBK_LOCAL_PORT = 8000
DBK_LOCAL_JSON = Path.home() / ".darkbloom" / "local.json"
LAN_PEER_NAME = "lan-peer"


def dbk_local_endpoint(path=None):
    """Darkbloom's local API (host, port): base_url of ~/.darkbloom/local.json, else 127.0.0.1:8000.
    BLOOM_DBK_LOCAL_PORT overrides the port. Never raises."""
    host, port = "127.0.0.1", DBK_LOCAL_PORT
    try:
        from urllib.parse import urlsplit
        u = urlsplit(str(json.loads(Path(path or DBK_LOCAL_JSON).read_text()).get("base_url") or ""))
        h, p = u.hostname, u.port
        if h and p and 0 < p < 65536:
            host, port = h, p
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        v = int(os.environ.get("BLOOM_DBK_LOCAL_PORT", "").strip() or 0)
        if 0 < v < 65536:
            port = v
    except ValueError:
        pass
    return host, port


def dbk_local_port():
    return dbk_local_endpoint()[1]


def queue_lanes():
    """Queue lanes that are this Mac's own (BLOOM_QUEUE_LANES, comma list; default darkbloom)."""
    lanes = [x.strip() for x in os.environ.get("BLOOM_QUEUE_LANES", "").split(",") if x.strip()]
    return lanes or ["darkbloom"]
# macOS's own processes never count as the owner's work, however busy they get (indexing, iCloud sync, photo analysis).
SYSTEM_PATH_PREFIXES = ("/System/", "/usr/libexec/", "/usr/sbin/", "/sbin/", "/usr/bin/", "/Library/Apple/")
SYSTEM_MAX_UID = 500           # macOS system accounts (root 0, _spotlight 89, ...) sit below the first human user (501)
SYSTEM_LOG_PCT = 50.0          # a macOS process at least this busy is recorded (other_procs sys=<cpu%>:<name>) but is never other_work
SYSTEM_HEAVY_TAG = "sys="
# Tools that live in /usr/bin but run the owner's own scripts: not system work.
USER_RUNNERS = ("python", "python3", "ruby", "perl", "node", "bash", "zsh", "sh", "osascript", "swift", "java", "php")


def is_system_process(cmd, uid=None):
    """True for a macOS system process: an executable under a system path, or one owned by a system account (uid < 500)."""
    cmd = cmd or ""
    if cmd.startswith(SYSTEM_PATH_PREFIXES):
        base = os.path.basename(cmd.split(" ")[0])
        return not (cmd.startswith("/usr/bin/") and base.rstrip("0123456789.") in USER_RUNNERS)
    try:
        return uid is not None and 0 <= int(uid) < SYSTEM_MAX_UID
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- time helpers
def utc_iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    s = str(s).strip().replace("Z", "+00:00")
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def month_of(ts_utc_str):
    return str(ts_utc_str)[:7]


# ---------------------------------------------------------------- atomic append
def append_line(path, line):
    """One O_APPEND write per record: records never interleave or tear (single write < PIPE_BUF-ish,
    and O_APPEND positions atomically on a local fs). Creates parent dirs."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (line.rstrip("\n") + "\n").encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def render_csv_row(cols, row):
    vals = []
    for c in cols:
        v = row.get(c, "")
        v = "" if v is None else str(v)
        if any(ch in v for ch in ',"\n'):
            v = '"' + v.replace('"', '""') + '"'
        vals.append(v)
    return ",".join(vals) + "\n"


def append_csv_row(path, columns, row):
    """Append one CSV row; the header goes in the SAME write that creates the file (O_EXCL), so a new
    month's file is never headerless and concurrent writers never double the header."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    hdr = ",".join(columns) + "\n"
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL, 0o644)
        data = hdr + render_csv_row(columns, row)
    except FileExistsError:
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND, 0o644)
        if os.fstat(fd).st_size == 0:
            data = hdr + render_csv_row(columns, row)
        else:
            data = render_csv_row(csv_columns_for(path, columns), row)
    try:
        os.write(fd, data.encode())
    finally:
        os.close(fd)


_SCOPE_HEADER_SEEN = set()      # sidecar paths known to carry a header line with net_scope (this process)


def append_net_row(path, columns, row):
    """append_csv_row for the net-bytes sidecar, which gained the net_scope column on 2026-11-19. A month file that
    began before then keeps its old first line (its bytes are already shipped and hashed), so the first row written
    after the change is preceded, in the SAME write, by a second header line carrying net_scope; ingest switches
    columns at a header line. Rows above that line have no net_scope: older "all traffic incl. LAN" rows."""
    path = Path(path)
    try:
        with open(path, newline="") as fh:
            first = fh.readline()
            if not first.endswith("\n"):
                return append_csv_row(path, columns, row)
            head = next(csv.reader([first]), [])
            if not head or NET_SCOPE_COLUMN in head:
                return append_csv_row(path, columns, row)
            if path in _SCOPE_HEADER_SEEN:
                return append_csv_row_as(path, columns, row)
            for ln in fh:
                if ln.startswith("ts_utc,") and NET_SCOPE_COLUMN in ln:
                    _SCOPE_HEADER_SEEN.add(path)
                    return append_csv_row_as(path, columns, row)
    except OSError:
        return append_csv_row(path, columns, row)
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND, 0o644)
    try:
        os.write(fd, (",".join(columns) + "\n" + render_csv_row(columns, row)).encode())
    finally:
        os.close(fd)
    _SCOPE_HEADER_SEEN.add(path)


def append_csv_row_as(path, columns, row):
    """Append a row with exactly `columns` (the file's first line is not consulted)."""
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND, 0o644)
    try:
        os.write(fd, render_csv_row(columns, row).encode())
    finally:
        os.close(fd)


def power_log_path(base, ts_utc_str):
    return Path(base) / POWER_DIRNAME / f"power-log-{month_of(ts_utc_str)}.csv"


# ---------------------------------------------------------------- Darkbloom state signals
def classify_state(dbk_up, inference_frac, requests_delta, tokens_delta):
    """off = provider process not up; serving = the daemon reported inference_active at any poll in
    the interval OR its served counters advanced; idle = up but neither (online, waiting for work)."""
    if not dbk_up:
        return "off"
    if (inference_frac or 0) > 0 or (requests_delta or 0) > 0 or (tokens_delta or 0) > 0:
        return "serving"
    return "idle"


def counter_delta(prev, cur):
    """Delta of a monotonically growing counter. A reset (provider restart) -> the new value counts
    as the delta; unknown previous -> 0 (no baseline yet)."""
    if prev is None or cur is None:
        return 0
    return cur - prev if cur >= prev else cur


DAEMON_STATE_MAX_AGE_S = 45.0    # daemon-state.json older than this says nothing (read_daemon_state, read_running_requests)


def read_daemon_state(path, now, max_age_s=DAEMON_STATE_MAX_AGE_S):
    """Return dict(ok, pid, inference_active, request_work_pending, requests, tokens, warm_models,
    load_transition_active, age_s). ok=False when missing/corrupt/stale (never raises)."""
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {"ok": False}
    try:
        age = now - float(d.get("written_at", 0))
    except (TypeError, ValueError):
        age = 1e9
    st = d.get("stats") or {}
    return {
        "ok": age <= max_age_s,
        "age_s": age,
        "pid": d.get("pid"),
        "inference_active": bool(d.get("inference_active")),
        "request_work_pending": bool(d.get("request_work_pending")),
        "requests": st.get("requests_served"),
        "tokens": st.get("tokens_generated"),
        "warm_models": list(d.get("warm_models") or []),
        "load_transition_active": bool(d.get("load_transition_active")),
        "extra": daemon_fields(d),
    }


def daemon_fields(d):
    """The DAEMON_COLUMNS values from one parsed daemon-state.json dict. Never raises; anything missing or of the
    wrong type becomes "" (bool is not a number here)."""
    if not isinstance(d, dict):
        d = {}
    out = {}
    # machine_id
    try:
        mid = d["trust"]["authorization"]["machine_id"]
        out["machine_id"] = mid.strip() if isinstance(mid, str) else ""
    except Exception:
        out["machine_id"] = ""
    # daemon_started_at
    try:
        sa = d["started_at"]
        if isinstance(sa, bool) or not isinstance(sa, (int, float)) or sa <= 0:
            out["daemon_started_at"] = ""
        elif sa > 1e11:
            out["daemon_started_at"] = utc_iso(sa / 1000.0)
        else:
            out["daemon_started_at"] = utc_iso(sa)
    except Exception:
        out["daemon_started_at"] = ""
    # coordinator_connected
    try:
        cc = d["coordinator_connection"]["connected"]
        out["coordinator_connected"] = int(cc) if isinstance(cc, bool) else ""
    except Exception:
        out["coordinator_connected"] = ""
    # coordinator_since
    try:
        cs = d["coordinator_connection"]["since"]
        if isinstance(cs, bool) or not isinstance(cs, (int, float)) or cs <= 0:
            out["coordinator_since"] = ""
        elif cs > 1e11:
            out["coordinator_since"] = utc_iso(cs / 1000.0)
        else:
            out["coordinator_since"] = utc_iso(cs)
    except Exception:
        out["coordinator_since"] = ""
    # DAEMON_STAT_KEYS counters
    for k in DAEMON_STAT_KEYS:
        try:
            v = d["stats"][k]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                out[k] = ""
            else:
                out[k] = int(v)
        except Exception:
            out[k] = ""
    # resident_seconds
    try:
        rm = d["autopilot_state"]["resident_models"]
        if isinstance(rm, list):
            total = 0
            for item in rm:
                if isinstance(item, dict):
                    rs = item.get("resident_seconds")
                    if isinstance(rs, bool) or not isinstance(rs, (int, float)):
                        pass  # counts as 0
                    else:
                        total += int(rs)
                # non-dict items count as 0
            out["resident_seconds"] = total
        else:
            out["resident_seconds"] = ""
    except Exception:
        out["resident_seconds"] = ""
    return out




def csv_columns_for(path, columns):
    """Columns to use when appending to an EXISTING csv file: the file's own header when its first line is a
    complete, non-empty header (an older, shorter header keeps the file consistent: the newer fields are left out
    until the next month's file starts); otherwise `columns`. Never raises."""
    try:
        with open(path, newline="") as fh:
            first_line = fh.readline()
    except OSError:
        return list(columns)
    if not first_line.endswith("\n"):
        return list(columns)
    header = next(csv.reader([first_line]), [])
    if not header or any(field.strip() == "" for field in header):
        return list(columns)
    return header


# ---------------------------------------------------------------- Darkbloom Sandbox
def sandbox_plist_status(plist=SANDBOX_PLIST):
    """status.json beside the Sandbox agent's config, from the LaunchAgent's ProgramArguments (only that key is read):
    a `--config <path>` / `--config=<path>` argument, else an argument naming agent.json. The Sandbox installer's plist
    is `/bin/sh -c '... --args agent --config "$config"' <exe> <app> <log> <agent.json>`, so there the path only
    appears positionally. None when nothing matches."""
    try:
        import plistlib
        with open(os.path.expanduser(plist), "rb") as fh:
            args = [a for a in (plistlib.load(fh).get("ProgramArguments") or []) if isinstance(a, str)]
        for i, a in enumerate(args):
            if a == "--config" and i + 1 < len(args):
                return Path(os.path.expanduser(args[i + 1])).parent / "status.json"
            if a.startswith("--config="):
                return Path(os.path.expanduser(a[9:])).parent / "status.json"
        for a in reversed(args):
            p = Path(os.path.expanduser(a))
            if p.name == "agent.json":
                return p.parent / "status.json"
    except Exception:
        pass
    return None


def sandbox_status_candidates(env=None, plist=SANDBOX_PLIST):
    """status.json locations in priority order: $BLOOM_SANDBOX_STATUS, the LaunchAgent's --config dir, ~/DarkbloomSandbox, legacy."""
    env = os.environ if env is None else env
    out = [Path(env["BLOOM_SANDBOX_STATUS"])] if env.get("BLOOM_SANDBOX_STATUS") else []
    p = sandbox_plist_status(plist)
    if p:
        out.append(p)
    out += [Path(os.path.expanduser(SANDBOX_HOME_STATUS)), Path(SANDBOX_LEGACY_STATUS)]
    return list(dict.fromkeys(out))


def resolve_sandbox_status(env=None, plist=SANDBOX_PLIST):
    """(path, tried): the first existing candidate (path None when none exists) and every path tried."""
    tried = sandbox_status_candidates(env, plist)
    for c in tried:
        if c.exists():
            return c, tried
    return None, tried


def read_sandbox_auto(now, env=None, plist=SANDBOX_PLIST, max_age_s=SANDBOX_STALE_S):
    """read_sandbox_jobs on the resolved status.json -> (jobs, note). With the Sandbox LaunchAgent plist installed, a
    missing status.json or one older than SANDBOX_WARN_AGE_S gives a note starting SANDBOX_PROBLEM_NOTE (never a silent
    healthy 0). Never raises."""
    try:
        path, tried = resolve_sandbox_status(env, plist)
        installed = os.path.exists(os.path.expanduser(plist))
        if path is None:
            if installed:
                return 0, f"{SANDBOX_PROBLEM_NOTE}: no status.json (tried {', '.join(map(str, tried))})"
            return 0, ""
        jobs, note = read_sandbox_jobs(path, now, max_age_s)
        if installed:
            age = now - path.stat().st_mtime
            if age > SANDBOX_WARN_AGE_S:
                return jobs, f"{SANDBOX_PROBLEM_NOTE}: {path} is {int(age)}s old (tried {', '.join(map(str, tried))})"
        return jobs, note
    except Exception:
        return 0, ""


def read_sandbox_jobs(path, now, max_age_s=SANDBOX_STALE_S):
    """(jobs, note) from the Darkbloom Sandbox agent's status.json (READ-ONLY: the agent rewrites it).
    jobs is its jobs_running, or 0 when the file is missing or unreadable, the value is not a whole
    number >= 0 (bool is not a number here), or the status is older than max_age_s (updated_at, else
    the file's mtime): a stopped agent's last word is not a running job. note is "" except when a
    stale status still claimed jobs. Never raises."""
    try:
        p = Path(path)
        d = json.loads(p.read_text())
        mtime = p.stat().st_mtime
    except Exception:
        return 0, ""
    j = d.get("jobs_running") if isinstance(d, dict) else None
    if isinstance(j, bool) or not isinstance(j, (int, float)) or not 0 <= j < 1e6 or int(j) != j:
        return 0, ""
    j = int(j)
    at = d.get("updated_at")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 < at < 1e11:
        at = mtime
    if now - at > max_age_s:
        return 0, (f"sandbox status stale ({j} jobs not counted)" if j else "")
    return j, ""


def bridge_row(base, row, columns=POWER_COLUMNS):
    """Append the row's ts_utc and values to each BRIDGES file whose columns the month's power-log header predates
    (csv_columns_for keeps such a header, so the bytes bloom_ledger's manifest covers never change; the net-bytes file
    is the one exception, append_net_row adds a second header line):
    sandbox-jobs-YYYY-MM.csv (ts_utc,sandbox_jobs), net-bytes-YYYY-MM.csv (ts_utc + NET_COLUMNS) and usage-YYYY-MM.csv
    (ts_utc + USAGE_COLUMNS, always: no power-log header has them).
    -> the bridge paths written, in BRIDGES order ([] when the header has every column). Raises OSError."""
    have = set(csv_columns_for(power_log_path(base, row["ts_utc"]), columns))
    written = []
    for name, cols in BRIDGES:
        if all(c in have for c in cols[1:]):
            continue
        bridge = Path(base) / POWER_DIRNAME / name.format(month=month_of(row["ts_utc"]))
        (append_net_row if name == NET_BRIDGE else append_csv_row)(bridge, cols, row)
        written.append(bridge)
    return written


# ---------------------------------------------------------------- network bytes
NET_FLOW_RE = re.compile(r"^(?:tcp|udp)[46]? .*<->")
NET_PORT_TAIL_RE = re.compile(r"[:.](?:\d+|\*)$")


def parse_nettop_line(line):
    """One line of `nettop -x -J interface,state,bytes_in,bytes_out` CSV (per-flow mode, a snapshot or a delta block) ->
    ("header", None) for a block header (it starts with ","),
    ("proc", (name, pid, bytes_in, bytes_out)) for a process row (name.pid,,,in,out,),
    ("flow", (remote, iface, bytes_in, bytes_out)) for a connection row ("tcp4 local<->remote,en0,Established,in,out,";
    remote is the address text without its port, '' when nettop printed a wildcard), else (None, None).
    Fields are read from the right (the last four are interface, state, in, out), so a process name may hold commas,
    dots and spaces. A negative count is read as 0. Never raises."""
    s = str(line).rstrip("\r\n")
    if s.startswith(","):
        return "header", None
    f = s.split(",")
    if f and f[-1] == "":
        f = f[:-1]
    if len(f) < 5:
        return None, None
    try:
        b_in, b_out = int(f[-2]), int(f[-1])
    except ValueError:
        return None, None
    b_in, b_out = max(b_in, 0), max(b_out, 0)
    name = ",".join(f[:-4])
    if NET_FLOW_RE.match(name):
        return "flow", (flow_remote(name), f[-4].strip(), b_in, b_out)
    name, dot, pid = name.rpartition(".")
    if not dot or not name or not pid.isdigit():
        return None, None
    return "proc", (name, int(pid), b_in, b_out)


def parse_nettop_snapshot(lines):
    """Lines of one `nettop -L 1` per-flow snapshot (L.NETTOP_CMD) -> {(name, pid, flow, iface): [bytes_in, bytes_out,
    remote]}: each connection's byte totals so far, keyed by its process and its full flow text (both addresses and
    ports). Connections with the same key (several wildcard sockets of one process) are summed. A flow row before any
    process row, and rows without byte counts (listening sockets), are ignored. Never raises."""
    snap, proc = {}, None
    for line in lines:
        kind, val = parse_nettop_line(line)
        if kind == "header":
            proc = None
        elif kind == "proc":
            proc = (val[0], val[1])
        elif kind == "flow" and proc is not None:
            f = str(line).rstrip("\r\n").split(",")
            if f and f[-1] == "":
                f = f[:-1]
            key = (proc[0], proc[1], ",".join(f[:-4]), val[1])
            cur = snap.get(key)
            if cur is None:
                snap[key] = [val[2], val[3], val[0]]
            else:
                cur[0] += val[2]
                cur[1] += val[3]
    return snap


def nettop_snapshot_delta(known, snap, now, memory_s=None):
    """Bytes each connection moved since it was last seen -> (rows, known'). known: {key: [bytes_in, bytes_out,
    remote, last_seen]} from the previous calls ({} before the first); snap: parse_nettop_snapshot of the new snapshot.
    rows are net_block_bytes rows, [(name, pid, [(remote, iface, bytes_in, bytes_out)])] with only flows that moved.
    A connection not in known opened since the last snapshot and counts its whole total. A total that went down (a
    socket closed and another opened under the same key) counts 0 for that direction. known' keeps the new totals and
    the flows missing from snap for memory_s (L.NETTOP_FLOW_MEMORY_S) after they were last seen. Never raises."""
    memory_s = NETTOP_FLOW_MEMORY_S if memory_s is None else memory_s
    out, order = {}, []
    nxt = {k: v for k, v in known.items() if k not in snap and now - v[3] <= memory_s}
    for key, (b_in, b_out, remote) in snap.items():
        prev = known.get(key)
        d_in, d_out = (b_in, b_out) if prev is None else (max(b_in - prev[0], 0), max(b_out - prev[1], 0))
        nxt[key] = [b_in, b_out, remote, now]
        if d_in or d_out:
            pk = (key[0], key[1])
            if pk not in out:
                out[pk] = []
                order.append(pk)
            out[pk].append((remote, key[3], d_in, d_out))
    return [(pk[0], pk[1], out[pk]) for pk in order], nxt


def flow_remote(flow_name):
    """'tcp4 192.0.2.5:5000<->203.0.113.9:443' -> '203.0.113.9' (the remote address without its port). IPv6 flows
    print the port after a dot ('tcp6 2001:db8::2.5000<->2001:db8::9.443'); a zone ('fe80::1%en0') is dropped.
    '' for a wildcard ('*') or anything unreadable."""
    r = str(flow_name).partition("<->")[2].strip()
    r = NET_PORT_TAIL_RE.sub("", r, count=1)
    r = r.partition("%")[0].strip("[]")
    return "" if "*" in r else r


def is_internet_remote(addr):
    """True when addr (text from flow_remote) is a publicly routable address; False for loopback, RFC1918, CGNAT
    100.64/10, link-local, ULA, multicast, reserved, a wildcard or text that is not an address."""
    try:
        ip = ipaddress.ip_address(str(addr or ""))
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return not any(ip in n for n in NET_NOT_INTERNET if n.version == ip.version)


def is_tunnel_iface(iface):
    """True for an interface that only carries another interface's packets (WARP's utun*, ipsec, loopback...)."""
    return bool(NET_TUNNEL_IFACE_RE.match(str(iface or "").strip()))


def darkbloom_subcommand(cmd):
    """'start' for '/…/Darkbloom.app/Contents/MacOS/darkbloom start --foreground …' ('' when there is none)."""
    m = re.search(r"(?:^|/)darkbloom\s+([A-Za-z][\w-]*)", cmd or "")
    return m.group(1) if m else ""


def classify_net_proc(name, pid, cmd=None, provider_pid=None):
    """'gpu', 'sandbox' or None (machine total only) for one nettop process row. name is nettop's (at most
    NET_NAME_MAX characters); cmd the process's ps command line, None when unknown (it has exited).
    sandbox: a Sandbox agent or worker helper (SANDBOX_PROCS), or the Virtualization.framework VM service.
    gpu: a `darkbloom` process that is the provider (provider_pid, from daemon-state.json) or runs a
    DARKBLOOM_SERVICE_CMDS subcommand (start, watchdog). A `darkbloom status` or other CLI call (the queue polls
    status every ~10 s) is not the provider, nor is a darkbloom process that exited before ps saw it."""
    name = str(name or "")
    if any(name.startswith(p) for p in NET_SANDBOX_NAMES):
        return "sandbox"
    if name != "darkbloom":
        return None
    try:
        if provider_pid is not None and int(provider_pid) == int(pid):
            return "gpu"
    except (TypeError, ValueError):
        pass
    return "gpu" if darkbloom_subcommand(cmd) in DARKBLOOM_SERVICE_CMDS else None


def net_block_bytes(rows, dt_s, classify):
    """Sum one per-flow block (nettop_snapshot_delta) -> ({"gpu": [in, out], "sandbox": [in, out], "total": [in, out]}, notes).
    rows are (name, pid, flows) with flows = [(remote, iface, bytes_in, bytes_out)]; classify(name, pid) -> 'gpu' |
    'sandbox' | None. Only flows whose remote is on the internet count. gpu/sandbox take the process's internet flows
    on any interface; total takes those not on a tunnel interface (WARP: the outer flow counts, inner utun flows do
    not), so each byte is counted once. A flow that moved more than NET_MAX_BPS allows in dt_s is a counter glitch:
    it counts 0 and adds a note."""
    out = {"gpu": [0, 0], "sandbox": [0, 0], "total": [0, 0]}
    notes = []
    try:
        cap = NET_MAX_BPS * max(float(dt_s), 1.0)
    except (TypeError, ValueError):
        cap = NET_MAX_BPS
    for name, pid, flows in rows:
        cls = classify(name, pid)
        for remote, iface, b_in, b_out in flows:
            if not is_internet_remote(remote):
                continue
            if b_in > cap or b_out > cap:
                notes.append(f"net spike dropped ({cls or 'total'}: {name}.{pid})")
                continue
            if cls in out:
                out[cls][0] += b_in
                out[cls][1] += b_out
            if not is_tunnel_iface(iface):
                out["total"][0] += b_in
                out["total"][1] += b_out
    return out, notes


# ---------------------------------------------------------------- non-Darkbloom work detection
def detect_other_work(ps_rows, local_clients, patterns=None, sandbox_vms=0):
    """ps_rows: [(pid, pcpu, command)]; local_clients: [(procname, pid)] of non-darkbloom processes
    holding an ESTABLISHED connection to Darkbloom's local endpoint (127.0.0.1:8000: the operator's own
    requests, never network jobs). sandbox_vms: Darkbloom Sandbox jobs running now: that many busy VM_SERVICE
    processes are the sandbox's VMs, not other work; the sandbox's own processes (SANDBOX_PROCS) never are. A macOS process at
    SYSTEM_LOG_PCT or more is returned as sys=<cpu%>:name (recorded so the ledger can see it, but never other work). Returns sorted unique short names."""
    pats = [re.compile(p) for p in (patterns or OTHER_WORK_PATTERNS)]
    names = set()
    try:
        vms_left = max(int(sandbox_vms or 0), 0)
    except (TypeError, ValueError):
        vms_left = 0
    for row in ps_rows:
        pid, pcpu, cmd = row[:3]
        uid = row[3] if len(row) > 3 else None
        base = os.path.basename(cmd.split(" ")[0]) if cmd else "?"
        hit = None
        for p in pats:
            m = p.search(cmd)
            if m:
                hit = m.group(0)
                break
        if hit:
            names.add(hit.replace("\\", ""))
        elif pcpu >= SYSTEM_LOG_PCT and not any(x in cmd for x in IGNORE_HEAVY + SANDBOX_PROCS):
            if is_system_process(cmd, uid):
                names.add(f"{SYSTEM_HEAVY_TAG}{int(pcpu)}:{base}")
            elif pcpu >= HEAVY_CPU_PCT:
                if vms_left and VM_SERVICE in cmd:
                    vms_left -= 1
                    continue
                names.add(f"cpu>{int(HEAVY_CPU_PCT)}%:{base}")
    for name, _pid in local_clients:
        names.add(f"local-endpoint-client:{name}")
    return sorted(names)


def _is_loopback_host(h):
    h = h.strip("[]")
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def parse_lsof_clients(text, port=None):
    """Parse `lsof -nP -iTCP:<port> -sTCP:ESTABLISHED` -> own-use client (name, pid) list.
    Counts a non-darkbloom client end `->127.0.0.1:<port>` / `->[::1]:<port>`, and one `lan-peer` for any
    server end (local side :<port>) whose remote side is not loopback (the operator's job on another machine;
    paid network jobs never connect inbound). The remote address is never kept."""
    if port is None:
        port = dbk_local_port()
    out, seen = [], set()
    for ln in text.splitlines()[1:]:
        parts = ln.split()
        if len(parts) < 9:
            continue
        name, pid = parts[0], parts[1]
        if name.lower().startswith("darkbloom"):
            name = None
        elif f"->127.0.0.1:{port}" in ln or f"->[::1]:{port}" in ln:
            if (name, pid) not in seen:
                seen.add((name, pid))
                out.append((name, pid))
            continue
        conn = next((t for t in parts[8:] if "->" in t), "")
        local, _, remote = conn.partition("->")
        lhost, _, lport = local.rpartition(":")
        rhost, _, _rport = remote.rpartition(":")
        if lport == str(port) and lhost and rhost and not _is_loopback_host(rhost):
            if (LAN_PEER_NAME, "") not in seen:
                seen.add((LAN_PEER_NAME, ""))
                out.append((LAN_PEER_NAME, ""))
    return out


# ---------------------------------------------------------------- macmon
def parse_macmon_line(line):
    """-> (all_power_w, gpu_active_ratio) or None for a bad line."""
    try:
        d = json.loads(line)
        w = float(d["all_power"])
        g = d.get("gpu_active_ratio")
        return w, (float(g) if g is not None else None)
    except (ValueError, KeyError, TypeError):
        return None


def parse_macmon_parts(line):
    """-> (cpu_power_w, gpu_power_w) from one `macmon pipe` line, or None when either is missing, not a number or < 0."""
    try:
        d = json.loads(line)
        c, g = float(d["cpu_power"]), float(d["gpu_power"])
    except (ValueError, KeyError, TypeError):
        return None
    if c != c or g != g or c < 0 or g < 0:
        return None
    return c, g


# ---------------------------------------------------------------- per-process CPU / GPU use
def usage_bucket(cmd, uid, my_uid):
    """The usage bucket of one process: "sys" (another user's process, or the sampler's own meters), "sbx" (the Sandbox
    agent and workers), "vm" (a Virtualization.framework VM) or "vmgpu" (a VM's paravirtualized GPU helper; usage_deltas
    gives both to the Sandbox while jobs run), "dbk" (the Darkbloom binary) or "own" (every other process of the
    operator)."""
    cmd = cmd or ""
    if uid != my_uid:
        return "sys"
    if any(x in cmd for x in SANDBOX_PROCS):
        return "sbx"
    if VM_GPU_SERVICE in cmd:
        return "vmgpu"
    if VM_SERVICE in cmd:
        return "vm"
    if DARKBLOOM_EXE.search(cmd):
        return "dbk"
    if any(x in cmd for x in USAGE_SYS_PROCS):
        return "sys"
    return "own"


def parse_gpu_clients(data):
    """`ioreg -a -r -d 1 -w 0 -c AGXDeviceUserClient` output (plist XML bytes) -> {IORegistryEntryID: (pid, gpu_ns)}:
    every GPU client's accumulated GPU time (its AppUsage entries summed) and the pid that opened it. An entry without a
    registry id or a "pid N, name" creator is skipped; unreadable data gives {}. Never raises."""
    try:
        items = plistlib.loads(data) if data else []
    except Exception:  # noqa: BLE001 - any parse failure is "no clients"
        return {}
    out = {}
    for e in items if isinstance(items, list) else []:
        if not isinstance(e, dict):
            continue
        m = re.match(r"pid (\d+),", str(e.get("IOUserClientCreator", "")))
        rid = e.get("IORegistryEntryID")
        if not m or isinstance(rid, bool) or not isinstance(rid, int):
            continue
        ns = 0
        for u in e.get("AppUsage") or []:
            t = u.get("accumulatedGPUTime") if isinstance(u, dict) else None
            if isinstance(t, int) and not isinstance(t, bool) and t > 0:
                ns += t
        out[rid] = (int(m.group(1)), ns)
    return out


USAGE_DELTA_COLUMNS = USAGE_COLUMNS[:USAGE_COLUMNS.index("cpu_mj")]     # usage_s .. sys_gpu_ms


def usage_deltas(prev, cur, sandbox_jobs=0, my_uid=None):
    """One row's CPU and GPU use per bucket from two counter snapshots (bloom-power-log.py UsageProbe), as the
    USAGE_DELTA_COLUMNS values: ints (ms / mJ), usage_s to 0.1 s, "" for a part not measured in both snapshots.
    None without both snapshots.

    A snapshot is {"t": monotonic seconds, "abs": mach ticks, "procs": {pid: (uid, command)},
    "cpu": {(pid, start_ticks): (cpu_ns, energy_nj)} or None, "gpu": {client id: (pid, gpu_ns)} or None,
    "meters": pids of the sampler and its children (macmon, nettop): the system's}.
    A process or GPU client in both snapshots counts its increase (a counter that went down counts 0). One that is new
    since prev counts all of it only when it began after prev (a process that started later, a client with a higher
    registry id); otherwise it was missed, not new, and counts nothing. One that ended in between loses its last part.
    sandbox_jobs: the most Sandbox jobs running in the row; that many VMs (busiest CPU first) and VM GPU helpers
    (busiest GPU first) are the Sandbox's, any other is the operator's own."""
    if not prev or not cur:
        return None
    uid = os.getuid() if my_uid is None else my_uid
    cpu, gpu = {}, {}
    if prev.get("cpu") is not None and cur.get("cpu") is not None:
        for key, (c, e) in cur["cpu"].items():
            old = prev["cpu"].get(key)
            if old is not None:
                d = (max(c - old[0], 0), max(e - old[1], 0))
            elif key[1] >= prev.get("abs", 0):
                d = (max(c, 0), max(e, 0))
            else:
                continue
            a = cpu.setdefault(key[0], [0, 0])
            a[0] += d[0]
            a[1] += d[1]
    else:
        cpu = None
    if prev.get("gpu") is not None and cur.get("gpu") is not None:
        top = max(prev["gpu"], default=-1)
        for rid, (pid, ns) in cur["gpu"].items():
            old = prev["gpu"].get(rid)
            if old is not None and old[0] == pid:
                d = max(ns - old[1], 0)
            elif rid > top:
                d = max(ns, 0)
            else:
                continue
            if d:
                gpu[pid] = gpu.get(pid, 0) + d
    else:
        gpu = None
    procs = cur.get("procs") or {}
    bucket = {pid: usage_bucket(cmd, u, uid) for pid, (u, cmd) in procs.items()}
    for p in cur.get("meters") or ():
        bucket[p] = "sys"
    try:
        jobs = max(int(sandbox_jobs or 0), 0)
    except (TypeError, ValueError):
        jobs = 0
    c_of, g_of = (lambda p: (cpu or {}).get(p, (0,))[0]), (lambda p: (gpu or {}).get(p, 0))
    for kind, rank in (("vm", lambda p: (-c_of(p), -g_of(p), p)), ("vmgpu", lambda p: (-g_of(p), -c_of(p), p))):
        for i, p in enumerate(sorted((p for p, b in bucket.items() if b == kind), key=rank)):
            bucket[p] = "sbx" if i < jobs else "own"
    sums = {c: 0 for c in USAGE_DELTA_COLUMNS[1:]}
    for pid, (c, e) in (cpu or {}).items():
        b = bucket.get(pid, "sys")
        if b != "sys":                       # readable meter processes: part of the cpu_mj remainder
            sums[b + "_cpu_ms"] += c
            sums[b + "_cpu_mj"] += e
    for pid, ns in (gpu or {}).items():
        sums[bucket.get(pid, "sys") + "_gpu_ms"] += ns
    out = {"usage_s": round(max(cur["t"] - prev["t"], 0.0), 1)}
    for col, v in sums.items():
        measured = gpu is not None if "_gpu_" in col else cpu is not None
        out[col] = int(round(v / 1e6)) if measured else ""
    return out


# ---------------------------------------------------------------- earnings normalisation
ID_KEYS = ("id", "ledger_id", "entry_id", "job_id", "request_id")
TS_KEYS = ("created_at", "timestamp", "time", "created", "ts", "date", "at")
AMT_KEYS = ("amount_micro_usd", "micro_usd", "amount_usd", "amount", "earned_micro_usd", "payout_micro_usd", "total_micro_usd")
MODEL_KEYS = ("model", "type", "kind", "entry_type", "source")
LIST_KEYS = ("earnings", "entries", "ledger", "items", "data", "history", "results")


def extract_entries(payload):
    """Find the list of ledger-entry dicts in an API response (list, or dict holding a list)."""
    if isinstance(payload, list):
        return [e for e in payload if isinstance(e, dict)]
    if isinstance(payload, dict):
        for k in LIST_KEYS:
            if isinstance(payload.get(k), list):
                return [e for e in payload[k] if isinstance(e, dict)]
        for v in payload.values():
            if isinstance(v, list) and v and all(isinstance(e, dict) for e in v):
                return v
    return []


def entry_id(e):
    for k in ID_KEYS:
        v = e.get(k)
        if v not in (None, ""):
            return f"{k}:{v}" if k != "id" else str(v)
    return None


def entry_ts(e):
    for k in TS_KEYS:
        v = e.get(k)
        if v in (None, ""):
            continue
        try:
            if isinstance(v, (int, float)):
                return dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, dt.timezone.utc)
            return parse_iso(v)
        except (ValueError, OverflowError, OSError):
            continue
    return None


def entry_usd(e):
    """Gross USD of one entry. Darkbloom amounts are int micro-USD (1 USD = 1,000,000)."""
    for k in AMT_KEYS:
        v = e.get(k)
        if v in (None, ""):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        return f if k == "amount_usd" else f / 1e6
    return 0.0


def entry_kind(e):
    """'base' for the per-epoch base reward ledger rows (model == 'base_reward' or job_id floor:*),
    'sandbox' for sandbox entries, else 'job' (per-job inference income)."""
    jid = str(e.get("job_id", ""))
    model = str(e.get("model", ""))
    if model == "base_reward" or jid.startswith("floor:"):
        return "base"
    if model.startswith("sandbox:") or jid.startswith("sandbox:"):
        return "sandbox"
    return "job"


def archive_path(base, ts):
    return Path(base) / ARCHIVE_DIRNAME / f"earnings-{ts.strftime('%Y-%m')}.jsonl"


def load_archive_ids(base):
    ids = set()
    d = Path(base) / ARCHIVE_DIRNAME
    for f in sorted(d.glob("earnings-*.jsonl")) if d.exists() else []:
        for ln in f.read_text().splitlines():
            try:
                i = json.loads(ln).get("_id")
            except ValueError:
                continue          # torn/corrupt line: never prune, never crash
            if i:
                ids.add(i)
    return ids


def merge_into_archive(base, entries, fetched_at):
    """Append entries not yet archived (dedupe by id). Entries with no recognizable id are keyed by a
    stable content hash so they are still kept exactly once. Returns (new_count, no_id_count)."""
    import hashlib
    seen = load_archive_ids(base)
    new = noid = 0
    for e in entries:
        i = entry_id(e)
        if i is None:
            noid += 1
            i = "sha:" + hashlib.sha256(json.dumps(e, sort_keys=True).encode()).hexdigest()[:24]
        if i in seen:
            continue
        seen.add(i)
        ts = entry_ts(e) or fetched_at
        rec = dict(e)
        rec["_id"] = i
        rec["_fetched_at"] = fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        append_line(archive_path(base, ts), json.dumps(rec, sort_keys=True))
        new += 1
    return new, noid


def load_earnings(base, month):
    """All archived entries whose own timestamp falls in `month` (YYYY-MM), deduped by _id."""
    out, seen = [], set()
    d = Path(base) / ARCHIVE_DIRNAME
    for f in sorted(d.glob("earnings-*.jsonl")) if d.exists() else []:
        for ln in f.read_text().splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("_id") in seen:
                continue
            seen.add(e.get("_id"))
            ts = entry_ts(e)
            if ts is not None and ts.strftime("%Y-%m") == month:
                out.append(e)
    return out


# ---------------------------------------------------------------- report maths
def _f(v):
    try:
        return float(v) if v not in ("", None) else None
    except (TypeError, ValueError):
        return None


def _i(v):
    f = _f(v)
    return int(f) if f is not None else None


def load_power_rows(base, month):
    p = Path(base) / POWER_DIRNAME / f"power-log-{month}.csv"
    rows = []
    if not p.exists():
        return rows
    with open(p, newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                rows.append({
                    "ts": parse_iso(r["ts_utc"]),
                    "up": r.get("dbk_up", "") in ("1", "True", "true"),
                    "inf": _f(r.get("inference_active_frac")) or 0.0,
                    "req_d": _i(r.get("requests_delta")),
                    "tok_d": _i(r.get("tokens_delta")),
                    "interval_s": float(r["interval_s"] or 0),
                    "power_ok": r["power_ok"] in ("1", "True", "true"),
                    "avg_w": float(r["avg_w"]) if r["avg_w"] not in ("", None) else None,
                    "state": r["dbk_state"] or "off",
                    "other": r["other_work"] in ("1", "True", "true"),
                    "other_procs": r.get("other_procs", ""),
                })
            except (ValueError, KeyError, TypeError):
                continue          # a torn row is a data gap, not a crash
    return rows


def _kwh(rows, cal, off_w):
    return sum(max(0.0, cal * r["avg_w"] + off_w) * r["interval_s"] for r in rows) / 3.6e6


def compute_report(rows, rate, calibration=1.0, offset_w=0.0, baseline_w=None, month=None):
    """Three transparent methods over one month of power rows."""
    ok = [r for r in rows if r["power_ok"] and r["avg_w"] is not None and r["interval_s"] > 0]
    unavailable_s = sum(r["interval_s"] for r in rows if not (r["power_ok"] and r["avg_w"] is not None))
    res = {"rate": rate, "calibration": calibration, "offset_w": offset_w, "rows": len(rows),
           "power_rows": len(ok), "power_unavailable_s": unavailable_s}
    # (a) total
    res["a_total_kwh"] = _kwh(ok, calibration, offset_w)
    res["a_total_cost"] = res["a_total_kwh"] * rate
    res["covered_s"] = sum(r["interval_s"] for r in ok)
    # (b) by Darkbloom state
    b = {}
    for st in ("off", "idle", "serving"):
        sub = [r for r in ok if r["state"] == st]
        k = _kwh(sub, calibration, offset_w)
        k_other = _kwh([r for r in sub if r["other"]], calibration, offset_w)
        b[st] = {"seconds": sum(r["interval_s"] for r in sub), "kwh": k, "cost": k * rate,
                 "kwh_with_other_work": k_other}
    b["online"] = {k: b["idle"][k] + b["serving"][k] for k in ("seconds", "kwh", "cost", "kwh_with_other_work")}
    res["b"] = b
    # (c) incremental over a baseline, own-LLM-work intervals excluded
    clean = [r for r in ok if not r["other"]]
    res["c_excluded_other_s"] = sum(r["interval_s"] for r in ok if r["other"] and r["state"] != "off")
    if baseline_w is not None:
        base, src = float(baseline_w), "configured --baseline-w"
    else:
        off = [calibration * r["avg_w"] + offset_w for r in clean if r["state"] == "off"]
        if len(off) >= 3:
            base, src = statistics.median(off), f"median of {len(off)} Darkbloom-OFF clean intervals"
        else:
            idle = sorted(calibration * r["avg_w"] + offset_w for r in clean if r["state"] == "idle")
            if len(idle) >= 3:
                base = idle[max(0, int(len(idle) * 0.10))]
                src = (f"ESTIMATE: 10th percentile of {len(idle)} online-idle clean intervals (no Darkbloom-off "
                       "data; model residency counts as baseline so incremental is UNDERSTATED)")
            else:
                base, src = 0.0, "NONE: no baseline data; set --baseline-w (incremental == total online clean kWh)"
    res["c_baseline_w"], res["c_baseline_src"] = base, src
    c = {}
    for st in ("idle", "serving"):
        sub = [r for r in clean if r["state"] == st]
        inc = sum((calibration * r["avg_w"] + offset_w - base) * r["interval_s"] for r in sub) / 3.6e6
        c[st] = {"seconds": sum(r["interval_s"] for r in sub), "kwh": inc, "cost": inc * rate}
    c["total"] = {"seconds": c["idle"]["seconds"] + c["serving"]["seconds"],
                  "kwh": c["idle"]["kwh"] + c["serving"]["kwh"],
                  "cost": c["idle"]["cost"] + c["serving"]["cost"]}
    res["c"] = c
    return res


def summarize_earnings(entries):
    by_day, tot = {}, {"base": 0.0, "job": 0.0, "sandbox": 0.0}
    for e in entries:
        ts, usd, kind = entry_ts(e), entry_usd(e), entry_kind(e)
        day = ts.strftime("%Y-%m-%d")
        d = by_day.setdefault(day, {"base": 0.0, "job": 0.0, "sandbox": 0.0, "n": 0})
        d[kind] += usd
        d["n"] += 1
        tot[kind] += usd
    return {"by_day": dict(sorted(by_day.items())), "base": tot["base"], "job": tot["job"],
            "sandbox": tot["sandbox"], "gross": tot["base"] + tot["job"] + tot["sandbox"], "n": len(entries)}


# ====================================================================== own-vs-paid attribution
# Which minutes of Darkbloom "serving" power are PAID network work and which are the operator's OWN work sent
# through Darkbloom's local endpoint (127.0.0.1:8000)? Evidence, strongest first:
#   paid  : daemon-state stats.requests_served / tokens_generated advance (per-minute requests_delta /
#           tokens_delta). Measured on real data: these counters did NOT move for 70+ local-endpoint calls
#           and DID move 1:1 with ledger rows (20 requests = 20 per-job ledger rows;
#           68,848 tokens = the ledger's completion tokens exactly), so they are network-side only.
#   own A : a job window from a job-metrics file (BLOOM_WORKER_METRICS) (host 127.0.0.1:8000: exact start/end,
#           completion tokens) or a done queue job in the Darkbloom lane (lane "darkbloom"): start..log mtime.
#   own B : a non-Darkbloom process had an ESTABLISHED connection to :8000 during the minute
#           (sampler flag local-endpoint-client:*).
#   own C : only the process-name / >150% CPU heuristic (weak: shares the Mac but may not touch Darkbloom).
# inference_active is NOT used as paid evidence: it is also true while Darkbloom runs a LOCAL request.
EARN_TOL_S = 120.0        # an earnings row is matched to a counter-advance minute up to this long after it
SETTLE_S = 900.0          # a counter-advance minute with no ledger row is "unpaid" only after this long
ADJ_GAP_S = 150.0
CLASSES = ("off", "idle", "paid", "own", "both", "unattributed", "network_unpaid")


def worker_metrics_path():
    """Optional job-metrics file of your own tooling (BLOOM_WORKER_METRICS); None when not configured."""
    v = os.environ.get("BLOOM_WORKER_METRICS")
    return Path(v) if v else None


def queue_state_path():
    """Optional job-queue state file of your own tooling (BLOOM_QUEUE_STATE); None when not configured."""
    v = os.environ.get("BLOOM_QUEUE_STATE")
    return Path(v) if v else None


def load_own_windows(month, metrics_path=None, queue_path=None):
    """Windows in which the operator's own jobs used Darkbloom's local endpoint. [{start,end,tokens,model,source}]
    (datetimes UTC; tokens = completion tokens or None). Missing/corrupt files give [] (never raises)."""
    out = []
    port = dbk_local_port()
    lanes = queue_lanes()
    mp = Path(metrics_path) if metrics_path else worker_metrics_path()
    try:
        fh = open(mp) if mp else None
    except OSError:
        fh = None
    if fh:
        with fh:
            for ln in fh:
                if month not in ln[:60]:          # "timestamp" is the first key of a metrics row
                    continue
                try:
                    d = json.loads(ln)
                    if not re.search(r":%d(?![0-9])" % port, str(d.get("host", ""))):   # ":80" must not match ":8000"
                        continue
                    end = parse_iso(d["timestamp"])
                    wall = float(d.get("wall_time_s") or 0)
                    tok = d.get("sum_completion_tokens")
                    out.append({"start": end - dt.timedelta(seconds=wall), "end": end, "model": d.get("model"),
                                "tokens": int(float(tok)) if tok not in (None, "None", "") else None, "source": "metrics"})
                except (ValueError, KeyError, TypeError):
                    continue
    qp = Path(queue_path) if queue_path else queue_state_path()
    try:
        jobs = json.loads(qp.read_text()).get("jobs", []) if qp else []
    except (OSError, ValueError, AttributeError):
        jobs = []
    for j in jobs:
        try:
            if j.get("status") != "done" or not any(x in lanes for x in (j.get("lane"), j.get("host_pref"))):
                continue
            lp = j.get("log_path") or j.get("live_log_path")
            st = parse_iso(j["launched_at"])
            en = dt.datetime.fromtimestamp(os.path.getmtime(lp), dt.timezone.utc)
            if en > st and st.strftime("%Y-%m") <= month <= en.strftime("%Y-%m"):
                out.append({"start": st, "end": en, "model": j.get("model"), "tokens": None, "source": "queue"})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda w: w["start"])


def paid_entries_from(entries):
    """Per-job (non-base) ledger rows as plain dicts for matching."""
    out = []
    for e in entries:
        if entry_kind(e) != "job":
            continue
        ts = entry_ts(e)
        if ts is None:
            continue
        out.append({"ts": ts, "ctok": int(e.get("completion_tokens") or 0), "ptok": int(e.get("prompt_tokens") or 0),
                    "usd": entry_usd(e), "model": e.get("model")})
    return sorted(out, key=lambda x: x["ts"])


def archive_settled_until(base):
    """Latest time the earnings archive was fetched (rows settled before it are in the archive)."""
    best = None
    d = Path(base) / ARCHIVE_DIRNAME
    for f in sorted(d.glob("earnings-*.jsonl")) if d.exists() else []:
        try:
            lines = f.read_text().splitlines()
        except OSError:
            continue
        for ln in lines[-50:]:
            try:
                t = parse_iso(json.loads(ln).get("_fetched_at"))
            except (ValueError, TypeError, AttributeError):
                continue
            if best is None or t > best:
                best = t
    return best


def _bounds(r):
    iv = r["interval_s"] if r["interval_s"] and r["interval_s"] > 0 else 1.0
    return r["ts"] - dt.timedelta(seconds=iv), r["ts"]


def _overlap(a0, a1, b0, b1):
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


def match_entries_to_minutes(rows, paid_entries, paid_idx, tol_s=EARN_TOL_S):
    """Assign each ledger row to exactly ONE counter-advance minute: the one whose interval contains the row's
    timestamp (measured: ledger stamps land within seconds of the counter advance), else the latest one that ended
    before it within tol_s. Returns {row_index: [entries]}, orphans list."""
    import bisect
    ends = [rows[i]["ts"].timestamp() for i in paid_idx]
    out, orphans = {}, []
    for e in paid_entries:
        t = e["ts"].timestamp()
        k = bisect.bisect_left(ends, t)            # first counter minute ending at/after t
        hit = None
        if k < len(paid_idx) and _bounds(rows[paid_idx[k]])[0].timestamp() <= t:
            hit = paid_idx[k]                      # contained
        elif k > 0 and t <= ends[k - 1] + tol_s:
            hit = paid_idx[k - 1]                  # settled shortly after the minute ended
        if hit is None:
            orphans.append(e)
        else:
            out.setdefault(hit, []).append(e)
    return out, orphans


def classify_minutes(rows, windows, paid_entries, settled_until=None, tol_s=EARN_TOL_S):
    """Per-minute paid / own / both / idle / off / unattributed / network_unpaid. Returns a list parallel to rows of
    dict(cls, paid_frac, tier, basis, own_tok, paid_tok, n_earn). paid_frac = share of the minute's energy that is
    paid network work (1.0 paid, 0.0 otherwise, token share for 'both')."""
    res = []
    P = [bool((r.get("req_d") or 0) > 0 or (r.get("tok_d") or 0) > 0) for r in rows]
    for i, r in enumerate(rows):
        st, en = _bounds(r)
        a = False
        own_tok = 0.0
        for w in windows:
            ov = _overlap(st, en, w["start"], w["end"])
            if ov <= 0:
                continue
            a = True
            if w.get("tokens") and w["source"] == "metrics":
                span = max(1.0, (w["end"] - w["start"]).total_seconds())
                own_tok += w["tokens"] * ov / span
        b = "local-endpoint-client" in (r.get("other_procs") or "")
        c = bool(r.get("other"))
        tier = "A" if a else "B" if b else "C" if c else "-"
        res.append({"cls": None, "paid_frac": 0.0, "tier": tier, "basis": "", "own_tok": own_tok,
                    "paid_tok": r.get("tok_d") or 0, "n_earn": 0})
    paid_idx = [i for i, p in enumerate(P) if p]
    matched, _orph = match_entries_to_minutes(rows, paid_entries, paid_idx, tol_s)
    for i, r in enumerate(rows):
        x = res[i]
        st, en = _bounds(r)
        strong_own = x["tier"] in ("A", "B")
        x["n_earn"] = len(matched.get(i, []))
        if not r.get("up", r["state"] != "off") or r["state"] == "off":
            x["cls"], x["basis"] = "off", "provider not running"
            continue
        active = (r.get("inf") or 0) > 0
        if P[i]:
            unpaid = (not x["n_earn"]) and settled_until is not None and en + dt.timedelta(seconds=SETTLE_S) <= settled_until
            if unpaid:
                x["cls"], x["paid_frac"], x["basis"] = "network_unpaid", 0.0, "network counters advanced but no ledger row after settle window"
            elif strong_own:
                tok = r.get("tok_d") or 0
                if tok > 0 and x["own_tok"] > 0:
                    x["cls"], x["paid_frac"] = "both", tok / (tok + x["own_tok"])
                    x["basis"] = "network counters + own job window; split by completion-token share"
                else:
                    x["cls"], x["paid_frac"] = "unattributed", 0.0
                    x["basis"] = "network counters AND own endpoint use, no token data to split"
            else:
                x["cls"], x["paid_frac"] = "paid", 1.0
                x["basis"] = "network counters advanced" + ("" if x["n_earn"] else " (ledger row not yet settled)")
                if x["tier"] == "C":
                    x["basis"] += "; weak own-process heuristic also present"
        elif strong_own:
            x["cls"], x["basis"] = "own", "own endpoint use (" + ("job window" if x["tier"] == "A" else "local connection") + ")"
        elif active:
            adj = False
            for j in (i - 1, i + 1):
                if 0 <= j < len(rows) and P[j] and res[j]["tier"] not in ("A", "B") \
                        and abs((rows[j]["ts"] - r["ts"]).total_seconds()) <= ADJ_GAP_S:
                    adj = True
            if adj:
                x["cls"], x["paid_frac"], x["basis"] = "paid", 1.0, "inference active, adjacent minute has network counters (long request)"
            else:
                x["cls"], x["basis"] = "unattributed", "inference active but no counters, no own evidence"
        elif x["tier"] == "C":
            x["cls"], x["basis"] = "own", "weak: own-process heuristic only"
        else:
            x["cls"], x["basis"] = "idle", "provider up, no work seen"
    return res


def attribution_report(rows, cls, rate, calibration=1.0, offset_w=0.0, baseline_w=0.0):
    """kWh per class and the four offset options. Option 1 = paid minutes with NO own-work signal at all, watts above
    baseline; 2 = paid (incl. weak-heuristic overlap + paid share of 'both') above baseline; 3 = paid gross watts;
    4 = 3 + online-idle (readiness)."""
    out = {"hours": {c: 0.0 for c in CLASSES}, "kwh": {c: 0.0 for c in CLASSES}, "minutes": {c: 0 for c in CLASSES}}
    o1 = o2 = o3 = 0.0
    for r, x in zip(rows, cls):
        if not (r["power_ok"] and r["avg_w"] is not None and r["interval_s"] > 0):
            continue
        w = max(0.0, calibration * r["avg_w"] + offset_w)
        k = w * r["interval_s"] / 3.6e6
        c = x["cls"]
        out["hours"][c] += r["interval_s"] / 3600
        out["kwh"][c] += k
        out["minutes"][c] += 1
        f = x["paid_frac"]
        if f > 0:
            inc = (w - baseline_w) * r["interval_s"] / 3.6e6 * f
            o2 += inc
            o3 += k * f
            if x["tier"] == "-":
                o1 += inc
    out["opt"] = {1: o1, 2: o2, 3: o3, 4: o3 + out["kwh"]["idle"]}
    out["opt_cost"] = {k: v * rate for k, v in out["opt"].items()}
    return out


def matching_qa(rows, cls, paid_entries, windows, tol_s=EARN_TOL_S):
    """How well do the signals agree? Everything here is measured on the rows given."""
    import statistics as st_
    P = [i for i, r in enumerate(rows) if (r.get("req_d") or 0) > 0 or (r.get("tok_d") or 0) > 0]
    matched, orph = match_entries_to_minutes(rows, paid_entries, P, tol_s)
    qa = {"minutes": len(rows), "counter_minutes": len(P), "counter_minutes_with_ledger": sum(1 for i in P if matched.get(i)),
          "ledger_rows_total": len(paid_entries)}
    if rows:
        lo = _bounds(rows[0])[0]
        hi = rows[-1]["ts"] + dt.timedelta(seconds=tol_s)
        cov = [e for e in paid_entries if lo <= e["ts"] <= hi]
    else:
        cov = []
    qa["ledger_rows_in_power_coverage"] = len(cov)
    qa["ledger_rows_matched"] = sum(len(v) for v in matched.values())
    qa["ledger_rows_orphan_in_coverage"] = sum(1 for e in orph if e in cov)
    tok_c = sum(rows[i].get("tok_d") or 0 for i in P if matched.get(i))
    tok_l = sum(e["ctok"] for i in P for e in matched.get(i, []))
    qa["tokens_counter_matched_minutes"], qa["tokens_ledger_matched_minutes"] = tok_c, tok_l
    lags = [(e["ts"] - rows[i]["ts"]).total_seconds() for i in P for e in matched.get(i, [])]
    qa["ledger_lag_median_s"] = st_.median(lags) if lags else None
    qa["ledger_lag_max_s"] = max(lags) if lags else None
    a_min = [i for i, x in enumerate(cls) if x["tier"] == "A"]
    qa["own_windows"] = len(windows)
    qa["minutes_with_own_window"] = len(a_min)
    qa["own_window_minutes_with_sampler_flag"] = sum(1 for i in a_min if rows[i].get("other"))
    qa["flag_only_minutes"] = sum(1 for x in cls if x["tier"] == "C")
    qa["active_own_only_minutes"] = sum(1 for r, x in zip(rows, cls) if (r.get("inf") or 0) > 0 and x["cls"] == "own")
    qa["unattributed_minutes"] = sum(1 for x in cls if x["cls"] == "unattributed")
    qa["network_unpaid_minutes"] = sum(1 for x in cls if x["cls"] == "network_unpaid")
    qa["both_minutes"] = sum(1 for x in cls if x["cls"] == "both")
    return qa


# ---------------------------------------------------------------- per-request energy
# Measured energy of every Darkbloom request (2026-12-04), so each model's running power can be set against what it
# earns. The sampler follows daemon-state.json's running_requests ({ref, model, elapsed_seconds, output_tokens, ...}) and
# credits each macmon interval (watts x dt) to the requests running in it, split equally. Rows go to the sidecar
# power/requests-YYYY-MM.csv, one row when a request is no longer running.
#   energy_j  whole-system joules of the intervals the request was running, split equally among the requests running
#   incr_j    the part above the idle baseline (median system watts of the last 10 minutes of samples with no running
#             request, no load transition and no operator work); blank until a baseline is known
#   gpu_j     the same split for macmon's gpu_power
#   flags     comma list of: partial (energy misses part of the request: seen first when already running, a gap longer
#             than MAX_DT, or the sampler or daemon state stopped), short (seen in one daemon-state read only),
#             contended (the operator's own work, other_work, ran during it), sandbox (a Darkbloom Sandbox VM ran during it:
#             its load is in the request's energy), estimated (part of the energy is from before the request was first
#             seen, credited from its start time, which is only known to about a state write)
REQUEST_COLUMNS = ["ref", "model", "start_ts", "end_ts", "output_tokens", "energy_j", "incr_j", "gpu_j", "samples",
                   "max_concurrency", "flags"]
REQUEST_BRIDGE = "requests-{month}.csv"          # power dir
REQUEST_MAX_DT_S = 5.0                           # a longer gap between two macmon samples is sleep/stall: not credited
REQUEST_BASELINE_S = 600.0                       # idle baseline window
REQUEST_FORGET_S = 600.0                         # finished refs are remembered this long (a ref that returns is ignored)
REQUEST_BAD_READ_GRACE_S = 5.0                   # bad/missing daemon-state reads this long (or less) do not end running requests
REQUEST_RESUME_S = 30.0                          # after a longer outage a request is kept this long, to continue if it is listed again
REQUEST_PARTIAL_ELAPSED_S = 3.0                  # first seen already running longer than this: its start was missed
REQUEST_RECENT_S = 30.0                          # idle samples kept this long, to credit the time before a request was first seen
REQUEST_RECENT_MAX = 600                         # most idle samples kept for that (a count bound as well)
REQUEST_FLAGS = ("partial", "short", "contended", "sandbox", "estimated")


def read_running_requests(path, now, max_age_s=DAEMON_STATE_MAX_AGE_S):
    """daemon-state.json -> {"ok", "written_at", "running": [{ref, model, elapsed, tokens}], "load_transition"}.
    ok=False when missing, corrupt or older than max_age_s (running is then []). Entries without a string ref or a
    number elapsed_seconds are skipped. Never raises."""
    out = {"ok": False, "written_at": None, "running": [], "load_transition": False}
    try:
        d = json.loads(Path(path).read_text())
        wa = d["written_at"]
        if isinstance(wa, bool) or not isinstance(wa, (int, float)) or now - wa > max_age_s:
            return out
    except (OSError, ValueError, KeyError, TypeError):
        return out
    out["ok"], out["written_at"] = True, float(wa)
    out["load_transition"] = bool(d.get("load_transition_active"))
    rr = d.get("running_requests")
    for e in rr if isinstance(rr, list) else []:
        try:
            ref, el, tok = e["ref"], e["elapsed_seconds"], e.get("output_tokens")
            if not isinstance(ref, str) or not ref or isinstance(el, bool) or not isinstance(el, (int, float)) or el < 0:
                continue
            m = e.get("model")
            out["running"].append({"ref": ref[:64], "model": m[:200] if isinstance(m, str) else "",
                                   "elapsed": float(el),
                                   "tokens": tok if isinstance(tok, int) and not isinstance(tok, bool) and tok >= 0 else None})
        except (KeyError, TypeError, AttributeError):
            continue
    return out


def request_row_path(base, end_ts):
    return Path(base) / POWER_DIRNAME / REQUEST_BRIDGE.format(month=utc_iso(end_ts)[:7])


def append_request_row(base, row):
    """Append one finished request to power/requests-YYYY-MM.csv (the month of its end). Raises OSError."""
    append_csv_row(request_row_path(base, row["end_ts"]), REQUEST_COLUMNS, row)


class RequestEnergy:
    """Follows running requests and their energy. Pure apart from the write callback (called with each finished row).

    step(now, state, samples): state is read_running_requests' answer, samples [(ts, system_w, gpu_w or None)] the
    macmon samples since the last step. A request is credited the samples between its start and the step that no longer
    lists it; the request's own sight times come from written_at. Memory is bounded: running requests plus finished
    refs of the last REQUEST_FORGET_S."""

    def __init__(self, write=None, max_dt=REQUEST_MAX_DT_S, baseline_s=REQUEST_BASELINE_S, forget_s=REQUEST_FORGET_S,
                 partial_elapsed_s=REQUEST_PARTIAL_ELAPSED_S, bad_grace_s=REQUEST_BAD_READ_GRACE_S,
                 resume_s=REQUEST_RESUME_S):
        self.write = write
        self.bad_grace_s, self.resume_s = bad_grace_s, resume_s
        self.bad_since = None        # time of the first bad read of the current run of bad reads
        self.pending = []            # samples taken during bad reads, credited at the next good read
        self.max_dt, self.baseline_s, self.forget_s = max_dt, baseline_s, forget_s
        self.partial_elapsed_s = partial_elapsed_s
        self.active = {}             # ref -> request being followed
        self.current = set()         # refs listed by the latest state
        self.done = {}               # ref -> end time of a request already written
        self.base = []               # (ts, watts) idle samples of the last baseline_s seconds
        self._median = (None, None)  # (len/last ts key, value)
        self.other_work = False      # the operator's own work is running (set by the sampler's poll)
        self.sandbox = False         # a Darkbloom Sandbox VM is running (set by the sampler's poll): no idle baseline
        self.recent = []             # (ts, watts, gpu_w, dt, in_base, other_work, sandbox, monotonic) samples taken with no request known
        self.load_transition = False
        self.prev_ts = None          # time of the previous macmon sample
        self.last_written_at = None
        self.last_active = None      # time of the latest step that had a running request

    # -------------------------------------------------------------- baseline
    def baseline(self):
        """Median system watts of the idle samples kept, or None when there are none."""
        key = (len(self.base), self.base[-1][0] if self.base else None)
        if self._median[0] != key:
            ws = sorted(w for _t, w in self.base)
            self._median = (key, (ws[len(ws) // 2] if len(ws) % 2 else (ws[len(ws) // 2 - 1] + ws[len(ws) // 2]) / 2) if ws else None)
        return self._median[1]

    def _idle_sample(self, ts, w):
        self.base.append((ts, w))
        cut = ts - self.baseline_s
        i = 0
        while i < len(self.base) and self.base[i][0] < cut:
            i += 1
        if i:
            del self.base[:i]

    # -------------------------------------------------------------- following
    def _unbase(self, ts, w):
        for i in range(len(self.base) - 1, -1, -1):
            if self.base[i] == (ts, w):
                del self.base[i]
                return

    def _retro(self, r):
        """Samples taken before r was first seen but at or after its start belong to it (they were idle or unattributed)."""
        mine = [e for e in self.recent if e[0] >= r["start"]]
        if not mine:
            return
        self.recent = [e for e in self.recent if e[0] < r["start"]]
        for ts, w, _g, _dt, in_base, _o, _s, _m in mine:
            if in_base:
                self._unbase(ts, w)
        base = self.baseline()
        for ts, w, g, gap, _b, oth, sbx, _m in mine:
            if gap > self.max_dt:
                r["flags"].add("partial")
                continue
            r["energy"] = (r["energy"] or 0.0) + w * gap
            if g is not None:
                r["gpu"] = (r["gpu"] or 0.0) + g * gap
            if base is not None:
                r["incr"] = (r["incr"] or 0.0) + max(0.0, w - base) * gap
            r["samples"] += 1
            r["flags"].add("estimated")
            if oth:
                r["flags"].add("contended")
            if sbx:
                r["flags"].add("sandbox")

    def _observe(self, state):
        wa = state["written_at"]
        for e in state["running"]:
            ref = e["ref"]
            if ref in self.done:
                continue
            r = self.active.get(ref)
            start = wa - e["elapsed"]
            if r is None:
                r = self.active[ref] = {"ref": ref, "model": e["model"], "start": start, "last": wa, "tokens": e["tokens"],
                                        "seen": 0, "energy": None, "incr": None, "gpu": None, "samples": 0, "maxc": len(state["running"]),
                                        "flags": set()}
                if e["elapsed"] > self.partial_elapsed_s:
                    r["flags"].add("partial")
                self._retro(r)
            r["seen"] += 1
            r["last"] = max(r["last"], wa)
            if e["tokens"] is not None:
                r["tokens"] = e["tokens"]
            if e["model"]:
                r["model"] = e["model"]
            r["maxc"] = max(r["maxc"], len(state["running"]))

    def _credit(self, ts, w, gpu_w, refs, buffered=False, unsure=False):
        dt = None if self.prev_ts is None else ts - self.prev_ts
        self.prev_ts = ts
        # unsure: the sample was taken during a bad read or is buffered from one. Whether the Mac was idle then is unknown, so it never feeds the baseline.
        # buffered: it was held back during the bad reads, so a request it is credited to is flagged estimated.
        idle = not refs and not unsure and not self.load_transition and not self.other_work and not self.sandbox
        if idle:
            self._idle_sample(ts, w)
        if not refs and dt is not None and dt > 0:
            # Bounded by the monotonic clock (a wall clock that steps back must not keep samples) and by count.
            mono = time.monotonic()
            self.recent = [e for e in self.recent if mono - e[7] <= REQUEST_RECENT_S and e[0] >= ts - REQUEST_RECENT_S][-(REQUEST_RECENT_MAX - 1):]
            self.recent.append((ts, w, gpu_w, dt, idle, self.other_work, self.sandbox, mono))
        if not refs or dt is None or dt <= 0:
            return
        reqs = [self.active[r] for r in refs if self.active[r]["start"] <= ts]
        if not reqs:
            return
        if dt > self.max_dt:
            for r in reqs:
                r["flags"].add("partial")
            return
        n = len(reqs)
        base = self.baseline()
        for r in reqs:
            r["energy"] = (r["energy"] or 0.0) + w * dt / n
            if gpu_w is not None:
                r["gpu"] = (r["gpu"] or 0.0) + gpu_w * dt / n
            if base is not None:
                r["incr"] = (r["incr"] or 0.0) + max(0.0, w - base) * dt / n
            r["samples"] += 1
            r["maxc"] = max(r["maxc"], n)
            if buffered:                 # its share may belong to a request that began and ended inside the bad reads
                r["flags"].add("estimated")
            if self.other_work:
                r["flags"].add("contended")
            if self.sandbox:
                r["flags"].add("sandbox")

    def step(self, now, state, samples):
        """One look: the macmon samples since the last look, then the daemon state. -> finished rows written."""
        ok = bool(state and state.get("ok"))
        prev = self.current
        ending = set()
        was_bad = self.bad_since is not None
        if ok:
            self.bad_since = None
            self.load_transition = bool(state.get("load_transition"))
            if state["written_at"] != self.last_written_at:
                self.last_written_at = state["written_at"]
                self._observe(state)
                self.current = {e["ref"] for e in state["running"] if e["ref"] in self.active}
                for ref in self.current:
                    if "susp" in self.active[ref]:       # listed again after a long outage: the same request goes on
                        del self.active[ref]["susp"]
                        self.active[ref]["flags"].add("partial")
            ending = prev - self.current
            samples, nbuf, self.pending = self.pending + list(samples), len(self.pending), []
        else:
            # A bad or missing read does not end requests: they are held for a short grace, then suspended.
            if self.bad_since is None:
                self.bad_since = now
            if now - self.bad_since <= self.bad_grace_s:
                for ref in self.current:
                    self.active[ref]["held"] = True
                self.pending.extend(samples)
                samples, nbuf = [], 0
            else:
                for ref in sorted(self.current):
                    self._suspend(ref, now)
                self.current = set()
                samples, nbuf, self.pending = self.pending + list(samples), len(self.pending), []
        # An interval is shared by the requests that were running at either end of it.
        for k, (ts, w, gpu_w) in enumerate(samples):
            self._credit(ts, w, gpu_w, sorted(self.current if (ok and was_bad) else self.current | ending), k < nbuf, k < nbuf or not ok)
        if self.current:
            self.last_active = now
        if ok:
            for ref in self.current:
                r = self.active[ref]
                r["snap"] = (r["energy"], r["incr"], r["gpu"], r["samples"], r["maxc"])
                r.pop("held", None)
        for ref in sorted(ending):
            self._finish(ref, None if ok else "partial")
        for ref in [r for r, v in self.active.items() if "susp" in v and r not in self.current
                    and (ok or now - v["susp"] > self.resume_s)]:
            self._finish(ref, "partial")
        # Refs never listed again and never ended by the loop above (cannot happen, but memory stays bounded).
        for ref in [r for r, v in self.active.items() if r not in self.current and now - v["last"] > self.forget_s]:
            self._finish(ref, "partial")
        for ref in [r for r, t in self.done.items() if now - t > self.forget_s]:
            del self.done[ref]

    def _restore(self, r):
        """Back to the last good read: what was credited since (during bad reads) is dropped."""
        s = r.get("snap")
        if s:
            r["energy"], r["incr"], r["gpu"], r["samples"], r["maxc"] = s

    def _suspend(self, ref, now):
        r = self.active[ref]
        self._restore(r)
        r["flags"].add("partial")
        r["susp"] = now
        r.pop("held", None)

    def flush(self, now=None):
        """Write every request still being followed as partial (the sampler is stopping)."""
        for ref in sorted(self.active):
            self._finish(ref, "partial")
        self.current = set()

    def _finish(self, ref, extra_flag):
        r = self.active.pop(ref, None)
        if r is None:
            return
        if r.pop("held", None):          # ended during bad reads: end at the last good read
            self._restore(r)
            r["flags"].add("partial")
        flags = set(r["flags"])
        if extra_flag:
            flags.add(extra_flag)
        if r["seen"] <= 1:
            flags.add("short")
        self.done[ref] = r["last"]

        def j(v):
            return "" if v is None else round(v, 3)
        row = {"ref": ref, "model": r["model"], "start_ts": round(r["start"], 3), "end_ts": round(max(r["last"], r["start"]), 3),
               "output_tokens": "" if r["tokens"] is None else r["tokens"], "energy_j": j(r["energy"]), "incr_j": j(r["incr"]),
               "gpu_j": j(r["gpu"]), "samples": r["samples"], "max_concurrency": r["maxc"],
               "flags": ",".join(f for f in REQUEST_FLAGS if f in flags)}
        if self.write:
            self.write(row)
        return row
