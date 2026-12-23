"""Frozen test: the optional Influx copy. History is copied once, changes are sent again, a payment that moves to
another Mac is never counted twice, and status points wait while Influx is down."""
import hashlib
import json
import threading

import bloom_accounting_index as A
import bloom_influx as F
import bloom_ingest as I
import bloom_now_store as NOW
from server_fixture import web  # noqa: F401

NOW_TS = 1793300000.0
ENV = {"BLOOM_INFLUX_URL": "http://influx.test:8086", "BLOOM_INFLUX_ORG": "o", "BLOOM_INFLUX_BUCKET": "b",
       "BLOOM_INFLUX_TOKEN": "t"}
HDR = ",".join(A.LEGACY_POWER_COLUMNS)


def put(db, root, machine, path, payload):
    body = json.dumps({"path": path, "offset": 0, "bytes": len(payload)}, sort_keys=True).encode() + b"\n" + payload.encode()
    sha = hashlib.sha256(body).hexdigest()
    I.store_object(root, machine, "log", sha, body)
    I.index_object(db, machine, "log", sha, len(body), NOW_TS)


def power(minutes):
    return HDR + "\n" + "".join("2026-10-20T12:%02d:00Z,60,60,1,150,200,2.5,1,serving,0.5,1,10,m,0,50,0,,\n" % m
                                for m in minutes)


def earning(i, minute, micro):
    return json.dumps({"_id": "L%d" % i, "created_at": "2026-10-20T%02d:%02d:00Z" % (12 + minute // 60, minute % 60),
                       "amount_micro_usd": micro, "job_id": "j%d" % i}) + "\n"


def ledger(tmp_path):
    root = tmp_path / "data"
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    put(db, root, "m1", "power/power-log-2026-10.csv", power(range(0, 5)))
    put(db, root, "m2", "power/power-log-2026-10.csv", power(range(0, 3)))
    put(db, root, "m1", "earnings-archive/earnings-2026-10.jsonl", earning(1, 2, 700) + earning(2, 70, 300))
    return db, root


def parse(ln):
    head, rest = ln.split(" ", 1)
    fields_s, ts = rest.rsplit(" ", 1)
    meas, *tags = head.split(",")
    fields, cur, quoted = {}, "", False
    for ch in fields_s + ",":
        if ch == '"':
            quoted = not quoted
        if ch == "," and not quoted:
            k, v = cur.split("=", 1)
            fields[k] = v.strip('"') if v.startswith('"') else (int(v[:-1]) if v.endswith("i") else
                                                                ({"true": True, "false": False}.get(v, None) if v in ("true", "false") else float(v)))
            cur = ""
        else:
            cur += ch
    return (meas, tuple(sorted(t.split("=", 1) for t in tags)) and tuple(tuple(t.split("=", 1)) for t in sorted(tags)),
            int(ts)), fields


class FakeInflux:
    """Keeps points the way Influx does: one per (measurement, tags, time), a later write replaces it."""

    def __init__(self, fail=False, on_write=None):
        self.points, self.fail, self.on_write, self.writes, self.deletes, self.lines = {}, fail, on_write, 0, [], []

    def write(self, lines):
        if self.fail:
            raise F.InfluxError("URLError: connection refused")
        self.writes += 1
        if self.on_write:
            hook, self.on_write = self.on_write, None
            hook()
        for ln in lines:
            self.lines.append(ln)
            key, fields = parse(ln)
            self.points[key] = fields

    def delete(self, measurement, start, stop):
        if self.fail:
            raise F.InfluxError("URLError: connection refused")
        self.deletes.append((measurement, start, stop))
        for k in [k for k in self.points if k[0] == measurement and start <= k[2] <= stop]:
            del self.points[k]

    def of(self, measurement):
        return {k: v for k, v in self.points.items() if k[0] == measurement}

    def earned_by_machine(self):
        out = {}
        for (_, tags, _), f in self.of("bloom_earned").items():
            m = dict(tags)["machine"]
            out[m] = out.get(m, 0) + f["micro_usd"]
        return out


def test_line_protocol_escapes_and_skips_empty_values():
    ln = F.line("m", {"machine": "a b,c", "empty": ""}, {"s": 'x"y', "n": (3, "i"), "f": 1.5, "b": True, "gone": None,
                                                           "bad": float("nan")}, 10)
    assert ln == 'm,machine=a\\ b\\,c b=true,f=1.5,n=3i,s="x\\"y" 10'
    assert F.line("m", {"machine": "x"}, {"gone": None}, 10) is None


def test_off_without_a_url(tmp_path):
    db, _ = ledger(tmp_path)
    assert F.config({}) is None and F.marker(db, {}) is None
    assert F.flush(db, threading.Lock(), env={}) is None
    assert F.queue_status(db, "m1", NOW_TS, env={}) is False


def test_missing_settings_are_named(tmp_path):
    db, _ = ledger(tmp_path)
    res = F.flush(db, threading.Lock(), env={"BLOOM_INFLUX_URL": "http://influx.test:8086",
                                             "BLOOM_INFLUX_TOKEN_FILE": str(tmp_path / "none")}, client=FakeInflux())
    assert res["state"] == "not_configured" and "org" in res["error"] and "bucket" in res["error"] and "token" in res["error"]


def test_first_run_copies_all_history_once(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)                       # indexed before the copy was switched on: the seed covers it
    fake = FakeInflux()
    res = F.flush(db, threading.Lock(), now=NOW_TS, client=fake, env=ENV)
    assert res["state"] == "ok" and not res["more"]
    pw = fake.of("bloom_power")
    assert len(pw) == 8
    assert {dict(k[1])["machine"] for k in pw} == {"m1", "m2"}
    assert all(f["state"] == "serving" and "watts" in f for f in pw.values())
    assert fake.earned_by_machine() == {"m1": 1000}
    assert len(fake.of("bloom_earned")) == 2   # two UTC hours
    again = F.flush(db, threading.Lock(), now=NOW_TS + 60, client=fake, env=ENV)
    assert again["sent"] == 0


def test_index_marks_what_changed(tmp_path):
    db, root = ledger(tmp_path)
    put(db, root, "m3", "power/sandbox-jobs-2026-10.csv", "ts_utc,sandbox_jobs\n2026-10-20T13:07:00Z,3\n")
    A.index_new(db, root, lock=threading.Lock(), turn_s=0, on_change=F.marker(db, ENV))
    rows = {(w, m) for w, m in db.execute("SELECT what, machine_id FROM influx_dirty")}
    assert rows == {("power", "m1"), ("power", "m2"), ("power", "m3"), ("earned", "")}


def test_a_payment_moved_to_another_mac_is_not_counted_twice(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    fake, lock = FakeInflux(), threading.Lock()
    F.flush(db, lock, now=NOW_TS, client=fake, env=ENV)
    ts = db.execute("SELECT ts FROM earnings WHERE ledger_id = 'L2'").fetchone()[0]
    db.execute("UPDATE earnings SET owner_machine = 'm2' WHERE ledger_id = 'L2'")
    F.mark(db, "earned", "", ts, ts)
    F.flush(db, lock, now=NOW_TS + 60, client=fake, env=ENV)
    assert fake.earned_by_machine() == {"m1": 700, "m2": 300}


def test_a_change_during_a_send_is_sent_too(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    late = int(db.execute("SELECT MAX(ts) FROM power_minutes WHERE machine_id = 'm1'").fetchone()[0]) - 60

    def arrives():   # the indexer updates a minute inside the piece being sent
        db.execute("UPDATE power_minutes SET sandbox_jobs = 4 WHERE machine_id = 'm1' AND ts = ?", (late,))
        F.mark(db, "power", "m1", late, late)
    fake = FakeInflux()
    F.seed(db, NOW_TS)
    first = db.execute("SELECT what, machine_id FROM influx_dirty ORDER BY id LIMIT 1").fetchone()
    assert first == ("power", "m1")
    fake.on_write = arrives
    F.flush(db, threading.Lock(), now=NOW_TS, client=fake, env=ENV)
    got = [f for k, f in fake.of("bloom_power").items() if dict(k[1])["machine"] == "m1" and k[2] == late]
    assert got[0]["sandbox_jobs"] == 4
    assert db.execute("SELECT COUNT(*) FROM influx_dirty").fetchone()[0] == 0


def test_status_points_wait_while_influx_is_down(tmp_path):
    db, _ = ledger(tmp_path)
    snap = {"v": 1, "sent_at": "2026-10-20T12:00:00Z",
            "darkbloom": {"state": "serving", "serving": ["model-a"], "warm_models": ["model-a"], "inference_active": True,
                          "models": [{"model": "model-a", "state": "ready", "running": 2, "waiting": 1}]},
            "memory": {"total_gb": 512, "free_for_load_gb": 100.5}, "sampler": {"watts": 180, "sandbox_jobs": 1}}
    assert NOW.post(db, "m1", json.dumps(snap).encode(), NOW_TS)[0] == 200
    assert F.queue_status(db, "m1", int(NOW_TS), env=ENV)
    lock = threading.Lock()
    down = F.flush(db, lock, now=NOW_TS, client=FakeInflux(fail=True), env=ENV)
    assert down["state"] == "error" and "refused" in down["error"]
    assert db.execute("SELECT COUNT(*) FROM influx_outbox").fetchone()[0] == 1
    assert F.health(db, NOW_TS, env=ENV)["state"] == "error"
    fake = FakeInflux()
    assert F.flush(db, lock, now=NOW_TS + 60, client=fake, env=ENV)["state"] == "ok"
    st = list(fake.of("bloom_status").values())
    assert st == [{"state": "serving", "serving": "model-a", "warm": "model-a", "inference_active": True, "running": 2,
                   "waiting": 1, "mem_total_gb": 512.0, "free_for_load_gb": 100.5, "watts": 180.0, "sandbox_jobs": 1,
                   "driver": "unknown"}]
    assert db.execute("SELECT COUNT(*) FROM influx_outbox").fetchone()[0] == 0
    assert F.health(db, NOW_TS + 120, env=ENV)["state"] == "ok"


def test_status_driver():
    on, off = {"enabled": True, "paused": False}, {"enabled": True, "paused": True}
    for snap, want in (({"host": {"bloomgauge_auto": True}, "darkbloom": {"autopilot": on}}, "autopilot"),
                       ({"settings": {"provider": {"backend.model_autopilot.enabled": True}}}, "autopilot"),
                       ({"host": {"bloomgauge_auto": True}, "darkbloom": {"autopilot": off}}, "bloomgauge"),
                       ({"host": {"bloomgauge_auto": False}, "darkbloom": {"autopilot": {"enabled": False}}}, "manual"),
                       ({"host": {"bloomgauge_auto": True}, "settings": {"provider": {
                           "backend.model_autopilot.enabled": True, "backend.model_autopilot.paused": True}}}, "bloomgauge"),
                       ({"host": {"bloomgauge_auto": None}, "darkbloom": {"autopilot": {"enabled": False}}}, "unknown"),
                       ({"host": {"bloomgauge_auto": False}}, "manual"), ({}, "unknown")):
        assert "driver=%s" % want in F.status_line("m1", snap, 1).replace('"', "")


def test_out_of_time_leaves_the_rest_for_the_next_pass(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    fake, lock = FakeInflux(), threading.Lock()
    res = F.flush(db, lock, now=NOW_TS, client=fake, env=ENV, budget_s=-1)
    assert res["more"] and res["sent"] == 0
    assert F.flush(db, lock, now=NOW_TS, client=fake, env=ENV)["more"] is False
    assert len(fake.of("bloom_power")) == 8


def ssd_row(db, machine, t, written, **health):
    import bloom_ssd_store as S
    S.ensure(db)
    cols = ("machine_id", "sampled_at", "boot", "bytes_written") + tuple(health)
    db.execute("INSERT OR REPLACE INTO ssd_samples (%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))),
               (machine, t, 1793000000, written) + tuple(health.values()))
    db.commit()


def test_ssd_samples_are_sent_once_and_null_health_is_left_out(tmp_path):
    db, _ = ledger(tmp_path)
    ssd_row(db, "m1", NOW_TS, 5000, percentage_used=3, available_spare=100, capacity_bytes=1000000)
    fake, lock = FakeInflux(), threading.Lock()
    assert F.flush(db, lock, now=NOW_TS, client=fake, env=ENV)["state"] == "ok"
    pts = fake.of("bloom_ssd")
    assert list(pts.values()) == [{"boot": 1793000000, "bytes_written": 5000, "percentage_used": 3,
                                   "available_spare": 100, "capacity_bytes": 1000000}]
    assert list(pts)[0][2] == int(NOW_TS)
    (raw,) = [ln for ln in fake.lines if ln.startswith("bloom_ssd")]   # counters go out as Influx integers, not floats
    assert "bytes_written=5000i" in raw and "boot=1793000000i" in raw
    w = fake.writes
    assert F.flush(db, lock, now=NOW_TS + 60, client=fake, env=ENV)["sent"] == 0 and fake.writes == w
    ssd_row(db, "m1", NOW_TS + 300, 9000, percentage_used=3)       # a new row: only it is sent
    F.mark(db, "ssd", "m1", NOW_TS + 300, NOW_TS + 300)
    assert F.flush(db, lock, now=NOW_TS + 400, client=fake, env=ENV)["sent"] == 1
    assert len(fake.of("bloom_ssd")) == 2


def test_ssd_machine_tag_uses_the_profile_name(tmp_path):
    import bloom_machine_profiles as MPR
    db, _ = ledger(tmp_path)
    ssd_row(db, "m1", NOW_TS, 5000)
    ssd_row(db, "m2", NOW_TS, 7000)
    fake = FakeInflux()
    F.flush(db, threading.Lock(), now=NOW_TS, client=fake, env=ENV)
    expect = {MPR.names(db).get("m1", "m1"), MPR.names(db).get("m2", "m2")}
    assert {dict(k[1])["machine"] for k in fake.of("bloom_ssd")} == expect
    assert F.tag_name(db, "m1") in expect


def test_ssd_history_before_the_watermark_is_not_resent_and_old_copies_backfill(tmp_path):
    db, _ = ledger(tmp_path)
    for i in range(3):
        ssd_row(db, "m1", NOW_TS + i * 300, 1000 * (i + 1))
    fake, lock = FakeInflux(), threading.Lock()
    F.flush(db, lock, now=NOW_TS, client=fake, env=ENV)
    assert len(fake.of("bloom_ssd")) == 3
    F.mark(db, "ssd", "m1", NOW_TS + 600, NOW_TS + 600)             # only the newest row changed
    w = fake.writes
    assert F.flush(db, lock, now=NOW_TS + 700, client=fake, env=ENV)["sent"] == 1 and fake.writes == w + 1
    # a copy that was seeded before bloom_ssd existed gets the SSD history once
    db.execute("DELETE FROM influx_state WHERE k = 'seeded_ssd'")
    db.commit()
    fake2 = FakeInflux()
    F.flush(db, lock, now=NOW_TS + 800, client=fake2, env=ENV)
    assert len(fake2.of("bloom_ssd")) == 3
    F.flush(db, lock, now=NOW_TS + 900, client=fake2, env=ENV)
    assert fake2.writes == 1


def test_ssd_backfill_is_chunked_like_power(tmp_path, monkeypatch):
    db, _ = ledger(tmp_path)
    monkeypatch.setattr(F, "POWER_CHUNK_S", 600)
    for i in range(6):
        ssd_row(db, "m1", NOW_TS + i * 300, 1000 * (i + 1))
    fake, lock = FakeInflux(), threading.Lock()
    assert F.flush(db, lock, now=NOW_TS, client=fake, env=ENV, budget_s=-1)["more"]
    assert fake.writes == 0
    assert F.flush(db, lock, now=NOW_TS, client=fake, env=ENV)["more"] is False
    assert len(fake.of("bloom_ssd")) == 6 and fake.writes == 3      # two samples per 600 s piece


# ---- the live status post marks a stored SSD sample for the copy

def _status_with_ssd(written):
    return json.dumps({"darkbloom": {"state": "idle", "serving": [], "models": [], "slots": []}, "memory": {"total_gb": 96},
                       "ssd": {"bytes_written": written, "boot": 1793000000, "percentage_used": 3}}).encode()


def _ssd_dirty(db):
    F.ensure(db)
    return db.execute("SELECT lo, hi, gen FROM influx_dirty WHERE what = 'ssd' AND machine_id = 'mac1'").fetchone()


def _influx_env(monkeypatch, on):
    for k, v in ENV.items():
        if on:
            monkeypatch.setenv(k, v)
        else:
            monkeypatch.delenv(k, raising=False)


def test_status_post_with_an_ssd_part_marks_the_sample_when_influx_is_on(web, monkeypatch):  # noqa: F811
    import bloom_ssd_store as S
    _influx_env(monkeypatch, True)
    assert web("POST", "/v1/status/now", _status_with_ssd(5000), "mac1-token")[0] == 200
    (t,) = web.db.execute("SELECT sampled_at FROM ssd_samples WHERE machine_id = 'mac1'").fetchone()
    lo, hi, gen = _ssd_dirty(web.db)
    assert lo == hi == int(t)
    # a second post inside MIN_GAP_S stores no sample, so the mark does not move
    assert web("POST", "/v1/status/now", _status_with_ssd(9000), "mac1-token")[0] == 200
    assert web.db.execute("SELECT COUNT(*) FROM ssd_samples WHERE machine_id = 'mac1'").fetchone()[0] == 1
    assert _ssd_dirty(web.db) == (lo, hi, gen)
    assert S.MIN_GAP_S > 1


def test_status_post_with_an_ssd_part_stores_it_but_marks_nothing_when_influx_is_off(web, monkeypatch):  # noqa: F811
    _influx_env(monkeypatch, False)
    assert web("POST", "/v1/status/now", _status_with_ssd(5000), "mac1-token")[0] == 200
    assert web.db.execute("SELECT COUNT(*) FROM ssd_samples WHERE machine_id = 'mac1'").fetchone()[0] == 1
    assert _ssd_dirty(web.db) is None
