"""The Macs table on the home page. Each row sets the current model against the recommended one and, when they differ,
says why and when it corrects itself; it also shows how busy the Mac was, its Sandbox work and what it earned today.
The only control is automatic switching, on or off. Every figure comes from one /v1/status/now response; these tests
run the page script against the sample response in fixtures/status_now_fleet.json."""
import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

import bloom_accounting_page as PG
import dom_support as D

HERE = Path(__file__).resolve().parent
FLEET = json.loads((HERE / "fixtures" / "status_now_fleet.json").read_text())
CONTROL = "POST /v1/fleet/control"
CLICK_B = [{"do": "click", "id": "sw-studio-b"}]


def run(tmp_path, view, steps=None, extra=None):
    page = tmp_path / "home.html"
    page.write_text(PG.render_page())
    sp = tmp_path / "s.json"
    fetch = {"/v1/status/now": {"status": 200, "body": view}}
    fetch.update(extra or {})
    sp.write_text(json.dumps({"fetch": fetch, "steps": steps or []}))
    res = subprocess.run(["node", str(HERE / "dom_harness.js"), str(page), str(sp)], capture_output=True, text=True, timeout=60,
                         env={**{k: v for k, v in os.environ.items() if k != "NODE_V8_COVERAGE"}, "TZ": "UTC"})
    assert res.returncode == 0 and res.stdout, res.stderr[-600:]
    out = json.loads(res.stdout)
    assert out["errors"] == [], out["errors"]   # alert(), confirm() and script errors all land here
    return out


def fleet():
    return copy.deepcopy(FLEET)


def mac(view, mid):
    return next(m for m in view["machines"] if m["machine_id"] == mid)


def has(node, cls):
    return cls in (node["class"] or "").split()


def by_class(node, cls):
    return [n for n in D.walk(node) if has(n, cls)]


def texts(node, cls):
    return [n["text"] for n in by_class(node, cls)]


def row(out, mid):
    return D.find(out["dom"], "mac-" + mid)


def cell(out, mid, cls):
    (c,) = by_class(row(out, mid), cls)
    return c


def test_rows_lead_with_the_macs_name_and_put_the_hardware_second(tmp_path):
    out = run(tmp_path, FLEET)
    who = cell(out, "studio-b", "c-who")
    assert [(n["class"], n["text"]) for n in who["children"]] == [("uname", "Studio B"), ("usub", "Mac Studio M5 Ultra 256GB (leased)")]
    assert [texts(cell(out, mid, "c-who"), "uname") for mid in ("studio-a", "studio-b", "office-max")] == [["Studio A"], ["Studio B"], ["Office Max"]]


def test_a_renamed_mac_is_called_by_its_name_everywhere_and_keeps_its_machine_id(tmp_path):
    view = fleet()
    mac(view, "studio-a")["name"] = "Garden shed"
    mac(view, "studio-b")["name"] = "Attic"
    steps = [{"do": "click", "id": "row-studio-b"}] + CLICK_B
    out = run(tmp_path, view, steps, {CONTROL: {"status": 200, "body": {"ok": True, "mode": "off"}}})
    assert texts(cell(out, "studio-b", "c-who"), "uname") == ["Attic"]
    assert "Earns 75% less than Garden shed" in cell(out, "studio-b", "c-use")["text"]
    assert D.find(out["dom"], "sw-studio-b")["attrs"]["aria-label"] == "Automatic switching, Attic"
    assert D.find(out["dom"], "now-msg")["text"] == "Automatic switching is off for Attic."
    (post,) = [f for f in out["fetches"] if f["method"] == "POST"]
    assert json.loads(post["body"]) == {"machine_id": "studio-b", "mode": "off"}   # the id, never the name, goes to the ledger
    assert "Machine idstudio-b" in D.find(out["dom"], "unit-studio-b")["text"]


@pytest.mark.parametrize("name", [None, "", "   "])
def test_a_mac_without_a_saved_name_falls_back_to_its_machine_id(tmp_path, name):
    view = fleet()
    mac(view, "studio-b")["name"] = name
    out = run(tmp_path, view)
    who = cell(out, "studio-b", "c-who")
    assert texts(who, "uname") == ["studio-b"] and texts(who, "usub") == ["Mac Studio M5 Ultra 256GB (leased)"]
    assert D.find(out["dom"], "sw-studio-b")["attrs"]["aria-label"] == "Automatic switching, studio-b"


def test_hardware_line_is_left_out_when_it_only_repeats_the_name(tmp_path):
    view = fleet()
    o = mac(view, "office-max")
    o["name"] = o["chip"].upper()
    who = cell(run(tmp_path, view), "office-max", "c-who")
    assert texts(who, "uname") == [o["name"]] and texts(who, "usub") == []


def test_mismatching_mac_shows_both_models_the_reason_and_when_it_corrects(tmp_path):
    out = run(tmp_path, FLEET)
    b, advice = row(out, "studio-b"), mac(FLEET, "studio-b")["advice"]
    assert has(b, "mis")
    assert texts(cell(out, "studio-b", "c-now"), "umodel") == ["Qwen 3.5 35B"]
    assert texts(cell(out, "studio-b", "c-rec"), "umodel") == ["Gemma 4 26B"]
    assert "About $4.31 a day more" in cell(out, "studio-b", "c-rec")["text"]
    (band,) = by_class(b, "uband")
    assert has(band, "b-pending")
    assert texts(band, "ueta") == ["Switches in about 14 minutes"] and texts(band, "uwhy") == [advice["why"]]
    assert D.find(out["dom"], "now-lead")["text"] == "2 of 3 Macs are not on their recommended model."


def test_matching_mac_shows_no_eta_and_no_band(tmp_path):
    out = run(tmp_path, FLEET)
    a = row(out, "studio-a")
    assert not has(a, "mis")
    assert by_class(a, "uband") == [] and by_class(a, "ueta") == [] and by_class(a, "uwhy") == []
    assert texts(cell(out, "studio-a", "c-now"), "umodel") == ["Gemma 4 26B"]
    rec = cell(out, "studio-a", "c-rec")
    assert texts(rec, "umodel") == ["Gemma 4 26B"] and has(by_class(rec, "umodel")[0], "quiet") and "Matches" in rec["text"]
    assert "Switches" not in D.find(out["dom"], "row-studio-a")["text"]


def test_mac_without_automatic_switching_shows_instructions_not_a_toggle(tmp_path):
    out = run(tmp_path, FLEET)
    o, advice = row(out, "office-max"), mac(FLEET, "office-max")["advice"]
    assert advice["control"] == "unavailable"
    assert [n for n in D.walk(o) if n["attrs"].get("role") == "switch"] == [] and D.find(out["dom"], "sw-office-max") is None
    (band,) = by_class(o, "uband")
    assert has(band, "b-manual") and texts(band, "ueta") == [advice["eta"]["text"]] and "--auto-switch" in band["text"]
    assert texts(o, "unoctl") == ["Not set up"]
    for mid in ("studio-a", "studio-b"):   # the Macs that allow it get one switch each, set from advice.control
        sw = D.find(out["dom"], "sw-" + mid)
        assert sw["tag"] == "button" and sw["attrs"]["role"] == "switch" and sw["attrs"]["aria-checked"] == "true"
        assert sw["attrs"]["aria-label"].startswith("Automatic switching, Studio ")


def test_there_is_no_control_for_picking_a_model(tmp_path):
    out = run(tmp_path, FLEET, [{"do": "click", "id": "row-studio-b"}])
    rack = D.find(out["dom"], "now")
    assert [n["tag"] for n in D.walk(rack) if n["tag"] in ("select", "input", "form")] == []
    buttons = [n for n in D.walk(rack) if n["tag"] == "button"]
    assert sorted(n["id"] for n in buttons) == ["row-office-max", "row-studio-a", "row-studio-b", "sw-studio-a", "sw-studio-b"]


def test_sandbox_job_count_comes_from_the_use_block_not_the_sampler(tmp_path):
    view = fleet()
    b = mac(view, "studio-b")
    b["use"]["sandbox_jobs_now"], b["status"]["sampler"]["sandbox_jobs"] = 2, 7
    b["sandbox_now"] = {"jobs": 2}
    mac(view, "office-max")["use"]["sandbox_jobs_now"] = 1
    mac(view, "office-max")["sandbox_now"] = {"jobs": 1}
    mac(view, "studio-a")["sandbox_now"] = {"jobs": 0}
    out = run(tmp_path, view)
    sbx = cell(out, "studio-b", "c-sbx")["text"]
    assert "2 running" in sbx and "41%" in sbx and "$0.42 today" in sbx, sbx
    assert "7 jobs" not in row(out, "studio-b")["text"]
    assert "Idle" in cell(out, "studio-a", "c-sbx")["text"] and "1 running" in cell(out, "office-max", "c-sbx")["text"]


def test_use_shows_how_busy_each_mac_was_and_how_it_compares(tmp_path):
    out = run(tmp_path, FLEET)
    a, b, o = (cell(out, mid, "c-use")["text"] for mid in ("studio-a", "studio-b", "office-max"))
    assert "64%" in a and "Your top M5 Ultra earner" in a and "7% above network median" in a, a
    assert "11%" in b and "Earns 75% less than Studio A" in b and "network median" not in b, b   # vs_peer is null for it
    assert "3%" in o and "Earns 20% above network median" in o and "Studio" not in o, o           # the only M4 Max
    rack = D.find(out["dom"], "now")
    note = FLEET["fleet"]["families"][0]["note"]
    assert texts(rack, "fam") == ["M5 Ultra, 2 Macs" + note, "M4 Max, 1 Mac"]
    order = [n["id"] or n["class"] for n in rack["children"]]
    assert order == ["rhead", "fam", "mac-studio-a", "mac-studio-b", "fam", "mac-office-max"], order


def test_each_row_and_the_total_show_what_was_earned_today(tmp_path):
    out = run(tmp_path, FLEET)
    assert cell(out, "studio-b", "c-earn")["text"] == "Today (UTC)$0.64$0.52 after power"
    assert cell(out, "office-max", "c-earn")["text"] == "Today (UTC)$0.02-$0.01 after power"
    assert D.find(out["dom"], "now-total")["text"] == "All 3 Macs, today (UTC)$3.78$3.22 after power"
    assert cell(out, "office-max", "c-who")["text"] == "Office MaxMac Studio M4 Max 64GB"   # the memory is not said twice
    view = fleet()
    mac(view, "studio-a")["today"]["net_micro"] = None
    out = run(tmp_path, view)
    assert "No power price set" in cell(out, "studio-a", "c-earn")["text"]
    assert D.find(out["dom"], "now-total")["text"] == "All 3 Macs, today (UTC)$3.78"


@pytest.mark.parametrize("state,tone", [("dwell", "b-pending"), ("waiting", "b-pending"), ("switching", "b-pending"),
                                        ("blocked", "b-stuck"), ("offline", "b-stuck"), ("off", "b-manual")])
def test_every_eta_state_shows_the_ledgers_sentence_in_its_tone(tmp_path, state, tone):
    view = fleet()
    mac(view, "studio-b")["advice"]["eta"] = {"state": state, "text": "The ledger's sentence for " + state, "seconds": None}
    (band,) = by_class(row(run(tmp_path, view), "studio-b"), "uband")
    assert has(band, tone) and texts(band, "ueta") == ["The ledger's sentence for " + state]


@pytest.mark.parametrize("eta,control,said", [
    ({"state": "dwell", "seconds": 840}, "auto", "Switches in about 14 minutes"),
    ({"state": "switching", "seconds": 150}, "auto", "Loading the recommended model now, about 3 minutes to go"),
    ({"state": "waiting"}, "auto", "Switches once this Mac is idle"),
    ({"state": "off"}, "off", "Automatic switching is off for this Mac"),
    ({"state": "off"}, "unavailable", "Automatic switching is not set up on this Mac"),
])
def test_an_eta_without_a_sentence_still_says_when(tmp_path, eta, control, said):
    view = fleet()
    mac(view, "studio-b")["advice"].update(eta=eta, control=control)
    assert texts(row(run(tmp_path, view), "studio-b"), "ueta") == [said]


def test_offline_mac_says_so_in_its_row(tmp_path):
    view = fleet()
    b = mac(view, "studio-b")
    b["stale"], b["age_s"] = True, 2520
    b["advice"]["eta"] = {"state": "offline", "text": "This Mac has not reported for 42 minutes. It switches once it is back.", "seconds": None}
    out = run(tmp_path, view)
    assert has(row(out, "studio-b"), "off")
    (act,) = by_class(cell(out, "studio-b", "c-now"), "uact")
    assert has(act, "bad") and act["text"] == "Offline, last seen 42 minutes ago"
    assert D.find(out["dom"], "now-lead")["text"] == "2 of 3 Macs are not on their recommended model. 1 is not reporting."


def test_mac_that_never_reported_gets_a_row_that_says_what_to_do(tmp_path):
    view = fleet()
    view["machines"].append({"machine_id": "spare", "name": "Spare Mini", "chip": None, "received_at": None, "age_s": None,
                             "stale": True, "status": None, "today": None, "advice": None, "use": None})
    out = run(tmp_path, view)
    r = row(out, "spare")
    assert "No report yet" in cell(out, "spare", "c-now")["text"] and "None yet" in cell(out, "spare", "c-rec")["text"]
    assert texts(r, "ueta") == ["This Mac has not reported yet"] and "Run the installer from Setup" in r["text"]
    assert D.find(out["dom"], "sw-spare") is None
    assert texts(D.find(out["dom"], "now"), "fam")[-1] == "Chip not reported yet, 1 Mac"


def test_model_names_fall_back_to_the_model_id(tmp_path):
    view = fleet()
    del mac(view, "studio-b")["advice"]["names"]["gemma-4-26b-qat-4bit"]
    out = run(tmp_path, view)
    assert texts(cell(out, "studio-b", "c-rec"), "umodel") == ["gemma-4-26b-qat-4bit"]
    assert texts(cell(out, "studio-b", "c-now"), "umodel") == ["Qwen 3.5 35B"]


def test_status_without_advice_still_lists_the_macs(tmp_path):
    view = fleet()
    del view["fleet"]
    for m in view["machines"]:
        del m["advice"], m["use"]
    out = run(tmp_path, view)
    rack = D.find(out["dom"], "now")
    assert by_class(rack, "uband") == [] and by_class(rack, "usw") == [] and by_class(rack, "fam") == []
    assert texts(cell(out, "studio-b", "c-now"), "umodel") == ["qwen3.5-35b-a3b"]
    assert D.find(out["dom"], "now-lead")["text"] == "3 Macs, 1 serving."
    assert D.find(out["dom"], "now-total")["text"] == "All 3 Macs, today (UTC)$3.78$3.22 after power"


def test_unreachable_network_figures_are_said_once_above_the_table(tmp_path):
    net = D.find(run(tmp_path, FLEET)["dom"], "now-net")
    assert net["hidden"] is True and net["text"] == ""
    view = fleet()
    view["fleet"]["network"] = {"ok": False, "as_of": view["at"] - 5400, "error": "api.darkbloom.dev timed out"}
    net = D.find(run(tmp_path, view)["dom"], "now-net")
    assert net["hidden"] is False and net["attrs"]["role"] == "status"
    assert net["text"].startswith("Can't reach Darkbloom's network figures (api.darkbloom.dev timed out). Recommendations use the figures from ")


def test_rows_are_buttons_that_open_their_details(tmp_path):
    out = run(tmp_path, FLEET)
    btn = D.find(out["dom"], "row-studio-b")
    assert btn["tag"] == "button" and btn["attrs"]["type"] == "button"
    assert btn["attrs"]["aria-expanded"] == "false" and btn["attrs"]["aria-controls"] == "unit-studio-b"
    assert D.find(out["dom"], "unit-studio-b")["hidden"] is True
    out = run(tmp_path, FLEET, [{"do": "click", "id": "row-studio-b"}])
    pane = D.find(out["dom"], "unit-studio-b")
    assert D.find(out["dom"], "row-studio-b")["attrs"]["aria-expanded"] == "true" and pane["hidden"] is False
    assert D.find(out["dom"], "row-studio-a")["attrs"]["aria-expanded"] == "false"
    assert "What each model would pay this Mac" in pane["text"] and "Gemma 4 26B (recommended)$4.47 a day" in pane["text"], pane["text"]
    out = run(tmp_path, FLEET, [{"do": "click", "id": "row-studio-b"}, {"do": "click", "id": "row-studio-b"}])
    assert D.find(out["dom"], "row-studio-b")["attrs"]["aria-expanded"] == "false" and D.find(out["dom"], "unit-studio-b")["hidden"] is True


def test_switch_posts_the_mode_and_says_what_changed(tmp_path):
    out = run(tmp_path, FLEET, [{"do": "click", "id": "row-studio-b"}] + CLICK_B, {CONTROL: {"status": 200, "body": {"ok": True, "mode": "off"}}})
    (post,) = [f for f in out["fetches"] if f["method"] == "POST"]
    assert post["url"] == "/v1/fleet/control" and post["headers"]["content-type"] == "application/json"
    assert json.loads(post["body"]) == {"machine_id": "studio-b", "mode": "off"}
    msg = D.find(out["dom"], "now-msg")
    assert msg["text"] == "Automatic switching is off for Studio B." and not has(msg, "bad")
    # the table is read again straight away, and the row that was open stays open
    assert [f["url"] for f in out["fetches"]].count("/v1/status/now") == 2
    assert D.find(out["dom"], "row-studio-b")["attrs"]["aria-expanded"] == "true" and D.find(out["dom"], "unit-studio-b")["hidden"] is False
    view = fleet()
    mac(view, "studio-b")["advice"]["control"] = "off"
    out = run(tmp_path, view, CLICK_B, {CONTROL: {"status": 200, "body": {"ok": True, "mode": "auto"}}})
    (post,) = [f for f in out["fetches"] if f["method"] == "POST"]
    assert json.loads(post["body"]) == {"machine_id": "studio-b", "mode": "auto"}
    assert D.find(out["dom"], "now-msg")["text"] == "Automatic switching is on for Studio B."


def test_refused_change_shows_the_error_in_the_status_line_and_puts_the_switch_back(tmp_path):
    refusal = {"status": 403, "body": {"error": "changes are only accepted from your local network"}}
    out = run(tmp_path, FLEET, CLICK_B, {CONTROL: refusal})   # run() fails on any alert()
    msg = D.find(out["dom"], "now-msg")
    assert msg["text"] == "Automatic switching for Studio B was not changed: changes are only accepted from your local network."
    assert has(msg, "bad") and msg["attrs"]["role"] == "status"
    assert D.find(out["dom"], "sw-studio-b")["attrs"]["aria-checked"] == "true"
    assert D.find(out["dom"], "row-studio-b")["attrs"]["aria-expanded"] == "false"   # the switch is not part of the row button
    out = run(tmp_path, FLEET, CLICK_B, {CONTROL: {"status": 500, "body": {}}})
    assert D.find(out["dom"], "now-msg")["text"] == "Automatic switching for Studio B was not changed: the ledger refused it (500)."
    out = run(tmp_path, FLEET, CLICK_B, {CONTROL: {"network_error": True}})
    assert D.find(out["dom"], "now-msg")["text"] == "Can't reach the ledger. Automatic switching for Studio B was not changed."
    assert D.find(out["dom"], "sw-studio-b")["attrs"]["aria-checked"] == "true"


def test_home_page_has_no_right_now_box_and_asks_only_for_status(tmp_path):
    h, js = PG.body_html(), PG.script_js()
    assert "Right now" not in h and 'id="live"' not in h and 'class="live"' not in h and "Last hour:" not in h
    assert "/v1/live" not in js and "alert(" not in js
    out = run(tmp_path, FLEET)
    assert [f["url"] for f in out["fetches"] if "/v1/live" in f["url"]] == []
    assert D.find(out["dom"], "live") is None and D.find(out["dom"], "now-box")["hidden"] is False


def test_copy_is_sentence_case_without_arrows_or_middle_dots(tmp_path):
    out = run(tmp_path, FLEET, [{"do": "click", "id": "row-studio-a"}, {"do": "click", "id": "row-office-max"}])
    section = next(n for n in D.walk(out["dom"]) if n["tag"] == "section" and has(n, "now"))
    for mark in ("→", "·", "•"):
        assert mark not in section["text"]
    rack = D.find(out["dom"], "now")
    (head,) = by_class(rack, "rhead")
    heads = [n["text"] for n in D.walk(head) if not n["children"]]
    assert "Current model" in heads and "Recommended" in heads and "Automatic switching" in heads, heads
    labels = texts(rack, "lab") + heads
    assert all(s[:1].isupper() and s != s.upper() for s in labels if s), labels
    assert "earned across" not in section["text"] and "Since " not in section["text"]


def sbx_view(**sn):
    v = fleet()
    m = v["machines"][0]
    m["use"]["sandbox_jobs_now"] = sn.get("jobs") or 0
    m["sandbox_now"] = m["use"]["sandbox_now"] = {"jobs": None, "linux_used": None, "linux_total": None, "macos_used": None, "macos_total": None,
                                                  "mode": None, "age_s": None, **sn}
    return v, m["machine_id"]


def test_sandbox_column_shows_running_jobs_and_slots(tmp_path):
    v, mid = sbx_view(jobs=2, linux_used=3, linux_total=3, macos_used=0, macos_total=2, mode="accepting", age_s=4)
    r = row(run(tmp_path, v), mid)
    assert "2 running" in texts(r, "spill")
    assert "Linux 3/3 · macOS 0/2 in use" in texts(r, "usub")


def test_sandbox_column_idle_and_mode(tmp_path):
    v, mid = sbx_view(jobs=0, linux_used=0, linux_total=3, mode="paused")
    r = row(run(tmp_path, v), mid)
    assert texts(r, "spill") == ["Idle", "paused"]
    assert "Linux 0/3 in use" in texts(r, "usub")


def test_status_page_has_the_sandbox_card_and_live_column():
    import bloom_web as W
    html = W.status_page()
    assert "<h2>Sandbox</h2>" in html and html.index("<h2>Macs</h2>") < html.index("<h2>Sandbox</h2>") < html.index("<h2>Alerts</h2>")
    assert 'id="sbx-rows"' in html and "Live data" in html and "Linux slots" in html and "macOS slots" in html
    assert "Jobs, 24 h" in html and "/v1/status/now" in html and "setInterval(loadLive, 15000)" in html
