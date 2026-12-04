"""BloomGauge mode: the two remote actions, the kept mode, the re-apply rule, the health report and the pages that show it.
BloomGauge's own agent tool is replaced by a stand-in module; every figure here is made up."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import bloom_actions as AC
import bloom_now_store as NOW_STORE
import bloom_remote as RM
import dom_support as D

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import bloom_act as A  # noqa: E402
import bloom_gauge as G  # noqa: E402
import bloom_update as UPD  # noqa: E402

NOW = 1_800_000_000.0
AGENT_OFF = "Turn on BloomGauge > More > Settings > Let your agent make changes on this Mac"


class Unavailable(Exception):
    pass


def off_row(event, at=NOW - 60, **fields):
    return {"event": event, "at": at, "fields": fields if event != "mode.change" else dict({"to": "off"}, **fields)}


class Gauge:
    """Stands in for agent_mcp: get(), set_manager(), Unavailable. Records every write."""

    def __init__(self, agent=True, manager=False, refusals=0, events="app"):
        self.agent, self.manager, self.refusals, self.writes, self.paths = agent, manager, refusals, [], []
        self.events = [off_row("mode.change", why="auto")] if events == "app" else events   # the newest Manager-off rows of the log
        self.Unavailable = Unavailable

    def get(self, path, params=None):
        self.paths.append(path)
        if path == "/api/activity/log":
            if isinstance(self.events, Exception):
                raise self.events
            return {"events": self.events} if self.events is not None else {"nope": 1}
        if path == "/api/agent-access":
            return {"enabled": self.agent}
        if path == "/api/optimizer/control":
            return {"automatic": {"mode": "on" if self.manager else "off"}, "manager": {"active": self.manager, "pinned": False},
                    "selected": ["m-one", "m-two"], "models": [{"id": "m-one", "available": True}, {"id": "m-two", "available": True},
                                                               {"id": "m-three", "available": True}],
                    "switchRules": {"rules": 5, "allowed": 3}}
        if path == "/api/model-control":
            return {"models": [{"id": "m-one"}, {"id": "m-two"}, {"id": "m-three"}]}
        if path == "/api/model-insights":
            if self.refusals:
                self.refusals -= 1
                raise Unavailable("already refreshing")
            return {"models": [{"id": "m-one", "expected": {"usdPerHour": 0.0012, "low": 0.001, "high": 0.002, "tier": "class", "switchable": True},
                                "observed": {"usdPerWarmHour": 0.056, "warmHours": 7.8, "creditedRequests": 5000, "secret": "x"}},
                               {"id": "m-two", "expected": {"switchable": False}, "observed": {}}]}
        raise ValueError(path)

    def set_manager(self, args):
        self.writes.append(args)
        self.manager = args["on"]
        return {}

    def local_timezone(self):
        return "UTC"


def client(tmp_path, remote=True):
    home, c = tmp_path / "home", tmp_path / "client"
    home.mkdir()
    c.mkdir()
    (c / "control.json").write_text(json.dumps({"remote_actions": remote}))
    return home, c


# ---- the action table
def test_the_two_actions_are_in_the_table_and_run_no_command():
    for name in ("bloomgauge-auto", "bloomgauge-manual"):
        assert AC.valid(name) and not AC.valid(name, 5) and AC.build(name) == []
        assert not AC.ACTIONS[name]["restart"] and "BloomGauge" in AC.display(name)
    assert {a["name"] for a in AC.catalog()} >= {"bloomgauge-auto", "bloomgauge-manual"}
    assert AC.ACTIONS["bloomgauge-auto"]["gauge"] == "auto" and AC.ACTIONS["bloomgauge-manual"]["gauge"] == "manual"
    assert AC.OUTCOME_RE.match("skipped:agent-changes-off") and AC.OUTCOME_RE.match("skipped:no-bloomgauge")


def test_update_keeps_the_mode_file():
    assert "bloomgauge-mode.json" in UPD.PROTECTED


# ---- applying a mode and keeping it
def test_auto_turns_the_manager_on_and_keeps_the_mode(tmp_path):
    home, c = client(tmp_path)
    g = Gauge()
    assert G.apply("auto", c, home, NOW, g) == "ok" and g.writes == [{"on": True}]
    kept = json.loads((c / "bloomgauge-mode.json").read_text())
    assert kept["mode"] == "auto" and kept["since"].startswith("2027-") and G.load_mode(c)["mode"] == "auto"


def test_manual_turns_the_manager_off_and_keeps_the_mode(tmp_path):
    home, c = client(tmp_path)
    g = Gauge(manager=True)
    assert G.apply("manual", c, home, NOW, g) == "ok" and g.writes == [{"on": False}] and G.load_mode(c)["mode"] == "manual"


def test_agent_changes_off_fails_clearly_and_changes_nothing(tmp_path):
    home, c = client(tmp_path)
    g = Gauge(agent=False)
    assert G.apply("auto", c, home, NOW, g) == "skipped:agent-changes-off"
    assert g.writes == [] and G.load_mode(c) is None and G.AGENT_OFF == AGENT_OFF
    assert "Let your agent make changes on this Mac" in (Path(__file__).parent / "settings.html").read_text()


def test_a_refused_change_fails_and_keeps_no_mode(tmp_path):
    home, c = client(tmp_path)
    g = Gauge()
    g.set_manager = lambda args: (_ for _ in ()).throw(Unavailable("no"))
    assert G.apply("auto", c, home, NOW, g) == "failed" and G.load_mode(c) is None
    assert G.apply("sideways", c, home, NOW, g) == "rejected"


def test_the_action_runs_through_the_clients_remote_action_step(tmp_path):
    home, c = client(tmp_path)
    g = Gauge()
    A.remember(home, {"id": "ab" * 8, "name": "bloomgauge-auto", "arg": None}, NOW)

    def no_commands(*a, **k):
        raise AssertionError("no command may run")
    last = A.step(home, c, NOW + 1, run=no_commands, gauge=g)
    assert last["outcome"] == "ok" and last["name"] == "bloomgauge-auto" and g.writes == [{"on": True}]


# ---- desired state
def test_auto_mode_turns_the_manager_back_on_at_most_every_15_minutes(tmp_path):
    home, c = client(tmp_path)
    G.save_mode(c, "auto", NOW)
    g = Gauge(manager=False)
    assert G.reapply(home, c, NOW, g) == "ok" and len(g.writes) == 1
    g.manager = False                                    # it went off again at once
    assert G.reapply(home, c, NOW + 60, g) is None and G.reapply(home, c, NOW + 899, g) is None and len(g.writes) == 1
    assert G.reapply(home, c, NOW + 901, g) == "ok" and len(g.writes) == 2
    assert "re-applied the Manager: ok" in (home / G.LOG_NAME).read_text()


def test_a_failed_reapply_also_waits_the_gap(tmp_path):
    home, c = client(tmp_path)
    G.save_mode(c, "auto", NOW)
    g = Gauge(agent=False)
    assert G.reapply(home, c, NOW, g) == "skipped:agent-changes-off" and G.reapply(home, c, NOW + 60, g) is None


def test_manager_already_on_is_left_alone(tmp_path):
    home, c = client(tmp_path)
    G.save_mode(c, "auto", NOW)
    g = Gauge(manager=True)
    assert G.reapply(home, c, NOW, g) is None and g.writes == []


def test_manual_mode_or_no_mode_never_reapplies(tmp_path):
    home, c = client(tmp_path)
    g = Gauge(manager=False)
    assert G.reapply(home, c, NOW, g) is None                 # nothing chosen
    G.save_mode(c, "manual", NOW)
    for i in range(3):
        assert G.reapply(home, c, NOW + i * 3600, g) is None
    assert g.writes == [] and g.paths == []                    # it did not even look


# ---- the reapply guard: who turned it off, holds, the pair, the queue
def guarded(tmp_path, events="app", holds=None, queue=None, cluster=None, run=None, manager=False):
    """-> (home, client dir, user home, gauge, run log) for one reapply call; `cluster` is "dir" or "plist" to put a cluster setup there."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    home, c = client(tmp_path)
    user = tmp_path / "user"
    (user / ".darkbloom" / "bin").mkdir(parents=True)
    (user / "Library" / "LaunchAgents").mkdir(parents=True)
    exe = user / ".darkbloom" / "bin" / "darkbloom"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    G.save_mode(c, "auto", NOW)
    for name, body in (holds or {}).items():
        (c / "holds").mkdir(exist_ok=True)
        (c / "holds" / name).write_text(body)
    if queue:
        (user / ".ollama-dispatch").mkdir()
        (user / ".ollama-dispatch" / "bloomgauge-control.mode").write_text(queue + "\n")
    if cluster == "dir":
        (user / ".darkbloom" / "cluster").mkdir()
    if cluster == "plist":
        (user / "Library" / "LaunchAgents" / "io.darkbloom.cluster.plist").write_text("x")
    calls = []

    def fake_run(cmd, timeout):
        calls.append((cmd, timeout))
        if isinstance(run, Exception):
            raise run
        return run
    return home, c, user, Gauge(manager=manager, events=events), calls, fake_run


def try_reapply(tmp_path, **kw):
    home, c, user, g, calls, fake_run = guarded(tmp_path, **kw)
    out = G.reapply(home, c, NOW, g, user=user, run=fake_run if kw.get("run") is not None else None)
    return out, home, g, calls


def test_the_owner_turning_it_off_is_left_alone(tmp_path):
    out, home, g, _ = try_reapply(tmp_path, events=[off_row("control.request", what="manager", on="no"), off_row("mode.change", at=NOW - 59, why="manager")])
    assert out is None and g.writes == []
    assert "left the Manager off: owner-or-agent-off" in (home / G.LOG_NAME).read_text()


def test_an_agent_turning_it_off_is_left_alone(tmp_path):
    out, _, g, _ = try_reapply(tmp_path, events=[off_row("agent.request", what="manager"), off_row("mode.change", at=NOW - 59, why="agent")])
    assert out is None and g.writes == []


def test_a_request_row_newer_than_the_app_row_wins(tmp_path):
    out, _, g, _ = try_reapply(tmp_path, events=[off_row("mode.change", at=NOW - 500, why="blocked"), off_row("agent.request", at=NOW - 10, what="follow")])
    assert out is None and g.writes == []


def test_the_apps_own_off_is_reapplied(tmp_path):
    for why in G.APP_WHYS:
        out, _, g, _ = try_reapply(tmp_path / why, events=[off_row("mode.change", why=why), off_row("control.request", at=NOW - 900, what="manager", on="no")])
        assert out == "ok" and g.writes == [{"on": True}], why


def test_empty_unreadable_or_off_less_log_means_unknown_and_leaves_it(tmp_path):
    for name, ev in (("empty", []), ("raises", ValueError("down")), ("garbage", None),
                     ("on-only", [{"event": "mode.change", "at": NOW - 5, "fields": {"to": "on", "why": "auto"}}]),
                     ("no-time", [{"event": "mode.change", "fields": {"to": "off", "why": "auto"}}])):
        out, home, g, _ = try_reapply(tmp_path / name, events=ev)
        assert out is None and g.writes == [], name
        assert "left the Manager off: unknown-off" in (home / G.LOG_NAME).read_text(), name
        assert G.health(home / "c", mod=g, home=home, now=NOW, sleep=lambda s: None) is not None


def test_unknown_off_is_reported_in_health_and_a_skip_is_logged_once(tmp_path):
    home, c, user, g, _, _ = guarded(tmp_path, events=[])
    for i in range(3):
        assert G.reapply(home, c, NOW + i, g, user=user) is None
    assert (home / G.LOG_NAME).read_text().count("left the Manager off") == 1
    h = G.health(c, mod=g, home=home, now=NOW, sleep=lambda s: None)
    assert h["left_off"] == "unknown-off" and h["automatic"] == "off"
    g.manager = True                                         # it came back on: the report clears, a later off is a new change
    assert G.reapply(home, c, NOW + 5, g, user=user) is None
    assert G.health(c, mod=g, home=home, now=NOW, sleep=lambda s: None)["left_off"] is None
    g.manager = False
    G.reapply(home, c, NOW + 6, g, user=user)
    assert (home / G.LOG_NAME).read_text().count("left the Manager off") == 2


def test_a_known_owner_off_is_not_an_alert(tmp_path):
    home, c, user, g, _, _ = guarded(tmp_path, events=[off_row("mode.change", why="manager")])
    G.reapply(home, c, NOW, g, user=user)
    assert G.health(c, mod=g, home=home, now=NOW, sleep=lambda s: None)["left_off"] is None


def test_a_fresh_hold_marker_stops_the_reapply(tmp_path):
    marker = json.dumps({"owner": "queue", "reason": "pair", "until": NOW + 60})
    out, home, g, _ = try_reapply(tmp_path, holds={"queue.json": marker})
    assert out is None and g.writes == [] and "left the Manager off: hold" in (home / G.LOG_NAME).read_text()


def test_an_expired_hold_marker_is_ignored_and_kept(tmp_path):
    old = json.dumps({"owner": "queue", "reason": "pair", "until": NOW - 1})
    out, home, g, _ = try_reapply(tmp_path, holds={"queue.json": old})
    assert out == "ok" and (tmp_path / "client" / "holds" / "queue.json").read_text() == old


def test_an_unreadable_hold_marker_holds(tmp_path):
    for name, body in (("bad", "not json"), ("list", "[1]"), ("no-until", "{}"), ("text-until", '{"until": "soon"}')):
        out, _, g, _ = try_reapply(tmp_path / name, holds={"x.json": body})
        assert out is None and g.writes == [], name
    out, _, g, _ = try_reapply(tmp_path / "mixed", holds={"a.json": json.dumps({"until": NOW - 5}), "b.json": "{"})
    assert out is None


def test_a_hold_directory_that_cannot_be_read_holds(tmp_path):
    home, c, user, g, _, _ = guarded(tmp_path)
    (c / "holds").write_text("a file where the folder should be")
    assert G.reapply(home, c, NOW, g, user=user) == "ok"      # not a folder: no markers
    (c / "holds").unlink()
    (c / "holds").mkdir()
    (c / "holds" / "m.json").mkdir()                          # a marker that cannot be read
    assert G.reapply(home, c, NOW + 1000, g, user=user) is None


def test_the_cluster_exit_codes(tmp_path):
    for rc in range(8):
        out, _, g, calls = try_reapply(tmp_path / str(rc), cluster="dir", run=rc)
        want_left = rc in (0, 3, 5, 7)
        assert (out is None) == want_left and (g.writes == []) == want_left, rc
        assert len(calls) == 1 and calls[0][0][1:] == ["cluster", "status", "--json"] and 0 < calls[0][1] <= 10
    out, home, _, _ = try_reapply(tmp_path / "log", cluster="plist", run=5)
    assert "left the Manager off: cluster-5" in (home / G.LOG_NAME).read_text()


def test_a_cluster_status_that_times_out_or_fails_leaves_it(tmp_path):
    for name, err in (("timeout", subprocess.TimeoutExpired("darkbloom", 5)), ("oserror", OSError("gone"))):
        out, home, g, _ = try_reapply(tmp_path / name, cluster="dir", run=err)
        assert out is None and g.writes == [], name
        assert "cluster-unknown" in (home / G.LOG_NAME).read_text()


def test_no_cluster_files_means_the_command_is_never_run(tmp_path):
    out, _, g, calls = try_reapply(tmp_path, run=0)
    assert out == "ok" and calls == []


def test_a_cluster_setup_with_no_darkbloom_binary_leaves_it(tmp_path, monkeypatch):
    monkeypatch.setattr(G.shutil, "which", lambda name: None)
    home, c, user, g, _, _ = guarded(tmp_path, cluster="dir")
    (user / ".darkbloom" / "bin" / "darkbloom").unlink()
    assert G.reapply(home, c, NOW, g, user=user, run=lambda cmd, t: 6) is None and g.writes == []


def test_the_queue_owning_the_manager_stops_the_reapply(tmp_path):
    for mode in ("on", "shadow"):
        out, home, g, _ = try_reapply(tmp_path / mode, queue=mode)
        assert out is None and g.writes == [], mode
        assert "left the Manager off: queue-owns" in (home / G.LOG_NAME).read_text()
    out, _, g, _ = try_reapply(tmp_path / "off", queue="off")
    assert out == "ok"
    out, _, g, _ = try_reapply(tmp_path / "none")
    assert out == "ok"


def test_skips_do_not_start_the_fifteen_minute_wait(tmp_path):
    home, c, user, g, _, _ = guarded(tmp_path, holds={"q.json": json.dumps({"until": NOW + 10})})
    assert G.reapply(home, c, NOW, g, user=user) is None
    assert G.reapply(home, c, NOW + 11, g, user=user) == "ok"


# ---- the health report
def test_health_has_counts_and_enums_only(tmp_path):
    home, c = client(tmp_path)
    G.save_mode(c, "auto", NOW)
    h = G.health(c, Gauge(manager=True), home, NOW, sleep=lambda s: None)
    assert {k: h[k] for k in ("mode", "agent_changes", "selected", "available", "automatic", "pinned", "blocked")} == {
        "mode": "auto", "agent_changes": True, "selected": 2, "available": 3, "automatic": "on", "pinned": False, "blocked": 2}
    one = next(r for r in h["models"] if r["model"] == "m-one")
    assert one == {"model": "m-one", "plan": True, "usd_h": 0.0012, "low": 0.001, "high": 0.002, "tier": "class", "switchable": True,
                   "warm_usd_h": 0.056, "warm_h": 7.8, "requests": 5000}
    assert "secret" not in json.dumps(h) and next(r for r in h["models"] if r["model"] == "m-two")["switchable"] is False


def test_insights_retry_three_times_five_seconds_apart(tmp_path):
    home, c = client(tmp_path)
    waits = []
    g = Gauge(refusals=2)
    assert len(G.health(c, g, home, NOW, sleep=waits.append)["models"]) == 2 and waits == [5, 5]
    home2 = tmp_path / "h2"
    home2.mkdir()
    waits.clear()
    assert G.health(c, Gauge(refusals=9), home2, NOW, sleep=waits.append)["models"] == [] and waits == [5, 5]


def test_insights_are_kept_for_ten_minutes(tmp_path):
    home, c = client(tmp_path)
    g = Gauge()
    G.health(c, g, home, NOW, sleep=lambda s: None)
    n = g.paths.count("/api/model-insights")
    G.health(c, g, home, NOW + 300, sleep=lambda s: None)
    assert g.paths.count("/api/model-insights") == n
    G.health(c, g, home, NOW + 700, sleep=lambda s: None)
    assert g.paths.count("/api/model-insights") == n + 1


def test_the_ledger_keeps_only_the_allowlisted_gauge_fields():
    snap = NOW_STORE.sanitize({"darkbloom": {"state": "idle"}, "gauge": {
        "mode": "auto", "agent_changes": True, "selected": 2, "available": 3, "key": "nope",
        "models": [{"model": "m-one", "plan": True, "usd_h": 0.5, "extra": "x"}]}})
    assert snap["gauge"]["mode"] == "auto" and "key" not in snap["gauge"] and snap["gauge"]["models"][0]["usd_h"] == 0.5
    assert "extra" not in snap["gauge"]["models"][0]


def test_the_panel_view_carries_the_macs_gauge_report():
    import sqlite3
    db = sqlite3.connect(":memory:")
    db.execute(NOW_STORE.SCHEMA)
    db.execute("INSERT INTO machine_now VALUES ('a', ?, ?)", (NOW, json.dumps({"gauge": {"mode": "manual", "blocked": 1}})))
    v = RM.view(db, NOW, ["a"], {}, {})
    assert v["machines"][0]["gauge"] == {"mode": "manual", "blocked": 1}
    assert {a["name"] for a in v["actions"]} >= {"bloomgauge-auto", "bloomgauge-manual"}


# ---- the control panel
def panel(tmp_path, gauge, mode="on", waiting=None):
    m = {"id": "studio-a", "name": "Studio A", "reports": True, "screen_share": "", "clamshell_url": "", "gauge": gauge,
         "screen": {"state": "links", "links": [{"label": "Screen Sharing (home)", "href": "vnc://192.0.2.10"}], "text": "n"},
         "remote": {"mac_allows": True, "mode": mode, "waiting": waiting, "last": None}}
    data = {"machines": [], "panel": {"machines": [m], "actions": AC.catalog(), "how": "h"}}
    base = {"machines": [], "health": {"version": "v", "time": 1793300000, "data_bytes": 1, "objects": 1}}
    return D.run_page(tmp_path, {"/v1/settings": {"status": 200, "body": base}, "/v1/settings/pins": {"status": 200, "body": data}})


def test_panel_shows_mode_buttons_and_each_warning_with_the_fix_link(tmp_path):
    res = panel(tmp_path, {"mode": "auto", "agent_changes": False, "selected": 2, "available": 5, "blocked": 3})
    assert res["errors"] == []
    box = next(n for n in D.walk(res["dom"]) if n["class"] == "mac-panel")
    notes = [n["text"] for n in D.walk(box) if "gauge-warn" in (n["class"] or "")]
    assert len(notes) == 3
    assert any(AGENT_OFF in t for t in notes) and any("2 of 5 models in plan." in t for t in notes) and any("3 models are blocked by switch rules." in t for t in notes), notes
    assert sum(1 for n in D.walk(box) if n["tag"] == "a" and n.get("attrs", {}).get("href") == "vnc://192.0.2.10") >= 3
    mode = next(n for n in D.walk(box) if "gauge-mode" in (n["class"] or ""))
    assert "Auto" in mode["text"] and "Manual" in mode["text"] and "Now: Auto." in mode["text"]
    labels = [n["text"] for n in D.walk(box) if n["tag"] == "button"]
    assert "BloomGauge: automatic (Manager on)" not in labels        # the generic list leaves them out


def test_panel_stays_quiet_when_the_plan_is_whole(tmp_path):
    res = panel(tmp_path, {"mode": "manual", "agent_changes": True, "selected": 5, "available": 5, "blocked": 0})
    box = next(n for n in D.walk(res["dom"]) if n["class"] == "mac-panel")
    assert not [n for n in D.walk(box) if "gauge-warn" in (n["class"] or "")]
    assert "Now: Manual (local work)." in next(n for n in D.walk(box) if "gauge-mode" in (n["class"] or ""))["text"]
