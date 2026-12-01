"""Frozen test: yesterday's figures as digest lines. Days are cut in the digest's local zone, earnings show only as a
share of the 7-day average, a Mac that stopped logging asks for the operator, every line passes the receiver's privacy
rule, and each pass is posted once."""
import datetime as dt
import json
import threading
import urllib.error
from zoneinfo import ZoneInfo

import bloom_accounting_index as A
import bloom_digest as DG
import bloom_ingest as I
import bloom_machine_profiles as MPR

TZ = "America/Los_Angeles"
DAY = "2026-11-29"
ENV = {"BLOOM_DIGEST_URL": "http://queue.test:8484", "BLOOM_DIGEST_TOKEN": "t", "BLOOM_DIGEST_TZ": TZ}
NOW = 1796000000


def midnight(day):
    return int(dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), ZoneInfo(TZ)).timestamp())


def minutes(db, mid, day, count, gpu=(0, 0), sandbox=(0, 0)):
    t0 = midnight(day)
    db.executemany("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work,"
                   " tokens_delta, sandbox_jobs) VALUES (?,?,?,?,?,?,?,?,?)",
                   [(mid, t0 + 60 * i, 2.5, 60, 1, "serving", 0, 5 if gpu[0] <= i < gpu[1] else 0,
                     1 if sandbox[0] <= i < sandbox[1] else 0) for i in range(count)])


def earn(db, lid, ts, micro, owner, kind=None, tokens=50):
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine, owner_machine)"
               " VALUES (?,?,?,?,?,?,?)", (lid, ts, micro, kind, 0 if kind == "sandbox" else tokens, "m2", owner))


def ledger(tmp_path, tokens=50):
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    for back in range(8):
        day = (dt.date.fromisoformat(DAY) - dt.timedelta(days=back)).isoformat()
        minutes(db, "m1", day, 1440, gpu=(0, 600), sandbox=(600, 900))
        minutes(db, "m2", day, 120 if back == 0 else 1440, gpu=(0, 60))
        t0 = midnight(day)
        for j in range(10):   # the last request lands 30 s before local midnight, which is the next UTC day
            earn(db, "g%d-%d" % (back, j), t0 + 86370 if j == 9 else t0 + 3600 * (j + 1), 100_000, "m1", tokens=tokens)
        if back == 0:
            earn(db, "s1", t0 + 40000, 250_000, "m1", kind="sandbox")
            earn(db, "s2", t0 + 50000, 250_000, "m1", kind="sandbox")
    earn(db, "late", midnight(DAY) + 86400 + 1800, 900_000, "m1")   # today: not in yesterday's figures
    MPR.upsert_profile(db, "m1", {"display_name": "Alpha"}, NOW)
    MPR.upsert_profile(db, "m3", {"display_name": "Gone"}, NOW)
    MPR.deactivate_profile(db, "m3", NOW)
    db.commit()
    return db


def test_lines_for_the_local_day(tmp_path):
    body, needs = DG.lines(DG.figures(ledger(tmp_path), TZ, DAY))
    assert needs is True
    assert body == [
        "m2 logged only 2 h (usually 24 h): check it is on and uploading",
        "All Macs: 16 paid h of 26 h logged (GPU 11, Sandbox 5), 3.9 kWh, earnings 150% of 7-day avg (Sandbox 33% of it)",
        "Alpha: 24 h logged, 15 paid (GPU 10, Sandbox 5), 10 requests, 500 tokens, 2 Sandbox runs, 3.6 kWh,"
        " earnings 150% of 7-day avg",
        "m2: 2 h logged, 1 paid (GPU 1, Sandbox 0), 0 requests, 0 tokens, 0 Sandbox runs, 0.3 kWh",
    ]


def test_a_mac_that_logged_but_did_no_paid_work_needs_you(tmp_path):
    db = ledger(tmp_path)
    db.execute("UPDATE power_minutes SET tokens_delta = 0, sandbox_jobs = 0 WHERE machine_id = 'm1' AND ts >= ?",
               (midnight(DAY),))
    body, needs = DG.lines(DG.figures(db, TZ, DAY))
    assert needs and body[0] == "Alpha logged 24 h but did no paid work: check Darkbloom is serving"


def test_every_line_passes_the_privacy_rule(tmp_path):
    db = ledger(tmp_path, tokens=1_234_567)
    body, _ = DG.lines(DG.figures(db, TZ, DAY))
    assert "12.3M tokens" in body[2]
    assert not any(DG.PRIVATE_RE.search(ln) for ln in body)
    MPR.upsert_profile(db, "m1", {"display_name": "ops@example"}, NOW)
    body, _ = DG.lines(DG.figures(db, TZ, DAY))
    assert not any("ops@" in ln for ln in body) and len(body) == 3   # a line the receiver would refuse is left out


def test_counts_and_hours_stay_short():
    assert [DG.compact(n) for n in (0, 950, 9999, 12345, 999_999, 4_500_000, 2_000_000_000)] == \
        ["0", "950", "9999", "12.3k", "1000k", "4.5M", "2B"]
    assert [DG.hours(m) for m in (0, 90, 1440, 1439)] == ["0", "1.5", "24", "24"]


def test_passes_are_due_once_each():
    zone = ZoneInfo(TZ)

    def at(h, m, day="2026-11-30"):
        return dt.datetime.combine(dt.date.fromisoformat(day), dt.time(h, m), zone)
    assert DG.due({}, at(0, 10)) is None
    assert DG.due({}, at(0, 25)) == (DAY, 0)
    assert DG.due({"day": DAY, "pass": 0}, at(3, 0)) is None
    assert DG.due({"day": DAY, "pass": 0}, at(4, 45)) == (DAY, 1)
    assert DG.due({"day": DAY, "pass": 1}, at(23, 0)) is None
    assert DG.due({}, at(10, 0)) == (DAY, 1)                       # started late: only the latest pass
    assert DG.due({"day": DAY, "pass": 1}, at(0, 30, "2026-12-01")) == ("2026-11-30", 0)


class Reply:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_run_posts_each_pass_once_and_retries_a_failure(tmp_path):
    db = ledger(tmp_path)
    state = tmp_path / "digest-lines.json"
    sent = []

    def ok(req, timeout):
        sent.append((req.full_url, req.get_header("Authorization"), json.loads(req.data)))
        return Reply()

    def down(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 503, "unavailable", {}, None)
    at = dt.datetime(2026, 11, 30, 8, 25, tzinfo=dt.timezone.utc)      # 00:25 local
    assert DG.run(db, state, at, threading.Lock(), env=ENV, opener=down)["status"] == 503
    assert not state.exists()
    res = DG.run(db, state, at, threading.Lock(), env=ENV, opener=ok)
    assert res == {"day": DAY, "pass": 0, "status": 200, "lines": 4, "needs_you": True}
    url, auth, body = sent[0]
    assert url == "http://queue.test:8484/api/digest-lines" and auth == "Bearer t"
    assert body["app"] == "bloom" and body["day"] == DAY and body["needs_you"] is True and len(body["lines"]) == 4
    assert DG.run(db, state, at, threading.Lock(), env=ENV, opener=ok) is None
    assert DG.run(db, state, at + dt.timedelta(hours=4, minutes=20), threading.Lock(), env=ENV, opener=ok)["pass"] == 1
    assert len(sent) == 2
    assert DG.health(state, ENV) == {"state": "ok", "detail": "on (%s days); last sent %s, pass 2 of 2" % (TZ, DAY)}


def test_off_until_configured(tmp_path):
    db = ledger(tmp_path)
    at = dt.datetime(2026, 11, 30, 8, 25, tzinfo=dt.timezone.utc)
    assert DG.config({}) is None and DG.health(tmp_path / "s.json", {}) is None
    assert DG.run(db, tmp_path / "s.json", at, threading.Lock(), env={}) is None
    env = {"BLOOM_DIGEST_URL": "queue.test/api/digest-lines", "BLOOM_DIGEST_TOKEN_FILE": str(tmp_path / "none"),
           "BLOOM_DIGEST_TZ": "Not/AZone"}
    assert DG.config(env)["missing"] == ["url (must start with http:// or https://)", "token",
                                         "tz (BLOOM_DIGEST_TZ is not a time zone)"]
    assert DG.run(db, tmp_path / "s.json", at, threading.Lock(), env=env) is None
    assert DG.health(tmp_path / "s.json", env)["state"] == "error"
    (tmp_path / "tok").write_text("from-file\n")
    cfg = DG.config({"BLOOM_DIGEST_URL": "http://q.test/", "BLOOM_DIGEST_TOKEN_FILE": str(tmp_path / "tok")})
    assert cfg["token"] == "from-file" and cfg["url"] == "http://q.test/api/digest-lines" and not cfg["missing"]
