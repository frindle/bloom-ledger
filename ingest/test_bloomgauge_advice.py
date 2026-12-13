"""The recommendation follows BloomGauge's own per-Mac numbers when the Mac has a fresh BloomGauge report, and the network
median otherwise; and the Your Macs card says who is switching. All figures and names are made up."""
import pytest

import bloom_advice as ADV
import test_fleet_advice as T
import test_home_page_rack as R


def gm(model, plan=True, switchable=True, usd_h=None, tier="class", warm=None, warm_h=None):
    return {"model": model, "plan": plan, "usd_h": usd_h, "low": None, "high": None, "tier": tier, "switchable": switchable,
            "warm_usd_h": warm, "warm_h": warm_h, "requests": None}


def status(models, **kw):
    s = T.status(**kw)
    s["gauge"] = {"mode": "auto", "models": models}
    return s


def pick(models, stale=False, **kw):
    a, _ = ADV.advise(status(models, **kw), None, T.net(), "off", stale)
    return a


def test_own_numbers_beat_estimates_and_the_network_once_there_are_two_warm_hours():
    a = pick([gm("near-tie", warm=0.08, warm_h=3.0, usd_h=0.2), gm("mid-payer", usd_h=0.05), gm("big-payer", switchable=False, usd_h=0.5)])
    assert a["recommended"] == ["near-tie"] and a["basis"] == "bloomgauge"
    assert "BloomGauge: $0.08/warm h on this Mac over 3.0 h" in a["why"]


def test_under_two_warm_hours_the_estimate_is_used_with_its_tier():
    a = pick([gm("near-tie", warm=0.08, warm_h=1.9, usd_h=0.01), gm("mid-payer", usd_h=0.05)])
    assert a["recommended"] == ["mid-payer"] and "BloomGauge estimate (Macs like yours) $0.05/h" in a["why"]
    a = pick([gm("mid-payer", usd_h=0.05, tier="own")])
    assert "BloomGauge estimate (this Mac) $0.05/h" in a["why"]


def test_a_model_that_cannot_be_switched_to_or_is_not_in_the_plan_is_never_recommended():
    a = pick([gm("big-payer", switchable=False, usd_h=9.0), gm("near-tie", plan=False, usd_h=9.0), gm("mid-payer", usd_h=0.05)])
    assert a["recommended"] == ["mid-payer"]
    a = pick([gm("big-payer", switchable=False, usd_h=9.0), gm("near-tie", plan=False, usd_h=9.0)])
    assert a["recommended"] == [] and "BloomGauge" in a["why"]


def test_a_model_with_no_gauge_numbers_falls_back_to_the_network_median():
    a = pick([gm("big-payer"), gm("mid-payer", usd_h=0.0001)])
    assert a["recommended"] == ["big-payer"] and "a median" in a["why"]


def test_no_gauge_report_or_a_stale_one_keeps_the_network_path():
    plain = ADV.advise(T.status(), None, T.net(), "off")[0]
    assert plain["basis"] == "network" and plain["recommended"] == ["big-payer"]
    stale = pick([gm("mid-payer", usd_h=9.0)], stale=True)
    assert stale["basis"] == "network" and stale["recommended"] == ["big-payer"]


def test_a_switch_target_never_names_an_unswitchable_model():
    st = status([gm("big-payer", switchable=False, usd_h=9.0), gm("mid-payer", usd_h=0.05)])
    a, target = ADV.advise(st, None, T.net(), "auto")
    assert target["models"] == ["mid-payer"] and "BloomGauge estimate" in target["why"]


# ---- the Your Macs card
def eta_text(tmp_path, control="unavailable", host=None, gauge=None):
    view = R.fleet()
    m = R.mac(view, "studio-b")
    m["advice"].update(eta={"state": "off"}, control=control)
    m["status"] = dict(m["status"] or {}, host=dict((m["status"] or {}).get("host") or {}, **(host or {})))
    if gauge:
        m["status"]["gauge"] = gauge
    return R.texts(R.row(R.run(tmp_path, view), "studio-b"), "ueta")


@pytest.mark.parametrize("host,gauge,said", [
    ({"bloomgauge_auto": True}, None, "BloomGauge Manager is switching"),
    ({"bloomgauge_auto": False}, None, "Automatic switching is not set up on this Mac"),
    ({"bloomgauge_auto": False}, {"mode": "manual"}, "Manual (local work)"),
    ({"bloomgauge_auto": None}, {"mode": "manual"}, "Manual (local work)"),
])
def test_card_says_who_is_switching(tmp_path, host, gauge, said):
    assert eta_text(tmp_path, host=host, gauge=gauge) == [said]
