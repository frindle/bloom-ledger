"""Per-request energy (2026-12-04): bloom_power_lib.RequestEnergy and read_running_requests. Fake states and samples only:
no macmon, no Darkbloom, no real daemon-state.json."""
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))        # client/bloom-power-log.py imports bloom_power_lib (installed beside it)


def _load(name, path):
    sp = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(m)
    return m


L = _load("bloom_power_lib_re", HERE / "bloom_power_lib.py")
S = _load("bloom_power_log_re", HERE.parent / "client" / "bloom-power-log.py")

T0 = 1_800_000_000.0


def st(wa, *reqs, load=False, ok=True):
    """A daemon state read at wa listing (ref, elapsed, tokens) requests."""
    return {"ok": ok, "written_at": wa, "load_transition": load,
            "running": [{"ref": r, "model": "model-a", "elapsed": el, "tokens": tk} for r, el, tk in reqs]}


def samples(t, n, w=100.0, g=40.0, step=0.5):
    return [(t + step * (i + 1), w, g) for i in range(n)]


def tracker():
    rows = []
    return L.RequestEnergy(write=rows.append), rows


def idle(tr, secs=20, w=20.0, t=T0 - 100):
    """Idle samples (baseline) and an idle state, ending at t + secs."""
    tr.step(t, st(t), [])
    tr.step(t + secs, st(t + secs, ), samples(t, int(secs / 0.5), w=w, g=2.0))
    return t + secs


def test_columns_and_path(tmp_path):
    assert L.REQUEST_COLUMNS == ["ref", "model", "start_ts", "end_ts", "output_tokens", "energy_j", "incr_j", "gpu_j",
                                 "samples", "max_concurrency", "flags"]
    L.append_request_row(tmp_path, {"ref": "ab12cd34", "model": "m", "start_ts": 1.0, "end_ts": T0, "flags": "short,partial"})
    p = tmp_path / "power" / "requests-2027-01.csv"
    assert p.read_text().splitlines()[0] == ",".join(L.REQUEST_COLUMNS)
    assert '"short,partial"' in p.read_text()


def test_single_request_energy():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaaaaaa", 0.2, 5)), samples(T0, 2))
    tr.step(T0 + 2, st(T0 + 2, ("aaaaaaaa", 1.2, 20)), samples(T0 + 1, 2))
    tr.step(T0 + 3, st(T0 + 3), samples(T0 + 2, 2))
    assert len(rows) == 1
    r = rows[0]
    assert r["ref"] == "aaaaaaaa" and r["output_tokens"] == 20 and r["max_concurrency"] == 1
    assert r["start_ts"] == round(T0 + 0.8, 3) and r["end_ts"] == T0 + 2
    # 6 samples of 100 W x 0.5 s, but the first sample (T0+0.5) ends before the request started at T0+0.8
    assert r["energy_j"] == 250.0 and r["samples"] == 5 and r["gpu_j"] == 100.0
    assert r["incr_j"] == "" and r["flags"] == ""


def test_equal_split_across_concurrent_requests():
    tr, rows = tracker()
    tr.step(T0, st(T0), [(T0 + 0.5, 100.0, 40.0)])      # the first sample only starts the clock
    tr.step(T0 + 1, st(T0 + 1, ("aaaaaaaa", 0.5, 1), ("bbbbbbbb", 0.5, 2)), samples(T0 + 0.5, 1))
    tr.step(T0 + 2, st(T0 + 2, ("aaaaaaaa", 1.5, 3), ("bbbbbbbb", 1.5, 4)), samples(T0 + 1, 2))
    tr.step(T0 + 3, st(T0 + 3), samples(T0 + 2, 2))
    by = {r["ref"]: r for r in rows}
    assert set(by) == {"aaaaaaaa", "bbbbbbbb"}
    assert by["aaaaaaaa"]["energy_j"] == by["bbbbbbbb"]["energy_j"] == 125.0     # 5 samples x (100 W x 0.5 s) / 2
    assert by["aaaaaaaa"]["gpu_j"] == 50.0 and by["aaaaaaaa"]["max_concurrency"] == 2


def test_request_seen_once_is_short():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1, ("cccccccc", 0.4, 7)), samples(T0 + 0.5, 1))
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2))
    assert len(rows) == 1 and rows[0]["flags"] == "short" and rows[0]["output_tokens"] == 7
    assert rows[0]["start_ts"] <= rows[0]["end_ts"]


def test_first_seen_late_is_partial():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1, ("dddddddd", 30.0, 9)), samples(T0, 2))
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2))
    assert rows[0]["flags"] == "partial,short"


def test_gap_longer_than_max_dt_is_skipped_and_flagged():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1, ("eeeeeeee", 0.0, 0)), [(T0 + 1, 100.0, 10.0)])
    tr.step(T0 + 2, st(T0 + 2, ("eeeeeeee", 1.0, 1)), [(T0 + 1.5, 100.0, 10.0), (T0 + 9.5, 100.0, 10.0), (T0 + 10.0, 100.0, 10.0)])
    tr.step(T0 + 10, st(T0 + 10), [])
    r = rows[0]
    assert "partial" in r["flags"]
    assert r["energy_j"] == 100.0 * 0.5 + 100.0 * 0.5      # the 8 s gap is not credited; 1.5 -> 9.5 is skipped
    assert L.REQUEST_MAX_DT_S == 5.0


def test_contended_flag():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.other_work = True
    tr.step(T0 + 1, st(T0 + 1, ("ffffffff", 0.2, 1)), samples(T0 + 0.5, 1))
    tr.step(T0 + 2, st(T0 + 2, ("ffffffff", 1.2, 2)), samples(T0 + 1, 2))
    tr.other_work = False
    tr.step(T0 + 3, st(T0 + 3), samples(T0 + 2, 2))
    assert rows[0]["flags"] == "contended"


def test_idle_baseline_and_incremental_energy():
    tr, rows = tracker()
    t = idle(tr, secs=20, w=20.0)
    assert tr.baseline() == 20.0
    tr.step(t + 1, st(t + 1, ("aaaaaaaa", 0.2, 1)), samples(t, 2, w=100.0))
    tr.step(t + 2, st(t + 2, ("aaaaaaaa", 1.2, 2)), samples(t + 1, 2, w=100.0))
    tr.step(t + 3, st(t + 3), samples(t + 2, 1, w=100.0))
    r = rows[0]
    assert r["incr_j"] == round(r["samples"] * (100.0 - 20.0) * 0.5, 3)
    # samples during a request, a load transition or the operator's own work are no baseline
    assert tr.baseline() == 20.0
    n_idle = len(tr.base)
    tr.load_transition = True
    tr.step(t + 4, st(t + 4, load=True), samples(t + 3, 2, w=300.0))
    tr.load_transition = False
    tr.other_work = True
    tr.step(t + 5, st(t + 5), samples(t + 4, 2, w=300.0))
    assert tr.baseline() == 20.0 and len(tr.base) == n_idle and 300.0 not in [w for _t, w in tr.base]


def test_baseline_is_median_of_the_last_ten_minutes():
    tr, _ = tracker()
    tr.step(T0, st(T0), [(T0, 999.0, 1.0)])
    for i in range(1, 12):                      # one idle sample a minute; the first falls out after 600 s
        tr.step(T0 + 60 * i, st(T0 + 60 * i), [(T0 + 60 * i, 10.0 * i, 1.0)])
    ws = sorted(w for _t, w in tr.base)
    assert len(ws) == 11 and 999.0 not in ws and tr.baseline() == 60.0


def test_no_idle_samples_means_blank_incremental():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaaaaaa", 0.1, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaaaaaa", 1.1, 3)), samples(T0, 2))
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2))
    assert rows[0]["incr_j"] == "" and rows[0]["energy_j"] != ""


def test_stale_state_ends_requests_as_partial_and_flush():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaaaaaa", 0.1, 0), ("bbbbbbbb", 0.1, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaaaaaa", 1.1, 1), ("bbbbbbbb", 1.1, 1)), samples(T0, 2))
    bad = st(0, ok=False)
    tr.step(T0 + 30, bad, [])
    assert rows == []                                     # a short bad run ends nothing
    tr.step(T0 + 30 + L.REQUEST_BAD_READ_GRACE_S + 1, bad, [])
    assert rows == [] and not tr.current                  # past the grace: suspended, kept to continue
    tr.step(T0 + 30 + L.REQUEST_RESUME_S + 10, bad, [])
    assert sorted(r["ref"] for r in rows) == ["aaaaaaaa", "bbbbbbbb"] and all("partial" in r["flags"] for r in rows)
    assert all(r["end_ts"] == round(T0 + 1, 3) for r in rows)      # ended at the last good read
    tr2, rows2 = tracker()
    tr2.step(T0, st(T0, ("aaaaaaaa", 0.1, 0)), [])
    tr2.step(T0 + 1, st(T0 + 1, ("aaaaaaaa", 1.1, 1)), samples(T0, 2))
    tr2.flush()
    assert rows2[0]["flags"] == "partial" and not tr2.active


def test_finished_ref_that_returns_is_ignored_and_memory_is_bounded():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaaaaaa", 0.1, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaaaaaa", 1.1, 1)), samples(T0, 2))
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2))
    tr.step(T0 + 3, st(T0 + 3, ("aaaaaaaa", 3.1, 5)), [])
    tr.step(T0 + 4, st(T0 + 4), [])
    assert len(rows) == 1 and not tr.active
    tr.step(T0 + 4 + L.REQUEST_FORGET_S + 1, st(T0 + 5 + L.REQUEST_FORGET_S), [])
    assert tr.done == {}


def test_read_running_requests(tmp_path):
    p = tmp_path / "daemon-state.json"
    assert L.read_running_requests(p, T0)["ok"] is False
    p.write_text(json.dumps({"written_at": T0 - 1, "load_transition_active": True, "running_requests": [
        {"ref": "0123abcd", "model": "m1", "elapsed_seconds": 2.5, "output_tokens": 11, "tokens_per_second": 4.0},
        {"ref": "", "model": "m1", "elapsed_seconds": 1}, {"model": "m1"}, "junk"]}))
    d = L.read_running_requests(p, T0)
    assert d["ok"] and d["load_transition"] and d["running"] == [{"ref": "0123abcd", "model": "m1", "elapsed": 2.5, "tokens": 11}]
    assert L.read_running_requests(p, T0 + 100)["ok"] is False          # older than the limit
    p.write_text("{not json")
    assert L.read_running_requests(p, T0)["ok"] is False
    p.write_text(json.dumps({"written_at": T0}))
    assert L.read_running_requests(p, T0) == {"ok": True, "written_at": T0, "running": [], "load_transition": False}


def test_python39_compile_of_client_files():
    import ast
    for f in (HERE / "bloom_power_lib.py", HERE.parent / "client" / "bloom-power-log.py", HERE.parent / "client" / "bloom_archive.py"):
        ast.parse(f.read_text(), feature_version=(3, 9))


# ---------------------------------------------------------------- fix round 1
def test_state_age_limit_is_the_daemon_state_readers():
    assert L.DAEMON_STATE_MAX_AGE_S == 45.0
    assert not hasattr(L, "REQUEST_STATE_MAX_AGE_S")


def test_state_age_limit_shared_by_both_readers(tmp_path):
    p = tmp_path / "daemon-state.json"
    p.write_text(json.dumps({"written_at": T0, "running_requests": []}))
    assert L.read_running_requests(p, T0 + 44)["ok"] and L.read_daemon_state(p, T0 + 44)["ok"]
    assert not L.read_running_requests(p, T0 + 46)["ok"] and not L.read_daemon_state(p, T0 + 46)["ok"]


def test_sample_before_start_is_not_credited_and_one_after_is():
    """A request first seen late gets the earlier samples from its start on (not before), out of the idle baseline."""
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1), samples(T0, 2, w=20.0, g=2.0))                    # T0+0.5 (no dt yet), T0+1.0
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2, w=20.0, g=2.0))                # T0+1.5, T0+2.0
    tr.step(T0 + 3, st(T0 + 3), samples(T0 + 2, 2, w=60.0, g=9.0))                # T0+2.5, T0+3.0: a request runs, unseen
    tr.step(T0 + 4, st(T0 + 4, ("aaaaaaaa", 1.8, 9)), samples(T0 + 3, 2, w=100.0, g=40.0))   # first seen; it began at T0+2.2
    tr.step(T0 + 5, st(T0 + 5), samples(T0 + 4, 2, w=100.0, g=40.0))
    r = rows[0]
    assert r["start_ts"] == round(T0 + 2.2, 3)
    # T0+2.0 is before the start (stays idle); T0+2.5 and T0+3.0 are credited late, then 4 live samples
    assert r["samples"] == 6 and r["energy_j"] == 60.0 * 0.5 * 2 + 100.0 * 0.5 * 4 and "estimated" in r["flags"]
    assert r["gpu_j"] == 9.0 * 0.5 * 2 + 40.0 * 0.5 * 4
    assert (T0 + 2.0, 20.0) in tr.base and (T0 + 2.5, 60.0) not in tr.base and (T0 + 3.0, 60.0) not in tr.base


def test_retro_sample_leaves_the_baseline_and_flags_estimated():
    tr, rows = tracker()
    t = idle(tr, secs=10, w=20.0)
    n0 = len(tr.base)
    tr.step(t + 1, st(t + 1), samples(t, 2, w=80.0, g=10.0))          # two samples that belong to a request not yet seen
    assert len(tr.base) == n0 + 2
    tr.step(t + 2, st(t + 2, ("bbbbbbbb", 1.6, 3)), samples(t + 1, 2, w=80.0, g=10.0))     # start = t + 0.4
    assert (t + 0.5, 80.0) not in tr.base and (t + 1.0, 80.0) not in tr.base
    tr.step(t + 3, st(t + 3), samples(t + 2, 2, w=80.0, g=10.0))
    r = rows[0]
    assert "estimated" in r["flags"] and r["energy_j"] == 40.0 * r["samples"]
    assert r["samples"] == 6 and r["incr_j"] == round(6 * 60.0 * 0.5, 3)


def test_sandbox_vm_is_not_idle_and_flags_overlapping_requests():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.sandbox = True
    tr.step(T0 + 1, st(T0 + 1), samples(T0, 2, w=70.0))
    assert tr.base == []                                   # a Sandbox VM's load is no idle baseline
    tr.step(T0 + 2, st(T0 + 2, ("aaaaaaaa", 0.1, 1)), samples(T0 + 1, 2, w=70.0))
    tr.step(T0 + 3, st(T0 + 3, ("aaaaaaaa", 1.1, 2)), samples(T0 + 2, 2, w=70.0))
    tr.step(T0 + 4, st(T0 + 4), samples(T0 + 3, 2, w=70.0))
    assert "sandbox" in rows[0]["flags"] and "contended" not in rows[0]["flags"]
    tr2, rows2 = tracker()
    t = idle(tr2, secs=4, w=20.0)
    tr2.step(t + 1, st(t + 1, ("cccccccc", 0.1, 1)), samples(t, 2, w=70.0))
    tr2.step(t + 2, st(t + 2, ("cccccccc", 1.1, 2)), samples(t + 1, 2, w=70.0))
    tr2.step(t + 3, st(t + 3), samples(t + 2, 2, w=70.0))
    assert "sandbox" not in rows2[0]["flags"]


def _feed_reader(items):
    class R:
        def drain(self):
            out, items[:] = list(items), []
            return out
    return R()


def test_feed_power_gpu_is_gpu_power_not_cpu_power():
    win = S.Window(T0)
    out = S.feed_power(win, _feed_reader([(T0 + 1, 50.0, 0.4, (11.0, 33.0)), (T0 + 2, 52.0, 0.5, None)]))
    assert out == [(T0 + 1, 50.0, 33.0), (T0 + 2, 52.0, None)]


def test_gpu_joules_in_a_request_row_come_from_gpu_power(monkeypatch, tmp_path):
    import time
    B = time.time() - 10             # the sampler reads the real clock: the state files stay fresh
    monkeypatch.setattr(S.L, "HOME_DIR", tmp_path)
    monkeypatch.setattr(S, "dbk_process_up", lambda pid: True)
    monkeypatch.setattr(S, "probe_other_work", lambda n: [])
    rows = []
    req = L.RequestEnergy(write=rows.append)
    win = S.Window(B)
    sd = tmp_path / "daemon-state.json"

    def poll(now, running, items):
        sd.write_text(json.dumps({"written_at": now, "running_requests": running}))
        S.sample_once(win, _feed_reader(items), sandbox_read=lambda n: (0, ""), req=req)
    poll(B + 1, [], [(B + 0.5, 100.0, None, (11.0, 33.0))])
    poll(B + 2, [{"ref": "aaaaaaaa", "model": "m", "elapsed_seconds": 0.5, "output_tokens": 1}],
         [(B + 1.0, 100.0, None, (11.0, 33.0)), (B + 1.5, 100.0, None, (11.0, 33.0))])
    poll(B + 3, [{"ref": "aaaaaaaa", "model": "m", "elapsed_seconds": 1.5, "output_tokens": 5}],
         [(B + 2.0, 100.0, None, (11.0, 33.0)), (B + 2.5, 100.0, None, (11.0, 33.0))])
    poll(B + 4, [], [(B + 3.0, 100.0, None, (11.0, 33.0))])
    assert len(rows) == 1
    assert rows[0]["gpu_j"] != "" and rows[0]["gpu_j"] == round(33.0 * 0.5 * rows[0]["samples"], 3)


def test_sample_once_sets_other_work_and_sandbox_on_the_tracker(monkeypatch, tmp_path):
    monkeypatch.setattr(S.L, "HOME_DIR", tmp_path)
    monkeypatch.setattr(S, "dbk_process_up", lambda pid: True)
    others = [["some-editor"]]
    monkeypatch.setattr(S, "probe_other_work", lambda n: others[0])
    req = L.RequestEnergy()
    win = S.Window(T0)
    S.sample_once(win, _feed_reader([]), sandbox_read=lambda n: (2, ""), req=req)
    assert req.other_work is True and req.sandbox is True
    others[0] = []
    S.sample_once(win, _feed_reader([]), sandbox_read=lambda n: (0, ""), req=req)
    assert req.other_work is False and req.sandbox is False
    others[0] = [L.SYSTEM_HEAVY_TAG + "x"]               # system work is not the operator's work
    S.sample_once(win, _feed_reader([]), sandbox_read=lambda n: (0, ""), req=req)
    assert req.other_work is False


def test_window_first_dt_is_the_real_interval():
    w = S.Window(T0, T0 - 0.5)                       # the previous window's last sample was 0.5 s before
    for i in range(120):
        w.add_power(T0 + 0.5 * i, 10.0, None)
    assert w.covered_s == 60.0 and w.energy_ws == 600.0
    w = S.Window(T0 - 60)                            # nothing before: a second, as always
    w.add_power(T0, 10.0, None)
    assert w.covered_s == 1.0


class FakeProc:
    def __init__(self, alive=True):
        self.alive, self.terminated, self.stdout = alive, 0, iter(())

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.terminated += 1

    def wait(self):
        return 0


def test_macmon_restarts_only_when_the_interval_differs():
    r = S.MacmonReader("/nonexistent/macmon")
    r.proc, r.running_ms = FakeProc(), S.MACMON_SLOW_MS
    r.set_interval(S.MACMON_SLOW_MS)
    assert r.proc.terminated == 0 and not r.restart_now
    r.set_interval(S.MACMON_FAST_MS)
    assert r.proc.terminated == 1 and r.restart_now
    r.set_interval(S.MACMON_FAST_MS)                  # the same again: it is already being restarted
    r.set_interval(S.MACMON_SLOW_MS)
    assert r.proc.terminated == 1
    r.restart_now = False                             # restarted; this one runs at the fast interval
    r.running_ms = S.MACMON_FAST_MS
    r.set_interval(S.MACMON_FAST_MS)                  # what it already has: nothing
    assert r.proc.terminated == 1 and not r.restart_now


def test_macmon_start_reads_the_current_interval(monkeypatch):
    r = S.MacmonReader("/nonexistent/macmon")
    seen = []

    def popen(cmd, **kw):
        seen.append(cmd)
        r.stop.set()                                  # one run only
        return FakeProc(alive=False)
    monkeypatch.setattr(S.subprocess, "Popen", popen)
    r.set_interval(S.MACMON_FAST_MS)                  # while macmon is not running yet
    r._run()
    assert seen == [["/nonexistent/macmon", "pipe", "-i", str(S.MACMON_FAST_MS)]] and r.running_ms == S.MACMON_FAST_MS


def _run_with_bad_reads(bad_at, secs=20.0, dt=0.5, end_at=None):
    """A request at 100 W from T0 for secs (or until end_at); reads at the times in bad_at are unreadable."""
    tr, rows = tracker()
    tr.step(T0 - 1, st(T0 - 1), [])
    t = T0
    last = end_at if end_at is not None else secs
    while t < T0 + secs + 3:
        rel = round(t - T0, 3)
        listed = rel <= last
        smp = [(t, 100.0 if rel <= last else 20.0, 40.0)]
        if rel in bad_at:
            tr.step(t, {"ok": False, "written_at": None, "running": [], "load_transition": False}, smp)
        else:
            tr.step(t, st(t, *([("aaaa0001", rel, int(rel * 40))] if listed else [])), smp)
        t += dt
    return tr, rows


def test_one_bad_read_does_not_end_a_running_request():
    tr, rows = _run_with_bad_reads({8.0})
    assert len(rows) == 1 and tr.active == {} and "partial" not in rows[0]["flags"]
    assert rows[0]["energy_j"] >= 0.95 * 100.0 * 20.0 and rows[0]["end_ts"] - rows[0]["start_ts"] >= 19.5
    tr2, rows2 = _run_with_bad_reads({7.5, 8.0, 8.5, 9.0})     # a run of bad reads inside the grace
    assert len(rows2) == 1 and rows2[0]["energy_j"] >= 0.95 * 100.0 * 20.0 and "partial" not in rows2[0]["flags"]


def test_request_that_ends_during_bad_reads_ends_at_the_last_good_sample():
    tr, rows = _run_with_bad_reads({8.5, 9.0, 9.5, 10.0}, end_at=8.0)
    assert len(rows) == 1
    r = rows[0]
    assert r["end_ts"] == round(T0 + 8.0, 3)                   # the last good read that listed it
    assert "partial" in r["flags"]
    assert r["energy_j"] <= 100.0 * 8.0 + 1e-6                 # nothing credited for the bad stretch (800 J up to the last good read)


def test_long_outage_ends_rows_flagged_and_a_returning_ref_continues_the_same_row():
    tr, rows = tracker()
    bad = {"ok": False, "written_at": None, "running": [], "load_transition": False}
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaa0001", 1.0, 5)), samples(T0, 2))
    t = T0 + 1.5
    while t < T0 + 1.5 + L.REQUEST_BAD_READ_GRACE_S + 3:
        tr.step(t, bad, [(t, 100.0, 40.0)])
        t += 0.5
    assert rows == [] and "aaaa0001" in tr.active and not tr.current
    assert abs(tr.active["aaaa0001"]["energy"] - 50.0) < 1e-6      # the bad stretch's samples were dropped on suspend
    # listed again after the outage: same request, same row, flagged partial
    t2 = t + 2
    tr.step(t2, st(t2, ("aaaa0001", t2 - T0, 90)), samples(t2 - 0.5, 1))
    tr.step(t2 + 0.5, st(t2 + 0.5, ("aaaa0001", t2 - T0 + 0.5, 95)), samples(t2, 1))
    tr.step(t2 + 1, st(t2 + 1), samples(t2 + 0.5, 1))
    assert len(rows) == 1 and rows[0]["ref"] == "aaaa0001" and "partial" in rows[0]["flags"]
    assert rows[0]["output_tokens"] == 95 and rows[0]["end_ts"] == round(t2 + 0.5, 3)
    # an outage that never ends: the row is written once the resume window passes
    tr3, rows3 = tracker()
    tr3.step(T0, st(T0, ("bbbb0002", 0.0, 0)), [])
    tr3.step(T0 + 1, st(T0 + 1, ("bbbb0002", 1.0, 5)), samples(T0, 2))
    tr3.step(T0 + 2, bad, [])
    tr3.step(T0 + 3 + L.REQUEST_BAD_READ_GRACE_S, bad, [])
    assert rows3 == []
    tr3.step(T0 + 3 + L.REQUEST_BAD_READ_GRACE_S + L.REQUEST_RESUME_S + 1, bad, [])
    assert len(rows3) == 1 and "partial" in rows3[0]["flags"] and not tr3.active


def test_suspended_request_not_listed_after_the_outage_is_written_at_once():
    tr, rows = tracker()
    bad = {"ok": False, "written_at": None, "running": [], "load_transition": False}
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaa0001", 1.0, 5)), samples(T0, 2))
    tr.step(T0 + 2, bad, [])
    tr.step(T0 + 3 + L.REQUEST_BAD_READ_GRACE_S, bad, [])
    tr.step(T0 + 10, st(T0 + 10), [])
    assert len(rows) == 1 and "partial" in rows[0]["flags"]


def test_avg_w_is_energy_over_covered_time_when_sample_rates_differ():
    win = S.Window(T0, T0 - 0.5)
    for i in range(20):                              # 10 s of 0.5 s samples at 10 W
        win.add_power(T0 + 0.5 * i, 10.0, 1.0)
    for i in range(50):                              # then 50 s of 1 s samples at 70 W
        win.add_power(T0 + 9.5 + 1.0 * (i + 1), 70.0, 1.0)
    row = win.row(T0 + 60, None)
    assert abs(row["avg_w"] - win.energy_ws / win.covered_s) < 0.01
    assert abs(row["avg_w"] - 10 * 10 / 60 - 50 * 70 / 60 * 1.0) < 1.0     # time-weighted (~60 W), not the sample mean (~50 W)
    assert abs(row["wh"] - row["avg_w"] * row["interval_s"] / 3600) < 0.002


# ---------------------------------------------------------------- fix round 2 (the re-check's surviving mutants)
def test_retro_credit_is_given_once_and_leaves_recent():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1), samples(T0, 2, w=60.0, g=9.0))
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2, w=60.0, g=9.0))
    tr.step(T0 + 3, st(T0 + 3, ("aaaaaaaa", 1.8, 9)), samples(T0 + 2, 2, w=60.0, g=9.0))     # start = T0 + 1.2
    assert tr.active["aaaaaaaa"]["start"] == T0 + 1.2
    assert all(e[0] < T0 + 1.2 for e in tr.recent)                  # what a request took is not left to the next one
    tr.step(T0 + 4, st(T0 + 4, ("aaaaaaaa", 2.8, 9), ("bbbbbbbb", 3.6, 1)), samples(T0 + 3, 2, w=60.0, g=9.0))   # b began at T0 + 0.4
    tr.step(T0 + 5, st(T0 + 5), samples(T0 + 4, 2, w=60.0, g=9.0))
    by = {r["ref"]: r for r in rows}
    assert by["aaaaaaaa"]["samples"] + by["bbbbbbbb"]["samples"] <= 10 + 4      # every sample belongs to one request, or shared live


def test_retro_gap_longer_than_max_dt_is_not_credited_and_flags_partial():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.step(T0 + 1, st(T0 + 1), [(T0 + 1, 100.0, 10.0)])
    tr.step(T0 + 9, st(T0 + 9), [(T0 + 9, 100.0, 10.0)])           # an 8 s gap while the request was not yet seen
    tr.step(T0 + 10, st(T0 + 10, ("aaaaaaaa", 9.5, 3)), [(T0 + 9.5, 100.0, 10.0)])      # it began at T0 + 0.5
    tr.step(T0 + 11, st(T0 + 11), [(T0 + 10, 100.0, 10.0)])
    r = rows[0]
    assert "partial" in r["flags"]
    assert r["energy_j"] <= 100.0 * 1.5 + 1e-6                     # the 800 J of the stall is not credited


def test_retro_samples_keep_the_contended_and_sandbox_marks_they_were_taken_with():
    tr, rows = tracker()
    tr.step(T0, st(T0), [])
    tr.other_work = True
    tr.step(T0 + 1, st(T0 + 1), samples(T0, 2))
    tr.other_work = False
    tr.sandbox = True
    tr.step(T0 + 2, st(T0 + 2), samples(T0 + 1, 2))
    tr.sandbox = False
    tr.step(T0 + 3, st(T0 + 3, ("aaaaaaaa", 2.8, 9)), samples(T0 + 2, 2))      # began at T0 + 0.2: both marked stretches are its own
    tr.step(T0 + 4, st(T0 + 4), samples(T0 + 3, 2))
    flags = set(rows[0]["flags"].split(","))
    assert {"contended", "sandbox", "estimated"} <= flags


def test_macmon_interval_is_fast_while_a_request_runs_and_for_the_hold_after():
    class Req:
        current, last_active = set(), None
    q = Req()
    assert S.macmon_interval(q, T0) == S.MACMON_SLOW_MS
    q.current = {"aaaaaaaa"}
    assert S.macmon_interval(q, T0) == S.MACMON_FAST_MS
    q.current, q.last_active = set(), T0
    assert S.macmon_interval(q, T0 + S.FAST_HOLD_S - 1) == S.MACMON_FAST_MS
    assert S.macmon_interval(q, T0 + S.FAST_HOLD_S + 1) == S.MACMON_SLOW_MS


def test_next_window_carries_the_last_sample_time():
    w = S.Window(T0)
    w.add_power(T0 + 0.5, 10.0, None)
    nw = S.next_window(w, T0 + 1)
    assert nw.start == T0 + 1 and nw.last_sample_ts == w.last_sample_ts
    nw.add_power(T0 + 1.0, 10.0, None)
    assert nw.covered_s == 0.5                                      # a real interval, not a second


# ---------------------------------------------------------------- fix round 3 (samples taken during bad reads)
BAD = {"ok": False, "written_at": None, "running": [], "load_transition": False}


def _feed(tr, t0, secs, run_at, power_at, bad=lambda t: False, step=0.5):
    """Step the tracker every step s from t0 for secs: the state lists run_at(t) = [(ref, start)], the power is power_at(t)."""
    t = t0
    while t < t0 + secs:
        smp = [(t, power_at(t), 50.0)]
        tr.step(t, BAD if bad(t) else st(t, *[(ref, t - s, 10) for ref, s in run_at(t)]), smp)
        t += step
    return t


def test_request_that_starts_inside_bad_reads_gets_its_share_of_those_samples():
    tr, rows = tracker()
    idle(tr, t=T0 - 20.5)
    tA = T0
    tB = tA + 10                                     # B starts at the first of 4 s of bad reads; 100 W alone, 160 W with both
    t = _feed(tr, tA, 30, lambda t: [("aaaa0001", tA)] + ([("bbbb0002", tB)] if t >= tB else []),
              lambda t: 160.0 if t >= tB else 100.0, bad=lambda t: tB <= t < tB + 4)
    tr.step(t, st(t), [(t, 20.0, 1.0)])
    by = {r["ref"]: r for r in rows}
    assert abs(by["aaaa0001"]["energy_j"] - 2600) < 60 and abs(by["bbbb0002"]["energy_j"] - 1600) < 60     # the gap power is shared (was 2925 / 1400)
    assert "partial" not in by["aaaa0001"]["flags"]
    assert not tr.pending


def test_request_that_starts_in_the_bad_reads_after_one_that_ended_there():
    tr, rows = tracker()
    idle(tr, t=T0 - 20.5)
    tA = T0
    t = _feed(tr, tA, 25, lambda t: [("aaaa0001", tA)] if t < tA + 11 else ([("bbbb0002", tA + 11.5)] if t >= tA + 11.5 else []),
              lambda t: 100.0, bad=lambda t: tA + 10 <= t < tA + 13)
    tr.step(t, st(t), [(t, 20.0, 1.0)])
    by = {r["ref"]: r for r in rows}
    assert "partial" in by["aaaa0001"]["flags"] and by["aaaa0001"]["energy_j"] <= 1000 + 1e-6      # A ended at its last good read, no bad-read samples
    assert abs(by["bbbb0002"]["energy_j"] - 1350) < 20                      # B gets the samples from its own start on (not 1080)


def test_a_sample_before_a_request_started_is_not_credited_to_it_from_the_buffer():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaa0001", 1.0, 5)), samples(T0, 2))
    tr.step(T0 + 1.5, BAD, [(T0 + 1.5, 100.0, 40.0)])
    tr.step(T0 + 2, BAD, [(T0 + 2, 100.0, 40.0)])
    assert len(tr.pending) == 2
    tr.step(T0 + 2.5, st(T0 + 2.5, ("aaaa0001", 2.5, 8), ("bbbb0002", 0.25, 1)), [(T0 + 2.5, 100.0, 40.0)])   # b began at T0 + 2.25
    tr.step(T0 + 3, st(T0 + 3), [(T0 + 3, 20.0, 1.0)])
    by = {r["ref"]: r for r in rows}
    assert by["aaaa0001"]["samples"] == 5 and by["bbbb0002"]["samples"] == 2 \
        and by["bbbb0002"]["energy_j"] == 30.0       # b: only the samples at T0 + 2.5 and T0 + 3, shared with a (not the two before its start)


def test_pending_samples_are_emptied_by_a_good_read_and_by_the_grace_running_out():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    tr.step(T0 + 1, BAD, [(T0 + 1, 100.0, 40.0)])
    tr.step(T0 + 2, BAD, [(T0 + 2, 100.0, 40.0)])
    assert len(tr.pending) == 2 and tr.active["aaaa0001"]["samples"] == 0       # held back, not credited yet
    tr.step(T0 + 3, st(T0 + 3, ("aaaa0001", 3.0, 5)), [(T0 + 3, 100.0, 40.0)])
    assert tr.pending == [] and tr.active["aaaa0001"]["samples"] == 2     # the first sample has no interval before it
    # the grace runs out: the buffer goes to `recent` (no request listed) and is empty again
    t = T0 + 4
    while t < T0 + 4 + L.REQUEST_BAD_READ_GRACE_S + 3:
        tr.step(t, BAD, [(t, 100.0, 40.0)])
        assert len(tr.pending) <= L.REQUEST_BAD_READ_GRACE_S / 0.5 + 1             # bounded by the grace
        t += 0.5
    assert tr.pending == [] and not tr.current
    assert any(e[0] > T0 + 4 for e in tr.recent)                                    # released, as before
    assert tr.active["aaaa0001"]["samples"] == 2                                    # the released samples are not the request's


def test_long_outage_with_buffered_samples_still_ends_rows_flagged():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    tr.step(T0 + 1, st(T0 + 1, ("aaaa0001", 1.0, 5)), samples(T0, 2))
    t = T0 + 1.5
    while t < T0 + 2 + L.REQUEST_BAD_READ_GRACE_S + L.REQUEST_RESUME_S + 2:
        tr.step(t, BAD, [(t, 100.0, 40.0)])
        t += 0.5
    assert len(rows) == 1 and "partial" in rows[0]["flags"] and not tr.active and tr.pending == []
    assert rows[0]["energy_j"] == 50.0                                              # nothing from the bad stretch


def test_bad_read_runs_are_each_judged_from_their_own_start():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    t = T0 + 0.5
    tr.step(t, BAD, [])
    tr.step(t + 4, BAD, [])                                          # inside the grace of the first run
    tr.step(t + 4.5, st(t + 4.5, ("aaaa0001", 4.5, 3)), [])
    assert tr.bad_since is None
    tr.step(t + 20, BAD, [])                                         # a second run starts here: it is held, not suspended at once
    assert "susp" not in tr.active["aaaa0001"] and tr.current == {"aaaa0001"} and tr.bad_since == t + 20


def test_bad_reads_exactly_at_the_grace_are_still_held_and_the_next_one_suspends():
    tr, rows = tracker()
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [])
    tr.step(T0 + 1, BAD, [])
    tr.step(T0 + 1 + L.REQUEST_BAD_READ_GRACE_S, BAD, [])            # now - bad_since == the grace: still held
    assert tr.current == {"aaaa0001"} and "susp" not in tr.active["aaaa0001"]
    tr.step(T0 + 1.5 + L.REQUEST_BAD_READ_GRACE_S, BAD, [])
    assert not tr.current and "susp" in tr.active["aaaa0001"]


def test_samples_released_when_the_grace_runs_out_are_still_there_for_a_request_first_seen_later():
    tr, rows = tracker()
    idle(tr, t=T0 - 20.5)
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 0)), [(T0, 100.0, 40.0)])
    t = T0 + 0.5
    while t < T0 + 2 * L.REQUEST_BAD_READ_GRACE_S:
        tr.step(t, BAD, [(t, 100.0, 40.0)])
        t += 0.5
    assert tr.pending == [] and not tr.current
    tr.step(t, st(t, ("bbbb0002", t - T0 - 3, 3)), [(t, 100.0, 40.0)])        # first seen after the outage; it began at T0 + 3
    tr.step(t + 1, st(t + 1), [(t + 1, 20.0, 1.0)])
    b = [r for r in rows if r["ref"] == "bbbb0002"][0]
    assert "estimated" in b["flags"] and b["energy_j"] >= 100.0 * 0.5 * 12      # its samples since T0 + 3 come back from `recent`, those released at the grace included


# ---------------------------------------------------------------- follow-up lows (buffered samples, clock steps)
def _flat_idle(tr, n, w, t):
    """n idle samples of w watts from t, half a second apart. -> the next time."""
    for _ in range(n):
        tr.step(t, st(t), [(t, w, 1.0)])
        t += 0.5
    return t


def test_samples_taken_during_bad_reads_never_feed_the_idle_baseline_when_the_grace_runs_out():
    tr, rows = tracker()
    t = _flat_idle(tr, 6, 20.0, T0)
    assert tr.baseline() == 20.0
    end = t + L.REQUEST_BAD_READ_GRACE_S + 3
    while t < end:                                     # a request really ran at 100 W, but nothing could be read
        tr.step(t, BAD, [(t, 100.0, 50.0)])
        t += 0.5
    assert tr.pending == []
    assert tr.baseline() == 20.0                       # was 100: the released bad-read samples counted as idle
    t = _flat_idle(tr, 1, 20.0, t)
    tr.step(t, st(t, ("aaaa0001", 4.0, 1)), [(t, 100.0, 50.0)])
    tr.step(t + 0.5, st(t + 0.5, ("aaaa0001", 4.5, 1)), [(t + 0.5, 100.0, 50.0)])
    tr.step(t + 1, st(t + 1), [(t + 1, 20.0, 1.0)])
    assert rows[0]["incr_j"] and rows[0]["incr_j"] >= 0.5 * 80.0 - 1e-6     # incremental power is measured against 20 W


def test_a_long_outage_past_the_grace_never_feeds_the_idle_baseline_and_idle_resumes_after():
    tr, rows = tracker()
    t = _flat_idle(tr, 6, 20.0, T0)
    end = t + L.REQUEST_BAD_READ_GRACE_S + 15
    while t < end:
        tr.step(t, BAD, [(t, 100.0, 50.0)])
        t += 0.5
    assert tr.baseline() == 20.0
    tr.step(t, st(t), [(t, 20.0, 1.0)])                # the outage ends with a good empty read
    for _ in range(8):                                 # new idle samples feed the baseline again
        t += 0.5
        tr.step(t, st(t), [(t, 30.0, 1.0)])
    assert tr.baseline() == 30.0
    t += 0.5
    tr.step(t, st(t, ("aaaa0001", 4.0, 1)), [(t, 100.0, 50.0)])
    t += 0.5
    tr.step(t, st(t, ("aaaa0001", 4.5, 1)), [(t, 100.0, 50.0)])
    t += 0.5
    tr.step(t, st(t), [(t, 30.0, 1.0)])
    assert rows and rows[0]["incr_j"] and rows[0]["incr_j"] >= 0.5 * 70.0 - 1e-6 and rows[0]["incr_j"] < 0.5 * 80.0 + 100  # measured against 30 W, not 100 W


def test_samples_of_a_bad_run_that_ends_with_an_empty_good_read_are_not_idle_either():
    tr, rows = tracker()
    t = _flat_idle(tr, 4, 20.0, T0)
    for _ in range(4):
        tr.step(t, BAD, [(t, 100.0, 50.0)])
        t += 0.5
    tr.step(t, st(t), [(t, 20.0, 1.0)])                # a good read listing nothing: the 4 buffered samples go to no request
    assert tr.baseline() == 20.0
    assert tr.pending == []
    t = _flat_idle(tr, 2, 20.0, t + 0.5)               # later samples of a really idle Mac still count
    assert tr.baseline() == 20.0 and len(tr.base) == 4 + 1 + 2 and all(w == 20.0 for _t, w in tr.base)


def test_a_request_credited_with_buffered_samples_is_flagged_estimated_and_one_without_is_not():
    tr, rows = tracker()
    idle(tr, t=T0 - 20.5)
    tA = T0
    t = _feed(tr, tA, 20, lambda t: [("aaaa0001", tA)], lambda t: 100.0, bad=lambda t: tA + 8 <= t < tA + 9)
    tr.step(t, st(t), [(t, 20.0, 1.0)])
    assert rows[0]["flags"] == "estimated"             # its share of the bad stretch may belong to a request nobody saw
    tr2, rows2 = tracker()
    idle(tr2, t=T0 - 20.5)
    t = _feed(tr2, tA, 20, lambda t: [("aaaa0001", tA)], lambda t: 100.0)
    tr2.step(t, st(t), [(t, 20.0, 1.0)])
    assert rows2[0]["flags"] == ""


def test_a_request_finished_inside_the_bad_reads_leaves_the_running_one_flagged():
    tr, rows = tracker()
    idle(tr, t=T0 - 20.5)
    tA = T0
    t = _feed(tr, tA, 20, lambda t: [("aaaa0001", tA)], lambda t: 160.0 if tA + 8 <= t < tA + 9 else 100.0,
              bad=lambda t: tA + 8 <= t < tA + 9)
    tr.step(t, st(t), [(t, 20.0, 1.0)])
    assert rows[0]["ref"] == "aaaa0001" and rows[0]["flags"] == "estimated"


def test_the_recent_buffer_is_bounded_by_the_monotonic_clock_when_the_wall_clock_steps_back(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(L.time, "monotonic", lambda: clock[0])
    tr, rows = tracker()
    t = T0 + 5000
    for _ in range(20):
        tr.step(t, st(t), [(t, 20.0, 1.0)])
        t += 0.5
        clock[0] += 0.5
    before = len(tr.recent)
    assert before >= 19
    t = T0                                             # the wall clock steps back by more than an hour
    for _ in range(80):
        tr.step(t, st(t), [(t, 20.0, 1.0)])
        t += 0.5
        clock[0] += 0.5
    assert all(clock[0] - e[7] <= L.REQUEST_RECENT_S + 1 for e in tr.recent)
    assert not any(e[0] >= T0 + 5000 for e in tr.recent)          # the future-dated ones are gone after REQUEST_RECENT_S
    assert len(tr.recent) <= L.REQUEST_RECENT_MAX


def test_a_good_read_with_the_written_at_of_the_last_one_changes_nothing():
    tr, rows = tracker()
    t = _flat_idle(tr, 4, 20.0, T0)
    tr.step(t, st(t, ("aaaa0001", 1.0, 5)), [(t, 100.0, 50.0)])
    tr.step(t + 0.5, st(t + 0.5, ("aaaa0001", 1.5, 6)), [(t + 0.5, 100.0, 50.0)])
    seen, cur = tr.active["aaaa0001"]["seen"], set(tr.current)
    tr.step(t + 1, st(t + 0.5, ("aaaa0001", 9.0, 99), ("bbbb0002", 1.0, 1)), [(t + 1, 100.0, 50.0)])   # the daemon wrote nothing new
    assert "bbbb0002" not in tr.active and tr.active["aaaa0001"]["seen"] == seen and tr.active["aaaa0001"]["tokens"] == 6
    assert tr.current == cur


def test_the_recent_buffer_also_has_a_count_bound(monkeypatch):
    monkeypatch.setattr(L, "REQUEST_RECENT_MAX", 5)
    tr, rows = tracker()
    _flat_idle(tr, 30, 20.0, T0)
    assert len(tr.recent) == 5


def test_a_request_whose_first_samples_were_buffered_is_flagged_too():
    tr, rows = tracker()
    idle(tr, t=T0 - 20.5)
    tr.step(T0, st(T0, ("aaaa0001", 0.0, 1)), [(T0, 100.0, 50.0)])
    tr.step(T0 + 0.5, BAD, [(T0 + 0.5, 100.0, 50.0)])
    tr.step(T0 + 1, st(T0 + 1, ("aaaa0001", 1.0, 2)), [(T0 + 1, 100.0, 50.0)])
    tr.step(T0 + 1.5, st(T0 + 1.5), [(T0 + 1.5, 20.0, 1.0)])
    assert rows[0]["flags"] == "estimated"
