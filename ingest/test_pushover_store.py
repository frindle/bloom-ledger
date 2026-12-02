"""Pushover keys: storage (0600, atomic, never returned), resolve order, new-alert diffing and the hourly cap.
Fake 30-character values; the Pushover call is always replaced (no network)."""
import json
import os
import stat

import pytest

import bloom_pushover as PO

TOK = "A" * 10 + "b" * 10 + "3" * 10
USR = "z" * 15 + "9" * 15
ENV_T, ENV_U = "E" * 30, "e" * 30


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    PO._alert_times.clear()
    PO._notify_times.clear()

    def no_network(*a, **k):
        raise AssertionError("the real Pushover call ran")
    monkeypatch.setattr(PO, "send", no_network)


def alert(kind="machine-silent", mid="mac1", name="Mac One", **extra):
    return dict({"alert": kind, "machine_id": mid, "name": name, "age_s": 3600}, **extra)


def test_save_is_0600_and_leaves_no_temp_file(tmp_path):
    PO.save(tmp_path, TOK, USR, now=1700000000)
    assert stat.S_IMODE(os.stat(tmp_path / PO.FILE).st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == [PO.FILE]
    assert json.loads((tmp_path / PO.FILE).read_text())["saved_at"] == 1700000000


def test_save_replaces_the_file_atomically(tmp_path, monkeypatch):
    PO.save(tmp_path, TOK, USR)
    seen = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (seen.append((os.path.basename(a), os.path.basename(b))), real(a, b)))
    PO.save(tmp_path, "N" * 30, USR)
    assert seen == [(PO.FILE + ".tmp", PO.FILE)]
    assert PO.resolve(tmp_path)[0] == "N" * 30


def test_a_failed_write_keeps_the_old_file(tmp_path, monkeypatch):
    PO.save(tmp_path, TOK, USR)
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        PO.save(tmp_path, "N" * 30, USR)
    assert PO.resolve(tmp_path) == (TOK, USR)
    assert sorted(p.name for p in tmp_path.iterdir()) == [PO.FILE]


@pytest.mark.parametrize("bad", ["", "short", "x" * 29, "x" * 31, "x" * 29 + "-", "x" * 29 + " é", None, 7, ["x" * 30]])
def test_shape_is_checked_and_the_error_never_holds_the_value(tmp_path, bad):
    with pytest.raises(ValueError) as e:
        PO.save(tmp_path, bad, USR)
    assert str(bad) not in str(e.value) or str(bad) == ""
    assert not (tmp_path / PO.FILE).exists()


def test_status_never_returns_a_value(tmp_path):
    PO.save(tmp_path, TOK, USR, now=1700000000)
    st = PO.status(tmp_path)
    assert st == {"configured": True, "source": "saved", "saved_at": 1700000000, "send_alerts": True}
    blob = json.dumps(st)
    assert TOK not in blob and USR not in blob and TOK[:6] not in blob and USR[:6] not in blob


def test_saved_wins_over_env_and_env_is_the_fallback(tmp_path):
    assert PO.resolve(tmp_path) == ("", "")
    assert PO.resolve(tmp_path, ENV_T, ENV_U) == (ENV_T, ENV_U)
    assert PO.status(tmp_path, ENV_T, ENV_U)["source"] == "env"
    PO.save(tmp_path, TOK, USR)
    assert PO.resolve(tmp_path, ENV_T, ENV_U) == (TOK, USR)
    PO.clear(tmp_path)
    assert PO.resolve(tmp_path, ENV_T, ENV_U) == (ENV_T, ENV_U)
    PO.clear(tmp_path)   # clearing twice is fine


def test_a_half_env_pair_is_not_configured(tmp_path):
    assert PO.resolve(tmp_path, ENV_T, "") == ("", "")


def test_a_corrupt_file_counts_as_nothing_saved(tmp_path):
    (tmp_path / PO.FILE).write_text("{not json")
    assert PO.resolve(tmp_path, ENV_T, ENV_U) == (ENV_T, ENV_U)


def test_alert_toggle_defaults_on_and_survives_a_replace(tmp_path):
    PO.save(tmp_path, TOK, USR)
    assert PO.alerts_on(tmp_path)
    PO.set_alerts(tmp_path, False)
    PO.save(tmp_path, "N" * 30, USR)
    assert not PO.alerts_on(tmp_path) and PO.resolve(tmp_path)[0] == "N" * 30


def test_only_new_alert_keys_are_pushed(tmp_path):
    PO.save(tmp_path, TOK, USR)
    sent = []
    send = lambda t, u, title, body, *a: sent.append((t, u, title, body))   # noqa: E731
    a1, a2 = alert(), alert(mid="mac2", name="Mac Two")
    import bloom_alerts as AL
    prev = [AL.alert_key(a1)]
    assert PO.push_new_alerts(tmp_path, prev, [a1, a2], sender=send, now=1000) == 1
    assert sent == [(TOK, USR, "machine-silent Mac Two", "Mac Two: machine-silent (60 min)")]
    # resolved alerts send nothing; the same set again sends nothing
    assert PO.push_new_alerts(tmp_path, [AL.alert_key(a1), AL.alert_key(a2)], [], sender=send, now=1001) == 0
    assert PO.push_new_alerts(tmp_path, [AL.alert_key(a1), AL.alert_key(a2)], [a1, a2], sender=send, now=1002) == 0
    assert len(sent) == 1


def test_alert_text_is_the_body_when_there_is_one(tmp_path):
    PO.save(tmp_path, TOK, USR)
    sent = []
    PO.push_new_alerts(tmp_path, [], [alert("settings-drift", key="sleep", text="Mac One: sleep is 1.")],
                       sender=lambda t, u, title, body, *a: sent.append((title, body)), now=1)
    assert sent == [("settings-drift Mac One", "Mac One: sleep is 1.")]


def test_first_pass_only_records_what_is_open(tmp_path):
    PO.save(tmp_path, TOK, USR)
    assert PO.push_new_alerts(tmp_path, None, [alert()], sender=lambda *a: 1 / 0, now=1) == 0


def test_toggle_off_and_no_keys_send_nothing(tmp_path):
    boom = lambda *a: 1 / 0   # noqa: E731
    assert PO.push_new_alerts(tmp_path, [], [alert()], sender=boom, now=1) == 0   # nothing saved, no env
    PO.save(tmp_path, TOK, USR)
    PO.set_alerts(tmp_path, False)
    assert PO.push_new_alerts(tmp_path, [], [alert()], sender=boom, now=1) == 0


def test_env_keys_push_when_nothing_is_saved(tmp_path):
    sent = []
    PO.push_new_alerts(tmp_path, [], [alert()], ENV_T, ENV_U, sender=lambda t, u, *a: sent.append((t, u)), now=1)
    assert sent == [(ENV_T, ENV_U)]


def test_at_most_ten_alert_pushes_an_hour(tmp_path):
    PO.save(tmp_path, TOK, USR)
    sent = []
    send = lambda *a: sent.append(a)   # noqa: E731
    many = [alert(mid="m%02d" % i) for i in range(15)]
    assert PO.push_new_alerts(tmp_path, [], many, sender=send, now=1000) == 10
    more = [alert(mid="n%02d" % i) for i in range(3)]
    assert PO.push_new_alerts(tmp_path, [], more, sender=send, now=1000 + 3599) == 0
    assert PO.push_new_alerts(tmp_path, [], more, sender=send, now=1000 + 3601) == 3   # the window slides
    assert len(sent) == 13


def test_a_push_dropped_by_the_cap_logs_failed(tmp_path):
    # the error digest picks lines up by words like "failed"; a dropped alert must say so
    PO.save(tmp_path, TOK, USR)
    lines = []
    many = [alert(mid="m%02d" % i) for i in range(11)]
    assert PO.push_new_alerts(tmp_path, [], many, sender=lambda *a: None, now=1000, log=lines.append) == 10
    assert lines == ["alert push failed: cap of 10 an hour reached, dropped"]


def test_a_pushover_failure_never_raises_and_is_logged_by_type_only(tmp_path):
    PO.save(tmp_path, TOK, USR)
    lines = []

    def down(*a):
        raise OSError("connect failed for " + TOK)
    assert PO.push_new_alerts(tmp_path, [], [alert(), alert(mid="x")], sender=down, now=1, log=lines.append) == 0
    assert lines == ["alert push failed OSError"] * 2
    assert all(TOK not in l and USR not in l for l in lines)
