"""Settings page, Notifications (Pushover): write-only fields, "Saved <date>" only, Replace / Clear / test / alerts toggle."""
import json

import dom_support as D

BASE = {"machines": [], "health": {"version": "v", "time": 1793300000, "data_bytes": 1, "objects": 1}}
SAVED = {"configured": True, "source": "saved", "saved_at": 1793299880, "send_alerts": True}
OFF = {"configured": False, "source": None, "saved_at": None, "send_alerts": True}
TOK, USR = "T" * 30, "u" * 30


def load(tmp_path, pushover=None, steps=None, **posts):
    data = dict(BASE)
    if pushover is not None:
        data["pushover"] = pushover
    fx = {"/v1/settings": {"status": 200, "body": data}}
    for k, v in posts.items():
        fx["POST /v1/settings/pushover" + k] = {"status": 200, "body": v}
    return D.run_page(tmp_path, fx, steps)


def hidden(res, id_):
    return D.find(res["dom"], id_)["hidden"]


def test_nothing_saved_shows_the_fields_and_save_only(tmp_path):
    res = load(tmp_path, OFF)
    assert res["errors"] == []
    assert D.find(res["dom"], "po-status")["text"] == "Not set up."
    assert not hidden(res, "po-save") and hidden(res, "po-replace") and hidden(res, "po-clear") and hidden(res, "po-test")


def test_saved_shows_only_the_date_and_the_actions(tmp_path):
    res = load(tmp_path, SAVED)
    assert res["errors"] == []
    assert D.find(res["dom"], "po-status")["text"] == "Saved 2026-10-29 18:51 UTC."
    assert hidden(res, "po-save") and not hidden(res, "po-replace") and not hidden(res, "po-clear") and not hidden(res, "po-test")
    assert hidden(res, "po-token-wrap") and hidden(res, "po-user-wrap")


def test_page_without_pushover_data_still_renders(tmp_path):
    res = load(tmp_path)
    assert res["errors"] == []
    assert D.find(res["dom"], "po-status")["text"] == "Not set up."


def test_save_posts_both_values_and_then_shows_only_the_date(tmp_path):
    steps = [{"do": "input", "id": "po-token", "values": {"po-token": TOK, "po-user": USR}}, {"do": "submit", "id": "po-form"}]
    res = load(tmp_path, OFF, steps, **{"": SAVED})
    assert res["errors"] == []
    assert D.find(res["dom"], "po-status")["text"].startswith("Saved 2026-10-29")
    assert TOK not in json.dumps(res["dom"]) and USR not in json.dumps(res["dom"])


def test_replace_shows_the_fields_again_without_a_value(tmp_path):
    res = load(tmp_path, SAVED, [{"do": "click", "id": "po-replace"}])
    assert res["errors"] == []
    assert not hidden(res, "po-token-wrap") and not hidden(res, "po-save")
    assert not D.find(res["dom"], "po-token")["value"]


def test_clear_and_test_and_alert_toggle_post_to_their_routes(tmp_path):
    res = load(tmp_path, SAVED, [{"do": "click", "id": "po-test"}, {"do": "change", "id": "po-alerts"}, {"do": "click", "id": "po-clear"}],
               **{"/test": {"ok": True}, "/alerts": SAVED, "/clear": OFF})
    assert res["errors"] == []
    assert [(f["method"], f["url"]) for f in res["fetches"] if f["method"] == "POST"] == [
        ("POST", "/v1/settings/pushover/test"), ("POST", "/v1/settings/pushover/alerts"), ("POST", "/v1/settings/pushover/clear")]
    assert D.find(res["dom"], "po-status")["text"] == "Not set up."
    assert hidden(res, "po-clear")
