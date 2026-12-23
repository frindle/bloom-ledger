"""Darkbloom Sandbox jobs: the agent.log parser, the outbox and its posts, POST /v1/sandbox/jobs, and the sbx_* status fields."""
import json
import sys
from pathlib import Path

import bloom_influx as IFX
import bloom_sandbox_jobs_store as S
from server_fixture import web  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
import bloom_now as CL  # noqa: E402
import bloom_sandbox_jobs as SJ  # noqa: E402

T0 = 1797906868.5
A, B = "11111111-aaaa-bbbb-cccc-000000000001", "22222222-aaaa-bbbb-cccc-000000000002"
SBX_REAL = HERE / "fixtures" / "sandbox_status_real.json"


def started(a, slot=0, profile="linux_arm64", disk="/Volumes/NVMe-Models"):
    return "darkbloom-sandbox info worker_started allocation_id=%s profile=%s slot=%d disk=%s pid=99000 worker_pin=plane runtime_digest=sha256:x" % (a, profile, slot, disk)


def diag(a, event, at):
    return 'darkbloom-sandbox info worker_diagnostic worker=%s line={"event":"%s","at":%r}' % (a, event, at)


def released(a, code=0):
    return ["darkbloom-sandbox info worker_exited worker=%s pid=99000 exit_code=0" % a,
            "darkbloom-sandbox info allocation_released allocation_id=%s exit_code=%d" % (a, code)]


def job(a, t=T0, **kw):
    ev = [("worker_seatbelt_enforce", 0), ("worker_ready", 1), ("output_dial", 5), ("output_dial", 5.5), ("job_started", 11),
          ("job_finished", 41), ("clone_destroyed", 43)]
    return [started(a, **kw)] + [diag(a, e, t + d) for e, d in ev] + released(a)


def feed(lines, st=None, now=T0 + 100):
    st = st or {"open": {}, "out": []}
    for ln in lines:
        SJ.feed(st, ln, now)
    return st


def test_a_job_becomes_one_record_with_derived_times():
    st = feed(job(A))
    assert st["open"] == {} and len(st["out"]) == 1
    r = st["out"][0]
    assert r == {"alloc": A, "profile": "linux_arm64", "slot": 0, "disk": "external", "exit": 0, "worker_exit": 0, "ts": int(T0 + 11),
                 "t_worker_seatbelt_enforce": 0.0, "t_worker_ready": 1.0, "t_output_dial": 5.0, "n_output_dial": 2, "t_job_started": 11.0,
                 "t_job_finished": 41.0, "t_clone_destroyed": 43.0, "setup_s": 10.0, "run_s": 30.0, "teardown_s": 2.0, "total_s": 43.0}
    assert "Volumes" not in json.dumps(r)


def test_internal_disk_and_interleaved_slots_and_ignored_lines():
    a, b = job(A, slot=0, disk="/System/Volumes/Data"), job(B, T0 + 3, slot=1, profile="macos_arm64", disk="/")
    mixed = [x for pair in zip(a, b) for x in pair] + ["darkbloom-sandbox info receipt_asserted attempt_id=x bytes=257", "junk",
                                                          "darkbloom-sandbox info mystery allocation_id=%s" % A]
    st = feed(mixed)
    got = {r["alloc"]: r for r in st["out"]}
    assert got[A]["disk"] == "internal" and got[B]["disk"] == "internal" and got[B]["slot"] == 1 and got[B]["profile"] == "macos_arm64"
    assert got[B]["ts"] == int(T0 + 3 + 11) and got[A]["run_s"] == got[B]["run_s"] == 30.0


def test_missing_events_unknown_allocations_and_bad_values():
    lines = [started(A), diag(A, "worker_ready", T0), diag(A, "job_started", T0 + 4), diag(A, "Bad Event", T0), diag(A, "x", "soon"),
             diag("nobody", "worker_ready", T0), "darkbloom-sandbox info worker_exited worker=nobody pid=1 exit_code=0",
             started("c", profile="windows"), started("d", slot=0).replace("slot=0", "slot=x"),
             started("e", slot=0).replace("slot=0", "slot=\u00b2")] + released(A, 3)[1:]   # isdigit() takes it, int() refuses it
    st = feed(lines)
    assert len(st["out"]) == 1 and st["open"] == {}
    r = st["out"][0]
    assert r["exit"] == 3 and "worker_exit" not in r and r["setup_s"] == 4.0 and "run_s" not in r and "teardown_s" not in r
    assert r["ts"] == int(T0 + 4) and set(r) >= {"t_worker_ready", "t_job_started"} and "t_x" not in r



def test_a_diagnostic_line_too_deep_to_decode_is_skipped(monkeypatch):
    def deep(_):
        raise RecursionError   # what a deep nest from inside the VM does to json; the depth that triggers it depends on the Python
    monkeypatch.setattr(SJ.json, "loads", deep)
    st = feed([started(A), diag(A, "worker_ready", T0)])
    assert st["open"][A]["ev"] == {}

def test_a_record_without_any_time_uses_when_it_was_read():
    r = feed([started(A)] + released(A), now=1800000000.0)["out"][0]
    assert r["ts"] == 1800000000 and "total_s" not in r


def test_unreleased_allocations_expire_after_24h_as_incomplete():
    st = feed([started(A), diag(A, "worker_ready", T0), started(B)], now=T0 + 10)
    SJ.expire(st, T0 + SJ.EXPIRE_S - 1)
    assert st["out"] == [] and set(st["open"]) == {A, B}
    SJ.expire(st, T0 + SJ.EXPIRE_S + 1)   # A: 24 h after its last event; B had none, so counted from when it was read (T0 + 10)
    assert [r["alloc"] for r in st["out"]] == [A] and "exit" not in st["out"][0] and set(st["open"]) == {B}
    SJ.expire(st, T0 + 10 + SJ.EXPIRE_S + 1)
    assert [r["alloc"] for r in st["out"]] == [A, B]


def test_too_many_open_allocations_send_the_stalest_as_incomplete(monkeypatch):
    monkeypatch.setattr(SJ, "MAX_OPEN", 2)
    st = feed([started(B), diag(B, "worker_ready", T0 + 50), started(A), diag(A, "worker_ready", T0), started("c")])
    assert [r["alloc"] for r in st["out"]] == [A] and "exit" not in st["out"][0] and set(st["open"]) == {B, "c"}


def write(p, lines, tail=""):
    p.write_text("\n".join(lines) + "\n" + tail)


def test_read_only_complete_lines_and_continue_from_the_offset(tmp_path):
    log, st = tmp_path / "agent.log", {"inode": None, "offset": 0, "open": {}, "out": []}
    lines = job(A)
    write(log, lines[:4], tail=lines[4][:30])   # a partial last line
    SJ.read_log(st, log, T0)
    assert st["offset"] == len("\n".join(lines[:4]) + "\n") and len(st["open"][A]["ev"]) == 3
    write(log, lines)
    SJ.read_log(st, log, T0)
    assert len(st["out"]) == 1 and st["out"][0]["t_clone_destroyed"] == 43.0
    SJ.read_log(st, log, T0)   # nothing new: nothing twice
    assert len(st["out"]) == 1


def test_truncation_and_rotation_start_again_at_zero(tmp_path):
    log, st = tmp_path / "agent.log", {"inode": None, "offset": 0, "open": {}, "out": []}
    write(log, job(A) + job(B, T0 + 100))
    SJ.read_log(st, log, T0)
    assert len(st["out"]) == 2
    write(log, job(A))   # shorter, same inode
    SJ.read_log(st, log, T0)
    assert len(st["out"]) == 3 and st["offset"] == log.stat().st_size
    log.rename(tmp_path / "agent.log.1")   # rotated: a new file, new inode, even if longer
    write(log, job(A) + job(B) + job(B))
    SJ.read_log(st, log, T0)
    assert len(st["out"]) == 6


def test_the_byte_cap_backfills_a_big_log_over_several_runs(tmp_path, monkeypatch):
    log, st = tmp_path / "agent.log", {"inode": None, "offset": 0, "open": {}, "out": []}
    allocs = ["%08d-aaaa-bbbb-cccc-000000000000" % i for i in range(30)]
    write(log, [ln for i, a in enumerate(allocs) for ln in job(a, T0 + i * 100)])
    monkeypatch.setattr(SJ, "READ_CAP", log.stat().st_size // 3)
    runs = 0
    while len(st["out"]) < 30 and runs < 10:
        SJ.read_log(st, log, T0)
        runs += 1
    assert len(st["out"]) == 30 and 3 <= runs <= 5 and [r["alloc"] for r in st["out"]] == allocs
    assert len({r["ts"] for r in st["out"]}) == 30


def test_a_line_longer_than_the_cap_does_not_stall_the_log(tmp_path, monkeypatch):
    log, st = tmp_path / "agent.log", {"inode": None, "offset": 0, "open": {}, "out": []}
    monkeypatch.setattr(SJ, "READ_CAP", 600)
    write(log, ["x" * 2000] + job(A))
    for _ in range(40):
        SJ.read_log(st, log, T0)
    assert len(st["out"]) == 1


# ---- the outbox and the posts ----

class Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_home(tmp_path, n=3):
    sdir = tmp_path / "sbx"
    sdir.mkdir()
    (sdir / "status.json").write_text("{}")
    allocs = ["%08d-aaaa-bbbb-cccc-000000000000" % i for i in range(n)]
    write(sdir / "agent.log", [ln for i, a in enumerate(allocs) for ln in job(a, T0 + i * 100)])
    home = tmp_path / "home"
    home.mkdir()
    return home, {"BLOOM_SANDBOX_STATUS": str(sdir / "status.json")}, allocs


def test_step_acks_only_on_2xx_and_keeps_the_outbox_otherwise(tmp_path):
    home, env, allocs = make_home(tmp_path)
    plist = str(tmp_path / "no.plist")
    sent = []

    def opener(status):
        def go(req, timeout=None):
            sent.append((req.full_url, req.get_header("Authorization"), json.loads(req.data)))
            return Resp(status)
        return go
    for bad in (500, 400, 401):
        SJ.step(home, "http://ledger.test/", "tok", opener(bad), T0 + 100, env, plist)
        assert len(SJ.load(home / SJ.STATE_NAME)["out"]) == 3
    assert len(sent) == 3   # one try per run: a failure stops the run
    SJ.step(home, "http://ledger.test", "tok", lambda r, timeout=None: (_ for _ in ()).throw(OSError("down")), T0 + 100, env, plist)
    assert len(SJ.load(home / SJ.STATE_NAME)["out"]) == 3
    SJ.step(home, "http://ledger.test", "tok", opener(200), T0 + 100, env, plist)
    st = SJ.load(home / SJ.STATE_NAME)
    assert st["out"] == [] and st["offset"] == (tmp_path / "sbx" / "agent.log").stat().st_size
    url, auth, body = sent[-1]
    assert url == "http://ledger.test/v1/sandbox/jobs" and auth == "Bearer tok" and [r["alloc"] for r in body["records"]] == allocs
    n = len(sent)
    SJ.step(home, "http://ledger.test", "tok", opener(200), T0 + 100, env, plist)   # nothing new: nothing sent
    assert len(sent) == n


def test_a_backfill_does_not_expire_jobs_cut_by_the_byte_cap(tmp_path, monkeypatch):
    home, env, allocs = make_home(tmp_path, 30)
    monkeypatch.setattr(SJ, "READ_CAP", (tmp_path / "sbx" / "agent.log").stat().st_size * 7 // 20)   # 10.5 jobs: cuts through one
    for _ in range(5):   # a month-old log read for the first time, the ledger refusing: everything stays in the outbox
        SJ.step(home, "http://l.test", "t", lambda r, timeout=None: Resp(500), T0 + 30 * 86400, env, str(tmp_path / "no.plist"))
    out = SJ.load(home / SJ.STATE_NAME)["out"]
    assert [r["alloc"] for r in out] == allocs and all(r["exit"] == 0 and "run_s" in r for r in out)


def test_batches_stay_under_the_body_limit_and_the_posts_per_run_are_capped(tmp_path, monkeypatch):
    home, env, allocs = make_home(tmp_path, 30)
    monkeypatch.setattr(SJ, "POST_LIMIT", 1500)
    bodies = []

    def opener(req, timeout=None):
        bodies.append(req.data)
        return Resp(204)
    SJ.step(home, "http://l.test", "t", opener, T0 + 100, env, str(tmp_path / "no.plist"))
    assert len(bodies) == SJ.MAX_POSTS and all(len(b) <= 1500 for b in bodies)
    left = SJ.load(home / SJ.STATE_NAME)["out"]
    sent = [r["alloc"] for b in bodies for r in json.loads(b)["records"]]
    assert sent + [r["alloc"] for r in left] == allocs and left
    monkeypatch.undo()
    assert len(SJ.batch([{"a": "x" * 100}] * 500)[0]) == SJ.MAX_PER_POST


def test_a_full_outbox_stops_the_read_so_a_dense_log_loses_nothing(tmp_path, monkeypatch):
    home, env, _ = make_home(tmp_path, 0)
    allocs = ["%08d-aaaa-bbbb-cccc-000000000000" % i for i in range(60)]
    write(tmp_path / "sbx" / "agent.log", [ln for a in allocs for ln in [started(a)] + released(a, 1)])   # all failed at once: tiny records
    monkeypatch.setattr(SJ, "MAX_OUTBOX", 10)
    monkeypatch.setattr(SJ, "MAX_PER_POST", 3)
    sent = []

    def opener(req, timeout=None):
        sent.extend(r["alloc"] for r in json.loads(req.data)["records"])
        return Resp(204)
    for _ in range(10):
        SJ.step(home, "http://l.test", "t", opener, T0 + 100, env, str(tmp_path / "no.plist"))
    assert sent == allocs


def test_the_outbox_drops_the_oldest_and_a_full_log_never_exceeds_the_post_limit(monkeypatch):
    monkeypatch.setattr(SJ, "MAX_OUTBOX", 5)
    st = feed([ln for i in range(8) for ln in job("%08d-aaaa-bbbb-cccc-000000000000" % i, T0 + i)])
    assert [r["alloc"][:8] for r in st["out"]] == ["00000003", "00000004", "00000005", "00000006", "00000007"]
    recs, body = SJ.batch(st["out"] * 400)
    assert len(body) <= SJ.POST_LIMIT < S.MAX_BODY


def test_step_never_raises_and_does_nothing_without_the_add_on(tmp_path):
    SJ.step(tmp_path / "nodir", "http://l.test", "t", None, T0, {"BLOOM_SANDBOX_STATUS": str(tmp_path / "none")}, str(tmp_path / "no.plist"))
    assert not SJ.enabled(tmp_path)
    (tmp_path / "control.json").write_text('{"sandbox_jobs": "yes"}')
    assert not SJ.enabled(tmp_path)
    (tmp_path / "control.json").write_text('{"sandbox_jobs": true}')
    assert SJ.enabled(tmp_path)


def test_client_files_compile_for_python_39():
    import ast
    ast.parse((HERE.parent / "client" / "bloom_sandbox_jobs.py").read_text(), feature_version=(3, 9))


# ---- the ledger side ----

def record(**kw):
    return dict({"alloc": A, "profile": "linux_arm64", "slot": 1, "disk": "external", "ts": 1797906879, "exit": 0, "worker_exit": 0,
                 "setup_s": 10.0, "run_s": 30.5, "teardown_s": 2.0, "total_s": 43.0, "t_job_started": 11.0, "t_output_dial": 5.0,
                 "n_output_dial": 2}, **kw)


def test_exact_line_output():
    lines, dropped = S.influx_lines("Ingen", [record()], 1797907000)
    assert dropped == 0 and lines == [
        'bloom_sandbox_job,machine=Ingen,profile=linux_arm64,slot=1 alloc="%s",disk="external",exit=0i,n_output_dial=2i,run_s=30.5,'
        'setup_s=10.0,t_job_started=11.0,t_output_dial=5.0,teardown_s=2.0,total_s=43.0,worker_exit=0i 1797906879' % A]


def test_validation_drops_only_the_bad_records():
    bad = [record(profile="x"), record(disk="/Volumes/x"), record(slot=100), record(slot=True), record(ts=5), record(ts=1797907000 + 7200),
           record(alloc="a b"), record(alloc="a" * 65), record(exit="0"), record(exit=True), record(run_s=float("nan")), record(run_s="1"),
           record(run_s=1e9), record(**{"t_Bad": 1.0}), record(**{"t_": 1.0}), record(**{"t_" + "x" * 41: 1.0}), record(n_x=0, t_x=1.0),
           record(n_x=1.5, t_x=1.0), record(n_other=2), record(extra=1), record(path="/Volumes/x"), "str", None, {}]
    bad.append(record(**{"t_" + chr(97 + i // 26) + chr(97 + i % 26): 1.0 for i in range(S.MAX_EVENTS + 1)}))
    lines, dropped = S.influx_lines("m", bad + [record()], 1797907000)
    assert len(lines) == 1 and dropped == len(bad)
    r = record()
    del r["exit"], r["worker_exit"], r["setup_s"]
    assert "exit" not in S.influx_lines("m", [r], 1797907000)[0][0]


def test_endpoint(web, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BLOOM_INFLUX_URL", "http://influx.test:8086")
    path = "/v1/sandbox/jobs"
    body = json.dumps({"records": [record(), record(profile="bad")]}).encode()
    assert web("POST", path, body)[0] == 401
    assert web("POST", path, body, "wrong")[0] == 401
    assert web("POST", path, b"x" * (S.MAX_BODY + 1), "mac1-token")[0] == 413
    for junk in (b"not json", b"[]", b'{"records": 5}', json.dumps({"records": [record()] * (S.MAX_RECORDS + 1)}).encode()):
        assert web("POST", path, junk, "mac1-token")[0] == 400
    code, _, out = web("POST", path, body, "mac1-token")
    assert code == 200 and json.loads(out) == {"ok": True, "queued": 1, "dropped": 1}
    rows = [r[0] for r in web.db.execute("SELECT line FROM influx_outbox ORDER BY id")]
    assert len(rows) == 1 and rows[0].startswith("bloom_sandbox_job,machine=mac1,profile=linux_arm64,slot=1 ")
    assert any("dropped 1 of 2" in m for m in web.lines)
    assert web("POST", path, body, "mac1-token")[0] == 200   # a resend queues the same point again
    assert len(web.db.execute("SELECT line FROM influx_outbox").fetchall()) == 2


def test_influx_off_queues_nothing(web, monkeypatch):  # noqa: F811
    monkeypatch.delenv("BLOOM_INFLUX_URL", raising=False)
    assert web("POST", "/v1/sandbox/jobs", json.dumps({"records": [record()]}).encode(), "mac1-token")[0] == 200
    assert not web.db.execute("SELECT name FROM sqlite_master WHERE name = 'influx_outbox'").fetchone() or \
        not web.db.execute("SELECT 1 FROM influx_outbox").fetchone()


# ---- the sbx_* status fields ----

def real_part(extra=None):
    d = json.loads(SBX_REAL.read_text())
    d.update(extra or {})
    return d


def sandbox(tmp_path, d, age=20):
    p = tmp_path / "status.json"
    p.write_text(json.dumps(d))
    return CL.sandbox_part(d["updated_at"] + age, {"BLOOM_SANDBOX_STATUS": str(p)}, str(tmp_path / "no.plist"))


def test_sandbox_part_copies_the_new_fields_and_no_path_or_digest(tmp_path):
    d = real_part({"mode": "paused", "pause_reason": "owner"})
    sb = sandbox(tmp_path, d)
    assert sb["pause_reason"] == "owner" and sb["image_fetch"] == "idle"
    imgs = d["disks"][0]["images"]
    assert sb["disk"] == {"free_bytes": 3052074196992, "floor_bytes": 107374182400, "volume_bytes": 4000577273856, "root_volume": False,
                          "images": len(imgs), "image_bytes": sum(i["bytes"] for i in imgs)}
    assert sb["cache"] == {"state": "on", "used_bytes": 90903731, "max_bytes": 34359738368, "room_bytes": 34359738368}
    assert sb["workspaces"] == {"count": 0, "reserved_bytes": 0, "room_bytes": 103079215104, "max_bytes": 103079215104}
    text = json.dumps(sb)
    assert "/Volumes" not in text and "digest" not in text and d["disks"][0]["images"][0]["manifest_digest"] not in text


def test_two_disks_are_summed_and_odd_values_are_dropped(tmp_path):
    d = real_part()
    d["disks"] = d["disks"] + [dict(d["disks"][0], root_volume=True, path="/", images=[{"bytes": "x"}, {"bytes": 5}])]
    d["cache"]["used_bytes"], d["workspaces"] = -1, "junk"
    sb = sandbox(tmp_path, d)
    assert sb["disk"]["root_volume"] is True and sb["disk"]["free_bytes"] == 2 * 3052074196992
    assert sb["disk"]["images"] == len(d["disks"][0]["images"]) + 2 and sb["disk"]["image_bytes"] == sum(i["bytes"] for i in d["disks"][0]["images"]) + 5
    assert sb["cache"]["used_bytes"] is None and sb["workspaces"] == {k: None for k in ("count", "reserved_bytes", "room_bytes", "max_bytes")}
    d.pop("disks")
    assert sandbox(tmp_path, d)["disk"] is None


def test_status_line_has_every_sbx_field(tmp_path):
    import bloom_now_store as NOW
    sb = sandbox(tmp_path, real_part({"mode": "paused", "pause_reason": "owner"}))
    snap = NOW.sanitize({"darkbloom": {"state": "idle"}, "sandbox": sb})
    assert snap["sandbox"] == sb   # the ledger keeps every new field
    ln = IFX.status_line("m1", snap, 1797906900, "Isla Nublar")
    n = len(real_part()["disks"][0]["images"])
    for want in ('sbx_state="on"', 'sbx_mode="paused"', 'sbx_pause_reason="owner"', 'sbx_session="connected"', 'sbx_image_fetch="idle"',
                 'sbx_version="1.3.14"', "sbx_updating=false", "sbx_disks_online=true", "sbx_jobs_running=0i", "sbx_status_age_s=20i",
                 "sbx_linux_free=2i", "sbx_linux_total=2i", "sbx_macos_free=1i", "sbx_macos_total=1i", "sbx_disk_free_bytes=3052074196992i",
                 "sbx_disk_floor_bytes=107374182400i", "sbx_disk_volume_bytes=4000577273856i", "sbx_disk_root_volume=false",
                 "sbx_disk_images=%di" % n, "sbx_disk_image_bytes=", 'sbx_cache_state="on"', "sbx_cache_used_bytes=90903731i",
                 "sbx_cache_max_bytes=34359738368i", "sbx_cache_room_bytes=34359738368i", "sbx_ws_count=0i", "sbx_ws_reserved_bytes=0i",
                 "sbx_ws_room_bytes=103079215104i", "sbx_ws_max_bytes=103079215104i"):
        assert want in ln, want
    assert 'state="idle"' in ln
    assert "sbx_" not in IFX.status_line("m1", {"darkbloom": {"state": "idle"}, "sandbox": {"state": "missing"}}, 1797906900).replace("sbx_state", "")


def test_a_realistic_snapshot_with_the_new_fields_stays_well_under_the_limit(tmp_path):
    import bloom_now_store as NOW
    sb = sandbox(tmp_path, real_part())
    assert len(json.dumps(sb, separators=(",", ":"))) < 900
    snap = {"v": 1, "sent_at": "2026-12-22T00:00:00Z", "darkbloom": {"state": "idle", "models": [{"model": "m" * 60, "state": "ready", "running": 1, "waiting": 0}] * 16},
            "memory": {}, "sampler": None, "sandbox": sb, "trace": [[100.5, 0.5, 1]] * 60,
            "local_models": [{"model": "mlx-community/some-long-model-name-4bit", "need_gb": 12.5, "load_s": 30.1}] * 32}
    assert len(CL._encode(CL.fit(snap))) <= CL.POST_LIMIT < NOW.MAX_BODY
    assert len(CL._encode(snap)) - len(CL._encode(dict(snap, sandbox=None))) < 1000
