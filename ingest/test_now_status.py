"""The "Now" status view: the Mac's snapshot builder, the POST/GET /v1/status/now routes, and the rack on the home page."""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import bloom_accounting_page as PA
import bloom_now_store as NOW
import dom_support as D
from server_fixture import web  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_now as CL  # noqa: E402
import bloom_power_lib as P  # noqa: E402

NOWTS = 1_800_000_000.0
HEAD = "ts_utc,avg_w,gpu_pct,dbk_state,other_procs,inference_active_frac\n"


def state_file(home, **over):
    d = {"written_at": NOWTS - 5, "inference_active": True, "version": "1.2.3", "started_at": "2026-11-01T00:00:00Z",
         "attestation_public_key": "SECRET-KEY", "app_attest": {"x": 1},
         "capacity": {"total_memory_gb": 192, "gpu_memory_active_gb": 40.5, "free_for_load_gb": 120,
                      "model_activity": [{"model": "qwen3.5-35b-a3b", "state": "ready", "running": 2, "waiting": 1}]},
         "coordinator": {"connected": True, "since": "2026-11-29T01:00:00Z"}}
    d.update(over)
    (Path(home) / "daemon-state.json").write_text(json.dumps(d))


def power_log(home, minutes=70):
    base = Path(home) / "power"
    base.mkdir()
    rows = []
    for i in range(minutes):
        ts = P.utc_iso(NOWTS - 60 * (minutes - 1 - i))
        rows.append(f"{ts},{100 + i},{i % 90},serving,,{0.5 if i % 2 else 0}\n")
    (base / f"power-log-{P.utc_iso(NOWTS)[:7]}.csv").write_text(HEAD + "".join(rows))


def fake_run(cmd):
    return (0, "15.1") if "sw_vers" in cmd[0] else (0, "123")


def test_snapshot_is_allowlisted_small_and_has_a_trace(tmp_path):
    state_file(tmp_path)
    power_log(tmp_path)
    snap = CL.build(tmp_path, NOWTS, fake_run)
    text = json.dumps(snap)
    assert "SECRET-KEY" not in text and "attestation" not in text and "app_attest" not in text
    assert snap["darkbloom"]["state"] == "serving" and snap["darkbloom"]["models"][0]["running"] == 2
    assert snap["memory"]["total_gb"] == 192
    assert len(snap["trace"]) == 60 and snap["trace"][-1][0] == 169 and snap["trace"][-1][1] == 0.5
    assert len(text) < 6000, len(text)


def test_missing_or_partial_state_file_still_builds(tmp_path):
    snap = CL.build(tmp_path, NOWTS, fake_run)
    assert snap["darkbloom"]["state"] == "unknown" and snap["sampler"] is None and snap["trace"] == []
    (tmp_path / "daemon-state.json").write_text('{"written_at": ')
    assert CL.build(tmp_path, NOWTS, fake_run)["darkbloom"]["state"] == "unknown"
    (tmp_path / "daemon-state.json").write_text("{}")
    assert CL.build(tmp_path, NOWTS, fake_run)["darkbloom"]["state"] in ("off", "unknown", "idle")


def test_store_drops_unknown_fields_and_bounds_the_trace():
    obj = {"darkbloom": {"state": "bogus", "attestation_public_key": "k", "version": "x" * 500},
           "trace": [[1, 0.5, 0]] * 100 + ["junk"], "extra": 1}
    snap = NOW.sanitize(obj)
    assert snap["darkbloom"]["state"] == "unknown" and len(snap["darkbloom"]["version"]) == 120
    assert "attestation_public_key" not in snap["darkbloom"] and "extra" not in snap and len(snap["trace"]) <= 60
    assert NOW.sanitize([1]) is None


def test_endpoint_needs_a_token_keeps_latest_and_marks_stale(web):  # noqa: F811
    body = json.dumps({"darkbloom": {"state": "serving"}, "trace": [[100, 0.4, 0]]}).encode()
    assert web("POST", "/v1/status/now", body)[0] == 401
    assert web("POST", "/v1/status/now", body, "wrong")[0] == 401
    assert web("POST", "/v1/status/now", b"nope", "mac1-token")[0] == 400
    assert web("POST", "/v1/status/now", b"x" * (NOW.MAX_BODY + 1), "mac1-token")[0] == 413
    assert web("POST", "/v1/status/now", body, "mac1-token")[0] == 200
    newer = json.dumps({"darkbloom": {"state": "idle"}}).encode()
    assert web("POST", "/v1/status/now", newer, "mac1-token")[0] == 200
    out = json.loads(web("GET", "/v1/status/now")[2])
    [m] = out["machines"]
    assert m["machine_id"] == "mac1" and m["status"]["darkbloom"]["state"] == "idle" and m["stale"] is False
    assert m["today"]["earned_micro"] == 0
    web.db.execute("UPDATE machine_now SET received_at = received_at - 500")
    web.db.commit()
    assert json.loads(web("GET", "/v1/status/now")[2])["machines"][0]["stale"] is True


# ---- the size of one post: the ledger refuses anything over MAX_BODY, and a Mac posts every minute

def models_cli(home, listed):
    """A stand-in `darkbloom` in <home>/bin, and a `run` that answers `models list` with these ids (and counts the asks)."""
    (home / "bin").mkdir()
    exe = home / "bin" / "darkbloom"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    calls = []

    def run(cmd):
        if "models" in cmd:
            calls.append(cmd)
            return 0, json.dumps({"models": [{"id": i, "estimated_memory_gb": 20.0} for i in listed]})
        return fake_run(cmd)
    return run, calls


def shown(web):  # noqa: F811
    return json.loads(web("GET", "/v1/status/now")[2])["machines"][0]["status"]


def test_a_long_model_list_is_trimmed_so_the_post_always_fits(tmp_path, web):  # noqa: F811
    """A Mac with many models on disk used to build a post the ledger refused, every minute, so it dropped off the page.
    It now sends at most MAX_LOCAL_MODELS rows with ids of at most MAX_MODEL_NAME characters, and cuts whatever is
    still too large for one post."""
    ids = ["org/model-%03d" % i for i in range(45)]
    long_ok, too_long = "L" * CL.MAX_MODEL_NAME, "T" * (CL.MAX_MODEL_NAME + 1)
    run, calls = models_cli(tmp_path, [too_long, long_ok] + ids)
    state_file(tmp_path, serving_selection=["org/model-044"])
    power_log(tmp_path)
    snap = CL.build(tmp_path, NOWTS, run)
    assert (CL.MAX_LOCAL_MODELS, CL.MAX_MODEL_NAME) == (32, 80) and CL.POST_LIMIT <= NOW.MAX_BODY - 4000
    # 32 rows, the served model first; the 81-character id is left out, not cut (a cut id is not a model's name)
    assert [r["model"] for r in snap["local_models"]] == ["org/model-044", long_ok] + ids[:30]
    assert CL.fit(snap) is snap and len(CL._encode(snap)) < CL.POST_LIMIT          # nothing more to cut
    # the kept copy holds the whole list: a model this Mac serves later is still sent, without asking the CLI again
    assert CL.local_models_part(tmp_path, NOWTS + 60, run, serving=["org/model-040"])[0]["model"] == "org/model-040"
    assert len(calls) == 1
    # the most the list can be (every id at full length, every load time known) still fits untouched
    worst = dict(snap, local_models=[{"model": ("org/m%02d-" % i).ljust(CL.MAX_MODEL_NAME, "x"), "need_gb": 123.4, "load_s": 1234.5}
                                     for i in range(CL.MAX_LOCAL_MODELS)])
    assert CL.fit(worst) is worst and len(CL._encode(worst)) < CL.POST_LIMIT < NOW.MAX_BODY
    # the backstop, should a snapshot still be too large: model rows go from the end, the caller's snapshot is not changed
    huge = dict(snap, local_models=[{"model": "org/pad-%03d-" % i + "y" * 60, "need_gb": 20.0} for i in range(200)])
    cut = CL.fit(huge)
    kept = len(cut["local_models"])
    assert len(CL._encode(huge)) > NOW.MAX_BODY and len(CL._encode(cut)) <= CL.POST_LIMIT
    assert 0 < kept < 200 and cut["local_models"] == huge["local_models"][:kept] and len(huge["local_models"]) == 200
    assert cut["trace"] == snap["trace"] and cut["darkbloom"] == snap["darkbloom"]
    # ... then the oldest minutes of the trace
    floor = len(CL._encode(dict(snap, local_models=[], trace=[])))
    tight = CL.fit(snap, limit=floor + 200)
    left = len(tight["trace"])
    assert tight["local_models"] == [] and 0 < left < len(snap["trace"]) == 60 and tight["trace"] == snap["trace"][-left:]
    assert len(CL._encode(tight)) <= floor + 200 and len(snap["local_models"]) == 32
    # end to end: as built the ledger would refuse it, as posted it is accepted
    assert web("POST", "/v1/status/now", CL._encode(huge), "mac1-token")[0] == 413
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    assert CL.post_reply("http://127.0.0.1:%d" % web.port, "mac1-token", huge, opener)[0] == "ok"
    stored = shown(web)
    assert stored["darkbloom"]["serving"] == ["org/model-044"] and len(stored["trace"]) == 60
    assert [r["model"] for r in stored["local_models"]] == [r["model"] for r in cut["local_models"]][:NOW.MAX_LOCAL_MODELS]


def test_only_the_oversized_post_is_refused_never_the_ones_after_it(web):  # noqa: F811
    good = json.dumps({"darkbloom": {"state": "serving"}}).encode()
    later = json.dumps({"darkbloom": {"state": "idle"}}).encode()
    big = json.dumps({"darkbloom": {"state": "loading"},
                      "local_models": [{"model": "org/pad-%04d" % i, "need_gb": 1.0} for i in range(600)]}).encode()
    assert NOW.MAX_BODY == 16384 < len(big)
    assert web("POST", "/v1/status/now", good, "mac1-token")[0] == 200
    for _ in range(3):
        assert web("POST", "/v1/status/now", big, "mac1-token")[0] == 413
        assert shown(web)["darkbloom"]["state"] == "serving"          # the last good snapshot stays
    assert web("POST", "/v1/status/now", b"x" * NOW.MAX_BODY, "mac1-token")[0] == 400   # at the limit it is read (and is not JSON)
    assert web("POST", "/v1/status/now", later, "mac1-token")[0] == 200 and shown(web)["darkbloom"]["state"] == "idle"
    # the refused body is never read as a request: one connection carrying the oversized post and then a good one gets
    # the refusal and nothing else, and the good one is not stored
    head = ("POST /v1/status/now HTTP/1.1\r\nHost: ledger\r\nAuthorization: Bearer mac1-token\r\n"
            "Content-Type: application/json\r\nContent-Length: %d\r\n\r\n")
    wire = (head % len(big)).encode() + big + (head % len(good)).encode() + good
    reply = b""
    with socket.create_connection(("127.0.0.1", web.port), timeout=10) as s:
        try:
            s.sendall(wire)
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                reply += chunk
        except OSError:
            pass                                                      # the ledger hung up with the body unread
    assert b" 200 " not in reply and reply.count(b"HTTP/1.") <= 1
    assert not reply or b" 413 " in reply.split(b"\r\n")[0]
    assert shown(web)["darkbloom"]["state"] == "idle"
    assert web("POST", "/v1/status/now", good, "mac1-token")[0] == 200 and shown(web)["darkbloom"]["state"] == "serving"
    assert not [line for line in web.lines if "Traceback" in str(line)]


def test_endpoint_reports_what_each_machine_earned_today_split_gpu_and_sandbox(web):  # noqa: F811
    import bloom_accounting_index as AX
    AX.create_schema(web.db)
    ts = int(time.time())
    for i, (kind, micro, mid) in enumerate([("inference", 3000000, "mac1"), ("sandbox", 500000, "mac1"), ("inference", 9, "other")]):
        web.db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, source_machine) VALUES (?,?,?,?,?)",
                       (f"L{i}", ts, micro, kind, mid))
    web.db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, source_machine) VALUES ('old', ?, 777, 'inference', 'mac1')",
                   (ts - 3 * 86400,))
    web.db.commit()
    [m] = json.loads(web("GET", "/v1/status/now")[2])["machines"]
    t = m["today"]
    assert t["earned_micro"] == 3500000 and t["gpu_micro"] == 3000000 and t["sandbox_micro"] == 500000, t


def test_view_lists_machines_that_never_reported_with_their_name(tmp_path):
    import bloom_ingest as I
    db = I.open_db(tmp_path / "i.sqlite")
    out = NOW.view(db, NOWTS, ["a", "b"], {"a": {"display_name": "Studio", "model": "M5 Ultra"}})
    names = {m["machine_id"]: m for m in out["machines"]}
    assert names["a"]["name"] == "Studio" and names["a"]["chip"] == "M5 Ultra" and names["a"]["stale"] is True
    assert names["b"]["name"] == "b" and names["b"]["status"] is None


def run_page(tmp_path, view, tz="UTC"):
    page = tmp_path / "home.html"
    page.write_text(PA.render_page())
    sp = tmp_path / "s.json"
    sp.write_text(json.dumps({"fetch": {"/v1/status/now": {"status": 200, "body": view}}, "steps": []}))
    res = subprocess.run(["node", str(HERE / "dom_harness.js"), str(page), str(sp)], capture_output=True, text=True, timeout=60,
                         env={**{k: v for k, v in os.environ.items() if k != "NODE_V8_COVERAGE"}, "TZ": tz})
    assert res.returncode == 0 and res.stdout, res.stderr[-600:]
    out = json.loads(res.stdout)
    assert out["errors"] == [], out["errors"]
    return out["dom"]


def mac(mid, state, age, earned, **kw):
    snap = None if state is None else {"darkbloom": {"state": state, "warm_models": ["m"],
                                                     "models": [{"model": "qwen3.5-35b-a3b", "running": 2, "waiting": 1}]},
                                       "memory": {"total_gb": 192, "gpu_active_gb": 40, "free_for_load_gb": 100},
                                       "sampler": {"watts": 150, "sandbox_jobs": 0}, "host": {"macos": "15.1"},
                                       "trace": [[100, 0.5, 0], [120, 0, 1]]}
    return {"machine_id": mid, "name": mid.title(), "chip": "M5 Ultra", "age_s": age, "stale": age is None or age > 180,
            "status": snap, "today": {"earned_micro": earned, "net_micro": earned - 100000}}


def test_rack_renders_one_row_per_mac_with_sentence_and_totals(tmp_path):
    view = {"machines": [mac("studio", "serving", 20, 2500000), mac("desk", "idle", 30, 0), mac("old", "serving", 720, 0)]}
    dom = run_page(tmp_path, view)
    rack, total = D.find(dom, "now"), D.find(dom, "now-total")["text"]
    assert rack["text"].count("Studio") == 1 and "qwen3.5-35b-a3b" in rack["text"], rack["text"]
    assert "Serving 2 requests, 1 waiting" in rack["text"] and "Idle" in rack["text"] and "Offline, last seen 12 minutes ago" in rack["text"]
    assert "$2.50" in rack["text"] and "$2.40 after power" in rack["text"]
    assert total == "All 3 Macs, today (UTC)$2.50$2.20 after power", total
    assert D.find(dom, "now-lead")["text"] == "3 Macs, 1 serving."


def test_rack_total_names_when_the_utc_day_started_here(tmp_path):
    view = {"machines": [mac("studio", "serving", 20, 2500000)]}
    total = D.find(run_page(tmp_path, view, tz="America/Los_Angeles"), "now-total")["text"]
    assert re.match(r"^Today \(UTC\)The UTC day started at [45]:00\sPM here\.\$2\.50\$2\.40 after power$", total), total


def test_rack_empty_state_says_what_to_do(tmp_path):
    dom = run_page(tmp_path, {"machines": [mac("new", None, None, 0)]})
    assert "Run the installer from Setup" in D.find(dom, "now-note")["text"]


# The Sandbox section. fixtures/sandbox_status_real.json is a real status.json written by the Sandbox agent.
SBX_REAL = HERE / "fixtures" / "sandbox_status_real.json"


def sbx_env(tmp_path):
    return {"BLOOM_SANDBOX_STATUS": str(SBX_REAL)}, json.loads(SBX_REAL.read_text())["updated_at"]


def test_sandbox_part_reads_the_agents_real_status_and_copies_only_the_allowlist(tmp_path):
    env, at = sbx_env(tmp_path)
    sb = CL.sandbox_part(at + 20, env, str(tmp_path / "no.plist"))
    assert sb["state"] == "on" and sb["mode"] == "accepting" and sb["session"] == "connected" and sb["version"] == "1.3.14"
    assert sb["jobs_running"] == 0 and sb["slots"] == {"linux": {"free": 2, "total": 2}, "macos": {"free": 1, "total": 1}}
    assert sb["disks_online"] is True and sb["updating"] is False and sb["status_age_s"] == 20
    assert "digest" not in json.dumps(sb) and "/Volumes" not in json.dumps(sb)
    assert NOW.sanitize({"darkbloom": {"state": "idle"}, "sandbox": sb})["sandbox"] == sb


def test_sandbox_part_says_off_when_the_agent_stopped_writing_and_nothing_without_the_add_on(tmp_path):
    env, at = sbx_env(tmp_path)
    sb = CL.sandbox_part(at + 3600, env, str(tmp_path / "no.plist"))
    assert sb["state"] == "off" and sb["jobs_running"] is None and sb["status_age_s"] == 3600


def test_sandbox_part_is_none_without_the_add_on_and_flags_a_missing_file_beside_an_installed_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "resolve_sandbox_status", lambda env=None, plist=None: (None, []))
    assert CL.sandbox_part(NOWTS, {}, str(tmp_path / "no.plist")) is None
    plist = tmp_path / "agent.plist"
    plist.write_text("x")
    assert CL.sandbox_part(NOWTS, {}, str(plist)) == {"state": "missing"}


def test_page_shows_the_sandbox_state_and_slots_per_mac(tmp_path):
    env, at = sbx_env(tmp_path)
    m = mac("studio", "idle", 20, 0)
    m["status"]["sandbox"] = CL.sandbox_part(at + 20, env, str(tmp_path / "no.plist"))
    dom = run_page(tmp_path, {"machines": [m]})
    text = D.find(dom, "now")["text"]
    assert "Sandboxaccepting, connected, 0 jobs running" in text, text
    assert "Sandbox slotsLinux 2 of 2 free, macOS 1 of 1 free" in text and "Sandbox agent1.3.14" in text
    m["status"]["sandbox"] = CL.sandbox_part(at + 3600, env, str(tmp_path / "no.plist"))
    assert "agent not reporting" in D.find(run_page(tmp_path, {"machines": [m]}), "now")["text"]
