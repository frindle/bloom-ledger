"""SSD writes over time: the Mac-side disk pick and parsing, the daily delta math, the store, and the GET /v1/ssd route."""
import json
import sqlite3
import sys
from pathlib import Path

import bloom_accounting_page as PA
import bloom_ssd_health as SH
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


SMART_JSON = (HERE / "fixtures" / "smartctl_apple_512gb.json").read_bytes()
SMART_TXT = (HERE / "fixtures" / "smartctl_apple_512gb.txt").read_bytes()
NO_BIN = lambda p: False  # noqa: E731


def fake(smart=None, text=None):
    def run(cmd, timeout=10):
        if cmd[0].endswith("diskutil"):
            return 0, DU
        if cmd[0].endswith("ioreg"):
            return 0, IO
        if cmd[0].endswith("sysctl"):
            return 0, b"{ sec = 1796145722, usec = 1 }"
        if cmd[1] == "-j":
            return (64, smart) if smart is not None else (1, b"")      # 64: Apple's "Error Information Log failed"
        return (64, text) if text is not None else (1, b"")
    return run


def test_smartctl_json_gives_the_health_fields_in_bytes_and_skips_power_on_hours():
    h = C.parse_smart_json(SMART_JSON)
    assert h == {"percentage_used": 3, "available_spare": 100, "available_spare_threshold": 99, "critical_warning": 0,
                 "media_errors": 0, "unsafe_shutdowns": 21, "bytes_written_life": 122460938 * 512000,
                 "bytes_read_life": 183000000 * 512000, "capacity_bytes": None}
    assert abs(h["bytes_written_life"] / 1e12 - 62.7) < 0.05          # the 62.7 TB the drive reports


def test_smartctl_text_gives_the_same_fields_and_ignores_the_error_log_line():
    assert C.parse_smart_text(SMART_TXT) == C.parse_smart_json(SMART_JSON)
    assert C.parse_smart_text(b"nothing here") is None and C.parse_smart_json(b"{}") is None and C.parse_smart_json(b"x") is None


def test_smart_values_out_of_range_are_dropped():
    j = json.loads(SMART_JSON)
    j["nvme_smart_health_information_log"].update(percentage_used=-1, available_spare=900, media_errors="x")
    h = C.parse_smart_json(json.dumps(j))
    assert h["percentage_used"] is None and h["available_spare"] is None and h["media_errors"] is None and h["unsafe_shutdowns"] == 21


def test_smartctl_is_looked_up_in_the_app_bin_first_then_homebrew_then_path():
    have = {"/app/bin/smartctl", "/opt/homebrew/bin/smartctl", "/usr/local/bin/smartctl"}
    assert C.find_smartctl("/app/bin", lambda n: "/p/smartctl", lambda p: p in have) == "/app/bin/smartctl"
    have.discard("/app/bin/smartctl")
    assert C.find_smartctl("/app/bin", lambda n: "/p/smartctl", lambda p: p in have) == "/opt/homebrew/bin/smartctl"
    have.discard("/opt/homebrew/bin/smartctl")
    assert C.find_smartctl("/app/bin", lambda n: "/p/smartctl", lambda p: p in have) == "/usr/local/bin/smartctl"
    assert C.find_smartctl("/app/bin", lambda n: "/p/smartctl", NO_BIN) == "/p/smartctl"
    assert C.find_smartctl("/app/bin", lambda n: None, NO_BIN) is None


def test_sample_without_smartctl_skips_it_quietly():
    got = C.sample(fake(), which=lambda name: None, exists=NO_BIN)
    assert got["bytes_written"] == 31775920128 and got["boot"] == 1796145722 and got["disks"] == 1
    assert got["percentage_used"] is None and got["bytes_written_life"] is None


def test_sample_with_smartctl_json_adds_health_and_falls_back_to_text():
    kw = {"which": lambda name: "/p/smartctl", "exists": NO_BIN}
    assert C.sample(fake(smart=SMART_JSON), **kw)["percentage_used"] == 3
    got = C.sample(fake(smart=b"not json", text=SMART_TXT), **kw)
    assert got["bytes_written_life"] == 122460938 * 512000 and got["unsafe_shutdowns"] == 21
    assert C.sample(fake(smart=b"{}", text=b"junk"), **kw)["percentage_used"] is None


def test_sample_is_none_when_a_tool_is_missing():
    assert C.sample(lambda cmd, timeout=10: (1, b""), which=lambda n: None, exists=NO_BIN) is None


def test_snapshot_carries_the_ssd_part_and_survives_a_failure(tmp_path):
    snap = CL.build(tmp_path, 1_800_000_000.0, lambda cmd: (1, ""), ssd=lambda: {"bytes_written": 5, "boot": 9, "disks": 1})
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
    assert S.clean({"boot": 5, "bytes_written": 9, "percentage_used": "z"}, T0)["percentage_used"] is None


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
        S.record(db, "m", {"boot": boot, "bytes_written": i * 50 * GB, "bytes_written_life": (1_000_000 + i) * 512000}, T0 + i * DAY + 5)
    now = T0 + 10 * DAY + 60
    s = SH.overview(db, "m", now)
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


# ---- health, projection and warnings ----

def life(tb):
    return int(tb * 1e12)


def sample_row(pct, tb, **over):
    d = {"percentage_used": pct, "available_spare": 100, "available_spare_threshold": 99, "critical_warning": 0, "media_errors": 0,
         "unsafe_shutdowns": 3, "bytes_written_life": life(tb), "bytes_read_life": 1}
    d.update(over)
    return d


def test_projection_needs_the_wear_to_move_past_the_first_sample():
    first = sample_row(3, 62.7)
    assert SH.projection((first, sample_row(3, 70.0)), sample_row(3, 70.0), 100 * GB)["state"] == "not enough data"
    assert SH.projection((None, None), None, 100 * GB)["state"] == "not enough data"
    assert SH.projection((first, sample_row(3, 70.0, bytes_written_life=None)), sample_row(3, 70.0), 100 * GB)["state"] == "not enough data"


def test_projection_math_tb_per_percent_and_days_to_100():
    p = SH.projection((sample_row(3, 62.7), sample_row(5, 102.7)), sample_row(5, 102.7), 200 * GB)      # 40 TB for 2 points: 20 TB per 1%
    assert p["state"] == "ok" and p["tb_per_pct"] == 20.0
    assert p["days_to_100"] == int(95 * 20e12 / 200e9) == 9500
    assert SH.projection((sample_row(3, 62.7), sample_row(5, 102.7)), sample_row(5, 102.7), 0)["state"] == "no writes"


def test_each_warning_threshold():
    ok = sample_row(3, 62.7)
    assert SH.warnings(ok, {"days_to_100": None}) == []
    assert SH.warnings(dict(ok, critical_warning=4), None) == ["SSD critical warning flag set"]
    assert "media errors" in SH.warnings(dict(ok, media_errors=2), None)[0]
    assert SH.warnings(dict(ok, available_spare=99), None) and not SH.warnings(dict(ok, available_spare=100), None)   # a full spare never warns
    assert SH.warnings(dict(ok, percentage_used=80), None) and not SH.warnings(dict(ok, percentage_used=79), None)
    assert SH.warnings(ok, {"days_to_100": 1094}) and not SH.warnings(ok, {"days_to_100": 1095})
    assert SH.warnings(None, None) == []


def test_overview_reports_wear_projection_and_warning_for_a_worn_mac():
    db = sqlite3.connect(":memory:")
    boot = T0 - 100 * DAY
    for i in range(12):
        pct = 3 if i < 4 else 4 if i < 8 else 5         # steps at samples 4 and 8: 4 x 3.4 TB between them for 1%
        S.record(db, "m", dict(sample_row(pct, 62.7 + i * 3.4), boot=boot, bytes_written=i * 3400 * GB // 1000 * 1000), T0 + i * DAY + 5)
    o = SH.overview(db, "m", T0 + 12 * DAY + 60)
    assert o["health"]["percentage_used"] == 5 and o["projection"]["state"] == "ok"
    assert o["projection"]["tb_per_pct"] == round(4 * 3.4, 1)
    assert o["gb_per_day_30"] > 0 and o["lifetime_bytes"] == life(62.7 + 11 * 3.4)
    assert o["warnings"] == [w for w in o["warnings"] if "projected" in w] and isinstance(o["warnings"], list)


def test_a_mac_without_health_data_has_no_projection_or_warning():
    db = sqlite3.connect(":memory:")
    S.record(db, "m", {"boot": T0 - 100, "bytes_written": GB}, T0)
    S.record(db, "m", {"boot": T0 - 100, "bytes_written": 2 * GB}, T0 + 600)
    o = SH.overview(db, "m", T0 + 700)
    assert o["health"] is None and o["warnings"] == [] and o["projection"]["state"] == "not enough data"


def test_route_carries_the_health_in_the_summary(web):  # noqa: F811
    snap = {"darkbloom": {"state": "idle"}, "ssd": dict(sample_row(80, 300), boot=1_700_000_000, bytes_written=10 * GB)}
    assert web("POST", "/v1/status/now", json.dumps(snap).encode(), "mac1-token")[0] == 200
    [m] = json.loads(web("GET", "/v1/ssd")[2])["machines"]
    assert m["summary"]["health"]["percentage_used"] == 80 and m["summary"]["warnings"] == ["SSD 80% worn"]


def test_digest_gets_a_line_when_a_warning_is_active():
    import bloom_digest as DG
    day = dict(paid_minutes=60, minutes=1440, gpu_minutes=60, sandbox_minutes=0, wh=1000, earned_micro=0, sandbox_micro=0, tokens=0)
    f = {"day": day, "day_minutes": 1440, "base_days": 0, "base_earned": None, "base_minutes": None}
    fig = {"fleet": f, "machines": [("m", "Studio", f)], "counts": {}, "ssd": {}}
    body, needs = DG.lines(fig)
    assert not needs and len(body) == 2
    fig["ssd"] = {"m": ["SSD 80% worn", "SSD projected 100% worn in 900 days"]}
    body, needs = DG.lines(fig)
    assert needs and body[0] == "Studio: SSD 80% worn; SSD projected 100% worn in 900 days (check AppleCare)"


def test_literal_sql_matches_the_column_lists():
    import re as _re
    import bloom_ssd_store as _S
    assert _S.INSERT_COLS == ("machine_id", "sampled_at", "boot", "bytes_written") + _S.HEALTH + _S.ATTR
    named = tuple(c.strip() for c in _re.search(r"\(([^)]*)\) VALUES", _S._INSERT).group(1).split(","))
    assert named == _S.INSERT_COLS
    assert _S._INSERT.count("?") == len(_S.INSERT_COLS)
    assert set(_S._ADD_ATTR) == set(_S.ATTR)
    for col, sql in _S._ADD_ATTR.items():
        assert sql.split()[-2] == col and sql.split()[-1] == ("TEXT" if col == "top_writers" else "INTEGER")
