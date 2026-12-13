"""The polled GET answers: built on a read snapshot (never under DB_LOCK), kept 10 s, dropped by the writes that change them."""
import json
import threading
import time
import types

import pytest

import bloom_alerts as AL
import bloom_accounting_live as LV
import bloom_earnings_machines as EM
import bloom_earnings_series as ES
import bloom_now_store as NOW
import bloom_shadow as SH
import server as SV
from lock_probe import ProbeLock
from server_fixture import web  # noqa: F401

PATHS = ("/v1/status/now", "/v1/alerts", "/v1/fleet/shadow", "/v1/live", "/v1/earnings/series", "/v1/earnings/machines")
STATUS = json.dumps({"darkbloom": {"state": "serving"}, "trace": [[100, 0.4, 0]]}).encode()
T = 1_800_000_000.0


@pytest.fixture
def fixed_time(monkeypatch):
    fake = types.SimpleNamespace(**{k: getattr(time, k) for k in ("strftime", "gmtime", "monotonic", "sleep")}, time=lambda: T)
    monkeypatch.setattr(SV, "time", fake)


def seed(web):  # noqa: F811
    web("POST", "/v1/status/now", STATUS, "mac1-token")
    web.db.execute("INSERT INTO objects (machine_id, kind, sha256, bytes, received_at, day) VALUES ('mac1', 'archive-run', 'ab', 1, ?, '2027-01-01')", (T - 100,))
    web.db.commit()


def test_every_endpoint_gives_the_same_bytes_with_and_without_the_cache(web, fixed_time):  # noqa: F811
    seed(web)
    cache = web.srv.resp_cache
    cache.TTL = 0.0   # no answer is ever reused: every call builds
    plain = {p: web("GET", p) for p in PATHS}
    assert all(r[0] == 200 for r in plain.values()), {p: r[0] for p, r in plain.items()}
    cache.TTL = 10.0
    for _ in range(2):   # first builds and keeps, second is served from the cache
        assert {p: web("GET", p) for p in PATHS} == plain


def test_a_fresh_status_post_is_in_the_next_get(web, fixed_time):  # noqa: F811
    web.srv.resp_cache.TTL = 10.0
    first = json.loads(web("GET", "/v1/status/now")[2])
    assert first["machines"][0]["age_s"] is None
    live_before = web("GET", "/v1/live")[2]
    web("POST", "/v1/status/now", STATUS, "mac1-token")
    after = json.loads(web("GET", "/v1/status/now")[2])
    assert after["machines"][0]["machine_id"] == "mac1" and after["machines"][0]["age_s"] is not None
    web("POST", "/v1/status/now", json.dumps({"darkbloom": {"state": "idle"}}).encode(), "mac1-token")
    assert json.loads(web("GET", "/v1/status/now")[2])["machines"][0]["status"]["darkbloom"]["state"] == "idle"
    assert web("GET", "/v1/live")[0] == 200 and live_before is not None


def test_answers_are_reused_and_a_settings_write_drops_them(web, monkeypatch):  # noqa: F811
    web.srv.resp_cache.TTL = 10.0
    n = []
    real = AL.evaluate_alerts
    monkeypatch.setattr(AL, "evaluate_alerts", lambda *a, **k: n.append(1) or real(*a, **k))
    for _ in range(3):
        assert web("GET", "/v1/alerts")[0] == 200
    assert len(n) == 1
    web("POST", "/v1/accounting/entries", json.dumps({"kind": "cost", "date": "2026-10-20", "amount_cents": 1, "category": "software"}).encode(),
        headers={"Host": "ledger.test", "Origin": "http://ledger.test"})
    web("GET", "/v1/alerts")
    assert len(n) == 2
    web.srv.resp_cache.TTL = 0.0
    web("GET", "/v1/alerts")
    web("GET", "/v1/alerts")
    assert len(n) == 4


def test_no_polled_endpoint_builds_under_db_lock(web, monkeypatch):  # noqa: F811
    web.srv.resp_cache.TTL = 10.0
    seed(web)
    probe = ProbeLock()
    monkeypatch.setattr(SV, "DB_LOCK", probe)
    for mod, name in ((AL, "evaluate_alerts"), (NOW, "view"), (SH, "summary"), (LV, "mac_view"), (ES, "series_response"), (EM, "machines_response")):
        monkeypatch.setattr(mod, name, probe.guard(getattr(mod, name)))
    for p in PATHS:
        assert web("GET", p)[0] == 200, p


def test_a_post_runs_alongside_a_slow_build(web, monkeypatch):  # noqa: F811
    started, release = threading.Event(), threading.Event()
    real = AL.evaluate_alerts

    def slow(*a, **k):
        started.set()
        release.wait(10)
        return real(*a, **k)
    monkeypatch.setattr(AL, "evaluate_alerts", slow)
    t = threading.Thread(target=lambda: web("GET", "/v1/alerts"))
    t.start()
    assert started.wait(10)
    t0 = time.time()
    assert web("POST", "/v1/status/now", STATUS, "mac1-token")[0] == 200
    assert web("GET", "/healthz")[0] == 200
    assert time.time() - t0 < 2
    release.set()
    t.join(10)
