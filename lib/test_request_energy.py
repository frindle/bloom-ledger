"""Per-request energy (2026-12-04): bloom_power_lib.RequestEnergy and read_running_requests. Fake states and samples only:
no macmon, no Darkbloom, no real daemon-state.json."""
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
sp = importlib.util.spec_from_file_location("bloom_power_lib_re", HERE / "bloom_power_lib.py")
L = importlib.util.module_from_spec(sp)
sp.loader.exec_module(L)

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
    tr.step(T0 + 30, st(0, ok=False), [])
    assert sorted(r["ref"] for r in rows) == ["aaaaaaaa", "bbbbbbbb"] and all("partial" in r["flags"] for r in rows)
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
