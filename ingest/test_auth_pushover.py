"""Pushover Settings routes with the real login (this file name keeps auth on): owner login and write guard required, and no
response, page or log line ever holds a key. The Pushover call is replaced (no network)."""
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


