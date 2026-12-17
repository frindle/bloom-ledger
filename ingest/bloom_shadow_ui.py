"""The "Shadow vs BloomGauge" section of the home page: markup, style and inline script (no external assets).

Reads /v1/fleet/shadow (bloom_shadow.summary): one line per Mac and a total, for the last 24 hours, the last 7 days or since
shadow started. It shows how often the ledger's dry run chose the model the Mac was serving, the switches each side made, what
was really earned and the two estimates. The period buttons follow the graph section's. Nothing here changes a Mac."""


def section_html():
    return (
        '  <section aria-labelledby="shadow-h"><h2 id="shadow-h">Shadow vs BloomGauge</h2>\n'
        '    <p class="meta">Dry run: the model the ledger would pick for each Mac against the one it served. Nothing is switched.</p>\n'
        '    <div class="picker">\n'
        '      <span id="shadow-win-l">Compare over</span>\n'
        '      <span role="group" aria-labelledby="shadow-win-l" class="seg"><button type="button" id="shadow-24h" aria-pressed="true">'
        '24 hours</button><button type="button" id="shadow-7d" aria-pressed="false">7 days</button>'
        '<button type="button" id="shadow-all" aria-pressed="false">Since it started</button></span>\n'
        '    </div>\n'
        '    <p id="shadow-note" class="meta" role="status"></p>\n'
        '    <div class="scroll"><table class="days shadow"><caption id="shadow-cap"></caption><thead id="shadow-head"></thead>'
        '<tbody id="shadow-rows"></tbody></table></div>\n'
        '    <ul id="shadow-now" class="shadow-now"></ul>\n'
        '    <details class="shadow-how"><summary>How the estimates work</summary><p id="shadow-basis" class="meta"></p></details>\n'
        '  </section>\n'
    )


def style():
    return (
        '  table.shadow tr.total th, table.shadow tr.total td { border-top: 2px solid var(--ink); font-weight: 600; }\n'
        '  .shadow-now { margin: .75rem 0 0; padding-left: 1.1rem; max-width: 46rem; } .shadow-now li { margin: .3rem 0; }\n'
        '  .shadow-now:empty { display: none; } .shadow-now li[title] { cursor: help; }\n'
        '  .shadow-how { margin-top: .75rem; max-width: 46rem; } .shadow-how summary { cursor: pointer; font-size: .9em; }\n'
    )


def script_js():
    return r"""(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const sign = v => v > 0 ? "+" : v < 0 ? "−" : "";
  const usd = m => (m < 0 ? "−" : "") + "$" + (Math.abs(m) / 1e6).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const HEADS = [["Same model", "Share of the compared hours both sides were on the same model (hours compared)"],
                 ["Switches", "Model switches: the ledger's / the Mac's"],
                 ["Earned", "Paid inference the ledger recorded; ~ = matched to a Mac rather than reported for it"],
                 ["Served (est.)", "The models the Macs served, at Darkbloom's median a day for that chip"],
                 ["Ledger (est.)", "The ledger's picks, priced the same way"],
                 ["Real vs median", "Earned divided by Served (est.): how far real earnings sit from the median prices (n/a with nothing to compare)"],
                 ["Served (scaled)", "Served (est.) times Real vs median, on the scale of Earned"],
                 ["Ledger (scaled)", "Ledger (est.) times Real vs median, on the scale of Earned"],
                 ["Difference", "Ledger minus served, at median prices"]];
  const SPANS = { "24h": "the last 24 hours", "7d": "the last 7 days", "all": "the whole time shadow has run" };
  let last = null, win = "24h";
  function cell(tag, text, cls, scope) {
    const c = document.createElement(tag);
    c.textContent = text;
    if (cls) c.className = cls;
    if (scope) c.scope = scope;
    return c;
  }
  // Real earnings over the median-priced estimate of what the Mac served: how far above (or below) Darkbloom's median this Mac earns.
  const ratio = w => w.actual_micro > 0 && w.served_est_micro > 0 ? w.actual_micro / w.served_est_micro : null;
  const scaled = (v, r) => v == null || r == null ? "n/a" : usd(Math.round(v * r));
  const money = (v, mark) => v == null ? "n/a" : (mark ? "~" : "") + usd(v);
  function line(name, w, total) {
    const tr = document.createElement("tr");
    if (total) tr.className = "total";
    tr.append(cell("th", name, "", "row"));
    if (!w) {
      tr.append(cell("td", "No status yet", ""));
      for (let i = 1; i < HEADS.length; i++) tr.append(cell("td", "", "num"));
      return tr;
    }
    tr.append(cell("td", w.agree_pct == null ? "n/a" : w.agree_pct + "% (" + w.hours + " h)", "num"));
    tr.append(cell("td", w.ledger_switches + " / " + w.served_switches, "num"));
    tr.append(cell("td", money(w.actual_micro, w.actual_estimated), "num"));
    tr.append(cell("td", money(w.served_est_micro), "num"));
    tr.append(cell("td", money(w.ledger_est_micro), "num"));
    const r = ratio(w);
    tr.append(cell("td", r == null ? "n/a" : r.toFixed(2) + "×", "num"));
    tr.append(cell("td", scaled(w.served_est_micro, r), "num"));
    tr.append(cell("td", scaled(w.ledger_est_micro, r), "num"));
    tr.append(cell("td", w.diff_micro == null ? "n/a" : sign(w.diff_micro) + usd(Math.abs(w.diff_micro))
      + (w.diff_pct == null ? "" : " (" + sign(w.diff_pct) + Math.abs(w.diff_pct) + "%)"), "num"));
    return tr;
  }
  function models(m, ids) {
    return (ids || []).map(x => m.names[x] || x).join(" + ") || "no model";
  }
  const same = (a, b) => (a || []).join("|") === (b || []).join("|");
  const day = v => v == null ? "" : " (" + usd(v) + "/day)";
  // One short line per Mac only when there is something to say; the pick's detail goes in the line's tooltip.
  function nowLine(m) {
    const li = document.createElement("li"), r = m.latest;
    if (!r) { li.textContent = m.name + ": no status yet."; return li; }
    const parts = [], pick = r.up && r.pick && r.pick.length ? r.pick : null;
    const fresh = pick && !same(pick, r.differ ? r.ledger : r.served);
    if (!r.up) parts.push("not serving, time left out");
    else if (r.differ) parts.push("ledger would serve " + models(m, r.ledger) + day(r.ledger_micro_per_day) + ", Mac serves "
      + models(m, r.served) + day(r.served_micro_per_day));
    if (fresh) parts.push("prefers " + models(m, pick) + (r.differ || r.pick_micro_per_day == null || r.served_micro_per_day == null
      ? day(r.pick_micro_per_day) : " (" + usd(r.pick_micro_per_day) + " vs " + usd(r.served_micro_per_day) + "/day)"));
    if (fresh && r.blocked) parts.push("left alone: " + r.blocked);
    else if (fresh && r.waiting_for) parts.push("waiting: " + r.waiting_for);
    if (r.up && !pick && r.why) parts.push(r.why.replace(/\.$/, ""));
    if (!parts.length) return null;
    li.textContent = m.name + ": " + parts.join("; ") + ".";
    if (pick) {
      const bits = [];
      if (r.pick_micro_per_day != null) bits.push("median " + usd(r.pick_micro_per_day) + " a day"
        + (r.pick_machines ? " across " + r.pick_machines + " Macs with this chip" : ""));
      bits.push(r.fits === true ? "fits in memory" : r.fits === false ? "does not fit in memory" : "memory fit not known");
      bits.push(r.on_disk === true ? "on this Mac's disk" : r.on_disk === false ? "not on this Mac's disk" : "disk contents not known");
      li.title = "Ledger's pick " + models(m, pick) + ": " + bits.join(", ");
    }
    return li;
  }
  function draw() {
    const d = last;
    if (!d) return;
    const seen = d.machines.filter(m => m.windows);
    const head = document.createElement("tr");
    head.append(cell("th", "Mac", "", "col"));
    for (const [h, tip] of HEADS) { const th = cell("th", h, "num", "col"); th.title = tip; head.append(th); }
    $("shadow-head").replaceChildren(head);
    const rows = d.machines.map(m => line(m.name, m.windows && m.windows[win], false));
    if (d.total[win]) rows.push(line("Total", d.total[win], true));
    $("shadow-rows").replaceChildren(...rows);
    const lines = d.machines.map(nowLine).filter(Boolean);
    if (!lines.length && seen.length) { const li = document.createElement("li"); li.textContent = "Every Mac is on the ledger's pick."; lines.push(li); }
    $("shadow-now").replaceChildren(...lines);
    $("shadow-cap").textContent = d.started_at == null ? ""
      : "Running since " + new Date(d.started_at * 1000).toISOString().slice(0, 16).replace("T", " ") + " UTC.";
    let note = "";
    if (!d.on) note = "Shadow mode is turned off (BLOOM_SHADOW=0), so nothing new is being compared.";
    else if (!seen.length) note = "Nothing to compare yet. It starts with each Mac's next status report.";
    else if (!d.network.ok && d.network.error) note = d.network.error;
    $("shadow-note").textContent = note;
    $("shadow-basis").textContent = "Estimates price each model at Darkbloom's public median a day for that Mac's chip, so they "
      + "compare model choices, not real earnings. Only Earned is real money; the scaled columns multiply the estimates by Real vs "
      + "median so they sit on the same scale as Earned, while Difference stays at median prices. A Mac serving several models counts "
      + "as its best-paid one. Each switch costs the model's load time (measured on that Mac, or " + d.assumed_load_s + " seconds where "
      + "it has no measurement). The ledger switches like automatic switching would: only for a clearly better-paid model, only while "
      + "idle, at most once every " + Math.round(d.min_gap_s / 60) + " minutes, and never on a Mac that serves more than one model or "
      + "has Darkbloom's own autopilot on. Time a Mac was not reporting or serving, or had no published median, is left out."
      + (d.keep_s ? " Detail older than " + Math.round(d.keep_s / 86400) + " days is kept as totals only." : "");
  }
  async function load() {
    try {
      const r = await fetch("/v1/fleet/shadow", { cache: "no-store", signal: AbortSignal.timeout(30000) });
      if (!r.ok) throw new Error("HTTP " + r.status);
      last = await r.json();
      draw();
    } catch (e) {
      $("shadow-note").textContent = "Can't load the shadow comparison.";
    }
    setTimeout(load, 300000);
  }
  for (const v of Object.keys(SPANS)) $("shadow-" + v).addEventListener("click", () => {
    win = v;
    for (const w of Object.keys(SPANS)) $("shadow-" + w).setAttribute("aria-pressed", String(w === v));
    draw();
  });
  load();
})();"""
