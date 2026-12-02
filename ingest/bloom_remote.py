"""The per-Mac control panel on the Machines view (stdlib only): the Screen Sharing links.

The ledger never touches a Mac. Screen Sharing links are built from what each Mac reports about how it can be reached
(snapshot "reach"), plus an optional per-Mac address the owner typed in the machine profile. The addresses are shown only on
the owner's own Settings page and are never logged."""

SCREEN_OFF = "Screen Sharing is off on this Mac. Turn it on in System Settings > General > Sharing."
SCREEN_NOTE = ("Opens the Screen Sharing app on a Mac. Choose High Performance in the app for the smoothest picture (both Macs "
               "need Apple silicon). Browsers can't run High Performance mode.")


def _snapshot(db, mid):
    import bloom_settings_pins as SP
    return SP._snapshot(db, mid)


def screen_links(snap, override=None):
    """{"state": "links" | "off" | "unknown", "links": [{"label", "href"}], "text"}: from the Mac's reported reach. `override`
    (the profile's screen_share) replaces the detected home address when set."""
    reach = snap.get("reach") if isinstance(snap, dict) else None
    sharing = reach.get("screen_sharing") if isinstance(reach, dict) else None
    if sharing is False:
        return {"state": "off", "links": [], "text": SCREEN_OFF}
    if sharing is not True:
        return {"state": "unknown", "links": [], "text": ""}
    links = []
    home = override or reach.get("lan_ip") or reach.get("local_name")
    if home:
        links.append({"label": "Screen Sharing (home)", "href": "vnc://" + home})
    if reach.get("vpn_ip"):
        links.append({"label": "Screen Sharing (away)", "href": "vnc://" + reach["vpn_ip"]})
    return {"state": "links" if links else "unknown", "links": links, "text": SCREEN_NOTE if links else ""}


def view(db, now, ids, names, overrides):
    macs = []
    for mid in ids:
        snap = _snapshot(db, mid)
        macs.append({"id": mid, "name": names.get(mid) or mid, "reports": snap is not None,
                     "screen": screen_links(snap, overrides.get(mid)), "screen_share": overrides.get(mid) or ""})
    return {"machines": macs, "screen_note": SCREEN_NOTE}
