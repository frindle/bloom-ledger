"""SSD push alerts: far too much written in a rolling 24 h (something writing nonstop), and the drive's own health flags."""
import sqlite3

import bloom_alerts as AL
import bloom_ingest as I
import bloom_machine_profiles as MPR
import bloom_pushover as PO
import bloom_ssd_health as SH
import bloom_ssd_store as S

DAY = 86400
HOUR = 3600
GB = 10 ** 9
NOW = 1_800_000_000 // DAY * DAY + 13 * HOUR
BOOT = NOW - 40 * DAY


def health(**over):
    d = {"percentage_used": 3, "available_spare": 100, "available_spare_threshold": 99, "critical_warning": 0, "media_errors": 0}
    d.update(over)
    return d


def steady(db, mid, gb_per_hour, hours=26, end=NOW, start_gb=1000, every_s=600, boot=BOOT, **h):
    """Samples every `every_s` seconds for `hours` up to `end`, writing `gb_per_hour`; returns the last counter."""
    n = hours * HOUR // every_s
    w = start_gb * GB
    for i in range(n + 1):
        t = end - (n - i) * every_s
        S.record(db, mid, dict(health(**h), boot=boot, bytes_written=int(w)), t)
        w += gb_per_hour * GB * every_s / HOUR
    return w


def writes(db, env="200"):
    """Write alerts at a 200 GB limit unless another is given (the default limit is tested on its own)."""
    return [a for a in SH.alerts(db, NOW, env) if a["alert"] == "ssd-writes-high"]


def test_under_the_limit_is_quiet_and_over_it_alerts():
    db = sqlite3.connect(":memory:")
    steady(db, "calm", 8)        # 192 GB in 24 h
    steady(db, "busy", 10)       # 240 GB in 24 h
    got = writes(db)
    assert [a["machine_id"] for a in got] == ["busy"]
    a = got[0]
    assert a["level"] == "high" and a["limit_gb"] == 200
    assert 239 <= a["gb_24h"] <= 241 and 9.9 <= a["gb_1h"] <= 10.1
    assert "240 GB in the last 24 h (alert above 200 GB)" in a["text"] and "10 GB of it in the last hour" in a["text"]


def test_a_fast_runaway_alerts_within_the_hour_after_a_quiet_day():
    db = sqlite3.connect(":memory:")
    w = steady(db, "m", 1, hours=23, end=NOW - HOUR)          # 23 GB over the day before
    for i in range(1, 7):                                     # then 210 GB in one hour (about 58 MB/s)
        S.record(db, "m", dict(health(), boot=BOOT, bytes_written=int(w + 35 * GB * i)), NOW - HOUR + i * 600)
    a = writes(db)
    assert len(a) == 1 and a[0]["gb_1h"] >= 209
    assert not writes(db, "300")                              # a higher limit: not yet


def test_a_piece_straddling_the_window_start_counts_in_proportion():
    db = sqlite3.connect(":memory:")
    S.record(db, "m", {"boot": BOOT, "bytes_written": 0}, NOW - 25 * HOUR)
    S.record(db, "m", {"boot": BOOT, "bytes_written": 400 * GB}, NOW - 23 * HOUR)   # half of this piece is inside the 24 h
    assert SH.written_between(db, "m", NOW - DAY, NOW) == 200 * GB
    assert not writes(db)                                     # exactly the limit is not over it
    S.record(db, "m", {"boot": BOOT, "bytes_written": 402 * GB}, NOW - 22 * HOUR)
    assert len(writes(db)) == 1


def test_a_reboot_is_not_a_spike_and_a_silent_mac_has_no_write_alert():
    db = sqlite3.connect(":memory:")
    steady(db, "m", 2, hours=12, end=NOW - 12 * HOUR, start_gb=90000)   # a counter at 90 TB from a long uptime
    steady(db, "m", 2, hours=11, end=NOW, start_gb=1, boot=NOW - 11 * HOUR - 300)
    assert SH.written_between(db, "m", NOW - DAY, NOW) < 60 * GB and not writes(db)
    db2 = sqlite3.connect(":memory:")
    steady(db2, "gone", 50, hours=10, end=NOW - 30 * HOUR)    # wrote a lot, but nothing in the last 24 h
    assert SH.written_between(db2, "gone", NOW - DAY, NOW) is None and not writes(db2)


def test_very_high_past_three_times_the_limit_is_a_new_key():
    db = sqlite3.connect(":memory:")
    steady(db, "m", 30)          # 720 GB in 24 h
    a = writes(db)[0]
    assert a["level"] == "very-high"
    b = writes(db, "250")[0]
    assert b["level"] == "high" and AL.alert_key(a) != AL.alert_key(b)


def test_the_default_limit_misses_a_busy_day_but_catches_a_runaway_within_hours():
    db = sqlite3.connect(":memory:")
    steady(db, "busy", 18)                   # 432 GB in 24 h, about the busiest real day seen after the cache tuning
    steady(db, "runaway", 75, hours=7)       # 1.8 TB a day pace, 525 GB after 7 h
    got = [a for a in SH.alerts(db, NOW) if a["alert"] == "ssd-writes-high"]
    assert [(a["machine_id"], a["limit_gb"], a["level"]) for a in got] == [("runaway", 500, "high")]


def test_limits_from_the_env_default_and_per_mac():
    assert SH.alert_limits("") == (500, {})
    assert SH.alert_limits("250") == (250, {})
    assert SH.alert_limits("250, m1=400 ,m2=300") == (250, {"m1": 400, "m2": 300})
    assert SH.alert_limits("m1=400") == (500, {"m1": 400})
    for bad in ("abc", "0", "-5", "nan", "inf", "=5", "m1=0", "m1=x", "m1=-1"):
        assert SH.alert_limits(bad) == (500, {}), bad
    db = sqlite3.connect(":memory:")
    steady(db, "a", 10)
    steady(db, "b", 10)
    assert [x["machine_id"] for x in writes(db, "250,b=100")] == ["b"]


def test_the_env_var_is_read_when_no_value_is_passed(monkeypatch):
    db = sqlite3.connect(":memory:")
    steady(db, "m", 25)          # 600 GB in 24 h
    monkeypatch.setenv("BLOOM_SSD_ALERT_GB", "700")
    assert not [a for a in SH.alerts(db, NOW) if a["alert"] == "ssd-writes-high"]
    monkeypatch.delenv("BLOOM_SSD_ALERT_GB")
    assert [a for a in SH.alerts(db, NOW) if a["alert"] == "ssd-writes-high"]


def test_health_alert_from_the_drives_own_flags_only():
    db = sqlite3.connect(":memory:")
    steady(db, "ok", 1, hours=2)
    steady(db, "bad", 1, hours=2, media_errors=3, percentage_used=81)
    steady(db, "spare", 1, hours=2, available_spare=12, available_spare_threshold=10)
    got = {a["machine_id"]: a for a in SH.alerts(db, NOW) if a["alert"] == "ssd-health"}
    assert set(got) == {"bad", "spare"}
    assert got["bad"]["level"] == "media,worn" and got["bad"]["text"] == "SSD media errors: 3; SSD 81% worn. Check AppleCare."
    assert got["spare"]["level"] == "spare"


def test_no_health_alert_from_a_stale_reading_or_a_projection():
    db = sqlite3.connect(":memory:")
    steady(db, "old", 1, hours=2, end=NOW - 8 * DAY, critical_warning=1)
    steady(db, "fresh", 1, hours=2, end=NOW - 6 * DAY, critical_warning=1)
    assert [a["machine_id"] for a in SH.alerts(db, NOW) if a["alert"] == "ssd-health"] == ["fresh"]
    assert SH.hard_warnings(health()) == [] and SH.warnings(health(), {"days_to_100": 10})   # projection: page only


def test_evaluate_alerts_names_the_mac_and_pushes_once(tmp_path):
    db = I.open_db(tmp_path / "i.sqlite")
    MPR.upsert_profile(db, "m1", {"display_name": "Alpha"}, NOW)
    steady(db, "m1", 24)
    steady(db, "m2", 1, hours=2, critical_warning=1)
    got = [a for a in AL.evaluate_alerts(db, NOW) if a["alert"].startswith("ssd-")]
    assert [(a["alert"], a["name"]) for a in got] == [("ssd-writes-high", "Alpha"), ("ssd-health", "m2")]
    assert got[0]["text"].startswith("Alpha: SSD wrote 576 GB") and got[1]["text"].startswith("m2: SSD critical warning")
    PO.save(tmp_path, "T" * 30, "U" * 30)
    sent = []
    send = lambda t, u, title, body, *a: sent.append((title, body))   # noqa: E731
    assert PO.push_new_alerts(tmp_path, [], got, sender=send, now=NOW) == 2
    assert sent[0][0] == "ssd-health m2" and sent[1][0] == "ssd-writes-high Alpha"
    keys = [AL.alert_key(a) for a in got]
    assert PO.push_new_alerts(tmp_path, keys, got, sender=send, now=NOW + 300) == 0


def test_dashboard_shows_the_text():
    from pathlib import Path
    html = (Path(__file__).resolve().parent / "dashboard.html").read_text()
    assert 'a.alert === "ssd-writes-high" || a.alert === "ssd-health") return a.text' in html
