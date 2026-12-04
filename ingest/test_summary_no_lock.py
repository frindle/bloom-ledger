"""The accounting summary (polled every minute) and the invoice routes build on a read snapshot, never under DB_LOCK."""
import json

import bloom_accounting_summary as AS
import bloom_invoice as INV
import server as SV
from lock_probe import ProbeLock
from server_fixture import web  # noqa: F401


def test_summary_and_invoice_do_not_hold_the_lock(web, monkeypatch):  # noqa: F811
    probe = ProbeLock()
    monkeypatch.setattr(SV, "DB_LOCK", probe)
    monkeypatch.setattr(AS, "build", probe.guard(AS.build))
    monkeypatch.setattr(INV, "invoice_response", probe.guard(INV.invoice_response))
    s = web("GET", "/v1/accounting/summary?period=month&today=2026-10-31")
    assert s[0] == 200 and json.loads(s[2])["period"] == "month"
    assert web("GET", "/v1/invoice/months")[0] == 200
    assert web("GET", "/v1/invoice/monthly?month=2026-10")[0] == 200
    assert web("GET", "/v1/accounting/summary?period=decade&today=2026-10-31")[0] == 400


def test_a_post_is_not_held_up_by_a_slow_summary(web, monkeypatch):  # noqa: F811
    import threading
    import time
    started, release = threading.Event(), threading.Event()
    real = AS.build

    def slow(*a, **k):
        started.set()
        release.wait(10)
        return real(*a, **k)
    monkeypatch.setattr(AS, "build", slow)
    t = threading.Thread(target=lambda: web("GET", "/v1/accounting/summary?period=month&today=2026-10-31"))
    t.start()
    assert started.wait(10)
    t0 = time.time()
    assert web("GET", "/healthz")[0] == 200   # healthz takes DB_LOCK
    assert time.time() - t0 < 2
    release.set()
    t.join(10)
