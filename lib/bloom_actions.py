"""The one table of control-panel actions, shared by the server and the Mac client (stdlib only, Python 3.9).

Both sides import this file: the server uses it to reject unknown names and bad numbers before queuing, the client uses it to
validate again and to build the argv lists it runs. An action is added here and nowhere else. Every command is an argv list,
never a shell string, and only Darkbloom's own CLI (and, for pause / resume / schedule, the Sandbox CLI) is ever named.

Never in this table and never reachable by any input: darkbloom start, any --force, stop, uninstall, logout, unenroll, update,
report, local, cluster, switch (model switching stays in bloom_control), payout / withdraw / wallet / key commands, editing any
file, Sandbox install, managed-disk, provider-hold, slots / cache / workspace sizing.

The two bloomgauge-* actions are the exception to "argv list": they run no command. The Mac client asks BloomGauge's own
agent tool (client/bloom_gauge.py) to turn its Manager on or off, and never picks a model."""
import re

TIMEOUT_S = 60
EXPIRE_S = 600                       # a queued action nobody picked up is dropped after this
ID_RE = re.compile(r"^[0-9a-f]{8,32}\Z")
OUTCOME_RE = re.compile(r"^(ok|failed|rejected|skipped:[a-z-]{1,40})\Z")
DB, SB = "darkbloom", "darkbloom-sandbox"


def _a(label, steps, arg=None, confirm=False, gauge=None):
    """steps: [(tool, argv builder taking the number)]; arg: (unit, lowest, highest) or None; gauge: "auto" or "manual" for
    the in-process BloomGauge actions (no steps)."""
    return {"label": label, "steps": steps, "arg": arg, "confirm": confirm, "gauge": gauge,
            "restart": any(argv(0) == ["restart"] for _, argv in steps)}


ACTIONS = {
    "restart": _a("Restart Darkbloom", [(DB, lambda n: ["restart"])], confirm=True),
    "autopilot-pause": _a("Pause autopilot", [(DB, lambda n: ["autopilot", "pause"])]),
    "autopilot-resume": _a("Resume autopilot", [(DB, lambda n: ["autopilot", "resume"])]),
    "idle-keep-loaded": _a("Keep models loaded", [(DB, lambda n: ["idle", "keep-loaded"])]),
    "idle-unload-after": _a("Unload models after idle time", [(DB, lambda n: ["idle", "unload-after", str(n)])],
                            arg=("minutes", 1, 10080)),
    "cache-limit": _a("Set daily cache writes, then restart",
                      [(DB, lambda n: ["cache", "set", "--daily-write-gb", str(n)]), (DB, lambda n: ["restart"])],
                      arg=("GB", 0, 10000), confirm=True),
    "autoupdate-on": _a("Turn Darkbloom auto-update on", [(DB, lambda n: ["autoupdate", "enable"])]),
    "autoupdate-off": _a("Turn Darkbloom auto-update off", [(DB, lambda n: ["autoupdate", "disable"])]),
    "sandbox-pause": _a("Pause Sandbox", [(SB, lambda n: ["pause"])]),
    "sandbox-resume": _a("Resume Sandbox", [(SB, lambda n: ["resume"])]),
    "sandbox-schedule-off": _a("Turn the Sandbox schedule off", [(SB, lambda n: ["schedule", "off"])]),
    "bloomgauge-auto": _a("BloomGauge: automatic (Manager on)", [], gauge="auto"),
    "bloomgauge-manual": _a("BloomGauge: manual (local work)", [], gauge="manual"),
}
GAUGE_TEXT = {"auto": "BloomGauge Manager on (through BloomGauge's own agent tool)",
              "manual": "BloomGauge Manager off, keeps the current model (through BloomGauge's own agent tool)"}


AUTOPILOT_OWNED = ("idle-keep-loaded", "idle-unload-after")   # Autopilot sets the idle policy itself while a Mac is enrolled


def valid(name, arg=None):
    """True when `name` is in the table and `arg` is what it needs: a whole number in range, or None for an action with none."""
    a = ACTIONS.get(name) if isinstance(name, str) else None
    if a is None:
        return False
    if a["arg"] is None:
        return arg is None
    _, lo, hi = a["arg"]
    return isinstance(arg, int) and not isinstance(arg, bool) and lo <= arg <= hi


def build(name, arg=None):
    """[(tool, argv without the binary name), ...] in order, or None when the name or number is not valid."""
    if not valid(name, arg):
        return None
    return [(tool, argv(arg)) for tool, argv in ACTIONS[name]["steps"]]


def display(name, arg=None):
    """The commands as an owner would type them. A numbered action with no number given shows its lowest value."""
    a = ACTIONS.get(name)
    if a is None:
        return None
    if a["gauge"]:
        return GAUGE_TEXT[a["gauge"]]
    steps = build(name, arg if arg is not None or a["arg"] is None else a["arg"][1])
    return " && ".join(" ".join([t] + av) for t, av in steps) if steps else None


def catalog():
    """What the Machines page needs to draw the buttons."""
    return [{"name": n, "label": a["label"], "confirm": a["confirm"], "restart": a["restart"], "runs": display(n),
             "arg": None if a["arg"] is None else {"unit": a["arg"][0], "min": a["arg"][1], "max": a["arg"][2]}}
            for n, a in ACTIONS.items()]
