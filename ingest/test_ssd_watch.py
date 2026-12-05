"""SSD write attribution on the Mac (fake libproc, fake vm_stat), the new columns, and the surge watch, digest line and
/v1/ssd split on the ledger. Fakes only."""
import ast
import json
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
from pathlib import Path

from server_fixture import web  # noqa: F401

import bloom_alerts as AL
import bloom_influx as IFX
import bloom_ssd_store as S
import bloom_ssd_watch as W

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_now as CL  # noqa: E402
import bloom_ssd as C  # noqa: E402

GB = 10 ** 9
HOUR = 3600
DAY = 86400
NOW = 1_800_000_000 // DAY * DAY + 13 * HOUR + 1200     # 13:20 UTC
BOOT = NOW - 60 * DAY
DBK = "/Users/someone/Library/Application Support/Darkbloom.app/Contents/MacOS/darkbloom-provider"
SBX = "/Applications/DarkbloomSandbox.app/Contents/MacOS/sandbox-agent"
# the digest receiver's rules, copied from its documentation
RECEIVER_RULES = re.compile(r"[@$¢-¥€]|\d{6,}|\b\d+[.,]\d{2}\b|\b(?:usd|eur|gbp|dollars?)\b", re.I)


# ---- the Mac side ----

class FakeLibproc:
    """pids() / rusage(pid) -> (start, written) | None / path(pid) -> str | None, like bloom_ssd.Libproc."""

    def __init__(self, procs):
        self.procs = procs   # pid -> (start, written, path) or None for an unreadable process

    def pids(self):
        return list(self.procs)

    def rusage(self, pid):
        p = self.procs[pid]
        return None if p is None else (p[0], p[1])

    def path(self, pid):
        return self.procs[pid][2]


def vm(swapouts, page=16384):
    return ("Mach Virtual Memory Statistics: (page size of %d bytes)\nPages free:      1234.\nSwapouts:     %d.\n" % (page, swapouts)).encode()


def runner(text):
    def run(cmd, timeout=10):
        if cmd[0].endswith("vm_stat"):
            return 0, text() if callable(text) else text
        return 1, b""
    return run


def fresh():
    C._STATE.clear()


def test_the_first_sample_is_a_baseline_only_then_deltas_follow():
    fresh()
    lp = FakeLibproc({1: (100, 1000, DBK), 2: (200, 5000, "/usr/bin/other")})
    assert C.attribute(runner(vm(10)), lp) == {"dbk_written": None, "user_written": None, "swapout_bytes": None, "top_writers": None}
    lp.procs[1] = (100, 4000, DBK)
    lp.procs[2] = (200, 5500, "/usr/bin/other")
    got = C.attribute(runner(vm(10)), lp)
    assert got["dbk_written"] == 3000 and got["user_written"] == 3500 and got["swapout_bytes"] == 0


def test_a_restart_of_the_client_is_a_new_baseline():
    fresh()
    lp = FakeLibproc({1: (100, 1000, DBK)})
    C.attribute(runner(vm(1)), lp)
    lp.procs[1] = (100, 2000, DBK)
    assert C.attribute(runner(vm(1)), lp)["dbk_written"] == 1000
    fresh()                                   # a new process: nothing carried over
    lp.procs[1] = (100, 9000, DBK)
    assert C.attribute(runner(vm(1)), lp)["dbk_written"] is None


def test_a_reused_pid_with_a_new_start_time_counts_its_whole_counter_and_never_goes_negative():
    fresh()
    lp = FakeLibproc({7: (100, 50_000, DBK)})
    C.attribute(runner(vm(1)), lp)
    lp.procs[7] = (999, 300, DBK)             # the old process exited, the pid went to a new one with a small counter
    got = C.attribute(runner(vm(1)), lp)
    assert got["dbk_written"] == 300 and got["user_written"] == 300
    lp.procs[8] = (1000, 70, SBX)             # first seen after the previous sample: its whole counter
    got = C.attribute(runner(vm(1)), lp)
    assert got["dbk_written"] == 70            # pid 7 is unchanged at 300, pid 8 is new (Sandbox app counts too)


def test_a_counter_that_goes_down_clamps_to_zero():
    fresh()
    lp = FakeLibproc({1: (100, 9000, DBK)})
    C.attribute(runner(vm(1)), lp)
    lp.procs[1] = (100, 4000, DBK)
    got = C.attribute(runner(vm(1)), lp)
    assert got["dbk_written"] == 0 and got["user_written"] == 0 and got["top_writers"] == ""


def test_an_unreadable_process_is_skipped_and_other_users_do_not_count():
    fresh()
    lp = FakeLibproc({1: (100, 1000, DBK), 2: None, 3: (5, 10, "/x/Other.app/y")})

    def boom_path(pid):
        raise OSError("gone")
    lp.path = lambda pid: boom_path(pid) if pid == 3 else FakeLibproc.path(lp, pid)
    C.attribute(runner(vm(1)), lp)
    lp.procs[1] = (100, 1600, DBK)
    got = C.attribute(runner(vm(1)), lp)
    assert got["dbk_written"] == 600 and got["user_written"] == 600


def test_swapouts_delta_uses_the_page_size_from_vm_stat_and_sysctl_as_a_fallback():
    fresh()
    lp = FakeLibproc({1: (1, 1, DBK)})
    C.attribute(runner(vm(100, 16384)), lp)
    assert C.attribute(runner(vm(103, 16384)), lp)["swapout_bytes"] == 3 * 16384
    assert C.attribute(runner(vm(1, 16384)), lp)["swapout_bytes"] == 0      # after a reboot the counter is lower: clamps

    def run(cmd, timeout=10):
        if cmd[0].endswith("vm_stat"):
            return 0, b"Swapouts:  50.\n"            # no header line
        return 0, b"4096\n"
    fresh()
    C.attribute(run, lp)
    assert C.attribute(lambda c, timeout=10: (0, b"Swapouts:  60.\n") if c[0].endswith("vm_stat") else (0, b"4096\n"), lp)["swapout_bytes"] == 10 * 4096
    assert C.parse_swapouts(b"nothing") == (None, None)


def test_top_writers_are_three_basenames_only_never_a_path():
    fresh()
    lp = FakeLibproc({i: (i, 0, "/private/var/%s/bin/w%d" % ("sec ret", i)) for i in range(1, 6)})
    C.attribute(runner(vm(1)), lp)
    for i in range(1, 6):
        lp.procs[i] = (i, i * 100, lp.procs[i][2])
    got = C.attribute(runner(vm(1)), lp)
    assert got["top_writers"] == "w5=500,w4=400,w3=300"
    assert "/" not in got["top_writers"] and "secret" not in got["top_writers"].replace(" ", "")
    assert C._base("/a/b/we ird;name$") == "we ird_name_" and C._base("") == "unknown"


def test_sample_never_raises_and_leaves_the_fields_none_on_failure():
    class Broken:
        def pids(self):
            raise RuntimeError("no libproc")
    fresh()
    from test_ssd_writes import DU, IO
    def run(cmd, timeout=10):
        if cmd[0].endswith("diskutil"):
            return 0, DU
        if cmd[0].endswith("ioreg"):
            return 0, IO
        if cmd[0].endswith("sysctl"):
            return 0, b"{ sec = 1796145722, usec = 1 }"
        return 1, b""
    got = C.sample(run, which=lambda n: None, exists=lambda p: False, libproc=Broken())
    assert got["bytes_written"] == 31775920128
    assert all(got[k] is None for k in C.ATTR_KEYS)


def test_libproc_reads_the_documented_struct_offsets_through_ctypes():
    assert C.RU_START_OFF == 16 + 8 * 8 == 80 and C.RU_WRITTEN_OFF == 16 + 17 * 8 == 152 and C.RU_BUF >= 160

    class FakeLib:
        def proc_listallpids(self, buf, size):
            if buf is None:
                return 2
            buf[0], buf[1] = 41, 42
            return 2

        def proc_pid_rusage(self, pid, flavor, buf):
            assert flavor == 2
            if pid == 42:
                return -1                         # another user's process
            struct.pack_into("<Q", buf, 80, 777)
            struct.pack_into("<Q", buf, 152, 123456789)
            return 0

        def proc_pidpath(self, pid, buf, size):
            buf.value = DBK.encode()
            return len(DBK)
    lp = C.Libproc(FakeLib())
    assert lp.pids() == [41, 42]
    assert lp.rusage(41) == (777, 123456789) and lp.rusage(42) is None
    assert lp.path(41) == DBK
    assert C.read_procs(lp) == {(41, 777): (123456789, DBK)}


def test_state_file_keeps_the_baseline_between_runs_and_moves_it_after_the_gap(tmp_path):
    f = str(tmp_path / "a.json")
    lp = FakeLibproc({1: (1, 1000, DBK)})
    assert C.attribute(runner(vm(5)), lp, f, 200, now=1000.0)["dbk_written"] is None
    lp.procs[1] = (1, 1500, DBK)
    assert C.attribute(runner(vm(5)), lp, f, 200, now=1060.0)["dbk_written"] == 500
    lp.procs[1] = (1, 1800, DBK)
    assert C.attribute(runner(vm(5)), lp, f, 200, now=1120.0)["dbk_written"] == 800    # baseline did not move yet
    assert C.attribute(runner(vm(5)), lp, f, 200, now=1240.0)["dbk_written"] == 800    # moves now
    assert C.attribute(runner(vm(5)), lp, f, 200, now=1300.0)["dbk_written"] == 0
    assert (tmp_path / "a.json").stat().st_mode & 0o777 == 0o600
    (tmp_path / "a.json").write_text("garbage")
    assert C.attribute(runner(vm(5)), lp, f, 200, now=1400.0)["dbk_written"] is None


def test_snapshot_passes_the_state_file_only_for_the_real_sampler(tmp_path):
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"bytes_written": 1, "boot": 2, "disks": 1}
    fake_s = fake
    CL.SSD.sample, real = fake_s, CL.SSD.sample
    try:
        assert CL._ssd_part(fake_s, tmp_path)["bytes_written"] == 1
    finally:
        CL.SSD.sample = real
    assert seen["state_file"] == str(tmp_path / "ssd-attrib.json") and seen["min_gap"] == CL.ATTR_GAP_S


def test_client_files_compile_for_python_39():
    for name in ("bloom_ssd.py", "bloom_now.py"):
        src = (HERE.parent / "client" / name).read_text()
        ast.parse(src, feature_version=(3, 9))
        py39 = shutil.which("python3.9")
        if py39:
            assert subprocess.run([py39, "-m", "py_compile", str(HERE.parent / "client" / name)], capture_output=True).returncode == 0


# ---- the ledger side: columns ----

def feed(db, mid, h0, h1, rate, attr=None, until=None):
    """Samples every 10 minutes from hour h0 to hour h1 (inclusive end, or `until`), writing rate(hour) GB per hour, carrying on
    from the Mac's last stored sample. `attr` is (darkbloom share, swap share, other share) of what is written."""
    S.ensure(db)
    last = db.execute("SELECT sampled_at, bytes_written FROM ssd_samples WHERE machine_id = ? ORDER BY sampled_at DESC LIMIT 1",
                      (mid,)).fetchone()
    w = last[1] if last else 1000 * GB
    for t in range(h0 * HOUR, (h1 * HOUR if until is None else until) + 1, 600):
        if last and t <= last[0]:
            continue
        first = last is None and t == h0 * HOUR
        step = 0 if first else rate((t - 1) // HOUR) * GB * 600 / HOUR
        w += step
        ssd = {"boot": BOOT, "bytes_written": int(w)}
        if attr and not first:
            d, s, o = attr
            ssd.update(dbk_written=int(step * d), user_written=int(step * (d + o)), swapout_bytes=int(step * s),
                       top_writers="darkbloom-provider=%d,mdworker=%d" % (int(step * d), int(step * o)))
        S.record(db, mid, ssd, t)


def newdb():
    return sqlite3.connect(":memory:")


H_NOW = NOW // HOUR


def surge(db, mid="m", hours=2, history_h=0, base=1, heavy=40, attr=None, end_h=H_NOW):
    """`history_h` hours at `base` GB/h, then `hours` hours at `heavy`, the last of which ends at `end_h` (hour numbers)."""
    start = end_h - hours - history_h
    feed(db, mid, start, end_h - hours, lambda h: base, attr)
    feed(db, mid, end_h - hours, end_h, lambda h: heavy, attr)


def test_old_clients_still_ingest_and_the_new_columns_are_null():
    db = newdb()
    assert S.record(db, "old", {"boot": BOOT, "bytes_written": 5 * GB}, NOW) is None
    row = db.execute("SELECT dbk_written, user_written, swapout_bytes, top_writers, bytes_written FROM ssd_samples").fetchone()
    assert row == (None, None, None, None, 5 * GB)


def test_new_columns_are_added_to_an_old_table_idempotently():
    db = newdb()
    db.execute("CREATE TABLE ssd_samples (machine_id TEXT NOT NULL, sampled_at REAL NOT NULL, boot INTEGER NOT NULL,"
               " bytes_written INTEGER NOT NULL, percentage_used INTEGER, PRIMARY KEY (machine_id, sampled_at))")
    db.execute("INSERT INTO ssd_samples (machine_id, sampled_at, boot, bytes_written) VALUES ('m', 1, 1, 1)")
    S.ensure(db)
    S.ensure(db)
    cols = {r[1] for r in db.execute("PRAGMA table_info(ssd_samples)")}
    assert set(S.ATTR) <= cols and set(S.HEALTH) <= cols
    S.record(db, "m", {"boot": BOOT, "bytes_written": 9, "dbk_written": 5, "user_written": 6, "swapout_bytes": 7, "top_writers": "a=1"}, NOW)
    assert db.execute("SELECT dbk_written, top_writers FROM ssd_samples WHERE sampled_at = ?", (NOW,)).fetchone() == (5, "a=1")


def test_ingest_cleans_the_new_fields():
    c = S.clean({"boot": BOOT, "bytes_written": 1, "dbk_written": -1, "user_written": True, "swapout_bytes": 10 ** 15,
                 "top_writers": "a=5,/etc/passwd=7,d=9,e=1,b c=x"}, NOW)
    assert c["dbk_written"] is None and c["user_written"] is None and c["swapout_bytes"] is None
    assert c["top_writers"] == "a=5,d=9"          # the path-like and non-numeric parts are dropped; 3 parts looked at
    assert S.clean({"boot": BOOT, "bytes_written": 1, "top_writers": 5}, NOW)["top_writers"] is None


def test_influx_gets_the_new_fields_and_leaves_missing_ones_out():
    db = newdb()
    S.record(db, "m", {"boot": BOOT, "bytes_written": 1 * GB}, NOW - 600)
    S.record(db, "m", {"boot": BOOT, "bytes_written": 2 * GB, "dbk_written": 11, "user_written": 22, "swapout_bytes": 0,
                       "top_writers": "darkbloom-provider=11"}, NOW)
    lines = IFX.ssd_lines(db, "m", NOW - 1000, NOW + 1)
    assert "dbk_written=11i" in lines[1] and "user_written=22i" in lines[1] and "swapout_bytes=0i" in lines[1]
    assert 'top_writers="darkbloom-provider=11"' in lines[1]
    assert "dbk_written" not in lines[0] and "top_writers" not in lines[0]
    one = S.influx_line("m", 5, 6, NOW, "Name", S.clean({"boot": BOOT, "bytes_written": 6, "dbk_written": 3}, NOW))
    assert "dbk_written=3i" in one and "user_written" not in one
    assert "dbk_written" not in S.influx_line("m", 5, 6, NOW, "Name")


def test_route_accepts_an_old_client_and_stores_a_new_one(web):  # noqa: F811
    old = {"darkbloom": {"state": "idle"}, "ssd": {"bytes_written": 10 * GB, "boot": 1_700_000_000, "disks": 1}}
    assert web("POST", "/v1/status/now", json.dumps(old).encode(), "mac1-token")[0] == 200
    assert web.db.execute("SELECT dbk_written FROM ssd_samples").fetchall() == [(None,)]
    web.db.execute("UPDATE ssd_samples SET sampled_at = sampled_at - 3600")
    web.db.commit()
    new = {"darkbloom": {"state": "idle"}, "ssd": dict(old["ssd"], bytes_written=11 * GB, dbk_written=500, user_written=900,
                                                     swapout_bytes=40, top_writers="darkbloom-provider=500")}
    assert web("POST", "/v1/status/now", json.dumps(new).encode(), "mac1-token")[0] == 200
    assert web.db.execute("SELECT dbk_written, swapout_bytes, top_writers FROM ssd_samples ORDER BY sampled_at DESC").fetchone() == \
        (500, 40, "darkbloom-provider=500")
    out = json.loads(web("GET", "/v1/ssd")[2])["machines"][0]
    assert set(out["attribution"]) == {"today", "last_7_days"}
    assert {"gb", "darkbloom_pct", "swap_pct", "other_pct", "system_pct", "top_writers"} <= set(out["attribution"]["today"])


# ---- the surge watch ----

def test_settings_default_and_are_validated():
    assert W.settings({}) == {"hour_gb": 25.0, "hour_x": 4.0, "day_gb": 250.0, "day_x": 2.0, "quiet_h": 6}
    got = W.settings({"BLOOM_SSD_SURGE_HOUR_GB": "40", "BLOOM_SSD_SURGE_QUIET_H": "3", "BLOOM_SSD_SURGE_DAY_X": "nan",
                      "BLOOM_SSD_SURGE_HOUR_X": "0", "BLOOM_SSD_SURGE_DAY_GB": "abc"})
    assert got["hour_gb"] == 40 and got["quiet_h"] == 3 and got["day_x"] == 2.0 and got["hour_x"] == 4.0 and got["day_gb"] == 250.0
    assert W.settings({"BLOOM_SSD_SURGE_QUIET_H": "2.5"})["quiet_h"] == 6 and W.settings({"BLOOM_SSD_SURGE_QUIET_H": "500"})["quiet_h"] == 6


def test_two_heavy_hours_in_a_row_alert_and_one_does_not():
    db = newdb()
    surge(db, "two", hours=2, heavy=40)
    surge(db, "one", hours=1, heavy=40)
    got = W.alerts(db, NOW)
    assert [a["machine_id"] for a in got] == ["two"]
    # one heavy hour then a quiet one is still not a surge
    db2 = newdb()
    feed(db2, "m", H_NOW - 4, H_NOW - 2, lambda h: 1)
    feed(db2, "m", H_NOW - 2, H_NOW - 1, lambda h: 90)
    feed(db2, "m", H_NOW - 1, H_NOW, lambda h: 1)
    assert W.alerts(db2, NOW) == []


def test_the_hour_in_progress_counts_once_it_is_over_the_limit():
    db = newdb()
    feed(db, "m", H_NOW - 3, H_NOW - 1, lambda h: 1)
    feed(db, "m", H_NOW - 1, H_NOW, lambda h: 40)
    feed(db, "m", H_NOW, H_NOW + 1, lambda h: 400, until=NOW)   # a very fast start of this hour: past 25 GB by 13:20
    assert len(W.alerts(db, NOW)) == 1


def test_hourly_limit_is_four_times_the_median_of_the_previous_week():
    db = newdb()   # 7 days at 10 GB/h: the limit is 40, not 25
    surge(db, "mild", hours=2, history_h=7 * 24, base=10, heavy=30)
    surge(db, "wild", hours=2, history_h=7 * 24, base=10, heavy=45)
    assert [a["machine_id"] for a in W.alerts(db, NOW)] == ["wild"]


def test_short_history_uses_the_absolute_floor_only():
    db = newdb()   # one day of 10 GB/h: not 2 days of history, so 30 GB/h passes the 25 GB floor
    surge(db, "short", hours=2, history_h=24, base=10, heavy=30)
    surge(db, "long", hours=2, history_h=72, base=10, heavy=30)    # 3 days: the limit is 40
    surge(db, "tiny", hours=2, history_h=0, base=1, heavy=24)      # under the floor, nothing to compare with
    assert [a["machine_id"] for a in W.alerts(db, NOW)] == ["short"]


def test_a_heavy_day_alerts_even_when_no_two_hours_do():
    db = newdb()   # 2 GB/h for 8 days, then 24 GB/h since midnight (under the 25 GB hourly floor): 300 GB by 13:20
    feed(db, "m", H_NOW - 8 * 24 - 13, NOW // DAY * 24, lambda h: 2)
    feed(db, "m", NOW // DAY * 24, H_NOW + 1, lambda h: 24, until=NOW)
    got = W.alerts(db, NOW)
    assert len(got) == 1 and got[0]["alert"] == "ssd-write-surge"


def test_the_daily_limit_is_twice_the_median_of_previous_days():
    db = newdb()   # 150 GB per day for a week: the limit is 300, so 22 GB/h so far (about 293 GB by now) is fine
    feed(db, "m", H_NOW - 8 * 24 - 13, NOW // DAY * 24, lambda h: 6.25)
    feed(db, "m", NOW // DAY * 24, H_NOW + 1, lambda h: 22, until=NOW)
    assert W.alerts(db, NOW) == []
    assert len(W.alerts(db, NOW, {"BLOOM_SSD_SURGE_DAY_X": "1"})) == 1


def test_one_alert_per_episode_then_cleared_after_six_quiet_hours_and_a_new_one_later():
    db = newdb()
    end = H_NOW - 10
    surge(db, "m", hours=3, history_h=2, base=1, heavy=40, end_h=end)          # three heavy hours ending 10 h ago
    t_end = end * HOUR
    for hours_after, n in ((0.5, 1), (5.9, 1), (6.0, 0), (9, 0)):
        feed(db, "m", end, int(t_end // HOUR + hours_after) + 1, lambda h: 1)
        got = W.alerts(db, int(t_end + hours_after * HOUR))
        assert len(got) == n, hours_after
    # a quiet gap inside an episode does not end it and does not make a second one
    db = newdb()
    feed(db, "m", H_NOW - 10, H_NOW - 8, lambda h: 40)
    feed(db, "m", H_NOW - 8, H_NOW - 5, lambda h: 1)       # 3 quiet hours
    feed(db, "m", H_NOW - 5, H_NOW - 3, lambda h: 40)
    feed(db, "m", H_NOW - 3, H_NOW, lambda h: 1)
    got = W.alerts(db, NOW)
    assert len(got) == 1 and got[0]["hours"] == 7 and "over 7 h" in got[0]["text"]
    # the same Mac surging again after the clear is a new alert (a new episode)
    feed(db, "m", H_NOW, H_NOW + 8, lambda h: 1)
    assert W.alerts(db, (H_NOW + 8) * HOUR) == []
    feed(db, "m", H_NOW + 8, H_NOW + 10, lambda h: 40)
    got = W.alerts(db, (H_NOW + 10) * HOUR)
    assert len(got) == 1 and got[0]["hours"] == 2


def test_the_alert_text_has_gb_and_the_four_shares_and_goes_through_the_alert_list(tmp_path):
    import bloom_ingest as I
    import bloom_pushover as PO
    db = I.open_db(tmp_path / "i.sqlite")
    surge(db, "m", hours=2, history_h=3, base=1, heavy=40, attr=(0.5, 0.1, 0.2))
    got = [x for x in AL.evaluate_alerts(db, NOW) if x["alert"] == "ssd-write-surge"]
    PO.save(tmp_path, "T" * 30, "U" * 30)
    sent = []
    send = lambda t, u, title, body, *a: sent.append((title, body))   # noqa: E731
    assert PO.push_new_alerts(tmp_path, [], got, sender=send, now=NOW) == 1
    assert PO.push_new_alerts(tmp_path, [AL.alert_key(a) for a in got], got, sender=send, now=NOW + 600) == 0   # one push per episode
    [a] = got
    assert a["level"] == "surge" and a["machine_id"] == "m" and 79 <= a["gb"] <= 81
    assert re.search(r"80 GB over 2 h", a["text"])
    assert "Darkbloom 50%, swap 10%, other user processes 20%, system 20%" in a["text"]
    assert "Top writers: darkbloom-provider 40 GB, mdworker 16 GB." in a["text"]
    assert AL.alert_key(a) == "ssd-write-surge:m::surge"


def test_a_surge_from_an_old_client_says_the_cause_is_not_known():
    db = newdb()
    surge(db, "m", hours=2, heavy=40)
    [a] = W.alerts(db, NOW)
    assert "not known" in a["text"] and "%" not in a["text"]


def test_shares_are_scaled_when_process_counters_exceed_the_disk_total():
    db = newdb()
    surge(db, "m", hours=2, heavy=40, attr=(1.5, 0.3, 0.5))     # logical writes above what the SSD saw
    sp = W.split(db, "m", (H_NOW - 2) * HOUR, H_NOW * HOUR)
    assert sp["darkbloom_pct"] + sp["swap_pct"] + sp["other_pct"] + sp["system_pct"] == 100 and sp["system_pct"] == 0


def test_a_reboot_in_the_hours_is_not_a_surge():
    db = newdb()
    feed(db, "m", H_NOW - 5, H_NOW - 3, lambda h: 1)
    S.record(db, "m", {"boot": NOW - 2 * HOUR, "bytes_written": 3 * GB}, (H_NOW - 2) * HOUR + 600)    # the counter restarts low
    S.record(db, "m", {"boot": NOW - 2 * HOUR, "bytes_written": 5 * GB}, (H_NOW - 1) * HOUR)
    assert W.alerts(db, NOW) == []


# ---- the digest line and /v1/ssd ----

def test_digest_line_shape_and_the_receivers_rules():
    line = W.digest_line("Ingen", 130.4 * GB, 889 * GB, {"darkbloom_pct": 4, "swap_pct": 9}, 3)
    assert line == "SSD Ingen: 130 GB yesterday (7-day 127/day), Darkbloom 4%, swap 9%, wear 3%"
    assert not RECEIVER_RULES.search(line)
    assert W.digest_line("Ingen", 0, 0, None, None) == "SSD Ingen: 0 GB yesterday (7-day 0/day)"


def test_the_daily_digest_carries_one_ssd_line_per_mac(tmp_path):
    import bloom_digest as DG
    from test_bloom_digest import DAY as DDAY, TZ, ledger, midnight
    db = ledger(tmp_path)
    lo = midnight(DDAY)
    h0 = (lo - 8 * DAY) // HOUR
    feed(db, "m1", h0, (lo + DAY) // HOUR + 2, lambda h: 5, attr=(0.5, 0.1, 0.2))
    db.execute("UPDATE ssd_samples SET percentage_used = 3 WHERE sampled_at = (SELECT MAX(sampled_at) FROM ssd_samples)")
    body, _needs = DG.lines(DG.figures(db, TZ, DDAY))
    [ln] = [x for x in body if x.startswith("SSD ")]
    assert ln == "SSD Alpha: 120 GB yesterday (7-day 120/day), Darkbloom 50%, swap 10%, wear 3%"
    assert all(not RECEIVER_RULES.search(x) for x in body)


def test_a_huge_day_still_passes_the_receivers_rules():
    line = W.digest_line("Mac", 99_999 * GB, 250_000 * GB, {"darkbloom_pct": 100, "swap_pct": 0}, 100)
    assert not RECEIVER_RULES.search(line), line


def test_v1_ssd_attribution_for_today_and_seven_days():
    db = newdb()
    feed(db, "m", H_NOW - 8 * 24, H_NOW + 1, lambda h: 5, attr=(0.4, 0.1, 0.3), until=NOW)
    v = S.view(db, ["m", "ghost"], NOW)["machines"]
    a = v[0]["attribution"]
    assert a["last_7_days"]["darkbloom_pct"] == 40 and a["last_7_days"]["swap_pct"] == 10 and a["last_7_days"]["other_pct"] == 30
    assert a["last_7_days"]["system_pct"] == 20 and 800 <= a["last_7_days"]["gb"] <= 850
    assert a["today"]["gb"] > 0 and a["today"]["top_writers"][0]["name"] == "darkbloom-provider"
    assert v[1]["attribution"] is None
