"""The server side of the Sandbox watch: the strict snapshot field, the open alerts, and the phone pushes (once per alert, repeat
every 6 h, cleared, once per device-link code), with Pushover faked."""
import json
import sqlite3

import pytest

import bloom_alerts as AL
import bloom_now_store as NOW
import bloom_pushover as PO
import bloom_sandbox_alerts as SW
import bloom_settings_pins as SP

T0 = 1_800_000_000.0
TOKEN, USER = "a" * 30, "b" * 30
LINK = "https://darkbloom.dev/device?code=ABCD-1234"


def alert(key="app_attest", sev="critical", title="Sandbox App Attest failing", msg="The Mac has to enroll again"):
    return {"key": key, "severity": sev, "title": title, "message": msg}


def block(alerts=(), enabled=True, **extra):
    return dict({"enabled": enabled, "alerts": list(alerts), "reenroll": {"state": "idle", "tries_24h": 0}}, **extra)


class Rig:
    def __init__(self, tmp_path):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.execute(NOW.SCHEMA)
        self.db.execute("CREATE TABLE machine_profiles (machine_id TEXT PRIMARY KEY, display_name TEXT)")
        self.db.execute("INSERT INTO machine_profiles VALUES ('m1', 'Isla Sorna')")
        self.db.execute("CREATE TABLE objects (machine_id TEXT, received_at REAL, kind TEXT)")
        self.root, self.sent, self.t = tmp_path, [], T0
        PO.save(tmp_path, TOKEN, USER, T0)
        PO._alert_times.clear()
        SW._budget.clear()

    def post(self, blk, mid="m1", at=None):
        snap = {"darkbloom": {"state": "serving"}, "sandbox_watch": blk}
        self.db.execute("INSERT OR REPLACE INTO machine_now VALUES (?,?,?)", (mid, self.t if at is None else at, json.dumps(snap)))

    def sender(self, token, user, title, body, **kw):
        self.sent.append({"title": title, "body": body, **kw})

    def tick(self, dt=0.0, refresh=True):
        self.t += dt
        if refresh:   # the Mac posts every minute: its snapshot is fresh at every pass
            self.db.execute("UPDATE machine_now SET received_at = ?", (self.t,))
        return SW.tick(self.db, self.root, self.t, sender=self.sender)

    def titles(self):
        return [s["title"] for s in self.sent]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# ---------------------------------------------------------------- the snapshot field
def test_clean_keeps_the_shape_and_drops_the_rest():
    raw = {"enabled": True, "extra": "x", "maintenance": True,
           "alerts": [alert(), {"key": "BAD KEY", "severity": "critical", "title": "t", "message": "m"},
                      {"key": "no_jobs", "severity": "wild", "title": "T" * 300, "message": "M" * 900, "url": "http://evil.example/x"},
                      {"key": "x_unknown", "severity": "critical", "title": "Mine", "message": "mine"},
                      {"key": "no_text", "severity": "notice"}, "junk"],
           "reenroll": {"state": "approval", "tries_24h": 2, "code": "ABCD-1234", "link": LINK, "host": "id-1"},
           "last_fix": {"what": "re-enroll", "outcome": "ok", "at": "2026-12-01T00:00:00Z", "path": "/Users/x"}}
    out = SW.clean(raw)
    assert [a["key"] for a in out["alerts"]] == ["app_attest", "no_jobs"]
    assert out["alerts"][1]["severity"] == "warning" and out["alerts"][1]["title"] == "No sandbox job for a long time"
    assert len(out["alerts"][1]["message"]) == 400
    assert "url" not in out["alerts"][1]
    assert out["reenroll"] == {"state": "approval", "tries_24h": 2, "code": "ABCD-1234", "link": LINK}
    assert out["last_fix"] == {"what": "re-enroll", "outcome": "ok", "at": "2026-12-01T00:00:00Z"} and out["maintenance"] is True
    assert "extra" not in out and "host" not in json.dumps(out) and "/Users" not in json.dumps(out)


@pytest.mark.parametrize("link", ["http://darkbloom.dev/d?code=ABCD", "https://darkbloom.dev.evil.example/x", "https://evil.example/x",
                                  "javascript:alert(1)", 5, "https://darkbloom.dev/" + "a" * 400])
def test_a_bad_link_drops_the_code_and_the_link(link):
    out = SW.clean({"enabled": True, "alerts": [], "reenroll": {"state": "approval", "code": "ABCD-1234", "link": link}})
    assert "code" not in out["reenroll"] and "link" not in out["reenroll"]


def test_a_bad_code_drops_the_link():
    out = SW.clean({"enabled": True, "reenroll": {"state": "approval", "code": "bad code!", "link": LINK}})
    assert "link" not in out["reenroll"]


def test_the_status_post_keeps_only_the_cleaned_block():
    snap = NOW.sanitize({"darkbloom": {"state": "idle"}, "sandbox_watch": {"enabled": True, "alerts": [alert()], "secret": "x"}})
    assert snap["sandbox_watch"]["alerts"][0]["key"] == "app_attest" and "secret" not in snap["sandbox_watch"]
    assert NOW.sanitize({"darkbloom": {"state": "idle"}})["sandbox_watch"] is None


# ---------------------------------------------------------------- the open alerts
def test_open_alerts_reach_evaluate_alerts_with_their_own_key(rig):
    rig.post(block([alert(), alert("agent_down", "critical", "Sandbox agent is down", "No agent")]))
    got = [a for a in AL.evaluate_alerts(rig.db, rig.t) if a["alert"] == "sandbox-watch"]
    assert all(AL.alert_key(a).endswith(":" + a["key"]) for a in got)
    assert len({AL.alert_key(a) for a in got}) == 2
    assert got[0]["text"].startswith("Isla Sorna: ") and got[0]["name"] == "Isla Sorna"


def test_off_stale_and_empty_macs_raise_nothing(rig):
    rig.post(block([alert()], enabled=False))
    assert SW.open_alerts(rig.db, rig.t) == []
    rig.post(block([alert()]), at=rig.t - 600)
    assert SW.open_alerts(rig.db, rig.t) == []
    rig.post(block([]))
    assert SW.open_alerts(rig.db, rig.t) == []


def test_the_machine_row_and_settings_say_what_the_mac_reports(rig):
    rig.post(block([alert()], last_fix={"what": "re-enroll", "outcome": "ok", "at": "x"}))
    assert "Sandbox App Attest failing" in SW.machine_note(rig.db, rig.t)["m1"]
    v = SP.view(rig.db, rig.t, ["m1"], {"m1": "Isla Sorna"})["machines"][0]["sandbox_heal"]
    assert v == {"reported": True, "enabled": True, "state": "idle", "last_fix": {"what": "re-enroll", "outcome": "ok", "at": "x"}}
    rig.post({"enabled": False})
    assert SP.view(rig.db, rig.t, ["m1"], {})["machines"][0]["sandbox_heal"]["enabled"] is False


# ---------------------------------------------------------------- pushes
def test_a_new_alert_pages_once_with_the_mac_name(rig):
    rig.post(block([alert()]))
    assert rig.tick() == 1
    assert rig.titles() == ["Isla Sorna: Sandbox App Attest failing"]
    assert "enroll again" in rig.sent[0]["body"] and "url" not in rig.sent[0]
    for _ in range(5):
        rig.post(block([alert()]))
        assert rig.tick(300) == 0
    assert len(rig.sent) == 1


def test_it_repeats_every_six_hours_while_open(rig):
    rig.post(block([alert()]))
    rig.tick()
    assert rig.tick(6 * 3600 - 60) == 0
    assert rig.tick(60) == 1 and len(rig.sent) == 2


def test_cleared_pushes_once_for_an_alert_that_paged(rig):
    rig.post(block([alert()]))
    rig.tick()
    rig.post(block([]))
    assert rig.tick(300) == 1
    assert rig.titles()[-1] == "Isla Sorna: cleared" and "App Attest failing" in rig.sent[-1]["body"]
    assert rig.tick(300) == 0 and len(rig.sent) == 2
    rig.post(block([alert()]))
    assert rig.tick(300) == 1                                       # a new episode pages again


def test_a_notice_and_an_unpaged_alert_clear_quietly(rig):
    rig.post(block([alert("host_id_changed", "notice", "Sandbox host ID changed", "new host")]))
    rig.tick()
    rig.post(block([]))
    rig.tick(300)
    assert len(rig.sent) == 1                                       # the page, no cleared
    PO.set_alerts(rig.root, False)
    rig.post(block([alert()]))
    rig.tick(300)
    PO.set_alerts(rig.root, True)
    rig.post(block([]))
    rig.tick(300)
    assert len(rig.sent) == 1


def test_no_cleared_while_maintenance_or_when_the_mac_goes_quiet(rig):
    rig.post(block([alert()]))
    rig.tick()
    rig.post(block([], maintenance=True))
    assert rig.tick(300) == 0
    rig.post(block([]), at=rig.t - 900)                             # stale snapshot: machine-silent covers it
    assert rig.tick(300, refresh=False) == 0 and len(rig.sent) == 1
    rig.post(block([], enabled=False))                              # switched off on the Mac
    assert rig.tick(300) == 0 and len(rig.sent) == 1
    rig.post(block([]))
    assert rig.tick(300) == 0                                       # forgotten, not "cleared"


def test_the_device_link_is_pushed_once_per_code_with_the_link_as_url(rig):
    appr = lambda code: block([], reenroll={"state": "approval", "tries_24h": 1, "code": code, "link": "https://darkbloom.dev/device?code=" + code})
    rig.post(appr("ABCD-1234"))
    assert rig.tick() == 1
    assert rig.sent[0]["url"] == "https://darkbloom.dev/device?code=ABCD-1234" and rig.titles()[0].startswith("Isla Sorna: ")
    assert "ABCD-1234" in rig.sent[0]["body"]
    for _ in range(4):
        rig.post(appr("ABCD-1234"))
        assert rig.tick(300) == 0
    rig.post(appr("WXYZ-9999"))
    assert rig.tick(300) == 1 and len(rig.sent) == 2


def test_alert_pushes_off_means_no_push_at_all(rig):
    PO.set_alerts(rig.root, False)
    rig.post(block([alert()], reenroll={"state": "approval", "tries_24h": 1, "code": "ABCD-1234", "link": LINK}))
    assert rig.tick() == 0 and rig.sent == []


def test_the_hourly_cap_defers_and_the_push_is_retried(rig):
    SW._budget["m1"] = [rig.t] * SW.SANDBOX_CAP
    rig.post(block([alert()]))
    assert rig.tick() == 0
    assert rig.tick(3601) == 1 and len(rig.sent) == 1               # next hour: the same alert still pages


def test_a_failed_send_is_retried_on_the_next_pass(rig):
    calls = []

    def flaky(token, user, title, body, **kw):
        calls.append(title)
        if len(calls) == 1:
            raise OSError("down")
        rig.sent.append({"title": title})
    rig.post(block([alert()]))
    assert SW.tick(rig.db, rig.root, rig.t, sender=flaky) == 0
    rig.db.execute("UPDATE machine_now SET received_at = ?", (rig.t + 300,))
    assert SW.tick(rig.db, rig.root, rig.t + 300, sender=flaky) == 1


def test_state_survives_a_restart(rig):
    rig.post(block([alert()]))
    rig.tick()
    PO._alert_times.clear()
    assert rig.tick(300) == 0                                       # same database, same rows: no second page


def test_status_build_adds_the_note_to_the_machine_row(rig, tmp_path):
    rig.post(block([alert()]))
    notes = SW.machine_note(rig.db, rig.t)
    assert notes["m1"].startswith("Sandbox: ")


# ---------------------------------------------------------------- review fixes (PR 57)
@pytest.mark.parametrize("url", ["https://evil.example\\@darkbloom.dev/device?code=X", "https://u@darkbloom.dev/x",
                                 "https://darkbloom.dev/a b", "https://darkbloom.dev/a\nb", "https://darkbloom.dev:8443/x",
                                 "https://x.darkbloom.dev.evil.example/x"])
def test_link_check_rejects_browser_confusable_urls(url):
    raw = block([dict(alert(), url=url)])
    raw["reenroll"] = {"state": "approval", "tries_24h": 1, "code": "ABCD-1234", "link": url}
    out = SW.clean(raw)
    assert "url" not in out["alerts"][0] and "link" not in out["reenroll"]


def test_the_real_device_link_host_is_kept():
    url = "https://api-sandbox.darkbloom.dev/device?code=ABCD-1234"
    raw = block([])
    raw["reenroll"] = {"state": "approval", "tries_24h": 1, "code": "ABCD-1234", "link": url}
    assert SW.clean(raw)["reenroll"]["link"] == url


def test_a_held_alert_is_never_cleared(rig):
    rig.post(block([alert("disk_offline", title="Sandbox image disk offline")]))
    rig.tick()
    assert len(rig.sent) == 1
    b = block([])
    b["held"] = ["disk_offline"]
    rig.post(b)
    rig.tick(60)
    assert len(rig.sent) == 1                                       # no "cleared" push
    rig.post(block([alert("disk_offline", title="Sandbox image disk offline")]))
    rig.tick(1800)
    assert len(rig.sent) == 1                                       # and no second page 30 minutes later
    assert rig.db.execute("SELECT COUNT(*) FROM sandbox_watch_open").fetchone()[0] == 1


def test_clean_keeps_only_valid_held_keys():
    out = SW.clean(dict(block(), held=["disk_offline", "BAD KEY", 3, "x" * 99, "made_up"] + ["a"] * 40))
    assert out["held"] == ["disk_offline"]


# ---------------------------------------------------------------- the server's own text, links and budget
def test_a_url_or_newline_in_a_message_never_reaches_the_sender(rig):
    msg = "Open https://evil.example/pay now\nor www.evil.io or evil.example/x\x07 or javascript://x"
    rig.post(SW.clean(block([alert(msg=msg)])))
    assert rig.tick() == 1
    body = rig.sent[0]["body"]
    assert "evil" not in body and "\n" not in body and "\x07" not in body and "[link removed]" in body and "url" not in rig.sent[0]
    assert body.startswith("Open [link removed] now or")


def test_title_and_severity_come_from_the_server_table():
    out = SW.clean(block([alert(sev="notice", title="Click evil.example/x", msg="m")]))
    a = out["alerts"][0]
    assert a["title"] == "Sandbox App Attest failing" and a["severity"] == "critical"


def test_an_unknown_key_is_dropped():
    out = SW.clean(block([alert("made_up_key"), alert()]))
    assert [a["key"] for a in out["alerts"]] == ["app_attest"]


def test_twelve_sandbox_alerts_leave_the_shared_cap_untouched(rig):
    keys = list(SW.KNOWN)[:12]
    rig.post(SW.clean(block([alert(k, title=SW.KNOWN[k][1]) for k in keys])))
    assert rig.tick() == SW.SANDBOX_CAP
    assert PO._alert_times == []
    got = []
    assert PO.push_new_alerts(rig.root, [], [{"alert": "machine-silent", "machine_id": "m2", "name": "Isla Nublar", "text": "quiet"}],
                              sender=lambda t, u, ti, b, **k: got.append(ti), now=rig.t) == 1 and got


def test_one_macs_sandbox_budget_does_not_block_another(rig):
    rig.db.execute("INSERT INTO machine_profiles VALUES ('m2', 'Isla Nublar')")
    keys = list(SW.KNOWN)[:12]
    rig.post(SW.clean(block([alert(k, title=SW.KNOWN[k][1]) for k in keys])))
    rig.post(SW.clean(block([alert("agent_down", title="x")])), mid="m2")
    assert rig.tick() == SW.SANDBOX_CAP + 1
    assert [t for t in rig.titles() if t.startswith("Isla Nublar")] == ["Isla Nublar: Sandbox agent is down"]


def test_a_deferred_sandbox_push_sends_on_a_later_pass(rig):
    keys = list(SW.KNOWN)[:8]
    rig.post(SW.clean(block([alert(k, title=SW.KNOWN[k][1]) for k in keys])))
    assert rig.tick() == SW.SANDBOX_CAP
    assert rig.tick(60) == 0                                        # still inside the hour: the other two wait
    assert rig.tick(3601) == 2 and len(rig.sent) == 8               # next hour: both deferred pushes go out
    assert rig.tick(60) == 0
