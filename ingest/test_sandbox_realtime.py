"""Near-real-time Sandbox jobs: the client runs bloom-now when the Sandbox agent's status.json changes (launchd WatchPaths,
two runs within 5 s post once), GET /v1/now/sandbox serves just the live Sandbox figures, and the pages poll it every ~5 s.
Also the three follow-ups from the first Sandbox card: one freshness rule, no negative slot counts, a Macs table that scrolls."""
import importlib.util
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import bloom_now_store as NOW
import bloom_web as W
import dom_support as D
import bloom_accounting_page as PG
from server_fixture import web  # noqa: F401, E402
from test_home_page_rack import fleet, run as run_home  # noqa: E402
from test_now_status import mac, run_page  # noqa: E402,F401

HERE = Path(__file__).resolve().parent
CLIENT = HERE.parent / "client"
sys.path.insert(0, str(CLIENT))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_now as CL  # noqa: E402
import bloom_update as U  # noqa: E402

T0 = 1_800_000_000.0
SLOTS = {"linux": {"free": 1, "total": 3}, "macos": {"free": 2, "total": 2}}


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), CLIENT / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- client: the trigger guard ----

def test_throttle_posts_once_for_two_runs_within_five_seconds(tmp_path):
    f = tmp_path / "status.json"
    f.write_text("{}")
    assert CL.throttle(tmp_path, now=T0, path=str(f)) is True
    assert CL.throttle(tmp_path, now=T0 + 2, path=str(f)) is False      # same file, 2 s later: skipped
    assert CL.throttle(tmp_path, now=T0 + 4.9, path=str(f)) is False
    assert CL.throttle(tmp_path, now=T0 + 5.0, path=str(f)) is False    # gap over, but nothing changed: the 60 s run posts
    assert CL.throttle(tmp_path, now=T0 + 54.9, path=str(f)) is False
    assert CL.throttle(tmp_path, now=T0 + 55.0, path=str(f)) is True    # the interval run still posts


def test_throttle_holds_a_changed_status_file_instead_of_losing_it(tmp_path):
    f = tmp_path / "status.json"
    f.write_text("{}")
    assert CL.throttle(tmp_path, now=T0, path=str(f)) is True
    f.write_text('{"jobs_running": 1}')                                  # changed 2 s later
    waited = []
    assert CL.throttle(tmp_path, now=T0 + 2, path=str(f), sleep=waited.append) is True
    assert waited == [3.0]                                               # waited out the rest of the gap, then went on
    assert CL.throttle(tmp_path, now=T0 + 6, path=str(f)) is False       # and that run counts: 1 s after it


def test_throttle_survives_a_bad_state_file_a_missing_status_file_and_a_clock_jump(tmp_path):
    (tmp_path / CL.THROTTLE_FILE).write_text("not json")
    assert CL.throttle(tmp_path, now=T0, path=str(tmp_path / "none.json")) is True
    assert CL.throttle(tmp_path, now=T0 + 1, path=str(tmp_path / "none.json")) is False   # no file: cannot tell it changed
    assert CL.throttle(tmp_path, now=T0 - 100, path=None) is True                         # the clock went back
    assert CL.throttle(tmp_path / "no-such-dir", now=T0) is True                          # cannot write state: still runs


def test_bloom_now_stops_before_building_when_throttled(tmp_path, monkeypatch):
    mod = load_script("bloom-now.py")
    monkeypatch.setattr(mod.LG, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(mod.N, "throttle", lambda *a, **k: False)
    monkeypatch.setattr(mod.N, "build", lambda *a, **k: (_ for _ in ()).throw(AssertionError("built a snapshot")))
    assert mod.main([]) == 0
    monkeypatch.setattr(mod.N, "throttle", lambda *a, **k: (_ for _ in ()).throw(AssertionError("--print is never throttled")))
    monkeypatch.setattr(mod.N, "build", lambda *a, **k: {"darkbloom": {"state": "idle"}})
    monkeypatch.setattr(mod.C, "step", lambda *a, **k: {})
    monkeypatch.setattr(mod.R, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.A, "enabled", lambda *a: False)
    assert mod.main(["--print"]) == 0


# ---- client: which file launchd watches ----

def agent_plist(tmp_path, cfg):
    p = tmp_path / "agent.plist"
    p.write_bytes(plistlib.dumps({"Label": "x", "ProgramArguments": ["agent", "--config", str(cfg)]}))
    return str(p)


def test_watch_path_is_the_file_the_snapshot_reads(tmp_path):
    st = tmp_path / "status.json"
    st.write_text("{}")
    assert CL.watch_path({"BLOOM_SANDBOX_STATUS": str(st)}, str(tmp_path / "no.plist")) == str(st)


def test_watch_path_follows_the_agent_plist_before_the_file_exists_and_is_none_without_the_add_on(tmp_path):
    assert CL.watch_path({}, agent_plist(tmp_path, tmp_path / "c" / "agent.json")) == str(tmp_path / "c" / "status.json")


def test_watch_path_none_without_add_on(tmp_path, monkeypatch):
    monkeypatch.setattr(CL.P, "resolve_sandbox_status", lambda env=None, plist=None: (None, []))
    assert CL.watch_path({}, str(tmp_path / "no.plist")) is None


def test_watch_path_refuses_a_path_that_would_need_escaping_in_the_plist(tmp_path):
    bad = tmp_path / "a&b"
    bad.mkdir()
    (bad / "status.json").write_text("{}")
    assert CL.watch_path({"BLOOM_SANDBOX_STATUS": str(bad / "status.json")}, str(tmp_path / "no.plist")) is None


def test_watch_path_option_prints_it_and_nothing_otherwise(tmp_path):
    st = tmp_path / "status.json"
    st.write_text("{}")
    env = {**os.environ, "BLOOM_POWER_HOME": str(tmp_path), "BLOOM_SANDBOX_STATUS": str(st)}
    r = subprocess.run([sys.executable, str(CLIENT / "bloom-now.py"), "--watch-path"], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == str(st)


# ---- install.sh: the plist it writes ----

def written_plist(tmp_path, watch):
    """Run install.sh's own plist() function with launchctl stubbed and return the parsed now plist."""
    sh = (CLIENT / "install.sh").read_text()
    fn = sh[sh.index("plist() {"):sh.index("\n}\n", sh.index("plist() {")) + 3]
    script = ("PREFIX=dev.bloom-ledger; AGENTS=%s; PY=/usr/bin/python3; BIN=/app/client; APP=/app; UID_NUM=501; WATCH='%s'\n"
              "launchctl() { return 0; }\nunload() { :; }\ndie() { echo \"$@\"; exit 1; }\n%s\nplist now 60 bloom-now.py\nplist ship 60 bloom-ship.py\n"
              % (tmp_path, watch, fn))
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return (plistlib.loads((tmp_path / "dev.bloom-ledger.now.plist").read_bytes()),
            plistlib.loads((tmp_path / "dev.bloom-ledger.ship.plist").read_bytes()))


def test_install_writes_watchpaths_beside_the_interval_for_the_now_job_only(tmp_path):
    now, ship = written_plist(tmp_path, "/Users/x/DarkbloomSandbox/status.json")
    assert now["WatchPaths"] == ["/Users/x/DarkbloomSandbox/status.json"] and now["StartInterval"] == 60 and now["RunAtLoad"] is True
    assert "WatchPaths" not in ship and ship["StartInterval"] == 60


def test_install_writes_no_watchpaths_without_the_add_on(tmp_path):
    now, _ = written_plist(tmp_path, "")
    assert "WatchPaths" not in now and now["StartInterval"] == 60


def test_install_asks_the_client_for_the_path_and_never_fails_on_it():
    sh = (CLIENT / "install.sh").read_text()
    assert '"$PY" "$BIN/bloom-now.py" --watch-path 2>/dev/null) || WATCH=""' in sh


# ---- existing installs: the update path ----

def now_plist(agents, **extra):
    agents.mkdir(exist_ok=True)
    p = agents / (U.WATCH_JOB + ".plist")
    p.write_bytes(plistlib.dumps({"Label": U.WATCH_JOB, "StartInterval": 60, "RunAtLoad": True, "ProgramArguments": ["py", "now"], **extra}))
    return p


class Rec:
    def __init__(self, fail=0):
        self.calls, self.fail = [], fail

    def __call__(self, cmd, **k):
        self.calls.append(cmd[1:3])
        bad = cmd[1] == "bootstrap" and self.fail > 0
        self.fail -= 1 if bad else 0
        return type("R", (), {"returncode": 1 if bad else 0})


def test_update_adds_watchpaths_to_an_older_install_and_reloads_only_that_job(tmp_path):
    p = now_plist(tmp_path / "la")
    rec = Rec()
    assert U.ensure_watch(tmp_path / "la", "/s/status.json", uid=501, run=rec, sleep=lambda s: None) is True
    d = plistlib.loads(p.read_bytes())
    assert d["WatchPaths"] == ["/s/status.json"] and d["StartInterval"] == 60 and d["ProgramArguments"] == ["py", "now"]
    assert rec.calls == [["bootout", "gui/501/dev.bloom-ledger.now"], ["bootstrap", "gui/501"]]


def test_update_leaves_a_current_plist_a_missing_plist_and_no_add_on_alone(tmp_path):
    p = now_plist(tmp_path / "la", WatchPaths=["/s/status.json"])
    before, rec = p.read_bytes(), Rec()
    assert U.ensure_watch(tmp_path / "la", "/s/status.json", uid=501, run=rec) is False and p.read_bytes() == before
    assert rec.calls == [["print", "gui/501/dev.bloom-ledger.now"]]     # it only asks whether the job is loaded
    assert U.ensure_watch(tmp_path / "la", None, run=rec) is False
    assert U.ensure_watch(tmp_path / "none", "/s/status.json", run=rec) is False
    assert len(rec.calls) == 1


def test_update_puts_the_old_plist_back_when_the_new_one_will_not_load(tmp_path):
    p = now_plist(tmp_path / "la")
    before = p.read_bytes()
    rec = Rec(fail=5)
    assert U.ensure_watch(tmp_path / "la", "/s/status.json", uid=501, run=rec, sleep=lambda s: None) is False
    assert p.read_bytes() == before
    assert rec.calls[-1] == ["bootstrap", "gui/501"]   # and the old one was loaded again


def test_update_touches_nothing_but_the_now_job_and_its_watchpaths(tmp_path):
    other = tmp_path / "la" / "dev.bloom-ledger.ship.plist"
    now_plist(tmp_path / "la")
    other.write_bytes(plistlib.dumps({"Label": "dev.bloom-ledger.ship"}))
    before = other.read_bytes()
    U.ensure_watch(tmp_path / "la", "/s/status.json", run=Rec(), sleep=lambda s: None)
    assert other.read_bytes() == before
    assert "control.json" not in Path(U.__file__).read_text().split("def ensure_watch")[1].split("def doctor_ok")[0]


def test_update_script_runs_ensure_watch_after_a_current_or_updated_check():
    src = (CLIENT / "bloom-update.py").read_text()
    assert 'res in ("current", "updated")' in src and "U.ensure_watch(" in src and "N.watch_path()" in src


# ---- server: GET /v1/now/sandbox ----

def snap(**sb):
    return {"darkbloom": {"state": "idle"}, "sampler": {"sandbox_jobs": 1},
            "sandbox": {"state": "on", "status_age_s": 2, "mode": "accepting", "jobs_running": 2, "slots": SLOTS, **sb}}


def put(db, mid, s, at):
    assert NOW.post(db, mid, json.dumps(s).encode(), at)[0] == 200


def test_light_view_has_only_the_live_sandbox_fields(tmp_path):
    import bloom_ingest as I
    db = I.open_db(tmp_path / "i.sqlite")
    put(db, "mac-a", snap(), T0 - 10)
    v = NOW.sandbox_light(db, T0, ["mac-a", "mac-b"])
    assert set(v) == {"at", "fresh_s", "machines"} and v["fresh_s"] == 180
    a, b = v["machines"]
    assert a == {"machine_id": "mac-a", "jobs": 2, "fresh": True, "linux_used": 2, "linux_total": 3, "macos_used": 0, "macos_total": 2,
                 "mode": "accepting", "age_s": 12}
    assert b == {"machine_id": "mac-b", "jobs": None, "fresh": False, "linux_used": None, "linux_total": None, "macos_used": None,
                 "macos_total": None, "mode": None, "age_s": None}


def test_light_view_old_reading_says_not_fresh_and_falls_back_to_the_sampler(tmp_path):
    import bloom_ingest as I
    db = I.open_db(tmp_path / "i.sqlite")
    put(db, "mac-a", snap(status_age_s=200), T0 - 5)
    (a,) = NOW.sandbox_light(db, T0, ["mac-a"])["machines"]
    assert a["fresh"] is False and a["age_s"] == 205 and a["mode"] is None and a["linux_used"] is None and a["jobs"] == 1
    put(db, "mac-a", snap(), T0 - 1000)                    # the Mac itself stopped posting
    (a,) = NOW.sandbox_light(db, T0, ["mac-a"])["machines"]
    assert a["fresh"] is False and a["jobs"] is None and a["age_s"] is None


def test_light_view_matches_the_full_view(tmp_path):
    import bloom_ingest as I
    import bloom_accounting_index as A
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    db.execute("INSERT INTO power_minutes (machine_id, ts, power_ok, tokens_delta, sandbox_jobs) VALUES ('mac-a', ?, 1, 0, 0)", (int(T0) - 60,))
    db.commit()
    put(db, "mac-a", snap(status_age_s=175), T0 - 10)       # 185 s old now: not fresh
    full = NOW.view(db, T0, known=["mac-a"])["machines"][0]["use"]
    (light,) = NOW.sandbox_light(db, T0, ["mac-a"])["machines"]
    assert light["fresh"] == full["sandbox_now"]["fresh"] is False
    assert light["jobs"] == full["sandbox_jobs_now"] and light["age_s"] == full["sandbox_now"]["age_s"]


def test_route_needs_no_db_lock_and_answers_while_a_slow_request_holds_it(web):  # noqa: F811
    import server as SV
    snap_body = json.dumps(snap()).encode()
    assert web("POST", "/v1/status/now", snap_body, "mac1-token")[0] == 200
    st, ctype, body = web("GET", "/v1/now/sandbox")          # the first call looks the database file up
    out = json.loads(body)
    assert st == 200 and "json" in ctype and [m["machine_id"] for m in out["machines"]] == ["mac1"]
    assert out["machines"][0]["jobs"] == 2 and out["machines"][0]["fresh"] is True
    held, done = threading.Event(), threading.Event()

    def hold():
        with SV.DB_LOCK:
            held.set()
            done.wait(20)
    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    try:
        st, _, body = web("GET", "/v1/now/sandbox")           # web() times out after 10 s: it must not queue on the lock
        assert st == 200 and json.loads(body)["machines"][0]["jobs"] == 2
    finally:
        done.set()
        t.join()


# ---- pages ----

def test_status_page_polls_the_light_endpoint_every_five_seconds_and_only_while_visible():
    js = W.status_page()
    assert '"/v1/now/sandbox"' in js and "setInterval(loadSbx, 5000)" in js
    assert "if (document.hidden) return;" in js and 'visibilitychange' in js
    assert "setInterval(loadLive, 15000)" in js            # the full refresh stays as it was


def test_home_page_polls_the_light_endpoint_every_five_seconds_and_only_while_visible():
    js = PG.now_js()
    assert '"/v1/now/sandbox"' in js and "setInterval(liveSbx, 5000)" in js and "setInterval(tick, 15000)" in js
    assert "if (document.hidden) return;" in js and "visibilitychange" in js
    assert "sbx-live" in PG.render_page()


def status_run(tmp_path, now_body, steps=None, sbx=None):
    page = tmp_path / "status.html"
    page.write_text(W.status_page())
    sp = tmp_path / "s.json"
    status = {"overall": {"text": "ok"}, "machines": [], "alerts": [], "integrations": [], "version": "t", "timezone": "UTC", "auth_mode": "off"}
    fetch = {"/v1/status": {"status": 200, "body": status}, "/v1/status/now": {"status": 200, "body": now_body}}
    if sbx is not None:
        fetch["/v1/now/sandbox"] = {"status": 200, "body": sbx}
    sp.write_text(json.dumps({"fetch": fetch, "steps": steps or []}))
    res = subprocess.run(["node", str(HERE / "dom_harness.js"), str(page), str(sp)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and res.stdout, res.stderr[-600:]
    out = json.loads(res.stdout)
    assert out["errors"] == [], out["errors"]
    return out


def sbx_cells(out):
    (tr,) = [n for n in D.walk(D.find(out["dom"], "sbx-rows")) if n["tag"] == "tr"]
    return [c["text"] for c in tr["children"]]


def sn(**o):
    return {"jobs": None, "linux_used": None, "linux_total": None, "macos_used": None, "macos_total": None, "mode": None, "age_s": None,
            "fresh": False, **o}


def machine(**live):
    jobs_now = live.pop("jobs_now", 2)
    return {"machine_id": "mac-a", "name": "Mac A", "sandbox_now": sn(**live),
            "use": {"sandbox_frac": 0.5, "sandbox_jobs_now": jobs_now, "sandbox_now": sn(**live)}}


def test_status_card_and_poll_update_only_the_live_cells(tmp_path):
    first = machine(jobs=2, mode="accepting", linux_used=1, linux_total=3, macos_used=0, macos_total=2, age_s=4, fresh=True)
    poll = {"machines": [{"machine_id": "mac-a", **sn(jobs=0, mode="paused", linux_used=0, linux_total=3, macos_used=0, macos_total=2, age_s=2, fresh=True)},
                         {"machine_id": "gone", **sn(jobs=9)}]}
    out = status_run(tmp_path, {"machines": [first]}, [{"do": "call", "fn": "loadSbx"}], poll)
    assert sbx_cells(out) == ["Mac A", "paused", "0", "0/3", "0/2", "2 s ago", "50%"]
    assert any(f["url"] == "/v1/now/sandbox" for f in out["fetches"])


def test_a_reading_between_180_and_300_seconds_is_not_reporting_on_both_views(tmp_path):
    old = dict(jobs=None, age_s=200, fresh=False, jobs_now=2)
    out = status_run(tmp_path, {"machines": [machine(**old)]})
    assert sbx_cells(out)[1] == "not reporting"
    # the home details: the same reading (agent status 200 s old, state "on" below the 300 s limit) is not "accepting"
    m = fleet()["machines"][0]
    m["status"]["sandbox"] = {"state": "on", "status_age_s": 200, "mode": "accepting", "session": "connected", "jobs_running": 2,
                              "slots": SLOTS, "version": "1", "updating": False, "disks_online": True}
    m["use"]["sandbox_now"] = m["sandbox_now"] = sn(age_s=200, fresh=False)
    text = detail_text(run_home_details(m))
    assert "agent not reporting" in text and "accepting" not in text and "Sandbox slots" not in text, text


def run_home_details(m):
    import tempfile
    v = fleet()
    v["machines"][0] = m
    d = Path(tempfile.mkdtemp())
    return run_home(d, v, [{"do": "click", "id": "row-" + m["machine_id"]}]), m["machine_id"]


def detail_text(res):
    out, mid = res
    return next(n for n in D.walk(out["dom"]) if n["id"] == "unit-" + mid)["text"]


def test_a_fresh_reading_reads_the_same_on_both_views(tmp_path):
    m = fleet()["machines"][0]
    m["status"]["sandbox"] = {"state": "on", "status_age_s": 20, "mode": "accepting", "session": "connected", "jobs_running": 2,
                              "slots": SLOTS, "version": "1", "updating": False, "disks_online": True}
    m["use"]["sandbox_now"] = m["sandbox_now"] = sn(age_s=22, fresh=True, mode="accepting", jobs=2, linux_used=2, linux_total=3, macos_used=0, macos_total=2)
    m["use"]["sandbox_jobs_now"] = 2
    assert "accepting, connected, 2 jobs running" in detail_text(run_home_details(m))


def test_slot_counts_that_are_negative_or_missing_read_n_a_in_the_details():
    m = fleet()["machines"][0]
    m["status"]["sandbox"] = {"state": "on", "status_age_s": 20, "mode": "accepting", "session": "connected", "jobs_running": 0,
                              "slots": {"linux": {"free": 1, "total": 3}, "macos": {"free": -5, "total": -2}}, "version": "1",
                              "updating": False, "disks_online": True}
    m["use"]["sandbox_now"] = m["sandbox_now"] = sn(age_s=22, fresh=True, mode="accepting", jobs=0)
    text = detail_text(run_home_details(m))
    assert "Linux 1 of 3 free, macOS n/a" in text and "-5" not in text and "-2" not in text, text


def test_the_macs_table_keeps_cells_on_one_line_and_scrolls_like_the_sandbox_table():
    html = W.status_page()
    macs = html[html.index('<table id="macs"'):html.index(">", html.index('<table id="macs"'))]
    sbx = html[html.index('<table id="sbx"'):html.index(">", html.index('<table id="sbx"'))]
    assert "white-space:nowrap" in macs and "min-width:40rem" in macs and "white-space:nowrap" in sbx
    assert html.index('<div style="overflow-x:auto"><table id="macs"') < html.index('<table id="macs"')


def test_sandbox_now_names_its_freshness_in_one_place():
    fresh = NOW.sandbox_now({"sandbox": {"status_age_s": 100, "mode": "accepting", "jobs_running": 1}}, 80)
    old = NOW.sandbox_now({"sandbox": {"status_age_s": 100, "mode": "accepting", "jobs_running": 1}}, 81)
    assert fresh["fresh"] is True and fresh["age_s"] == 180 and old["fresh"] is False and old["mode"] is None
    assert NOW.sandbox_now({})["fresh"] is False


# ---- review fixes: one figure for both views ----

def both_views(tmp_path, s, post_at, minutes=True, now=T0):
    import bloom_ingest as I
    import bloom_accounting_index as A
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    if minutes:
        db.execute("INSERT INTO power_minutes (machine_id, ts, power_ok, tokens_delta, sandbox_jobs) VALUES ('mac-a', ?, 1, 0, 0)", (int(T0) - 60,))
        db.commit()
    if s is not None:
        put(db, "mac-a", s, post_at)
    (full,) = NOW.view(db, now, known=["mac-a"])["machines"]
    (light,) = NOW.sandbox_light(db, now, ["mac-a"])["machines"]
    return full, {k: v for k, v in light.items() if k != "machine_id"}


def test_offline_mac_reads_the_same_on_both_views(tmp_path):
    full, light = both_views(tmp_path, snap(), T0 - 1000)       # posted 1000 s ago, minutes in the last 24 h
    assert light["jobs"] is None and light["fresh"] is False
    assert full["sandbox_now"] == light and full["use"]["sandbox_jobs_now"] is None and full["use"]["sandbox_now"] == light


def test_fresh_post_with_an_old_agent_reading_and_no_sampler_reads_the_same_on_both_views(tmp_path):
    s = snap(status_age_s=400)
    del s["sampler"]
    full, light = both_views(tmp_path, s, T0 - 5)
    assert light["jobs"] is None and light["fresh"] is False
    assert full["sandbox_now"] == light and full["use"]["sandbox_jobs_now"] is None


def test_full_view_has_the_sandbox_figures_without_a_power_minute(tmp_path):
    full, light = both_views(tmp_path, snap(), T0 - 10, minutes=False)
    assert full["use"] is None                                   # "No figures yet" for busy/sandbox shares, as before
    assert light["jobs"] == 2 and light["fresh"] is True and light["mode"] == "accepting"
    assert full["sandbox_now"] == light                          # but the Sandbox row has the same figures as the poll


def test_a_fresh_reading_with_minutes_matches_on_both_views(tmp_path):
    full, light = both_views(tmp_path, snap(), T0 - 10)
    assert full["sandbox_now"] == light == full["use"]["sandbox_now"] and full["use"]["sandbox_jobs_now"] == 2


def test_status_row_reads_the_poll_fields_even_without_minutes(tmp_path):
    m = {"machine_id": "mac-a", "name": "Mac A", "use": None,
         "sandbox_now": sn(jobs=2, mode="accepting", linux_used=2, linux_total=3, macos_used=0, macos_total=2, age_s=4, fresh=True)}
    out = status_run(tmp_path, {"machines": [m]})
    assert sbx_cells(out)[:5] == ["Mac A", "accepting", "2", "2/3", "0/2"]


# ---- review fixes: a locked database is not "nothing reported" ----

def test_light_view_raises_on_a_database_error_but_not_on_a_missing_table():
    class Db:
        def __init__(self, msg):
            self.msg = msg

        def execute(self, *a):
            raise sqlite3.OperationalError(self.msg)
    assert NOW.sandbox_light(Db("no such table: machine_now"), T0, ["mac-a"])["machines"][0]["jobs"] is None
    for msg in ("database is locked", "disk I/O error"):
        try:
            NOW.sandbox_light(Db(msg), T0, ["mac-a"])
        except sqlite3.OperationalError:
            continue
        raise AssertionError("swallowed: " + msg)


def test_route_answers_503_when_the_database_cannot_be_read(web, monkeypatch):  # noqa: F811
    import server as SV
    assert web("POST", "/v1/status/now", json.dumps(snap()).encode(), "mac1-token")[0] == 200

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(SV.NOW, "sandbox_light", locked)
    st, _, body = web("GET", "/v1/now/sandbox")
    assert st == 503 and "machines" not in json.loads(body)


# ---- review fixes: an offline Mac's age includes the post's own age ----

def test_offline_mac_says_how_long_since_the_agent_last_reported_including_the_post_age():
    m = fleet()["machines"][0]
    m["age_s"] = 1000
    m["status"]["sandbox"] = {"state": "on", "status_age_s": 2, "mode": "accepting", "session": "connected", "jobs_running": 1,
                              "slots": SLOTS, "version": "1", "updating": False, "disks_online": True}
    m["sandbox_now"] = m["use"]["sandbox_now"] = sn()            # the server knows nothing fresh: no age
    text = detail_text(run_home_details(m))
    assert "agent not reporting (last status 17 minutes ago)" in text, text      # 2 s + the post's 1000 s, not "2 seconds ago"


# ---- review fixes: client ----

def test_signature_ignores_a_rewrite_with_the_same_figures_and_sees_a_real_change(tmp_path):
    f = tmp_path / "status.json"
    base = {"mode": "accepting", "session": "connected", "jobs_running": 1, "slots": SLOTS, "updated_at": 1_800_000_000}
    f.write_text(json.dumps(base))
    a = CL._signature(str(f))
    f.write_text(json.dumps({**base, "updated_at": 1_800_000_030, "version": "9"}))
    assert CL._signature(str(f)) == a
    f.write_text(json.dumps({**base, "jobs_running": 2}))
    assert CL._signature(str(f)) != a
    f.write_text("not json")
    assert CL._signature(str(f)) is None and CL._signature(str(tmp_path / "none")) is None


def test_a_rewrite_with_the_same_fields_does_not_post_but_a_changed_jobs_count_posts_at_once(tmp_path):
    f = tmp_path / "status.json"
    base = {"mode": "accepting", "jobs_running": 1, "slots": SLOTS, "updated_at": 1}
    f.write_text(json.dumps(base))
    assert CL.throttle(tmp_path, now=T0, path=str(f)) is True
    f.write_text(json.dumps({**base, "updated_at": 31}))
    assert CL.throttle(tmp_path, now=T0 + 30, path=str(f)) is False      # the agent's 30 s rewrite: nothing to say
    f.write_text(json.dumps({**base, "jobs_running": 2, "updated_at": 61}))
    assert CL.throttle(tmp_path, now=T0 + 40, path=str(f)) is True       # a real change: now, not at the next minute
    assert CL.throttle(tmp_path, now=T0 + 100, path=str(f)) is True      # the 60 s interval run still posts (60 s after)


def test_a_change_triggered_run_does_not_make_the_next_interval_run_skip(tmp_path):
    f = tmp_path / "status.json"
    base = {"mode": "accepting", "jobs_running": 0, "slots": SLOTS}
    f.write_text(json.dumps(base))
    assert CL.throttle(tmp_path, now=T0, path=str(f)) is True
    f.write_text(json.dumps({**base, "jobs_running": 1}))
    assert CL.throttle(tmp_path, now=T0 + 20, path=str(f)) is True       # the change runs at once
    assert CL.throttle(tmp_path, now=T0 + 60, path=str(f)) is True       # and the interval run is not skipped (was: T0 + 120)


def test_a_change_held_by_the_gap_does_not_push_the_interval_run_out(tmp_path):
    f = tmp_path / "status.json"
    base = {"mode": "accepting", "jobs_running": 0, "slots": SLOTS}
    f.write_text(json.dumps(base))
    assert CL.throttle(tmp_path, now=T0, path=str(f)) is True
    f.write_text(json.dumps({**base, "jobs_running": 1}))
    assert CL.throttle(tmp_path, now=T0 + 2, path=str(f), sleep=lambda s: None) is True   # held to T0 + 5
    assert CL.throttle(tmp_path, now=T0 + 59.5, path=str(f)) is True     # startup jitter: still a minute from the last unchanged run


def test_an_unchanged_wake_right_after_an_unchanged_run_still_skips(tmp_path):
    f = tmp_path / "status.json"
    base = {"mode": "accepting", "jobs_running": 0, "slots": SLOTS}
    f.write_text(json.dumps(base))
    assert CL.throttle(tmp_path, now=T0, path=str(f)) is True
    f.write_text(json.dumps({**base, "jobs_running": 1}))
    assert CL.throttle(tmp_path, now=T0 + 20, path=str(f)) is True
    assert CL.throttle(tmp_path, now=T0 + 60, path=str(f)) is True
    assert CL.throttle(tmp_path, now=T0 + 65, path=str(f)) is False     # a WatchPaths wake with the same figures
    assert CL.throttle(tmp_path, now=T0 + 114.9, path=str(f)) is False
    assert CL.throttle(tmp_path, now=T0 + 115, path=str(f)) is True


def test_the_throttle_state_has_the_ledger_prefix_and_the_old_name_is_moved_once(tmp_path):
    assert CL.THROTTLE_FILE == "ledger-now-last-run.json"
    (tmp_path / "now-last-run.json").write_text(json.dumps({"at": T0, "sig": None}))
    assert CL.throttle(tmp_path, now=T0 + 2) is False                    # the old state still counts
    assert not (tmp_path / "now-last-run.json").exists() and (tmp_path / CL.THROTTLE_FILE).exists()


def test_uninstall_removes_the_throttle_state():
    sh = (CLIENT / "install.sh").read_text()
    block = sh[sh.index('if [ "$UNINSTALL" = 1 ]'):sh.index('say "To remove this Mac')]
    assert "ledger-now-last-run.json" in block and "now-last-run.json" in block


def run_bloom_now(tmp_path, monkeypatch, status, during_run, post=None):
    """Run bloom-now.py main() with a fake status file, a fake build/post, and `during_run(n)` called as run n builds."""
    mod = load_script("bloom-now.py")
    monkeypatch.setattr(mod.LG, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(mod.N, "watch_path", lambda *a, **k: str(status))
    real = mod.N.throttle
    monkeypatch.setattr(mod.N, "throttle", lambda home, path=None: real(home, path=path, sleep=lambda s: None))
    builds = []

    def build(home):
        builds.append(1)
        during_run(len(builds))
        return {"darkbloom": {"state": "idle"}}
    monkeypatch.setattr(mod.N, "build", build)
    monkeypatch.setattr(mod.N, "post_reply", lambda *a, **k: ("ok", {}))
    monkeypatch.setattr(mod.C, "step", lambda *a, **k: {})
    monkeypatch.setattr(mod.C, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.R, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.A, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.W, "step", lambda *a, **k: None)
    monkeypatch.setattr(mod.S, "ingest_url", lambda home: "http://192.168.1.2:8080")
    monkeypatch.setattr(mod.S, "is_lan_url", lambda u: True)
    monkeypatch.setenv("BLOOM_SHIP_TOKEN", "t")
    return mod, builds


def test_a_status_change_during_the_run_gets_one_more_run_and_no_more(tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"mode": "accepting", "jobs_running": 0}))

    def during(n):   # launchd is not watching now: the agent writes a new count, then another, while we run
        status.write_text(json.dumps({"mode": "accepting", "jobs_running": n}))
    mod, builds = run_bloom_now(tmp_path, monkeypatch, status, during)
    assert mod.main([]) == 0
    assert len(builds) == 2                                              # one extra run, even though the file changed again


def test_no_extra_run_when_the_file_did_not_change_during_the_run(tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"mode": "accepting", "jobs_running": 1}))
    mod, builds = run_bloom_now(tmp_path, monkeypatch, status, lambda n: None)
    assert mod.main([]) == 0 and len(builds) == 1


# ---- review fixes: the updater survives a broken bloom_now, and a job left unloaded comes back ----

def test_updater_still_runs_when_bloom_now_cannot_be_imported(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "bloom_now", None)                  # `import bloom_now` raises ImportError
    mod = load_script("bloom-update.py")
    monkeypatch.setattr(mod.LG, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(mod.S, "ingest_url", lambda home: "http://192.168.1.2:8080")
    monkeypatch.setattr(mod.S, "is_lan_url", lambda u: True)
    monkeypatch.setenv("BLOOM_SHIP_TOKEN", "t")
    ran = []
    monkeypatch.setattr(mod.U, "run", lambda *a, **k: ran.append(1) or "updated")
    assert mod.main([]) == 0 and ran == [1]


def test_update_loads_the_job_again_when_the_plist_is_right_but_the_job_is_not_loaded(tmp_path):
    p = now_plist(tmp_path / "la", WatchPaths=["/s/status.json"])
    before = p.read_bytes()

    class Fake(Rec):
        def __call__(self, cmd, **k):
            self.calls.append(cmd[1:3])
            return type("R", (), {"returncode": 113 if cmd[1] == "print" else 0})
    rec = Fake()
    assert U.ensure_watch(tmp_path / "la", "/s/status.json", uid=501, run=rec, sleep=lambda s: None) is True
    assert rec.calls == [["print", "gui/501/dev.bloom-ledger.now"], ["bootstrap", "gui/501"]] and p.read_bytes() == before


def test_the_rollback_is_written_through_a_temp_file(tmp_path, monkeypatch):
    p = now_plist(tmp_path / "la")
    before = p.read_bytes()
    seen = []
    real = os.replace
    monkeypatch.setattr(U.os, "replace", lambda a, b: (seen.append((Path(a).name, Path(b).name)), real(a, b))[1])
    assert U.ensure_watch(tmp_path / "la", "/s/status.json", uid=501, run=Rec(fail=5), sleep=lambda s: None) is False
    assert p.read_bytes() == before
    assert seen == [(p.name + ".tmp", p.name)] * 2 and not list((tmp_path / "la").glob("*.tmp"))   # new plist, then the old one back
