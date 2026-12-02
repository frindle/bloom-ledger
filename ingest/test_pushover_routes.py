"""Pushover over HTTP: the Settings routes (owner login + write guard, secrets never returned), /v1/notify (machine token,
limits, 503), and the scheduler hook. A real server on a temp dir; the Pushover call is replaced (no network)."""
import json

import pytest

import bloom_machine_profiles as MPR
import bloom_pushover as PO
import bloom_auth as AU
import server as SV
from server_fixture import web  # noqa: F401

TOK, USR = "T" * 30, "u" * 30
ENV_T, ENV_U = "E" * 30, "e" * 30
H = {"Content-Type": "application/json", "Host": "127.0.0.1:1", "Origin": "http://127.0.0.1:1"}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    PO._alert_times.clear()
    PO._notify_times.clear()
    monkeypatch.setattr(SV, "PUSHOVER_TOKEN", "")
    monkeypatch.setattr(SV, "PUSHOVER_USER", "")
    sent = []
    monkeypatch.setattr(PO, "send", lambda t, u, title, body, priority=None, opener=None: sent.append((t, u, title, body, priority)))
    return sent


def call(web, method, path, obj=None, cookie=None, token=None, origin=True, raw=None):
    h = dict(H)
    if not origin:
        h.pop("Origin")
    if cookie:
        h["Cookie"] = cookie
    s, _c, body = web(method, path, body=raw if raw is not None else (None if obj is None else json.dumps(obj).encode()),
                      token=token, headers=h)
    return s, body


def login(web):
    AU._fails.clear()
    s, _b = call(web, "POST", "/v1/auth/setup", {"username": "me", "password": "longenough1", "timezone": "UTC", "rate": "0.15", "bloomgauge": False})
    assert s == 200
    return web.last_headers["set-cookie"].split(";")[0]


def test_save_needs_the_owner_login_and_the_write_guard(web, fresh):
    assert call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR})[0] == 401        # no owner yet, no cookie
    cookie = login(web)
    assert call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR}, cookie, origin=False)[0] == 403   # cross-origin
    assert not (SV.ROOT / PO.FILE).exists()
    s, body = call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR}, cookie)
    assert s == 200 and json.loads(body)["source"] == "saved"
    assert PO.resolve(SV.ROOT) == (TOK, USR)


def test_other_pushover_writes_are_guarded_too(web, fresh):
    for path, body in (("", {"token": TOK, "user": USR}), ("/clear", {}), ("/alerts", {"on": False}), ("/test", {})):
        assert call(web, "POST", "/v1/settings/pushover" + path, body)[0] == 401, path
    cookie = login(web)
    for path, body in (("", {"token": TOK, "user": USR}), ("/clear", {}), ("/alerts", {"on": False}), ("/test", {})):
        assert call(web, "POST", "/v1/settings/pushover" + path, body, cookie, origin=False)[0] == 403, path


def test_no_response_ever_holds_a_secret(web, fresh):
    cookie = login(web)
    seen = []
    seen.append(call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR}, cookie)[1])
    seen.append(call(web, "GET", "/v1/settings/pushover")[1])
    seen.append(call(web, "GET", "/v1/settings")[1])
    seen.append(call(web, "GET", "/settings")[1])
    seen.append(call(web, "POST", "/v1/settings/pushover/test", {}, cookie)[1])
    seen.append(call(web, "POST", "/v1/settings/pushover", {"token": TOK + "!", "user": USR}, cookie)[1])
    seen.append(call(web, "POST", "/v1/settings/pushover", b"x", cookie, raw=b"{"))
    for b in seen:
        text = b.decode() if isinstance(b, bytes) else str(b)
        assert TOK not in text and USR not in text and TOK[:8] not in text, text[:200]
    assert "\n".join(web.lines).count(TOK) == 0 and "\n".join(web.lines).count(USR) == 0


def test_get_reports_status_only(web, fresh):
    s, body = call(web, "GET", "/v1/settings/pushover")
    assert s == 200 and json.loads(body) == {"configured": False, "source": None, "saved_at": None, "send_alerts": True}
    cookie = login(web)
    call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR}, cookie)
    st = json.loads(call(web, "GET", "/v1/settings/pushover")[1])
    assert st["configured"] and st["source"] == "saved" and isinstance(st["saved_at"], int)
    assert json.loads(call(web, "GET", "/v1/settings")[1])["pushover"] == st


def test_bad_shapes_are_400_and_save_nothing(web, fresh):
    cookie = login(web)
    for obj in ({"token": TOK}, {"token": TOK, "user": "short"}, {"token": 5, "user": USR}, {"token": TOK, "user": USR + "-"}):
        assert call(web, "POST", "/v1/settings/pushover", obj, cookie)[0] == 400
    assert call(web, "POST", "/v1/settings/pushover/alerts", {"on": "yes"}, cookie)[0] == 400
    assert not (SV.ROOT / PO.FILE).exists()


def test_alerts_toggle_clear_and_test_button(web, fresh):
    cookie = login(web)
    assert call(web, "POST", "/v1/settings/pushover/test", {}, cookie)[0] == 400   # nothing set up
    call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR}, cookie)
    assert call(web, "POST", "/v1/settings/pushover/test", {}, cookie)[0] == 200
    assert [(t, u) for t, u, *_ in fresh] == [(TOK, USR)]
    assert json.loads(call(web, "POST", "/v1/settings/pushover/alerts", {"on": False}, cookie)[1])["send_alerts"] is False
    assert json.loads(call(web, "POST", "/v1/settings/pushover/clear", {}, cookie)[1])["configured"] is False
    assert not (SV.ROOT / PO.FILE).exists()


def test_test_button_failure_is_502_without_a_secret(web, fresh, monkeypatch):
    cookie = login(web)
    call(web, "POST", "/v1/settings/pushover", {"token": TOK, "user": USR}, cookie)

    def down(*a, **k):
        raise OSError("failed " + TOK)
    monkeypatch.setattr(PO, "send", down)
    s, body = call(web, "POST", "/v1/settings/pushover/test", {}, cookie)
    assert s == 502 and TOK.encode() not in body


def test_daily_push_uses_the_saved_pair_then_env(web, fresh, monkeypatch, tmp_path):
    import bloom_daily_push as DP
    got = []
    monkeypatch.setattr(DP, "run", lambda path, now, hour, build, token, user, opener=None: got.append((token, user)))
    monkeypatch.setattr(SV, "PUSHOVER_TOKEN", ENV_T)
    monkeypatch.setattr(SV, "PUSHOVER_USER", ENV_U)
    SV.daily_push_tick(web.db)
    PO.save(SV.ROOT, TOK, USR)
    SV.daily_push_tick(web.db)
    assert got == [(ENV_T, ENV_U), (TOK, USR)]


# ---- /v1/notify ----

def notify(web, obj, token="mac1-token", raw=None):
    s, body = call(web, "POST", "/v1/notify", obj, token=token, raw=raw)
    return s, json.loads(body or b"{}")


def test_notify_needs_a_machine_token(web, fresh):
    PO.save(SV.ROOT, TOK, USR)
    assert notify(web, {"title": "t", "message": "m"}, token=None)[0] == 401
    assert notify(web, {"title": "t", "message": "m"}, token="wrong")[0] == 401
    assert notify(web, {"title": "t", "message": "m"}, token="blk_nope")[0] == 403   # an API key is not a machine token
    assert fresh == []


def test_notify_503_when_pushover_is_not_set_up(web, fresh):
    assert notify(web, {"title": "t", "message": "m"}) == (503, {"error": "pushover not configured"})
    assert fresh == []


def test_notify_sends_with_the_mac_name_prefixed_once(web, fresh):
    PO.save(SV.ROOT, TOK, USR)
    assert notify(web, {"title": "Backup done", "message": "ok", "priority": 1}) == (200, {"ok": True})
    assert fresh[-1] == (TOK, USR, "mac1: Backup done", "ok", 1)           # no display name: the machine id
    MPR.create_table(web.db)
    web.db.execute("INSERT INTO machine_profiles (machine_id, display_name, updated_at) VALUES ('mac1', 'Studio', 0)")
    web.db.commit()
    notify(web, {"title": "Disk low", "message": "x"})
    notify(web, {"title": "studio rebooted", "message": "x"})
    assert [f[2] for f in fresh[1:]] == ["Studio: Disk low", "studio rebooted"]


def test_notify_limits(web, fresh):
    PO.save(SV.ROOT, TOK, USR)
    ok = {"title": "t" * 100, "message": "m" * 1000}
    assert notify(web, ok)[0] == 200
    for bad in ({"title": "t" * 101, "message": "m"}, {"title": "t", "message": "m" * 1001}, {"title": "", "message": "m"},
                {"title": "t"}, {"title": 3, "message": "m"}, {"title": "t", "message": "m", "priority": 2},
                {"title": "t", "message": "m", "priority": -2}, {"title": "t", "message": "m", "priority": True},
                {"title": "t", "message": "m", "priority": "1"}, [1]):
        assert notify(web, bad)[0] == 400, bad
    assert notify(web, None, raw=b"{")[0] == 400
    assert len(fresh) == 1


def test_notify_is_30_an_hour_per_machine(web, fresh, monkeypatch):
    PO.save(SV.ROOT, TOK, USR)
    for _ in range(30):
        assert notify(web, {"title": "t", "message": "m"})[0] == 200
    assert notify(web, {"title": "t", "message": "m"})[0] == 429
    assert len(fresh) == 30
    PO._notify_times["mac1"][:] = [t - 3601 for t in PO._notify_times["mac1"]]   # an hour later
    assert notify(web, {"title": "t", "message": "m"})[0] == 200
    PO._notify_times["other-mac"] = []   # another Mac has its own allowance
    assert PO.notify_post(SV.ROOT, "other-mac", None, b'{"title":"t","message":"m"}', sender=lambda *a: None)[0] == 200


def test_notify_failure_is_502_and_never_logs_the_body(web, fresh, monkeypatch):
    PO.save(SV.ROOT, TOK, USR)

    def down(*a, **k):
        raise OSError("boom " + TOK)
    monkeypatch.setattr(PO, "send", down)
    s, obj = notify(web, {"title": "secret-title-xyz", "message": "secret-body-xyz"})
    assert s == 502 and TOK not in json.dumps(obj)
    log = "\n".join(web.lines)
    assert "secret-title-xyz" not in log and "secret-body-xyz" not in log and TOK not in log


def test_notify_works_from_env_keys(web, fresh, monkeypatch):
    monkeypatch.setattr(SV, "PUSHOVER_TOKEN", ENV_T)
    monkeypatch.setattr(SV, "PUSHOVER_USER", ENV_U)
    assert notify(web, {"title": "t", "message": "m"})[0] == 200 and fresh[0][:2] == (ENV_T, ENV_U)


# ---- scheduler hook ----

class Passes:
    def __init__(self, n):
        self.n, self.calls = n, 0

    def wait(self, timeout=None):
        self.calls += 1
        return self.calls > 2 * self.n


def run_scheduler(monkeypatch, tmp_path, sets, webhook=""):
    """Run the real scheduler loop once per entry of `sets` (each the alerts open on that pass)."""
    import bloom_accounting_index as AX
    import bloom_ingest as I
    db = I.open_db(tmp_path / "s.sqlite")
    feed = iter(sets)
    logs, hooks = [], []
    monkeypatch.setattr(SV, "ROOT", tmp_path)
    monkeypatch.setattr(SV, "log", logs.append)
    monkeypatch.setattr(SV, "WEBHOOK", webhook)
    monkeypatch.setattr(SV, "days_to_close", lambda *a: [])
    monkeypatch.setattr(SV, "daily_push_tick", lambda db_: None)
    monkeypatch.setattr(SV, "digest_tick", lambda db_: None)
    monkeypatch.setattr(AX, "index_new", lambda *a, **k: 0)
    monkeypatch.setattr(SV.AL, "evaluate_alerts", lambda db_, now: next(feed))
    monkeypatch.setattr(SV.urllib.request, "urlopen", lambda req, timeout=None: hooks.append(req.full_url) or open(__file__, "rb"))
    SV.scheduler(db, Passes(len(sets)))
    return logs, hooks


def silent(mid):
    return {"alert": "machine-silent", "machine_id": mid, "name": "Mac " + mid, "age_s": 7200}


def test_scheduler_pushes_each_new_alert_once_and_not_the_first_pass(monkeypatch, tmp_path, fresh):
    PO.save(tmp_path, TOK, USR)
    a, b = silent("a"), silent("b")
    run_scheduler(monkeypatch, tmp_path, [[a], [a], [a, b], [b], []])
    assert [(f[2], f[3]) for f in fresh] == [("machine-silent Mac b", "Mac b: machine-silent (120 min)")]


def test_scheduler_survives_a_pushover_failure_and_keeps_the_webhook(monkeypatch, tmp_path, fresh):
    PO.save(tmp_path, TOK, USR)

    def down(*a, **k):
        raise OSError("down " + TOK)
    monkeypatch.setattr(PO, "send", down)
    logs, hooks = run_scheduler(monkeypatch, tmp_path, [[], [silent("a")], [silent("a"), silent("b")]], webhook="http://hook.invalid/x")
    assert len(hooks) == 3   # the webhook fired on every change, as before
    assert not any("scheduler error" in l for l in logs)
    assert any(l == "alert push failed OSError" for l in logs) and not any(TOK in l for l in logs)


def test_scheduler_cap_is_ten_an_hour(monkeypatch, tmp_path, fresh):
    PO.save(tmp_path, TOK, USR)
    run_scheduler(monkeypatch, tmp_path, [[], [silent("m%02d" % i) for i in range(14)]])
    assert len(fresh) == PO.ALERT_CAP


def test_scheduler_pushes_nothing_when_alerts_are_off(monkeypatch, tmp_path, fresh):
    PO.save(tmp_path, TOK, USR)
    PO.set_alerts(tmp_path, False)
    run_scheduler(monkeypatch, tmp_path, [[], [silent("a")]])
    assert fresh == []
