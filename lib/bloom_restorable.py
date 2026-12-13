"""The one table of settings the ledger may put back, shared by the server and the Mac client (stdlib only, Python 3.9).

Both sides import this file: the server uses it to decide what to send and to print the fix command, the client uses it to
validate again and to build the argv list it runs. A row is added here and nowhere else. Every command is an argv list,
never a shell string, and only Darkbloom's own CLI (and, for direct egress, the Sandbox CLI) is ever named.

Not in the table, and never run: darkbloom start / stop / update / report / local / cluster / uninstall / logout / unenroll,
any --force, and any darkbloom-sandbox command other than the two direct-egress rows. Turning direct egress itself on is
not a row yet (its command is not confirmed): it is flag-only."""

RESTART_ARGV = ["restart"]
EGRESS_GATE = "direct-egress"      # the Sandbox usage text must contain this before a row with this gate is used
SANDBOX_HINT = "change it in Darkbloom Sandbox"
FLAG_ONLY = {"egress.enabled": "turn direct egress back on in Darkbloom Sandbox"}   # drifted, but no command to run


def _num(lo, hi, whole=False):
    def ok(v):
        return (isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi      # NaN and inf fail the range
                and (not whole or v == int(v)))
    return ok


def _bool(v):
    return isinstance(v, bool)


def _false(v):
    return v is False


def _n(v):
    """A number as plain digits for an argv (no exponent, no trailing zeros)."""
    return str(int(v)) if v == int(v) else ("%.6f" % v).rstrip("0").rstrip(".")


def _action(aid, scope, tool, gate, restart, keys, argv):
    return {"id": aid, "scope": scope, "tool": tool, "gate": gate, "restart": restart, "keys": keys, "argv": argv}


ACTIONS = (
    _action("cache-write-limit", "provider", "darkbloom", None, True,
            {"cache.daily_write_gb": _num(0, 10000)},
            lambda v: ["cache", "set", "--daily-write-gb", _n(v["cache.daily_write_gb"])]),
    _action("auto-update", "provider", "darkbloom", None, False,
            {"provider.auto_update": _bool},
            lambda v: ["autoupdate", "enable" if v["provider.auto_update"] else "disable"]),
    _action("idle-timeout", "provider", "darkbloom", None, False,
            {"backend.idle_timeout_mins": _num(0, 10080, whole=True)},
            lambda v: (["idle", "keep-loaded"] if v["backend.idle_timeout_mins"] == 0
                       else ["idle", "unload-after", _n(v["backend.idle_timeout_mins"])])),
    _action("autopilot", "provider", "darkbloom", None, False,
            {"backend.model_autopilot.paused": _bool},
            lambda v: ["autopilot", "pause" if v["backend.model_autopilot.paused"] else "resume"]),
    # all four caps are set together
    _action("egress-caps", "sandbox", "darkbloom-sandbox", EGRESS_GATE, False,
            {"egress.down_mbps": _num(1, 10000), "egress.up_mbps": _num(1, 10000),
             "egress.daily_gb": _num(1, 10000), "egress.monthly_gb": _num(1, 100000)},
            lambda v: ["direct-egress", "caps", "--down-mbps", _n(v["egress.down_mbps"]), "--up-mbps", _n(v["egress.up_mbps"]),
                       "--daily-gb", _n(v["egress.daily_gb"]), "--monthly-gb", _n(v["egress.monthly_gb"])]),
    # The schedule field name in the egress status is not confirmed; it is only ever put back to "off" (false).
    _action("egress-schedule-off", "sandbox", "darkbloom-sandbox", EGRESS_GATE, False,
            {"egress.schedule_enabled": _false},
            lambda v: ["direct-egress", "schedule", "off"]),
)
# Settings Darkbloom Autopilot decides itself once a Mac is enrolled (models, idle policy, preload, slots): auto-restore never
# puts these back then, so the two never take turns undoing each other.
AUTOPILOT_OWNED = frozenset({"backend.idle_timeout_mins", "backend.enabled_models", "backend.preload_models",
                             "backend.startup_preload", "backend.max_model_slots"})
RESTORABLE = {k: a for a in ACTIONS for k in a["keys"]}


def action_for(scope, key):
    a = RESTORABLE.get(key)
    return a if a is not None and a["scope"] == scope else None


def valid(key, value):
    a = RESTORABLE.get(key)
    return a is not None and a["keys"][key](value)


def build(items):
    """Actions to run for the reply's list of key/expected pairs: unknown keys, bad values and multi-key rows that miss a
    key are dropped. Each is a dict (id, tool, gate, restart, keys, argv) with argv WITHOUT the binary name."""
    have = {}
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and isinstance(it.get("key"), str) and it["key"] in RESTORABLE and "expected" in it:
            have[it["key"]] = it["expected"]
    out = []
    for a in ACTIONS:
        if all(k in have and a["keys"][k](have[k]) for k in a["keys"]):
            out.append({"id": a["id"], "tool": a["tool"], "gate": a["gate"], "restart": a["restart"], "keys": sorted(a["keys"]),
                        "argv": a["argv"](have)})
    return out


def display(action):
    """The command as an owner would type it (for alerts and the Machines page)."""
    text = " ".join([action["tool"]] + action["argv"])
    return text + " && darkbloom restart" if action["restart"] else text


def fix_command(scope, key, values):
    """The command that sets `key` back, given `values` (every value of that scope the row needs); None when not restorable."""
    a = action_for(scope, key)
    if a is None:
        return None
    built = build([{"key": k, "expected": values[k]} for k in a["keys"] if k in values])
    return display(built[0]) if built else None


def hint(scope, key):
    """What to tell the owner for a setting that has no command in the table."""
    if key in FLAG_ONLY:
        return FLAG_ONLY[key]
    return SANDBOX_HINT if scope == "sandbox" and key not in RESTORABLE else None
