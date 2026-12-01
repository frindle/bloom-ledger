"""SSD writes over time: the Mac-side disk pick and parsing, the daily delta math, the store, and the GET /v1/ssd route."""
import json
import sqlite3
import sys
from pathlib import Path

import bloom_accounting_page as PA
import bloom_ssd_store as S
from server_fixture import web  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_now as CL  # noqa: E402
import bloom_ssd as C  # noqa: E402

DAY = 86400
T0 = 1_800_000_000 // DAY * DAY      # a UTC midnight
GB = 10 ** 9
IO = (HERE / "fixtures" / "ioreg_storage_sample.plist").read_bytes()
DU = (HERE / "fixtures" / "diskutil_internal_sample.plist").read_bytes()


# ---- Mac side: which disk, parsing ----

def test_picks_the_internal_disk_not_the_external_or_the_disk_image():
    assert C.internal_disks(DU) == ["disk0"]
    assert C.write_counter(IO, ["disk0"]) == (31775920128, 1)       # not the external 421 GB one, not the 0-byte disk image
    assert C.write_counter(IO, ["disk6"]) == (421152866304, 1)
    assert C.write_counter(IO, ["disk0", "disk6"]) == (31775920128 + 421152866304, 2)


def test_no_internal_disk_or_garbage_means_no_reading():
    assert C.write_counter(IO, []) == (None, 0)
    assert C.write_counter(IO, ["disk9"]) == (None, 0)
    assert C.write_counter(b"not a plist", ["disk0"]) == (None, 0)
    assert C.internal_disks(b"") == [] and C.internal_disks(b"<plist/>") == []


def test_boot_time_parse():
    assert C.boot_epoch(b"{ sec = 1796145722, usec = 943420 } Tue Dec  1 09:22:02 2026") == 1796145722
    assert C.boot_epoch(b"garbage") is None


def fake(smart=None):
    def run(cmd, timeout=10):
        if cmd[0].endswith("diskutil"):
            return 0, DU
        if cmd[0].endswith("ioreg"):
            return 0, IO
        if cmd[0].endswith("sysctl"):
            return 0, b"{ sec = 1796145722, usec = 1 }"
        return (0, smart) if smart is not None else (1, b"")
    return run


def test_sample_without_smartctl_skips_it_quietly():
    got = C.sample(fake(), which=lambda name: None)
    assert got == {"bytes_written": 31775920128, "boot": 1796145722, "disks": 1, "lifetime_units": None}


def test_sample_with_smartctl_adds_lifetime_units():
    smart = json.dumps({"nvme_smart_health_information_log": {"data_units_written": 123456}}).encode()
    assert C.sample(fake(smart), which=lambda name: "/opt/x/smartctl")["lifetime_units"] == 123456
    assert C.sample(fake(b"{}"), which=lambda name: "/opt/x/smartctl")["lifetime_units"] is None
    assert C.sample(fake(b"nope"), which=lambda name: "/opt/x/smartctl")["lifetime_units"] is None


def test_sample_is_none_when_a_tool_is_missing():
    assert C.sample(lambda cmd, timeout=10: (1, b""), which=lambda n: None) is None


def test_snapshot_carries_the_ssd_part_and_survives_a_failure(tmp_path):
    snap = CL.build(tmp_path, 1_800_000_000.0, lambda cmd: (1, ""), ssd=lambda: {"bytes_written": 5, "boot": 9, "disks": 1, "lifetime_units": None})
    assert snap["ssd"]["bytes_written"] == 5

    def boom():
        raise RuntimeError("x")
    assert CL.build(tmp_path, 1_800_000_000.0, lambda cmd: (1, ""), ssd=boom)["ssd"] is None


# ---- delta math ----

def row(t, boot, written, units=None):
    return (t, boot, written, units)


def test_steady_writes_within_one_boot():
    rows = [row(T0 + 100, T0 - 1000, 10 * GB), row(T0 + 700, T0 - 1000, 13 * GB), row(T0 + 1300, T0 - 1000, 20 * GB)]
    assert list(S.per_day(rows).values()) == [10 * GB]


def test_reboot_counts_the_new_counter_and_not_the_lost_tail_and_never_negative():
    boot2 = T0 + 1000
    rows = [row(T0 + 500, T0 - 5000, 100 * GB), row(T0 + 1500, boot2, 4 * GB), row(T0 + 2100, boot2, 6 * GB)]
    day = next(iter(S.per_day(rows)))
    assert S.per_day(rows)[day] == 6 * GB            # 4 GB since the new boot, then 2 GB more; the old 100 GB is not re-counted
    assert all(n >= 0 for _a, _b, n in S.pieces(rows))


def test_boot_time_jitter_is_not_a_reboot():
    rows = [row(T0 + 100, T0 - 1000, 10 * GB), row(T0 + 400, T0 - 997, 11 * GB)]
    assert sum(S.per_day(rows).values()) == 1 * GB


def test_a_gap_is_spread_over_its_days_and_counted_once():
    rows = [row(T0 + DAY - 3600, T0 - 10, 10 * GB), row(T0 + DAY + 3600, T0 - 10, 20 * GB)]   # 2 h gap across midnight
    d = S.per_day(rows)
    assert sorted(d.values()) == [5 * GB, 5 * GB] and sum(d.values()) == 10 * GB


def test_a_gap_between_samples_is_spread_over_its_days_and_the_total_is_kept():
    db = sqlite3.connect(":memory:")
    boot = T0 - 50 * DAY
    S.record(db, "m", {"boot": boot, "bytes_written": 100 * GB}, T0 + 100)
    S.record(db, "m", {"boot": boot, "bytes_written": 130 * GB}, T0 + 700)
    S.record(db, "m", {"boot": boot, "bytes_written": 150 * GB}, T0 + 3 * DAY + 100)      # nothing seen on days 1 and 2
    s = S.series(db, "m", T0 + 3 * DAY + 200, 4)
    assert [d["bytes"] > 0 for d in s["days"]] == [False, True, True, True, True]    # the day before the first sample is 0
    assert sum(d["bytes"] for d in s["days"]) == 50 * GB


def test_counter_wrap_or_garbage_never_goes_negative_or_huge():
    boot = T0 - 1000
    rows = [row(T0 + 100, boot, 10 * GB), row(T0 + 400, boot, 2 * GB),         # went down with no reboot: re-baseline
            row(T0 + 700, boot, 3 * GB),
            row(T0 + 1000, boot, 3 * GB + 10 ** 17)]                          # an impossible jump: ignored
    assert sum(S.per_day(rows).values()) == 2 * GB + 1 * GB
    assert S.clean({"boot": 5, "bytes_written": -1}, T0) is None
    assert S.clean({"boot": 5, "bytes_written": 2 ** 70}, T0) is None
    assert S.clean({"boot": 5, "bytes_written": True}, T0) is None
    assert S.clean({"boot": 5, "bytes_written": "9"}, T0) is None
    assert S.clean("x", T0) is None
    assert S.clean({"boot": 5, "bytes_written": 9, "lifetime_units": "z"}, T0) == (5, 9, None)


def test_record_keeps_one_sample_per_few_minutes_and_returns_the_new_writes():
    db = sqlite3.connect(":memory:")
    ssd = {"boot": T0 - 100, "bytes_written": 10 * GB}
    assert S.record(db, "m", ssd, T0 + 10) is None                        # first sample: nothing to compare
    assert S.record(db, "m", dict(ssd, bytes_written=11 * GB), T0 + 60) is None   # too soon: not stored
    assert S.record(db, "m", dict(ssd, bytes_written=12 * GB), T0 + 400) == 2 * GB
    assert db.execute("SELECT count(*) FROM ssd_samples").fetchone()[0] == 2


def test_summary_averages_and_lifetime():
    db = sqlite3.connect(":memory:")
    boot = T0 - 100 * DAY
    for i in range(0, 10):
        S.record(db, "m", {"boot": boot, "bytes_written": i * 50 * GB, "lifetime_units": 1_000_000 + i}, T0 + i * DAY + 5)
    now = T0 + 10 * DAY + 60
    s = S.summary(S.series(db, "m", now, 90))
    assert 44.9 <= s["gb_per_day_30"] <= 45.1 and s["gb_per_day_30"] == s["gb_per_day_90"]   # 450 GB over the 10 days seen
    assert s["lifetime_bytes"] == 1_000_009 * 512000
    assert S.summary(None) is None and S.series(db, "nobody", now) is None


# ---- route ----

def test_route_records_from_the_status_post_and_serves_the_series(web):  # noqa: F811
    snap = {"darkbloom": {"state": "idle"}, "ssd": {"bytes_written": 10 * GB, "boot": 1_700_000_000, "disks": 1}}
    assert web("POST", "/v1/status/now", json.dumps(snap).encode(), "mac1-token")[0] == 200
    assert web.db.execute("SELECT machine_id, bytes_written FROM ssd_samples").fetchall() == [("mac1", 10 * GB)]
    bad = {"darkbloom": {"state": "idle"}, "ssd": {"bytes_written": -5, "boot": 1}}
    assert web("POST", "/v1/status/now", json.dumps(bad).encode(), "mac1-token")[0] == 200
    assert web.db.execute("SELECT count(*) FROM ssd_samples").fetchone()[0] == 1
    web.db.execute("UPDATE ssd_samples SET sampled_at = sampled_at - 3600")
    web.db.commit()
    snap["ssd"]["bytes_written"] = 12 * GB
    assert web("POST", "/v1/status/now", json.dumps(snap).encode(), "mac1-token")[0] == 200
    code, _ct, raw = web("GET", "/v1/ssd?days=7")
    out = json.loads(raw)
    assert code == 200
    [m] = out["machines"]
    assert m["machine_id"] == "mac1" and len(m["series"]["days"]) == 8
    assert sum(d["bytes"] for d in m["series"]["days"]) == 2 * GB
    assert json.loads(web("GET", "/v1/ssd?days=oops")[2])["machines"][0]["machine_id"] == "mac1"
    assert json.loads(web("GET", "/v1/status/now")[2])["machines"][0]["ssd"] is not None


def test_a_mac_that_never_sent_a_sample_has_no_series(web):  # noqa: F811
    [m] = json.loads(web("GET", "/v1/ssd")[2])["machines"]
    assert m["series"] is None and m["summary"] is None


def test_page_shows_ssd_writes_per_mac():
    assert "SSD writes" in PA.render_page()
