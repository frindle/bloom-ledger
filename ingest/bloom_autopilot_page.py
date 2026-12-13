"""The Autopilot page (GET /autopilot): per Mac, whether Darkbloom's Autopilot is on and what it has loaded, then the journal of
what it changed with the earnings check for each change. Reads GET /v1/autopilot/journal. Nothing here changes a Mac."""
import bloom_web as WEB

BODY = """<main><h1>Autopilot</h1>
<p class="meta">Once a Mac is enrolled, Darkbloom's Autopilot, not the ledger, decides which models it loads. This page only records
each change it makes and whether the model it loaded earned anything on that Mac. Every earnings figure is an estimate. A verdict
is Unknown when the ledger cannot say (no earnings for the Mac or the window yet, jobs not matched to a Mac, or a change that
happened in a gap between two status posts) and Too early while its first 6 hours are not over. Nothing here changes a Mac.</p>
<div class="picker"><label for="days">Show the last</label>
<select id="days"><option value="7">7 days</option><option value="30" selected>30 days</option><option value="90">90 days</option>
<option value="400">400 days</option></select></div>
<p id="err" class="bl-err" role="alert"></p>
<p id="cut" class="note" hidden></p>
<div id="macs"></div>
<p id="none" class="note" hidden>No Macs yet.</p>
<p id="basis" class="meta"></p></main>"""

SCRIPT = r"""
var VERDICT = {"earned": ["ok", "Earned"], "nothing yet": ["warn", "Nothing yet"], "too early": ["off", "Too early"], "unknown": ["off", "Unknown"]};
var PHASE = {"active": "ok", "transitioning": "warn", "recovering": "warn", "shadow": "off", "waiting": "off", "paused": "warn", "off": "off"};
function usd(m){ return m == null ? "n/a" : (m < 0 ? "−" : "") + "$" + (Math.abs(m) / 1e6).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2}); }
function when(t){ return t == null ? "n/a" : new Date(t * 1000).toISOString().replace("T", " ").slice(0, 16) + " UTC"; }
function pill(cls, text){ var s = document.createElement("span"); s.className = "pill " + cls; s.textContent = text; return s; }
function cell(tag, child, cls){ var c = document.createElement(tag); if (cls) c.className = cls; if (child == null) child = ""; if (typeof child === "string") c.textContent = child; else c.appendChild(child); return c; }
function names(l){ return l && l.length ? l.join(", ") : "none"; }
function yn(v, yes, no){ return v === true ? yes : v === false ? no : "n/a"; }
function stateLines(m){
  var dl = m.downloads === true ? "on" : m.downloads === false ? "off" : m.downloads_default ? "on (the default)" : "n/a";
  var phase = m.phase || (m.posted ? "n/a" : "no status yet");
  return [["Enrolled", yn(m.enrolled, "yes", "no")], ["Phase", phase], ["Paused", yn(m.paused, "yes", "no")], ["Autopilot in control", yn(m.active, "yes", m.observe_only ? "no (shadow, watching only)" : "no")],
          ["Loaded now", m.posted && m.resident != null ? names(m.resident) : "n/a"], ["Models Autopilot may use", m.selected_n == null ? "n/a" : String(m.selected_n)],
          ["Downloads on its behalf", dl]];
}
function opText(r){
  var t = (r.op_kind || "operation") + (r.reason ? " (" + r.reason + ")" : "");
  var f = r.from_models.length ? "unload " + names(r.from_models) : "", l = r.to_models.length ? "load " + names(r.to_models) : "";
  return t + (f || l ? ": " + [l, f].filter(Boolean).join(", ") : "") + (r.result ? ". Result: " + r.result : r.finished_at == null && r.kind === "operation" ? ". Running" : "");
}
function what(r){
  if (r.kind === "phase") return "Phase " + (r.phase_from ? r.phase_from + " to " : "now ") + r.phase_to;
  if (r.kind === "residency" && r.reason === "restart") return "Provider restarted" + (r.unloaded.length ? " (was loaded: " + names(r.unloaded) + ")" : "");
  if (r.kind === "residency") return "Models changed between two posts (loaded: " + names(r.loaded) + "; unloaded: " + names(r.unloaded) + ")" + (r.uncertain ? ". The time is not known: more than a few minutes passed between the two posts" : "");
  return opText(r);
}
function detail(c){
  if (!c) return "";
  var bits = [];
  if (c.basis === "mac") bits.push("Only models were unloaded, so this compares the Mac's total earnings (it does not show the unload paid)");
  c.new_models.forEach(function(p){ bits.push(p.model + " earned about " + usd(p.earned_micro) + " while loaded" + (p.unattributed_micro ? " (and " + usd(p.unattributed_micro) + " not matched to a Mac)" : "")); });
  [c.windows["6h"], c.windows["24h"]].forEach(function(w){
    if (w.before_micro == null) return;
    bits.push(w.hours + " h after " + usd(w.after_micro) + " vs " + usd(w.before_micro) + " before" + (w.over ? "" : " (pending)"));
  });
  if (c.uncertain || c.reason) bits.push({gap: "The change time is not known (a gap between two posts), so no verdict", prior_unknown: "What was loaded before this operation is not known, so which of its models are new is not known and there is no verdict", restart: "The provider restarted, so everything it had loaded was unloaded. No verdict"}[c.reason] || "No verdict for this change");
  var e = c.expect;
  if (e.old_micro_per_day != null || e.new_micro_per_day != null) bits.push("network median a day: old " + usd(e.old_micro_per_day) + ", new " + usd(e.new_micro_per_day));
  return bits.join(". ") + (bits.length ? "." : "");
}
function summaryText(s){
  var t = s.changes_7d + " changes in 7 days, " + s.changes_30d + " in 30 days; " + s.earned_30d + " of the " + s.judged_30d + " 30-day changes whose first 6 hours are over earned (estimate).";
  return t + (s.rate_change_micro_per_day == null ? " Earnings rate after vs before: n/a." : " Average change in earnings a day, 24 h after vs 24 h before: " + usd(s.rate_change_micro_per_day) + " (" + s.measured_30d + " changes).");
}
function panel(m, rows){
  var sec = document.createElement("section"); sec.className = "bl-panel";
  var h = document.createElement("h2"); h.textContent = m.name; sec.appendChild(h);
  var dl = document.createElement("dl"); dl.style.cssText = "display:grid;grid-template-columns:max-content 1fr;gap:.35rem 1.25rem;margin:0";
  stateLines(m).forEach(function(kv){ var a = document.createElement("dt"), b = document.createElement("dd"); a.className = "meta"; a.textContent = kv[0]; b.style.margin = "0"; b.textContent = kv[1]; dl.appendChild(a); dl.appendChild(b); });
  sec.appendChild(dl);
  var p = document.createElement("p"); p.className = "meta"; p.textContent = summaryText(m.summary); sec.appendChild(p);
  var wrap = document.createElement("div"); wrap.className = "scroll"; wrap.style.overflowX = "auto";
  var t = document.createElement("table"); t.style.cssText = "width:100%;min-width:40rem";
  var hd = document.createElement("thead"), hr = document.createElement("tr");
  ["When", "What Autopilot did", "Verdict", "Earnings check"].forEach(function(x){ var th = cell("th", x); th.scope = "col"; hr.appendChild(th); });
  hd.appendChild(hr); t.appendChild(hd);
  var tb = document.createElement("tbody");
  rows.forEach(function(r){
    var tr = document.createElement("tr"), c = r.check, v = c ? (VERDICT[c.verdict] || ["off", c.verdict]) : null;
    tr.appendChild(cell("td", when(r.at))); tr.appendChild(cell("td", what(r)));
    tr.appendChild(cell("td", v ? pill(v[0], v[1]) : "")); tr.appendChild(cell("td", detail(c)));
    tb.appendChild(tr);
  });
  t.appendChild(tb); wrap.appendChild(t); sec.appendChild(wrap);
  if (!rows.length) { var n = document.createElement("p"); n.className = "note"; n.textContent = m.enrolled ? "No changes recorded in this period." : "Not enrolled in Autopilot: nothing to record."; sec.appendChild(n); }
  return sec;
}
function render(d){
  var box = $("macs"); box.textContent = "";
  d.machines.forEach(function(m){ box.appendChild(panel(m, d.journal.filter(function(r){ return r.machine_id === m.machine_id; }))); });
  var cut = d.machines.filter(function(m){ return m.truncated; });
  $("cut").hidden = !cut.length;
  $("cut").textContent = cut.length ? "Only the newest " + d.limit + " changes are listed for " + cut.map(function(m){ return m.name + " (" + m.total + " recorded)"; }).join(", ") + ", so its counts are incomplete." : "";
  $("none").hidden = d.machines.length > 0; $("basis").textContent = d.basis || ""; $("err").textContent = "";
}
var busy = false, again = false;   // one request at a time: a poll that finds one pending is skipped, a change of period waits for it
function load(force){
  if (busy) { if (force) again = true; return; }
  busy = true;
  fetch("/v1/autopilot/journal?days=" + encodeURIComponent($("days").value), {cache: "no-store"})
    .then(function(r){ return r.ok ? r.json() : Promise.reject(); }).then(render)
    .catch(function(){ $("err").textContent = "Could not load the Autopilot journal."; })
    .then(function(){ busy = false; if (again) { again = false; load(false); } });
}
$("days").addEventListener("change", function(){ load(true); }); load(false); setInterval(function(){ if (!document.hidden) load(false); }, 30000);
"""


def page():
    return WEB.shell("Autopilot - bloom-ledger", BODY, WEB.COMMON_JS + SCRIPT)
