"""BloomGauge mode, Mac side (stdlib only): the control panel's Auto / Manual switch and a read-only health report.

BloomGauge (a separate app) owns model switching through its Manager. This module never picks a model, never reads, stores,
logs or prints the app's agent key, never runs Darkbloom and never touches provider.toml. The only way it changes anything is
BloomGauge's own agent tool (agent_mcp.py, inside the app bundle), loaded as a module by path: get() for the reads and
set_manager() for the one write, and that write only works while the app's "Let your agent make changes" setting is on.

  auto    the Manager is on. While control.json has remote_actions true, bloom-now turns it back on when BloomGauge reports it
          off and BloomGauge itself turned it off (not the owner, an agent or this Mac's queue), at most once every 15 minutes,
          and logs it. See reapply for every case it leaves alone.
  manual  the Manager is off and the current model stays put, for local work. Nothing is ever re-applied.

The chosen mode is kept in bloomgauge-mode.json next to the client ({"mode", "since"}; bloom_update never replaces it). Only
counts and short words go to the ledger (health)."""
import importlib.util
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

MODE_NAME = "bloomgauge-mode.json"
LOG_NAME = "ledger-bloomgauge.log"
STATE_NAME = "ledger-control.json"
MODES = ("auto", "manual")
REAPPLY_GAP_S = 15 * 60
INSIGHTS_NAME = "ledger-bloomgauge-insights.json"
INSIGHTS_KEEP_S = 10 * 60      # BloomGauge's per-model numbers move slowly and its endpoint can be busy refreshing
INSIGHTS_TRIES, INSIGHTS_WAIT_S = 3, 5
MAX_MODELS = 16
MCP_CANDIDATES = (
    "/Applications/BloomGauge Beta.app/Contents/Resources/agent_mcp.py",
    "/Applications/BloomGauge.app/Contents/Resources/agent_mcp.py",
)
LOG_LIMIT = 200
# BloomGauge's own reasons on a mode.change row of its activity log; any other reason is a request (owner, agent, queue).
APP_WHYS = ("blocked", "startup", "recovery", "auto", "autopilot", "pick-done")
MANAGER_REQUEST_WHATS = ("manager", "follow")
HOLDS_DIR = "holds"
QUEUE_MODE_FILE = (".ollama-dispatch", "bloomgauge-control.mode")
QUEUE_MODES = ("on", "shadow")
CLUSTER_TIMEOUT_S = 5
CLUSTER_BLOCKING_RC = (0, 3, 5, 7)   # serving, loading / not serving / unknown, other Mac away, pairing unreadable
AGENT_OFF = "Turn on BloomGauge > More > Settings > Let your agent make changes on this Mac"


def load_client(path=None):
    """BloomGauge's agent_mcp.py (path, else MCP_CANDIDATES in order) loaded as a module, or None when none loads or it lacks
    get / set_manager / Unavailable. Never raises."""
    for cand in [path] if path else MCP_CANDIDATES:
        if not cand or not Path(cand).is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location("bloomgauge_agent_mcp", cand)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if all(hasattr(mod, n) for n in ("get", "set_manager", "Unavailable")):
                return mod
        except Exception:  # noqa: BLE001
            continue
    return None


def load_mode(client_dir):
    """{"mode", "since"} from bloomgauge-mode.json, or None when it is missing or not a valid mode."""
    try:
        d = json.loads((Path(client_dir) / MODE_NAME).read_text())
    except (OSError, ValueError):
        return None
    if isinstance(d, dict) and d.get("mode") in MODES:
        since = d.get("since")
        return {"mode": d["mode"], "since": since if isinstance(since, str) else ""}
    return None


def save_mode(client_dir, mode, now):
    p = Path(client_dir) / MODE_NAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"mode": mode, "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}, sort_keys=True))
    os.replace(tmp, p)


def _log(home, now, line):
    try:
        with open(Path(home) / LOG_NAME, "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)) + " " + line + "\n")
    except OSError:
        pass


def _agent_changes(mod):
    return bool((mod.get("/api/agent-access") or {}).get("enabled"))


def _manager_set(mod, on):
    """Ask BloomGauge to turn its Manager on or off. -> "ok", "skipped:agent-changes-off" or "failed"."""
    try:
        if not _agent_changes(mod):
            return "skipped:agent-changes-off"
        mod.set_manager({"on": on})
        return "ok"
    except Exception:  # noqa: BLE001 - BloomGauge not answering, a refused change, a bad answer
        return "failed"


def apply(mode, client_dir, home, now=None, mod=None):
    """Set the mode: the Manager on (auto) or off (manual), then keep the mode. -> an outcome word for the action report:
    ok, failed, skipped:no-bloomgauge or skipped:agent-changes-off (the panel says AGENT_OFF). The mode is kept only when
    BloomGauge took the change."""
    now = time.time() if now is None else now
    if mode not in MODES:
        return "rejected"
    mod = mod or load_client()
    if mod is None:
        return "skipped:no-bloomgauge"
    out = _manager_set(mod, mode == "auto")
    _log(home, now, "set " + mode + ": " + out)
    if out == "ok":
        save_mode(client_dir, mode, now)
    return out


def _manager_state(d):
    """True or False for the Manager in BloomGauge's /api/optimizer/control answer, None when it does not say."""
    d = d if isinstance(d, dict) else {}
    auto, mgr = d.get("automatic"), d.get("manager")
    mode = auto.get("mode") if isinstance(auto, dict) else None
    if mode == "on" or (isinstance(mgr, dict) and mgr.get("active") is True):
        return True
    return False if mode == "off" else None


def _off_source(mod):
    """Who turned the Manager off, from the newest Manager-off row of BloomGauge's activity log: "app" (a mode.change to off
    with one of BloomGauge's own reasons), "request" (a mode.change to off for any other reason, or an agent or owner request
    row that may have turned it off) or None when the log is unreadable, empty or has no such row."""
    try:
        d = mod.get("/api/activity/log", {"kind": "manager", "limit": LOG_LIMIT})
        rows = d.get("events") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            return None
        best, src = None, None
        for e in rows:
            at = e.get("at") if isinstance(e, dict) else None
            if not isinstance(at, (int, float)) or isinstance(at, bool):
                continue
            f = e.get("fields") if isinstance(e.get("fields"), dict) else {}
            kind = e.get("event")
            if kind == "mode.change" and f.get("to") == "off":
                cand = "app" if f.get("why") in APP_WHYS else "request"
            elif kind == "control.request" and f.get("what") == "manager" and f.get("on") != "yes":
                cand = "request"
            elif kind == "agent.request" and f.get("what") in MANAGER_REQUEST_WHATS:
                cand = "request"
            else:
                continue
            if best is None or at >= best:
                best, src = at, cand
        return src
    except Exception:  # noqa: BLE001 - an unreadable log is unknown
        return None


def _held(client_dir, now):
    """True while an unexpired hold marker is in <client_dir>/holds/*.json ({"owner", "reason", "until" epoch seconds}). An
    unreadable marker counts as held; an expired one is ignored (never deleted here)."""
    d = Path(client_dir) / HOLDS_DIR
    try:
        if not d.is_dir():
            return False
        names = sorted(d.glob("*.json"))
    except OSError:
        return True
    for p in names:
        try:
            until = json.loads(p.read_text()).get("until")
            if isinstance(until, bool) or not isinstance(until, (int, float)):
                return True
            if until > now:
                return True
        except (OSError, ValueError, AttributeError):
            return True
    return False


def _queue_owns(user):
    """True on a Mac where the dispatch queue's control mode file reads on or shadow: the queue owns this Manager."""
    try:
        return (Path(user).joinpath(*QUEUE_MODE_FILE).read_text().strip().lower()) in QUEUE_MODES
    except OSError:
        return False


def _darkbloom_bin(user):
    for b in (shutil.which("darkbloom"), str(Path(user) / ".darkbloom" / "bin" / "darkbloom")):
        if b and os.access(b, os.X_OK):
            return b
    return None


def _cluster_blocks(user, run=None):
    """A reason word when this Mac's pair is up or may be (`darkbloom cluster status --json` exits 0, 3, 5 or 7), or when
    that cannot be asked while a cluster setup is here; None when there is no cluster setup or the pair is stopped or absent.
    Runs the read-only command only when the cluster launch agent or ~/.darkbloom/cluster exists."""
    try:
        u = Path(user)
        if not ((u / ".darkbloom" / "cluster").exists() or list((u / "Library" / "LaunchAgents").glob("io.darkbloom.*cluster*.plist"))):
            return None
    except OSError:
        return "cluster-unknown"
    binary = _darkbloom_bin(user)
    if binary is None:
        return "cluster-unknown"
    try:
        if run is None:
            rc = subprocess.run([binary, "cluster", "status", "--json"], capture_output=True, text=True, timeout=CLUSTER_TIMEOUT_S).returncode
        else:
            rc = run([binary, "cluster", "status", "--json"], CLUSTER_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - a timeout or a missing binary: unknown, so leave it
        return "cluster-unknown"
    return "cluster-" + str(rc) if rc in CLUSTER_BLOCKING_RC else None


def _skip(home, st, now, word, left_off=False):
    """Note why the Manager is left off: logged once per change (not every tick); left_off marks a reason nobody knows, which
    health reports so the panel can say it."""
    if st.get("gauge_skip") != word:
        _log(home, now, "left the Manager off: " + word)
    st["gauge_skip"] = word
    st["gauge_left_off"] = word if left_off else None
    _save_state(home, st)
    return None


def reapply(home, client_dir, now=None, mod=None, user=None, run=None):
    """Desired state: in auto mode, turn the Manager back on when BloomGauge reports it off, at most once per REAPPLY_GAP_S
    (counted from the last try, a failed one too). Never in manual mode or with no mode chosen. And only when ALL hold:
      - the newest Manager-off row of BloomGauge's activity log is its own (a mode.change to off with a BloomGauge reason), not
        an owner's or an agent's; an unreadable, empty or off-less log means unknown, and unknown is left alone (health reports
        it as left_off "unknown-off");
      - no unexpired hold marker is in <client_dir>/holds/;
      - this Mac's pair is not up (`darkbloom cluster status --json` exit 0, 3, 5 or 7; asked only when a cluster setup is here);
      - this Mac's dispatch queue does not own the Manager (its control mode reads on or shadow).
    -> the outcome word, or None when nothing was tried. The caller checks control.json remote_actions. Never raises."""
    now = time.time() if now is None else now
    try:
        chosen = load_mode(client_dir)
        if chosen is None or chosen["mode"] != "auto":
            return None
        st = _state(home)
        last = st.get("gauge_reapplied_at")
        if isinstance(last, (int, float)) and 0 <= now - last < REAPPLY_GAP_S:
            return None
        mod = mod or load_client()
        if mod is None:
            return None
        if _manager_state(mod.get("/api/optimizer/control")) is not False:
            if st.get("gauge_skip") or st.get("gauge_left_off"):   # the Manager is on again: the next off is a new change
                st["gauge_skip"] = st["gauge_left_off"] = None
                _save_state(home, st)
            return None
        user = Path.home() if user is None else user
        if _queue_owns(user):
            return _skip(home, st, now, "queue-owns")
        if _held(client_dir, now):
            return _skip(home, st, now, "hold")
        src = _off_source(mod)
        if src != "app":
            return _skip(home, st, now, "owner-or-agent-off" if src == "request" else "unknown-off", left_off=src is None)
        why = _cluster_blocks(user, run)
        if why:
            return _skip(home, st, now, why)
        st["gauge_reapplied_at"] = now
        st["gauge_skip"] = st["gauge_left_off"] = None
        _save_state(home, st)
        out = _manager_set(mod, True)
        _log(home, now, "re-applied the Manager: " + out)
        return out
    except Exception:  # noqa: BLE001 - this must never stop the status post
        return None


def _state(home):
    try:
        st = json.loads((Path(home) / STATE_NAME).read_text())
    except (OSError, ValueError):
        st = {}
    return st if isinstance(st, dict) else {}


def _save_state(home, st):
    p = Path(home) / STATE_NAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    os.replace(tmp, p)


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10 ** 6 else None


def _num(v, digits=6):
    return round(float(v), digits) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v < 1e9 else None


def _row(model, plan, d):
    """One model's numbers from BloomGauge's model-insights: expected (usd / hour, its range, tier, switchable) and observed on
    this Mac (usd / warm hour, warm hours, credited requests). Nothing else is copied."""
    exp = d.get("expected") if isinstance(d.get("expected"), dict) else {}
    obs = d.get("observed") if isinstance(d.get("observed"), dict) else {}
    tier = exp.get("tier")
    return {"model": model, "plan": plan, "usd_h": _num(exp.get("usdPerHour")), "low": _num(exp.get("low")),
            "high": _num(exp.get("high")), "tier": tier if tier in ("own", "class", "network") else None,
            "switchable": exp.get("switchable") if isinstance(exp.get("switchable"), bool) else None,
            "warm_usd_h": _num(obs.get("usdPerWarmHour")), "warm_h": _num(obs.get("warmHours"), 2),
            "requests": _count(obs.get("creditedRequests"))}


def _insights_now(mod, ids, sleep):
    """GET /api/model-insights for `ids`; retried (5 s apart, 3 tries) while BloomGauge says it is refreshing. -> its models
    keyed by id, or None."""
    zone = mod.local_timezone() if hasattr(mod, "local_timezone") else "UTC"
    for i in range(INSIGHTS_TRIES):
        try:
            d = mod.get("/api/model-insights", {"timezone": zone, "model": ids})
            rows = d.get("models") if isinstance(d, dict) else None
            if isinstance(rows, list):
                return {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
        except Exception:  # noqa: BLE001 - "already refreshing" and any other refusal: ask again
            pass
        if i + 1 < INSIGHTS_TRIES:
            sleep(INSIGHTS_WAIT_S)
    return None


def model_rows(mod, home, selected, now, sleep=time.sleep):
    """[row] for the models BloomGauge lists (ids from /api/model-control), at most MAX_MODELS; kept for INSIGHTS_KEEP_S in
    <home>. [] when BloomGauge gives no numbers. Never raises."""
    try:
        path = Path(home) / INSIGHTS_NAME if home else None
        if path:
            try:
                c = json.loads(path.read_text())
                if isinstance(c, dict) and isinstance(c.get("at"), (int, float)) and 0 <= now - c["at"] < INSIGHTS_KEEP_S \
                        and isinstance(c.get("models"), list):
                    return [dict(r, plan=r.get("model") in selected) for r in c["models"] if isinstance(r, dict)]
            except (OSError, ValueError):
                pass
        listed = (mod.get("/api/model-control") or {}).get("models")
        ids = [m["id"] for m in listed if isinstance(m, dict) and isinstance(m.get("id"), str) and 0 < len(m["id"]) <= 80][:MAX_MODELS]
        got = _insights_now(mod, ids, sleep) if ids else None
        if got is None:
            return []
        rows = [_row(i, i in selected, got.get(i) or {}) for i in ids if i in got]
        if path:
            try:
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps({"at": now, "models": rows}, sort_keys=True))
                os.replace(tmp, path)
            except OSError:
                pass
        return rows
    except Exception:  # noqa: BLE001
        return []


def health(client_dir, mod=None, home=None, now=None, sleep=time.sleep):
    """What goes to the ledger, counts and short words only (read-only): {"mode": auto|manual|None, "agent_changes": bool,
    "selected": models in the plan, "available": models that can run here, "automatic": on|off|None, "pinned": bool,
    "blocked": models the switch rules do not allow, "models": per-model numbers (model_rows), "left_off": "unknown-off" while the Manager is off for a reason nobody knows}. None when BloomGauge is not there or does not answer."""
    mod = mod or load_client()
    if mod is None:
        return None
    try:
        agent = _agent_changes(mod)
        d = mod.get("/api/optimizer/control")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(d, dict):
        return None
    models = [m for m in d.get("models") or [] if isinstance(m, dict)]
    sel = d.get("selected")
    rules = d.get("switchRules") if isinstance(d.get("switchRules"), dict) else {}
    total, allowed = _count(rules.get("rules")), _count(rules.get("allowed"))
    mgr = d.get("manager") if isinstance(d.get("manager"), dict) else {}
    state = _manager_state(d)
    chosen = load_mode(client_dir)
    left = _state(home).get("gauge_left_off") if home else None
    return {"mode": chosen["mode"] if chosen else None, "agent_changes": agent, "left_off": left if state is False and left == "unknown-off" else None,
            "selected": len(sel) if isinstance(sel, list) else None, "available": sum(1 for m in models if m.get("available") is True),
            "automatic": None if state is None else "on" if state else "off", "pinned": mgr.get("pinned") is True,
            "blocked": max(0, total - allowed) if total is not None and allowed is not None else None,
            "models": model_rows(mod, home, [x for x in sel if isinstance(x, str)] if isinstance(sel, list) else [],
                                 time.time() if now is None else now, sleep)}
