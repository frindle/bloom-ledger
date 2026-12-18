"""The ledger home page as Python-built HTML: no external assets, one inline style block and one inline script.

Bookkeeping view, not tax advice."""


import bloom_earnings_graph as GR
import bloom_earnings_machines_ui as EMU
import bloom_shadow_ui as SHU


def body_html():
    """The page <main> markup as a string."""
    return (
        '<main>\n'
        '  <div class="top">\n'
        '    <h1>Ledger</h1>\n'
        '    <nav aria-label="Pages"><a href="/log">Log</a> <a href="/tax">Tax year</a> <a href="/settings">Settings</a></nav>\n'
        '  </div>\n'
        '  <p id="banner" class="banner" role="alert" hidden>Can\'t reach the ledger. Showing nothing until it answers.</p>\n'
        '  <section class="now" aria-labelledby="now-h"><h2 id="now-h">Your Macs</h2>\n'
        '    <p id="now-lead" class="nlead"></p>\n'
        '    <p id="now-net" class="nnet" role="status" hidden></p>\n'
        '    <div id="now-box" class="rackbox" hidden>\n'
        '      <ul id="now" class="rack"></ul>\n'
        '      <p id="now-total" class="rtotal"></p>\n'
        '    </div>\n'
        '    <p id="now-msg" class="nmsg" role="status"></p>\n'
        '    <p id="now-note" class="meta" role="status"></p>\n'
        '  </section>\n'
        + GR.section_html() + EMU.section_html() + SHU.section_html() +
        '  <div class="picker">\n'
        '    <label for="period">Period</label>\n'
        '    <select id="period"><option value="day">Today</option><option value="week">This week</option><option value="month" selected>This month</option><option value="quarter">This quarter</option><option value="ytd">Year to date</option><option value="last_year">Last year</option></select>\n'
        '    <label for="machine">Machine</label>\n'
        '    <select id="machine"><option value="">All machines</option></select>\n'
        '  </div>\n'
        '  <section aria-labelledby="streams-h"><h2 id="streams-h">What each kind of work paid</h2>\n'
        '    <div id="streams" class="streams"></div>\n'
        '    <p class="meta">Power while working is the metered cost of the minutes that stream was running a job. Idle minutes and your own work are counted below, in the net after costs.</p>\n'
        '  </section>\n'
        '  <section aria-labelledby="data-h"><h2 id="data-h">Data moved</h2>\n'
        '    <div id="data" class="data"></div>\n'
        '    <p id="data-note" class="meta"></p>\n'
        '  </section>\n'
        '  <section aria-labelledby="sum-h"><h2 id="sum-h">Net after costs: all Macs</h2><div id="summary" class="ledger"></div><p id="power-note" class="meta"></p><p id="whole-days-note" class="meta">Lease and depreciation count whole days, including the rest of today, so a period that is still running shows the full day\'s cost.</p><div id="mac-table"></div></section>\n'
        '  <section aria-labelledby="models-h"><h2 id="models-h">By model</h2><p id="models-lead" class="meta"></p><div id="models-table"></div></section>\n'
        '  <section aria-labelledby="days-h"><h2 id="days-h">Days</h2>\n'
        '    <div class="scroll"><table class="days"><caption>Newest first. Open a day to see its minutes and every payment.</caption>\n'
        '      <thead><tr><th scope="col">Date</th><th scope="col" class="num">GPU</th><th scope="col" class="num">Sandbox</th><th scope="col" class="num">Power</th><th scope="col" class="num">Energy (kWh)</th><th scope="col" class="num">Paid h</th><th scope="col" class="num">Hours</th><th scope="col" class="num">Tokens</th></tr></thead>\n'
        '      <tbody id="day-rows"></tbody></table></div>\n'
        '  </section>\n'
        '  <section aria-labelledby="entries-h"><h2 id="entries-h">Purchases and other entries</h2>\n'
        '    <p class="meta">Add what you buy for this work so it counts as a write-off on the tax year. Hardware is depreciated; everything else is expensed in the year you paid. Internet and machine-loan interest count at the business share (enter interest only, never loan principal); electricity bills are already covered by metered power.</p>\n'
        '    <form id="entry-form" class="entry-form" novalidate>\n'
        '      <label for="e-date">Date paid</label>\n'
        '      <input id="e-date" type="date">\n'
        '      <label for="e-amount">Amount (USD)</label>\n'
        '      <input id="e-amount" inputmode="decimal">\n'
        '      <label for="e-category">Category</label>\n'
        '      <select id="e-category"><option value="hardware">Hardware</option><option value="software">Software or subscription</option><option value="internet">Internet service</option><option value="supplies" selected>Supplies</option><option value="electricity">Electricity bill</option><option value="interest">Loan interest (machine)</option><option value="other">Other</option></select>\n'
        '      <label for="e-kind">Type</label>\n'
        '      <select id="e-kind"><option value="cost">Expense (write-off)</option><option value="receipt">Other income</option><option value="contribution">Card top-up of the Darkbloom balance (your own money in)</option></select>\n'
        '      <label for="e-note">Note</label>\n'
        '      <input id="e-note">\n'
        '      <label for="e-machine">Mac</label>\n'
        '      <select id="e-machine"><option value="">Mac in the filter above, if any</option></select>\n'
        '      <label for="e-vendor">Paid to</label>\n'
        '      <input id="e-vendor" maxlength="200" autocomplete="off">\n'
        '      <label for="e-purpose">Business purpose</label>\n'
        '      <input id="e-purpose" maxlength="200" autocomplete="off">\n'
        '      <label for="e-pct">Business use (%)</label>\n'
        '      <input id="e-pct" inputmode="numeric" value="100">\n'
        '      <label for="e-receipt">Receipt (PDF or photo, up to 10 MB)</label>\n'
        '      <input id="e-receipt" type="file" accept="application/pdf,image/jpeg,image/png,image/heic,image/webp">\n'
        '      <button type="submit" class="add">Add entry</button>\n'
        '    </form>\n'
        '    <p id="entry-msg" class="meta" role="status"></p>\n'
        '    <p class="meta">A voided entry stays listed for the record but no longer counts.</p>\n'
        '    <div class="scroll"><table><caption>Manual entries for the period; voided entries are marked</caption>\n'
        '      <thead><tr><th scope="col">Date</th><th scope="col">Kind</th><th scope="col">Category</th><th scope="col" class="num">Amount</th><th scope="col">Machine</th><th scope="col">Note</th><th scope="col">Paid to</th><th scope="col">Purpose</th><th scope="col" class="num">Business %</th><th scope="col">Receipt</th><th scope="col">Status</th><th scope="col"><span class="sr">Action</span></th></tr></thead>\n'
        '      <tbody id="entry-rows"></tbody></table></div>\n'
        '  </section>\n'
        '  <section class="alerts" aria-labelledby="alerts-h"><h2 id="alerts-h">Alerts</h2><ul id="alerts"></ul></section>\n'
        '</main>\n'
    )


def render_page():
    """The complete home page as one HTML string."""
    return (
        '<!doctype html>\n'
        '<html lang="en">\n'
        '<head>\n'
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <title>Ledger</title>\n'
        '  ' + style_block() + '\n'
        '</head>\n'
        '<body>\n'
        '  ' + body_html() + '\n'
        '  <script>' + script_js() + '</script>\n'
        '</body>\n'
        '</html>'
    )


def now_js():
    """The rack: one row per Mac from GET /v1/status/now, refreshed every 15 s (the Sandbox cells every 5 s). A row puts the model the Mac is on next
    to the one the ledger recommends, then how busy the Mac was over the last day on Darkbloom and on Sandbox, what it
    earned today, and its automatic-switching switch (POST /v1/fleet/control). When the two models differ, a band under
    the row says when that corrects itself and why. A row is a button that opens that Mac's details. Every figure in a
    row comes from the one response, so a row cannot contradict itself."""
    return r"""
(function () {
  "use strict";
  const $ = id => document.getElementById(id);
  const rack = $("now"), box = $("now-box"), note = $("now-note"), total = $("now-total"), lead = $("now-lead"), net = $("now-net"), msg = $("now-msg");
  if (!rack) return;
  const SVGNS = "http" + ":" + "//www.w3.org/2000/svg";   // an XML namespace id, not a link
  const open = new Set(), saving = new Set();
  const TONE = { dwell: "pending", waiting: "pending", switching: "pending", blocked: "stuck", offline: "stuck" };
  const BASIS = { network: "network median", this_mac: "this Mac's own earnings", blend: "this Mac and the network" };
  // The column heads. Each cell repeats its head as a label, shown once the table no longer fits side by side.
  const HEADS = ["Mac", "Current model", "Recommended", "Darkbloom busy, 24 h", "Sandbox busy, 24 h", "Today (UTC)"], SWITCHING = "Automatic switching";
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function sv(tag, attrs) {
    const n = document.createElementNS(SVGNS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }
  function money(m) {
    if (m == null) return "n/a";
    return (m < 0 ? "-" : "") + "$" + (Math.abs(m) / 1e6).toFixed(2);
  }
  function pct(f) {
    if (f == null) return "n/a";
    return f > 0 && f < 0.005 ? "<1%" : Math.round(f * 100) + "%";
  }
  function count(n) { return Math.round(n).toLocaleString("en-US"); }
  function plural(n, one, many) { return n + " " + (n === 1 ? one : many); }
  function ago(s) {
    if (s == null) return "never";
    if (s < 90) return Math.round(s) + " seconds ago";
    if (s < 5400) return Math.round(s / 60) + " minutes ago";
    if (s < 172800) return Math.round(s / 3600) + " hours ago";
    return Math.round(s / 86400) + " days ago";
  }
  function span(s) {
    if (s == null) return "unknown";
    if (s < 5400) return Math.round(s / 60) + " minutes";
    if (s < 172800) return (s / 3600).toFixed(1) + " hours";
    return (s / 86400).toFixed(1) + " days";
  }
  function left(s) {
    if (s < 60) return "under a minute";
    if (s < 5400) return plural(Math.ceil(s / 60), "minute", "minutes");
    return (s / 3600).toFixed(1) + " hours";
  }
  function clock(ts) { return new Date(ts * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }); }
  function stamp(iso) {
    const d = iso ? new Date(iso) : null;
    return d && !isNaN(d) ? d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : (iso || "");
  }
  function modelName(a, id) { return (a && a.names && a.names[id]) || id; }
  function modelNames(a, ids) { return (ids || []).map(id => modelName(a, id)).join(", "); }
  function shortChip(c) { return String(c || "").replace(/^Apple\s+/, ""); }
  // What the Mac is called: the display name saved for it in Settings, or its machine id until one is saved.
  function label(m) { return String(m.name || "").trim() || m.machine_id; }

  // What Darkbloom on the Mac is doing, in a few words, and the colour of the Mac's light.
  function activity(m) {
    const st = m.status, dbk = (st && st.darkbloom) || {}, models = dbk.models || [];
    const running = models.reduce((s, x) => s + (x.running || 0), 0), waiting = models.reduce((s, x) => s + (x.waiting || 0), 0);
    if (!st) return { kind: "missing", text: "No report yet" };
    if (m.stale) return { kind: "missing", text: "Offline, last seen " + ago(m.age_s) };
    if (dbk.state === "off") return { kind: "missing", text: "Darkbloom is not running" };
    if (dbk.state === "unknown") return { kind: "missing", text: "Darkbloom has not written its state yet" };
    if (dbk.state === "loading") return { kind: "waiting", text: "Loading a model" };
    if (dbk.state === "serving") return { kind: "sealed", serving: true,
      text: running ? "Serving " + plural(running, "request", "requests") + (waiting ? ", " + waiting + " waiting" : "") : "Serving" };
    return { kind: "idle", text: "Idle" };
  }
  // The Mac's own description, with its memory added only when the description does not already say it.
  function hardware(m) {
    const st = m.status, ho = (st && st.host) || {}, mem = (st && st.memory) || {};
    const gb = Math.round(ho.memory_gb || mem.total_gb || 0), base = m.chip || ho.chip || "";
    if (!gb || new RegExp("(^|\\D)" + gb + "\\s?GB", "i").test(base)) return base;
    return base ? base + ", " + gb + " GB" : gb + " GB memory";
  }
  // When the mismatch corrects itself. The ledger's own sentence when it sent one.
  function etaText(a, st) {
    const e = a.eta || {}, s = e.seconds, g = (st && st.gauge) || {}, h = (st && st.host) || {};
    if (e.state !== "offline") {
      if (g.mode === "manual") return "Manual (local work)";
      if (h.bloomgauge_auto === true || g.automatic === "on") return "BloomGauge Manager is switching";
    }
    if (e.text) return e.text;
    if (e.state === "dwell") return s != null ? "Switches in about " + left(s) : "Switches after its minimum time on the current model";
    if (e.state === "waiting") return "Switches once this Mac is idle";
    if (e.state === "switching") return "Loading the recommended model now" + (s != null ? ", about " + left(s) + " to go" : "");
    if (e.state === "blocked") return "Can't switch on its own";
    if (e.state === "offline") return "This Mac has stopped reporting";
    return a.control === "unavailable" ? "Automatic switching is not set up on this Mac" : "Automatic switching is off for this Mac";
  }
  function versus(r) {
    const d = Math.round((r - 1) * 100);
    return d ? Math.abs(d) + "% " + (d > 0 ? "above" : "below") : "";
  }
  // Earnings against the network median for the same chip on the same model. After a line that already
  // speaks of earnings it drops its verb, so both fit the column.
  function peerLine(u, after) {
    if (u.vs_peer == null) return "";
    const v = versus(u.vs_peer);
    if (!v) return after ? "At the network median" : "Earns the network median";
    return (after ? "" : "Earns ") + v + " network median";
  }
  function familyLine(u, fam) {
    if (u.vs_family == null || !fam || fam.n < 2) return "";
    if (u.vs_family >= 0.995) return "Your top " + shortChip(fam.chip) + " earner";
    return "Earns " + Math.round((1 - u.vs_family) * 100) + "% less than " + (fam.best || "your best " + shortChip(fam.chip));
  }
  function meter(frac, kind) {
    const m = el("span", "umeter"), track = el("span", "mtrack"), fill = el("span", "mfill m-" + kind);
    fill.style.width = (100 * Math.max(0, Math.min(1, frac || 0))).toFixed(1) + "%";
    track.setAttribute("aria-hidden", "true"); track.appendChild(fill);
    m.append(track, el("span", "mnum", pct(frac)));
    return m;
  }
  // The live Sandbox state: a pill with the running jobs (or Idle), and the mode when the Mac is not accepting work.
  function sandboxNow(sn, jobs) {
    if (jobs == null) return sub("No figures yet");
    const wrap = el("span", "sbx-now");
    wrap.appendChild(el("span", "spill" + (jobs > 0 ? " on" : ""), jobs > 0 ? jobs + " running" : "Idle"));
    if (sn.mode && sn.mode !== "accepting") wrap.appendChild(el("span", "spill warn", sn.mode));
    return wrap;
  }
  function slotLine(sn) {
    const part = (name, used, tot) => used == null || tot == null ? null : name + " " + used + "/" + tot;
    const parts = [part("Linux", sn.linux_used, sn.linux_total), part("macOS", sn.macos_used, sn.macos_total)].filter(Boolean);
    return parts.length ? parts.join(" \u00b7 ") + " in use" : "";
  }
  // The live part of the Sandbox cell (jobs pill, mode, slots): rebuilt on its own by the 5 s poll of /v1/now/sandbox.
  const sbxLive = new Map();
  function sbxKids(sn, jobs) { return [sandboxNow(sn, jobs), sub(slotLine(sn))].filter(Boolean); }
  async function liveSbx() {
    if (document.hidden) return;
    let d;
    try {
      const r = await fetch("/v1/now/sandbox", { cache: "no-store" });
      if (!r.ok) return;
      d = await r.json();
    } catch (e) { return; }
    for (const sn of d.machines || []) {
      const w = sbxLive.get(sn.machine_id);
      if (w && sn.jobs != null) w.replaceChildren(...sbxKids(sn, sn.jobs));
    }
  }
  function cell(cls, name, kids) {
    const c = el("span", "c " + cls);
    c.appendChild(el("span", "lab", name));
    for (const k of kids) if (k) c.appendChild(k);
    return c;
  }
  // Local work: the owner's own work on a Mac (their own model runs, a local-endpoint client). It is not paid work and does not
  // count toward the business share, so say so plainly while it runs, and how long it ran today (UTC).
  function localBadge(m) {
    const lw = m.local_work;
    if (!lw || !lw.running) return null;
    const b = el("span", "usub ulocal"), kinds = (lw.kinds || []).join(", ");
    b.append(el("span", "ulocal-t", "Local work running"), kinds ? " (" + kinds + ")" : "");
    return b;
  }
  function localToday(m) {
    const lw = m.local_work;
    return lw && lw.minutes_today ? el("span", "usub", "Local work today: " + lw.hours_today.toFixed(1) + " h" + (lw.unverified_minutes_today ? " (may be overstated: this Mac's older client does not say which process was busy)" : "")) : null;
  }
  // Notices on a Mac's row: a runaway macOS process, something slowing Darkbloom, a not-wanted process. Never "local work".
  function notices(m) {
    const ns = m.notices || [];
    if (!ns.length) return null;
    const box = el("span", "usub unotice");
    for (const n of ns) box.appendChild(el("span", "unotice-i" + (n.level === "alert" ? " bad" : ""), n.text));
    return box;
  }
  // This Mac's client version, whether it is current, and "updating" or "update failed: why" (self-update).
  function clientLine(m) {
    const c = m.client;
    if (!c || !c.text) return null;
    return el("span", "usub uclient" + (c.state === "failed" ? " bad" : ""), c.text);
  }
  function sub(text) { return text ? el("span", "usub", text) : null; }
  function trace(st) {
    const rows = ((st && st.trace) || []).filter(r => r[0] != null);
    const wrap = el("div", "utrace");
    if (!rows.length || !document.createElementNS) return null;
    const W = 120, H = 36, n = rows.length, step = W / Math.max(59, n - 1), peak = Math.max(40, ...rows.map(r => r[0]));
    const svg = sv("svg", { viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none", role: "img", focusable: "false",
      "aria-label": "Power over the last hour, peak " + Math.round(peak) + " watts" });
    const x0 = W - (n - 1) * step;
    rows.forEach((r, i) => {
      const x = x0 + i * step - step / 2;
      if (r[1] > 0) svg.appendChild(sv("rect", { x: x, y: 0, width: step, height: H, class: "tr-inf" }));
      if (r[2] > 0) svg.appendChild(sv("rect", { x: x, y: H - 5, width: step, height: 5, class: "tr-sbx" }));
    });
    svg.appendChild(sv("polyline", { class: "tr-w", fill: "none", "vector-effect": "non-scaling-stroke",
      points: rows.map((r, i) => (x0 + i * step).toFixed(2) + "," + (H - 3 - (H - 8) * r[0] / peak).toFixed(2)).join(" ") }));
    wrap.append(svg, el("p", "meta", "Power over the last hour, peak " + Math.round(peak) + " W. Shaded minutes were serving; the strip along the bottom marks Sandbox jobs."));
    return wrap;
  }
  function line(dl, term, value, bad) {
    const d = el("div", bad ? "bad" : ""); d.append(el("dt", "", term), el("dd", "", value)); dl.appendChild(d);
  }
  function details(m) {
    const st = m.status, a = m.advice, u = m.use, pane = el("div", "udetail"), one = el("div", "dcol"), two = el("div", "dcol");
    if (a && a.match !== false && a.why) one.append(el("h3", "dh", a.match ? "Why this model" : "No recommendation yet"), el("p", "dp", a.why));
    const cands = (a && a.candidates) || [];
    if (cands.length) {
      const ul = el("ul", "cands");
      for (const c of cands) {
        const tags = [], why = [BASIS[c.basis] || ""], li = el("li");
        if ((a.recommended || []).includes(c.model)) tags.push("recommended");
        if ((a.current || []).includes(c.model)) tags.push("current");
        if (c.fits === false) why.push("does not fit in memory");
        if (c.on_disk === false) why.push("not on disk");
        li.append(el("span", "cn", modelName(a, c.model) + (tags.length ? " (" + tags.join(", ") + ")" : "")),
          el("span", "cv", c.micro_per_day == null ? "n/a" : money(c.micro_per_day) + " a day"), el("span", "cb", why.filter(Boolean).join(", ")));
        ul.appendChild(li);
      }
      one.append(el("h3", "dh", "What each model would pay this Mac"), ul);
    }
    if (u) {
      const dl = el("dl", "nrows"), p = u.peer;
      line(dl, "Darkbloom", "Busy " + pct(u.busy_frac) + (u.minutes != null ? " of " + count(u.minutes) + " reported minutes" : ""));
      line(dl, "Sandbox", "Jobs in " + pct(u.sandbox_frac) + " of those minutes");
      if (u.earned_micro_per_day != null) line(dl, "Earning rate", money(u.earned_micro_per_day) + " a day");
      if (u.tokens_per_h != null) line(dl, "Tokens", count(u.tokens_per_h) + " an hour");
      if (p && p.median_micro_per_day != null) line(dl, "Network median", money(p.median_micro_per_day) + " a day for " + shortChip(p.chip) +
        " on " + modelName(a, p.model) + (p.machines != null ? ", " + plural(p.machines, "Mac", "Macs") : ""));
      one.append(el("h3", "dh", "Last " + (u.window_h || 24) + " hours"), dl);
    }
    const ctl = st && st.control;
    if (a || ctl) {
      const dl = el("dl", "nrows"), last = ctl && ctl.last;
      if (a) line(dl, "In the ledger", a.control === "auto" ? "on" : a.control === "off" ? "off" : "not available for this Mac");
      line(dl, "On this Mac", ctl ? (ctl.enabled ? "allowed" : "not allowed") : "not set up");
      if (ctl && ctl.waiting_for) line(dl, "Waiting for", ctl.waiting_for);
      if (last) line(dl, "Last switch", [last.outcome, modelNames(a, last.models), stamp(last.at), last.seconds != null ? "took " + left(last.seconds) : ""].filter(Boolean).join(", "));
      if (ctl && (ctl.on_disk || []).length) line(dl, "On disk", modelNames(a, ctl.on_disk));
      one.append(el("h3", "dh", "Automatic switching"), dl);
      if (a && a.control === "unavailable" && !(st && st.host && st.host.bloomgauge_auto === true) && (a.match || !(a.eta && a.eta.text)))
        one.appendChild(el("p", "meta", "To allow it, run the installer on this Mac again with --auto-switch."));
    }
    if (!st) { two.appendChild(el("p", "meta", "Nothing else to show until this Mac reports.")); }
    else {
      const dbk = st.darkbloom || {}, mem = st.memory || {}, sa = st.sampler, co = dbk.coordinator || {}, ho = st.host || {}, tr = trace(st);
      two.appendChild(el("h3", "dh", "This Mac"));
      if (tr) two.appendChild(tr);
      if (mem.total_gb) {
        const used = mem.gpu_active_gb || 0, w = Math.max(0, Math.min(100, 100 * used / mem.total_gb));
        const bar = el("div", "nbar"); bar.setAttribute("role", "img");
        bar.setAttribute("aria-label", "Memory " + used + " of " + mem.total_gb + " GB in use");
        const fill = el("div", "nfill"); fill.style.width = w.toFixed(1) + "%"; bar.appendChild(fill);
        two.append(bar, el("p", "meta", used + " of " + mem.total_gb + " GB in use" +
          (mem.free_for_load_gb != null ? ", " + mem.free_for_load_gb + " GB free for loading a model" : "")));
      }
      const dl = el("dl", "nrows");
      line(dl, "Power", sa && sa.watts != null ? sa.watts + " W" : "not measured");
      line(dl, "GPU", sa && sa.gpu_pct != null ? sa.gpu_pct + " %" : "not measured");
      line(dl, "Coordinator", co.connected === true ? "connected" + (co.since ? " since " + stamp(co.since) : "")
        : co.connected === false ? "not connected" : "unknown", co.connected === false);
      line(dl, "Darkbloom", (dbk.version || "unknown version") + ", running for " + span(dbk.uptime_s));
      const sb = st.sandbox;
      if (sb) {
        // One freshness rule with the /status Sandbox card: the server's sandbox_now.fresh (reading at most 180 s old).
        const live = m.sandbox_now && m.sandbox_now.age_s != null ? m.sandbox_now : null;
        const fresh = sb.state === "on" && (live ? live.fresh === true : sb.status_age_s != null && sb.status_age_s + (m.age_s || 0) <= 180);
        const sl = sb.slots || {}, count = v => typeof v === "number" && v >= 0;
        const slotText = k => sl[k] && count(sl[k].total) && count(sl[k].free) ? sl[k].free + " of " + sl[k].total + " free" : "n/a";
        line(dl, "Sandbox", fresh ? (sb.mode || "unknown mode") + ", " + (sb.session || "unknown session") + ", " +
          plural(m.sandbox_now && m.sandbox_now.jobs != null ? m.sandbox_now.jobs : sb.jobs_running || 0, "job", "jobs") + " running" + (sb.updating ? ", updating" : "")
          : sb.state === "off" || sb.state === "on" ? "agent not reporting (last status " + span(live ? live.age_s : sb.status_age_s + (m.age_s || 0)) + " ago)"
          : sb.state === "missing" ? "installed but no status file" : "status unreadable", !fresh || sb.session !== "connected");
        if (fresh) {
          line(dl, "Sandbox slots", "Linux " + slotText("linux") + ", macOS " + slotText("macos"));
          line(dl, "Sandbox agent", (sb.version || "unknown version") + (sb.disks_online === false ? ", image disk offline" : ""), sb.disks_online === false);
        }
      }
      line(dl, "BloomGauge", ho.bloomgauge ? "running" : "not running");
      line(dl, "macOS", (ho.macos || "unknown") + ", up " + span(ho.uptime_s));
      line(dl, "Last seen", ago(m.age_s), m.stale);
      if (sa && (sa.other_procs || []).length) line(dl, "Other work", sa.other_procs.join(", "));
      if (m.local_work) line(dl, "Local work today", m.local_work.minutes_today ? m.local_work.hours_today.toFixed(1) + " h (" + m.local_work.minutes_today + " minutes)" : "none");
      if (m.ssd) {
        const sd = m.ssd, h = sd.health, pj = sd.projection || {}, gb = v => v == null ? "no data" : v.toFixed(v < 10 ? 1 : 0) + " GB/day";
        const tb = b => (b / 1e12).toFixed(1) + " TB";
        line(dl, "SSD writes", gb(sd.gb_per_day_30) + " over 30 days, " + gb(sd.gb_per_day_90) + " over 90 days" +
          (sd.lifetime_bytes != null ? ", " + tb(sd.lifetime_bytes) + " written in its life" : ""));
        if (h) {
          line(dl, "SSD health", (h.percentage_used != null ? h.percentage_used + "% worn" : "wear unknown") +
            (h.available_spare != null ? ", spare " + h.available_spare + "%" + (h.available_spare_threshold != null ? " (threshold " + h.available_spare_threshold + "%)" : "") : "") +
            (h.media_errors != null ? ", " + plural(h.media_errors, "media error", "media errors") : "") +
            (h.critical_warning ? ", critical warning " + h.critical_warning : ""), (sd.warnings || []).length > 0);
          const fc = sd.forecast || {}, fl = fc.basis === "fleet", why = fl ? " (estimate from other Macs' measured wear, scaled to this drive's size)" : "";
          line(dl, "SSD wear forecast", pj.state === "ok" || pj.state === "no writes"
            ? (pj.state === "no writes" ? "no writes seen at the 30-day rate, so no date for 100%" : (fc.days_to_100 === 0 ? "100% worn now" : "100% in about " + count(pj.days_to_100) + " days, around " + fc.date_100) + " at the 30-day rate") +
              ", " + pj.tb_per_pct + " TB written per 1% of wear" + (fl ? "" : " (measured on this Mac)") + why
            : "not enough data yet" + (pj.why ? ": " + pj.why : ""), fl && pj.days_to_100 != null && pj.days_to_100 < 1095);
          if (fc.wear_3y != null) line(dl, "SSD wear in 3 years", fc.wear_3y + "% worn at the 30-day rate" + (fl ? " (estimate)" : ""));
          if (fc.lease_end) line(dl, "SSD wear at lease end", fc.lease_end.wear + "% worn on " + fc.lease_end.date + (fl ? " (estimate)" : ""));
          const rt = fc.rates || {};
          line(dl, "SSD write rate", "today so far " + (rt.today_gb == null ? "no data" : rt.today_gb.toFixed(rt.today_gb < 10 ? 1 : 0) + " GB") + ", 7 days " + gb(rt.gb_per_day_7) + ", 30 days " + gb(rt.gb_per_day_30));
        } else line(dl, "SSD health", "not reported (smartctl not found on this Mac)");
        for (const w of sd.warnings || []) line(dl, "SSD warning", w, true);
      } else line(dl, "SSD writes", "not reported yet");
      line(dl, "Machine id", m.machine_id);
      two.appendChild(dl);
    }
    if (one.children.length) pane.appendChild(one);
    pane.appendChild(two);
    return pane;
  }
  async function refused(res) {
    let b = null;
    try { b = await res.json(); } catch (e) { b = null; }
    if (b && b.error) return String(b.error).replace(/[.\s]+$/, "");
    return res.status === 403 ? "changes are only accepted from your local network" : "the ledger refused it (" + res.status + ")";
  }
  async function setMode(m, b, word) {
    if (saving.has(m.machine_id)) return;
    const was = b.getAttribute("aria-checked") === "true", want = was ? "off" : "auto";
    const show = on => { b.setAttribute("aria-checked", on ? "true" : "false"); word.textContent = on ? "On" : "Off"; };
    saving.add(m.machine_id); b.setAttribute("aria-busy", "true"); show(!was); msg.textContent = "";
    let res = null, failed = "";
    try {
      res = await fetch("/v1/fleet/control", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ machine_id: m.machine_id, mode: want }) });
      if (!res.ok) failed = "Automatic switching for " + label(m) + " was not changed: " + await refused(res) + ".";
    } catch (e) { failed = "Can't reach the ledger. Automatic switching for " + label(m) + " was not changed."; }
    saving.delete(m.machine_id); b.removeAttribute("aria-busy");
    if (failed) { show(was); msg.className = "nmsg bad"; msg.textContent = failed; return; }
    msg.className = "nmsg"; msg.textContent = "Automatic switching is " + (want === "auto" ? "on" : "off") + " for " + label(m) + ".";
    await tick();
  }
  function switchButton(m, on) {
    const b = el("button", "usw"), track = el("span", "usw-track"), word = el("span", "usw-t", on ? "On" : "Off");
    b.type = "button"; b.id = "sw-" + m.machine_id; b.dataset.key = "sw:" + m.machine_id;
    b.setAttribute("role", "switch"); b.setAttribute("aria-checked", on ? "true" : "false");
    b.setAttribute("aria-label", "Automatic switching, " + label(m));
    track.appendChild(el("span", "usw-thumb")); b.append(track, word);
    b.addEventListener("click", () => setMode(m, b, word));
    return b;
  }
  function unit(m, fam) {
    const a = m.advice || null, u = m.use || null, st = m.status, t = m.today, act = activity(m), mis = !!(a && a.match === false);
    const li = el("li", "unit" + (act.kind === "missing" ? " off" : "") + (mis ? " mis" : "")), did = "unit-" + m.machine_id, isOpen = open.has(m.machine_id);
    li.id = "mac-" + m.machine_id;
    const btn = el("button", "uhead"); btn.type = "button"; btn.id = "row-" + m.machine_id; btn.dataset.key = "row:" + m.machine_id;
    btn.setAttribute("aria-expanded", isOpen ? "true" : "false"); btn.setAttribute("aria-controls", did);
    const who = el("span", "c c-who"), called = label(m), kit = hardware(m), hw = sub(kit.toLowerCase() === called.toLowerCase() ? "" : kit);
    const doing = el("span", "usub uact" + (act.kind === "missing" ? " bad" : ""));
    who.appendChild(el("span", "uname", called)); if (hw) who.appendChild(hw);
    doing.append(el("span", "light l-" + act.kind), el("span", "uact-t", act.text));
    const cur = a ? modelNames(a, a.current) : ((st && st.darkbloom && st.darkbloom.models) || []).map(x => x.model).join(", ");
    const rec = a ? modelNames(a, a.recommended) : "";
    const recName = el("span", "umodel" + (rec && mis ? "" : " quiet"), rec || "None yet");
    const recSub = !rec ? "" : !mis ? "Matches" : a.gain_micro_per_day > 0 ? "About " + money(a.gain_micro_per_day) + " a day more" : "Not on it";
    const jobs = m.sandbox_now ? m.sandbox_now.jobs : null, famLine = u ? familyLine(u, fam) : "";
    const sbxWrap = el("span", "sbx-live");
    sbxWrap.replaceChildren(...sbxKids(m.sandbox_now || {}, jobs));
    sbxLive.set(m.machine_id, sbxWrap);
    btn.append(who,
      cell("c-now", HEADS[1], [el("span", "umodel", cur || (st ? "No model loaded" : "Not known yet")), doing, localBadge(m), localToday(m), notices(m), clientLine(m)]),
      cell("c-rec", HEADS[2], [recName, sub(recSub)]),
      cell("c-use", HEADS[3], u ? [meter(u.busy_frac, "db"), sub(famLine), sub(peerLine(u, !!famLine))] : [sub("No figures yet")]),
      cell("c-sbx", HEADS[4], [u ? meter(u.sandbox_frac, "sbx") : null,
        sbxWrap, sub(t ? money(t.sandbox_micro) + " today" : "")]),
      cell("c-earn", HEADS[5], [el("span", "uearn-n" + (t ? "" : " quiet"), t ? money(t.earned_micro) : "n/a"),
        sub(t ? (t.net_micro == null ? "No power price set" : money(t.net_micro) + " after power") : "")]));
    const ctl = el("div", "uctl");
    ctl.appendChild(el("span", "lab", SWITCHING));
    if (a && (a.control === "auto" || a.control === "off")) ctl.appendChild(switchButton(m, a.control === "auto"));
    else ctl.appendChild(el("span", "usub unoctl", a ? "Not set up" : "Not available yet"));
    // The band under a row: when the mismatch corrects itself, then why the other model is recommended.
    const bandOf = (tone, when, why) => {
      const b = el("div", "uband b-" + tone), inner = el("div", "uband-in");
      inner.appendChild(el("p", "ueta", when));
      if (why) inner.appendChild(el("p", "uwhy", why));
      b.appendChild(inner);
      return b;
    };
    let band = null;
    if (!st) band = bandOf("manual", "This Mac has not reported yet", "Run the installer from Setup on this Mac and it will appear here with its figures.");
    else if (mis) band = bandOf(TONE[(a.eta || {}).state] || "manual", etaText(a, st), a.why);
    const d = details(m); d.id = did; d.hidden = !isOpen;
    btn.addEventListener("click", () => {
      const now = btn.getAttribute("aria-expanded") !== "true";
      btn.setAttribute("aria-expanded", now ? "true" : "false"); d.hidden = !now; d.classList.toggle("fresh", now);
      if (now) open.add(m.machine_id); else open.delete(m.machine_id);
    });
    li.append(btn, ctl);
    if (band) li.appendChild(band);
    li.appendChild(d);
    return li;
  }
  function familyHead(f) {
    const li = el("li", "fam"), h = el("p", "fam-h");
    h.append(el("strong", "", f.chip ? shortChip(f.chip) : "Chip not reported yet"), ", " + plural(f.n, "Mac", "Macs"));
    li.appendChild(h);
    if (f.note) li.appendChild(el("p", "fam-note", f.note));
    return li;
  }
  function headRow() {
    const li = el("li", "rhead"), inner = el("span", "rh-in");
    li.setAttribute("aria-hidden", "true");
    HEADS.forEach((text, i) => inner.appendChild(el("span", i === 5 ? "rh-earn" : "", text)));
    li.append(inner, el("span", "rh-ctl", SWITCHING));
    return li;
  }
  function summary(ms) {
    const n = ms.length, advised = ms.filter(m => m.advice).length, mism = ms.filter(m => m.advice && m.advice.match === false).length;
    const away = ms.filter(m => !m.status || m.stale).length;
    if (!n) return "";
    let s;
    if (!advised) s = plural(n, "Mac", "Macs") + ", " + ms.filter(m => activity(m).serving).length + " serving.";
    else if (!mism) s = n === 1 ? "This Mac is on its recommended model." : "All " + n + " Macs are on their recommended model.";
    else if (n === 1) s = "This Mac is not on its recommended model.";
    else s = mism + " of " + n + " Macs " + (mism === 1 ? "is not on its" : "are not on their") + " recommended model.";
    return s + (away && advised ? " " + away + (away === 1 ? " is" : " are") + " not reporting." : "");
  }
  function totals(ms) {
    total.replaceChildren();
    if (!ms.length) return;
    const withDay = ms.filter(m => m.today), earned = withDay.reduce((s, m) => s + (m.today.earned_micro || 0), 0);
    const priced = withDay.length && withDay.every(m => m.today.net_micro != null);
    // the ledger's day is the UTC day (same as the books), so say when it started here
    const t0 = new Date(); t0.setUTCHours(0, 0, 0, 0);
    const name = el("span", "rt-label"), fig = el("span", "rt-fig");
    name.append(ms.length === 1 ? "Today (UTC)" : "All " + ms.length + " Macs, today (UTC)");
    if (t0.getTimezoneOffset()) name.append(el("span", "rt-day", "The UTC day started at " + t0.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) + " here."));
    fig.appendChild(el("span", "rt-n", money(earned)));
    if (priced) fig.appendChild(el("span", "usub", money(withDay.reduce((s, m) => s + m.today.net_micro, 0)) + " after power"));
    total.append(name, fig);
  }
  function network(fleet) {
    const nw = fleet && fleet.network;
    if (!nw || nw.ok !== false) { net.hidden = true; net.textContent = ""; return; }
    net.textContent = "Can't reach Darkbloom's network figures" + (nw.error ? " (" + nw.error + ")" : "") + ". " +
      (nw.as_of ? "Recommendations use the figures from " + clock(nw.as_of) + "." : "Recommendations will appear once they load.");
    net.hidden = false;
  }
  async function tick() {
    let d;
    try {
      const r = await fetch("/v1/status/now", { cache: "no-store" });
      if (!r.ok) throw new Error("http");
      d = await r.json();
    } catch (e) { note.textContent = "Can't reach the ledger for Mac status."; return; }
    const ms = d.machines || [], fams = (d.fleet && d.fleet.families) || [], byId = new Map(ms.map(m => [m.machine_id, m]));
    const active = document.activeElement, key = active && active.dataset && active.dataset.key;
    const grouped = ms.length > 1 && fams.length > 0, placed = new Set(), items = [];
    for (const f of fams) {
      const mine = (f.machines || []).map(id => byId.get(id)).filter(x => x && !placed.has(x.machine_id));
      if (!mine.length) continue;
      const best = mine.find(m => m.use && m.use.vs_family != null && m.use.vs_family >= 0.995);
      const fam = { chip: f.chip, n: mine.length, best: best ? label(best) : "", note: f.note };
      if (grouped) items.push(familyHead(fam));
      for (const m of mine) { placed.add(m.machine_id); items.push(unit(m, fam)); }
    }
    const rest = ms.filter(m => !placed.has(m.machine_id));
    if (rest.length && grouped && placed.size) items.push(familyHead({ chip: "", n: rest.length, note: null }));
    for (const m of rest) items.push(unit(m, null));
    rack.replaceChildren(...(ms.length ? [headRow()] : []), ...items);
    if (key) for (const b of rack.querySelectorAll("button")) if (b.dataset.key === key) { b.focus(); break; }
    box.hidden = !ms.length;
    lead.textContent = summary(ms);
    totals(ms);
    network(d.fleet);
    note.textContent = ms.some(m => m.status) ? "" : "No Mac has checked in yet. Run the installer from Setup on each Mac.";
  }
  tick();
  setInterval(tick, 15000);
  setInterval(liveSbx, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) liveSbx(); });
})();
""".strip() + '\n'


def tokens_format_js():
    """Return JS source defining fmtTokensFull and fmtTokensCompact."""
    return (
        "function fmtTokensFull(n) {\n"
        '  if (typeof n !== "number" || !isFinite(n) || n < 0 || isNaN(n)) return "0";\n'
        "  var s = String(Math.floor(n));\n"
        '  return s.replace(/\\B(?=(\\d{3})+(?!\\d))/g, ",");\n'
        "}\n"
        "function fmtTokensCompact(n) {\n"
        '  if (typeof n !== "number" || !isFinite(n) || n < 0 || isNaN(n)) return "0";\n'
        '  if (n >= 1000000) return (n / 1000000).toFixed(1) + "M";\n'
        "  return fmtTokensFull(n);\n"
        "}\n"
    )


def kwh_format_js():
    """Return JS source for the fmtKwh formatter used in the inline script."""
    return """function fmtKwh(n) {
  if (typeof n !== "number" || isNaN(n) || !isFinite(n) || n < 0) return "0.0";
  return n.toFixed(1);
}
""".strip() + '\n'


def bytes_format_js():
    """Return JS source for fmtBytes: decimal units, one decimal above 1000 bytes."""
    return """function fmtBytes(n) {
  if (typeof n !== "number" || !isFinite(n) || n < 0) return "0 B";
  if (n < 1000) return Math.floor(n) + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let i = -1;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return n.toFixed(1) + " " + units[i];
}
"""


def script_js():
    """The inline JavaScript: fetches the summary, draws both streams and the days, and opens a day's logs on request."""
    return tokens_format_js() + kwh_format_js() + bytes_format_js() + GR.script_js() + EMU.script_js() + SHU.script_js() + """(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const NAMES = { gpu: "Darkbloom GPU", sandbox: "Sandbox", other: "Your own work", idle: "Idle", gap: "No reading" };
  const COLS = 8;
  let last = null;
  const open = new Set();
  const details = new Map();
  const showAll = new Set();
  function usd(micro) {
    const v = Math.abs(micro) / 1e6;
    return (micro < 0 ? "\\u2212$" : "$") + v.toFixed(2);
  }
  function usdFine(micro) {
    if (micro !== 0 && Math.abs(micro) < 10000) {
      const v = Math.abs(micro) / 1e6;
      const sign = micro < 0 ? "\\u2212$" : "$";
      return sign + v.toFixed(6).replace(/(\\.\\d{4}\\d*?)0+$/, "$1");
    }
    return usd(micro);
  }
  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }
  function notSet() {
    const span = el("span", "not set ", "notset");
    const a = el("a", "Set in Settings");
    a.href = "/settings";
    span.appendChild(a);
    return span;
  }
  function figure(label, value, note, title) {
    const d = document.createElement("div");
    d.appendChild(el("dt", label));
    const dd = document.createElement("dd");
    if (value === null) {
      dd.className = "notset";
      dd.appendChild(document.createTextNode("not set "));
      const a = el("a", "Set in Settings");
      a.href = "/settings";
      dd.appendChild(a);
    } else {
      dd.textContent = value;
    }
    if (title) dd.setAttribute("title", title);
    d.appendChild(dd);
    if (note !== undefined && note !== null) d.appendChild(el("p", note, "meta"));
    return d;
  }
  function sumLine(label, value, cls) {
    const row = el("div", null, cls || "line");
    row.appendChild(el("dt", label));
    const dd = el("dd");
    if (value === null) dd.appendChild(notSet()); else dd.textContent = value;
    row.appendChild(dd);
    return row;
  }
  function stream(key, earned, cost, minutes, extra, costKnown) {
    const art = el("article", null, "stream s-" + key);
    art.appendChild(el("h3", NAMES[key]));
    const dl = el("dl", null, "sum");
    dl.appendChild(sumLine("Earned", usd(earned)));
    dl.appendChild(sumLine("Power while working", costKnown ? usdFine(-cost) : null));
    dl.appendChild(sumLine("Margin over power", costKnown ? usdFine(earned - cost) : null, "line total"));
    art.appendChild(dl);
    const h = (minutes / 60).toFixed(minutes < 600 ? 2 : 1);
    art.appendChild(el("p", minutes + " paid minutes (" + h + " h)" + (extra ? ", " + extra : ""), "meta"));
    return art;
  }
  function dataText(t, key) {
    if (!t.net_minutes) return t.net_legacy_minutes ? "data not counted (before internet-only counting)" : "data not measured";
    return "data " + fmtBytes(t[key + "_bytes_in"] || 0) + " in, " + fmtBytes(t[key + "_bytes_out"] || 0) + " out";
  }
  function dataTile(key, label, t) {
    const art = el("article", null, "dtile s-" + key);
    art.appendChild(el("h3", label));
    const dl = el("dl", null, "bytes");
    for (const [dir, word] of [["in", "Downloaded"], ["out", "Uploaded"]]) {
      const row = el("div");
      row.appendChild(el("dt", word));
      row.appendChild(el("dd", fmtBytes(t[key + "_bytes_" + dir] || 0)));
      dl.appendChild(row);
    }
    art.appendChild(dl);
    return art;
  }
  function drawData(t) {
    const box = $("data");
    const note = $("data-note");
    if (!box) return;
    // Data moved is internet traffic only. Minutes recorded before the sampler counted internet-only (2026-11-19)
    // included LAN traffic (Time Machine, file shares); the server leaves their bytes out and counts them in
    // net_legacy_minutes.
    const legacy = t.net_legacy_minutes || 0;
    const legacyText = (legacy / 60).toFixed(1) + " h recorded before internet-only counting started on 2026-11-19 "
      + "included local network traffic such as Time Machine and file shares, so they are left out.";
    if (!t.net_minutes) {
      box.replaceChildren(el("p", legacy
        ? "Not counted: this period has no internet-only minutes yet. " + legacyText
        : "Not measured: the Mac sent no network counts for this period, so this is unknown, not zero.", "meta"));
      if (note) note.textContent = "";
      return;
    }
    box.replaceChildren(dataTile("gpu", NAMES.gpu, t), dataTile("sandbox", NAMES.sandbox, t), dataTile("total", "Whole machine (internet)", t));
    if (note) {
      const mh = (t.net_minutes / 60).toFixed(1);
      const of = t.minutes ? " of " + (t.minutes / 60).toFixed(1) + " h" : "";
      let txt = "Measured over " + mh + " h" + of + " in this period. The totals include idle time and your own work."
        + " Internet traffic only: Time Machine, file shares and other local traffic are not counted.";
      if (legacy > 0) txt += " " + legacyText;
      note.textContent = txt;
    }
  }
  function macTable(s) {
    const fine = (v) => v === null || v === undefined ? null : usdFine(v);
    const cell = (v) => {
      const td = el("td", null, "num");
      if (v === null || v === undefined) td.appendChild(notSet()); else td.textContent = v;
      return td;
    };
    const wrap = el("div", null, "scroll");
    const tb = el("table", null, "inner");
    tb.appendChild(el("caption", "Each Mac's share of the figures above"));
    const hr = el("tr");
    [["Mac", false], ["Inference", true], ["Sandbox", true], ["Lease", true], ["Depreciation", true], ["Net", true]].forEach((h) => {
      const th = el("th", h[0], h[1] ? "num" : null);
      th.setAttribute("scope", "col");
      hr.appendChild(th);
    });
    const thead = el("thead");
    thead.appendChild(hr);
    tb.appendChild(thead);
    const body = el("tbody");
    const line = (name, r, isTotal) => {
      const tr = el("tr", null, isTotal ? "total" : null);
      const th = el("th", name);
      th.setAttribute("scope", "row");
      tr.appendChild(th);
      tr.appendChild(cell(fine(r.inference_micro)));
      tr.appendChild(cell(fine(r.sandbox_micro)));
      tr.appendChild(cell(r.lease_cents === null || r.lease_cents === undefined ? null : (r.lease_cents === 0 && !isTotal ? "none" : usd(-r.lease_cents * 10000))));
      tr.appendChild(cell(r.depreciation_business_cents === null || r.depreciation_business_cents === undefined ? null : usd(-r.depreciation_business_cents * 10000)));
      tr.appendChild(cell(r.net_micro === null || r.net_micro === undefined ? null : usd(r.net_micro)));
      body.appendChild(tr);
    };
    for (const r of s.by_machine) line(r.display_name, r, false);
    const t = s.totals;
    const known = t.cost_micro !== null && t.cost_micro !== undefined;
    line("Total", {
      inference_micro: known ? (t.gpu_micro || 0) - (t.gpu_cost_micro || 0) : null, sandbox_micro: known ? (t.sandbox_micro || 0) - (t.sandbox_cost_micro || 0) : null,
      lease_cents: s.lease_cents, depreciation_business_cents: s.depreciation_business_cents, net_micro: s.net_micro }, true);
    tb.appendChild(body);
    wrap.appendChild(tb);
    return wrap;
  }
  function modelsTable(m) {
    const cell = (v) => {
      const td = el("td", null, "num");
      if (v === null || v === undefined) td.appendChild(notSet()); else td.textContent = v;
      return td;
    };
    const names = {};
    for (const r of m.rows) if (r.machine_id) names[r.machine_id] = r.display_name || r.machine_id;
    const several = Object.keys(names).length > 1 && !m.machine;
    const wrap = el("div", null, "scroll");
    const tb = el("table", null, "inner");
    tb.appendChild(el("caption", "Earned minus metered power per model, best net first. Each minute's power is shared among the jobs paid in it by tokens; minutes that served tokens with no payment in that minute (serving, unattributed), idle, Sandbox and own-work minutes and base rewards are listed last."));
    const hr = el("tr");
    [["Model", false], ["Jobs", true], ["Earned", true], ["Power", true], ["Net", true], ["$ per kWh", true]].forEach((h) => {
      const th = el("th", h[0], h[1] ? "num" : null);
      th.setAttribute("scope", "col");
      hr.appendChild(th);
    });
    const thead = el("thead");
    thead.appendChild(hr);
    tb.appendChild(thead);
    const body = el("tbody");
    for (const r of m.rows) {
      const tr = el("tr");
      const th = el("th", (r.bucket ? "(" + (r.bucket === "unattributed" ? r.model : r.bucket) + ")" : r.model) + (several && r.machine_id ? " on " + names[r.machine_id] : ""));
      th.setAttribute("scope", "row");
      tr.appendChild(th);
      tr.appendChild(cell(r.jobs));
      tr.appendChild(cell(usdFine(r.earned_micro)));
      tr.appendChild(cell(r.power_micro === null ? null : usdFine(r.power_micro)));
      tr.appendChild(cell(r.net_micro === null ? null : usdFine(r.net_micro)));
      tr.appendChild(cell(r.micro_per_kwh === null ? null : usd(r.micro_per_kwh)));
      body.appendChild(tr);
    }
    tb.appendChild(body);
    wrap.appendChild(tb);
    return wrap;
  }
  let modelsKey = null;
  async function loadModels(period, machine) {
    const box = $("models-table");
    if (!box) return;
    let url = "/v1/accounting/models?period=" + encodeURIComponent(period);
    if (machine) url += "&machine=" + encodeURIComponent(machine);
    try {
      const r = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(30000) });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const m = await r.json();
      const lead = $("models-lead");
      if (lead) lead.textContent = m.power_known ? "Power per model is " + (m.basis === "measured" ? "measured per request" : m.basis === "mixed" ? "measured for some days and Macs, estimated for the rest" : "estimated from tokens") + "." : (m.power_reason || "Power is not known.");
      if (m.rows.length) box.replaceChildren(modelsTable(m)); else box.replaceChildren();
    } catch (e) {
      modelsKey = null;
      const lead = $("models-lead");
      if (lead) lead.textContent = "Can't load the per-model figures.";
      box.replaceChildren();
    }
  }
  function render(s) {
    last = s;
    const t = s.totals;
    const costKnown = t.cost_micro !== null && t.cost_micro !== undefined;
    const gpuEarned = t.gpu_micro !== undefined ? t.gpu_micro : t.earned_micro - (t.sandbox_micro || 0);
    const box = $("streams");
    if (box) {
      box.replaceChildren(
        stream("gpu", gpuEarned, t.gpu_cost_micro || 0, t.gpu_minutes || 0, fmtTokensCompact(t.tokens) + " tokens, " + dataText(t, "gpu"), costKnown),
        stream("sandbox", t.sandbox_micro || 0, t.sandbox_cost_micro || 0, t.sandbox_minutes || 0, dataText(t, "sandbox"), costKnown)
      );
    }
    const gpu = t.gpu_micro || 0;
    const gpuCost = t.gpu_cost_micro || 0;
    const sbx = t.sandbox_micro || 0;
    const sbxCost = t.sandbox_cost_micro || 0;
    const sumDl = document.createElement("dl");
    sumDl.className = "sum";
    const marginKnown = costKnown;
    sumDl.appendChild(sumLine("Darkbloom inference (earned minus its power)", marginKnown ? usdFine(gpu - gpuCost) : null));
    sumDl.appendChild(sumLine("Darkbloom sandbox (earned minus its power)", marginKnown ? usdFine(sbx - sbxCost) : null));
    sumDl.appendChild(sumLine("Power while idle or on your own work (shown, not deducted)", marginKnown ? usdFine(Math.max(0, t.cost_micro - gpuCost - sbxCost)) : null));
    sumDl.appendChild(sumLine("Lease", usd(-(s.lease_cents || 0) * 10000)));
    if (s.depreciation_business_cents === null) {
      sumDl.appendChild(sumLine("Depreciation (business share)", null));
    } else {
      sumDl.appendChild(sumLine("Depreciation (business share)", usd(-(s.depreciation_business_cents || 0) * 10000)));
    }
    const netVal = s.net_micro !== null ? usd(s.net_micro) : null;
    sumDl.appendChild(sumLine("Net", netVal, "line total"));
    const metaText = fmtKwh(t.kwh) + " kWh metered" + (t.minutes ? ", " + t.paid_hours + " h paid of " + t.total_hours + " h, " + (t.business_bp !== null ? (t.business_bp / 100) + "% paid" : "not set") : "") + (t.other_minutes ? ", " + (t.other_minutes / 60).toFixed(1) + " h your own work" : "") + ", " + dataText(t, "total") + ", ";
    const metaP = document.createElement("p");
    metaP.className = "meta";
    metaP.appendChild(document.createTextNode(metaText));
    const tokenSpan = el("span", fmtTokensCompact(t.tokens) + " tokens");
    tokenSpan.setAttribute("title", fmtTokensFull(t.tokens));
    metaP.appendChild(tokenSpan);
    const sh = $("sum-h");
    if (sh) sh.textContent = "Net after costs: " + (s.machine ? (s.machine_name || s.machine) : "all Macs");
    $("summary").replaceChildren(sumDl, metaP);
    const mt = $("mac-table");
    if (mt) { if (s.by_machine && s.by_machine.length) mt.replaceChildren(macTable(s)); else mt.replaceChildren(); }
    const rc = s.darkbloom_reconcile;
    if (rc) {
      const c = (v) => usd(v * 10000);
      let txt;
      if (rc.supported === "earnings_pay") txt = "Darkbloom balance: earnings pay for your API use. Withdrawable moved " + c(rc.withdrawable_change_cents) + " = earnings " + c(rc.earnings_cents) + " minus API use " + c(rc.draws_cents) + ".";
      else if (rc.supported === "credit_pays") txt = "Darkbloom balance: card credit pays for your API use. Withdrawable moved with earnings alone (" + c(rc.withdrawable_change_cents) + ") while credits changed " + c(rc.credits_change_cents) + " (API use " + c(rc.draws_cents) + ").";
      else txt = "Darkbloom balance: not enough data yet" + (rc.why ? " (" + rc.why + ")" : "") + ".";
      const rp = document.createElement("p");
      rp.className = "meta";
      rp.textContent = txt;
      $("summary").appendChild(rp);
    }
    drawData(t);
    drawDays();
    const entryRows = $("entry-rows");
    if (entryRows) {
      const entries = [];
      for (const e of s.entries.slice().reverse()) {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", e.date));
        tr.appendChild(el("td", e.kind));
        tr.appendChild(el("td", e.category));
        tr.appendChild(el("td", "$" + (e.amount_cents / 100).toFixed(2), "num"));
        tr.appendChild(el("td", e.machine_id !== null ? (e.machine_name || e.machine_id) : "All"));
        tr.appendChild(el("td", e.note || ""));
        tr.appendChild(el("td", e.vendor || ""));
        tr.appendChild(el("td", e.purpose || ""));
        tr.appendChild(el("td", (e.business_pct === null || e.business_pct === undefined ? 100 : e.business_pct) + "%", "num"));
        const rc = el("td");
        if (e.receipt) {
          const a = el("a", "View");
          a.href = "/v1/accounting/entries/" + e.id + "/receipt";
          a.setAttribute("aria-label", "View the receipt for the " + e.category + " entry from " + e.date);
          rc.appendChild(a);
        } else if (e.kind === "cost") {
          rc.textContent = "Missing";
        }
        tr.appendChild(rc);
        tr.appendChild(el("td", e.voided ? "Voided" : "Active"));
        const act = el("td");
        if (!e.voided) {
          const vb = el("button", "Void", "void");
          vb.type = "button";
          vb.setAttribute("aria-label", "Void the " + e.category + " entry from " + e.date);
          vb.addEventListener("click", () => voidEntry(e.id));
          act.appendChild(vb);
        }
        tr.appendChild(act);
        if (e.voided) tr.className = "voided";
        entries.push(tr);
      }
      entryRows.replaceChildren(...entries);
    }
    const pwr = s.power || {};
    const pn = $("power-note");
    if (pn) {
      let prefix;
      if (pwr.basis === "metered") prefix = "Power is metered";
      else if (pwr.estimated) prefix = "Power is estimated from watts";
      else prefix = "No power readings in this period";
      pn.textContent = prefix + "; " + (pwr.note || "") + ".";
    }
  }
  function dayRow(d) {
    const tr = el("tr", null, open.has(d.date) ? "day open" : "day");
    const th = el("th");
    th.setAttribute("scope", "row");
    const b = el("button", d.date, "toggle");
    b.type = "button";
    b.setAttribute("aria-expanded", open.has(d.date) ? "true" : "false");
    b.setAttribute("aria-controls", "day-" + d.date);
    b.addEventListener("click", () => toggleDay(d.date));
    th.appendChild(b);
    tr.appendChild(th);
    const gpu = d.gpu_micro !== undefined ? d.gpu_micro : d.earned_micro - (d.sandbox_micro || 0);
    tr.appendChild(el("td", usd(gpu), "num"));
    tr.appendChild(el("td", usd(d.sandbox_micro || 0), "num"));
    tr.appendChild(el("td", d.cost_micro === null || d.cost_micro === undefined ? "\\u2013" : usd(d.cost_micro), "num"));
    tr.appendChild(el("td", fmtKwh(d.wh / 1000), "num"));
    tr.appendChild(el("td", ((d.paid_minutes || 0) / 60).toFixed(2), "num"));
    tr.appendChild(el("td", (d.minutes / 60).toFixed(2), "num"));
    tr.appendChild(el("td", fmtTokensFull(d.tokens), "num"));
    return tr;
  }
  function drawDays() {
    const body = $("day-rows");
    if (!body || !last) return;
    const rows = [];
    for (const d of last.days) {
      rows.push(dayRow(d));
      if (open.has(d.date)) {
        const tr = el("tr", null, "detail");
        tr.id = "day-" + d.date;
        const td = el("td");
        td.setAttribute("colspan", String(COLS));
        td.appendChild(detailView(d.date));
        tr.appendChild(td);
        rows.push(tr);
      }
    }
    body.replaceChildren(...rows);
  }
  async function toggleDay(date) {
    if (open.has(date)) {
      open.delete(date);
      drawDays();
      return;
    }
    open.add(date);
    details.set(date, "loading");
    drawDays();
    let url = "/v1/accounting/day?date=" + encodeURIComponent(date);
    const m = $("machine");
    if (m && m.value) url += "&machine=" + encodeURIComponent(m.value);
    try {
      const r = await fetch(url, { cache: "no-store" });
      details.set(date, r.ok ? await r.json() : "error");
    } catch (e) {
      details.set(date, "error");
    }
    drawDays();
  }
  function table(caption, heads, rows) {
    const wrap = el("div", null, "scroll");
    const tb = el("table", null, "inner");
    tb.appendChild(el("caption", caption));
    const thead = el("thead");
    const hr = el("tr");
    for (const h of heads) {
      const th = el("th", h[0], h[1] ? "num" : null);
      th.setAttribute("scope", "col");
      hr.appendChild(th);
    }
    thead.appendChild(hr);
    tb.appendChild(thead);
    const body = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      r.forEach((v, i) => tr.appendChild(el("td", v, heads[i][1] ? "num" : null)));
      body.appendChild(tr);
    }
    tb.appendChild(body);
    wrap.appendChild(tb);
    return wrap;
  }
  function strip(minutes) {
    const slots = new Array(1440).fill("none");
    const counts = { gpu: 0, sandbox: 0, other: 0, idle: 0, gap: 0 };
    for (const m of minutes) {
      if (m.slot >= 0 && m.slot < 1440) slots[m.slot] = m.stream;
      counts[m.stream] = (counts[m.stream] || 0) + 1;
    }
    const bar = el("div", null, "strip");
    bar.setAttribute("role", "img");
    bar.setAttribute("aria-label", "Minute by minute: " + Object.keys(counts).map(k => counts[k] + " " + NAMES[k].toLowerCase()).join(", "));
    let i = 0;
    while (i < 1440) {
      let j = i;
      while (j < 1440 && slots[j] === slots[i]) j++;
      const seg = el("span", null, "seg s-" + slots[i]);
      seg.style.flexGrow = String(j - i);
      const hhmm = n => String(Math.floor(n / 60)).padStart(2, "0") + ":" + String(n % 60).padStart(2, "0");
      seg.title = hhmm(i) + "\\u2013" + hhmm(j) + " " + (slots[i] === "none" ? "no data" : NAMES[slots[i]]);
      bar.appendChild(seg);
      i = j;
    }
    const wrap = el("figure", null, "timeline");
    wrap.appendChild(bar);
    const ticks = el("div", null, "ticks");
    for (const h of ["00", "06", "12", "18", "24"]) ticks.appendChild(el("span", h + ":00"));
    wrap.appendChild(ticks);
    const legend = el("ul", null, "legend");
    for (const k of ["gpu", "sandbox", "other", "idle", "gap"]) {
      const li = el("li");
      li.appendChild(el("span", null, "key s-" + k));
      li.appendChild(document.createTextNode(NAMES[k] + " " + counts[k] + " min"));
      legend.appendChild(li);
    }
    wrap.appendChild(legend);
    return wrap;
  }
  function detailView(date) {
    const box = el("div", null, "daydetail");
    const d = details.get(date);
    if (d === "loading" || d === undefined) {
      box.appendChild(el("p", "Loading " + date + "\\u2026", "meta"));
      return box;
    }
    if (d === "error") {
      box.appendChild(el("p", "Couldn't load " + date + ". Close and open the day to try again.", "notset"));
      return box;
    }
    box.appendChild(strip(d.minutes));
    if (d.earnings.length) {
      box.appendChild(table(d.earnings.length + (d.earnings.length === 1 ? " payment" : " payments") + ", UTC", [["Time (UTC)"], ["Stream"], ["Model"], ["Job"], ["Tokens", 1], ["Amount", 1]],
        d.earnings.map(e => [e.time, NAMES[e.stream], e.model, e.job_id, fmtTokensFull(e.tokens), usdFine(e.micro_usd)])));
    } else {
      box.appendChild(el("p", "No payments on " + date + ".", "meta"));
    }
    const hr = h => String(h).padStart(2, "0") + ":00";
    box.appendChild(table("By hour", [["Hour"], ["GPU min", 1], ["Sandbox min", 1], ["Own work min", 1], ["Idle min", 1], ["kWh", 1], ["Power", 1], ["Earned", 1]],
      d.hours.map(h => [hr(h.hour), String(h.gpu), String(h.sandbox), String(h.other), String(h.idle), (h.wh / 1000).toFixed(3),
        h.cost_micro === null ? "\\u2013" : usdFine(h.cost_micro), usdFine(h.earned_micro)])));
    const more = el("button", (showAll.has(date) ? "Hide" : "Show") + " all " + d.minutes.length + " minutes", "more");
    more.type = "button";
    more.setAttribute("aria-expanded", showAll.has(date) ? "true" : "false");
    more.addEventListener("click", () => {
      if (showAll.has(date)) showAll.delete(date); else showAll.add(date);
      drawDays();
    });
    box.appendChild(more);
    if (showAll.has(date)) {
      box.appendChild(table("Every power minute (UTC)", [["Time (UTC)"], ["Stream"], ["Darkbloom state"], ["Wh", 1], ["Tokens", 1], ["Sandbox jobs", 1], ["Cost", 1]],
        d.minutes.map(m => [m.time, NAMES[m.stream], m.state, m.wh.toFixed(2), fmtTokensFull(m.tokens), String(m.sandbox_jobs),
          m.cost_micro === null ? "\\u2013" : usdFine(m.cost_micro)])));
    }
    return box;
  }
  function dollarsToCents(s) {
    const t = String(s).trim().replace(/^\\$/, "").replace(/,/g, "");
    const m = /^(\\d+)(?:\\.(\\d{1,2}))?$/.exec(t);
    if (!m) return null;
    const cents = Number(m[1]) * 100 + Number((m[2] || "").padEnd(2, "0"));
    return cents > 0 ? cents : null;
  }
  function todayUtc() {   // Darkbloom's accounting day
    return new Date().toISOString().slice(0, 10);
  }
  async function addEntry(ev) {
    ev.preventDefault();
    const msg = $("entry-msg");
    const date = $("e-date").value;
    const cents = dollarsToCents($("e-amount").value);
    if (!/^\\d{4}-\\d{2}-\\d{2}$/.test(date)) { msg.textContent = "Pick the date you paid."; return; }
    if (cents === null) { msg.textContent = "Enter the amount in dollars, like 49.99."; return; }
    const pctText = $("e-pct").value.trim();
    const pct = pctText === "" ? 100 : (/^\\d{1,3}$/.test(pctText) ? Number(pctText) : 0);
    if (pct < 1 || pct > 100) { msg.textContent = "Enter the business-use percent as a whole number from 1 to 100."; return; }
    const file = ($("e-receipt").files || [])[0] || null;
    if (file && file.size > 10485760) { msg.textContent = "The receipt is over 10 MB. Nothing was added."; return; }
    const note = $("e-note").value.trim();
    const vendor = $("e-vendor").value.trim();
    const purpose = $("e-purpose").value.trim();
    const entry = { kind: $("e-kind").value || "cost", date: date, amount_cents: cents, category: $("e-category").value || "other",
                    machine_id: $("e-machine").value || $("machine").value || null, note: note || null, vendor: vendor || null, purpose: purpose || null,
                    business_pct: pct };
    let res;
    try { res = await postJson("/v1/accounting/entries", entry); } catch (e) { msg.textContent = "Can't reach the ledger. Nothing was added."; return; }
    if (res.status !== 201) { msg.textContent = await refused(res); return; }
    let added = "Added " + usd(cents * 10000) + " for " + entry.category + " on " + date;
    if (file) {
      const id = (await res.json()).id;
      let up = null;
      try {
        up = await fetch("/v1/accounting/entries/" + id + "/receipt", { method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, body: file });
      } catch (e) { up = null; }
      if (up && up.status === 201) added += ", with the receipt";
      else added += ", but the receipt was not saved (" + (up ? (await refused(up)).replace(/^Not saved: /, "").replace(/\\.$/, "") : "can't reach the ledger") + "). Void the entry and add it again with the receipt";
    }
    msg.textContent = added + ".";
    $("e-amount").value = ""; $("e-note").value = ""; $("e-vendor").value = ""; $("e-purpose").value = ""; $("e-pct").value = "100"; $("e-receipt").value = "";
    await load();
  }
  const entryForm = $("entry-form");
  if (entryForm) { if (!$("e-date").value) $("e-date").value = todayUtc(); entryForm.addEventListener("submit", addEntry); }
  async function postJson(path, body) {
    return fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  async function refused(res) {
    if (res.status === 403) return "Changes are only accepted from your local network.";
    let b = null;
    try { b = await res.json(); } catch (e) { b = null; }
    return "Not saved: " + ((b && b.error) || "the server refused it") + ".";
  }
  async function voidEntry(id) {
    const msg = $("entry-msg");
    let res;
    try { res = await postJson("/v1/accounting/entries/void", { id: id }); } catch (e) { msg.textContent = "Can't reach the ledger. Nothing was voided."; return; }
    if (res.ok) {
      msg.textContent = "Entry voided.";
      await load();
    } else {
      msg.textContent = await refused(res);
    }
  }
  async function load() {
    const period = $("period").value || "month";
    let url = "/v1/accounting/summary?period=" + encodeURIComponent(period);
    const machine = $("machine");
    if (machine && machine.value) url += "&machine=" + encodeURIComponent(machine.value);
    try {
      const r = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(30000) });
      if (r.ok) {
        render(await r.json());
        $("banner").hidden = true;
        const mkey = period + "|" + (machine ? machine.value : "");
        if (mkey !== modelsKey) { modelsKey = mkey; loadModels(period, machine ? machine.value : ""); }   // only on first load and when a filter changes
      } else {
        $("banner").hidden = false;
      }
    } catch (e) {
      $("banner").hidden = false;
    }
  }
  load();
  async function loadAlerts() {
    try {
      const r = await fetch("/v1/alerts", { cache: "no-store" });
      if (!r.ok) return;
      const alerts = (await r.json()) || [];
      const ul = $("alerts");
      if (!ul) return;
      ul.replaceChildren();
      if (alerts.length === 0) {
        ul.appendChild(el("li", "No open alerts."));
      } else {
        for (const a of alerts) {
          let txt;
          if (a.alert === "machine-silent") txt = (a.name || a.machine_id) + " has sent nothing for " + Math.round(a.age_s / 60) + " minutes.";
          else if (a.alert === "ring-snapshot-stale") txt = (a.name || a.machine_id) + " has an old ring snapshot.";
          else if (a.alert === "runaway-process") txt = (a.level === "alert" ? "ALERT: " : "Note: ") + (a.name || a.machine_id) + ": " + a.text;
          else if (a.alert === "provider-recover-failed" || a.alert === "sandbox-watch" || a.alert === "settings-restore-failed" || String(a.alert).indexOf("ssd-") === 0) txt = a.text;
          else if (String(a.alert).indexOf("fan") === 0) txt = a.text
          else if (a.alert === "settings-drift") txt = a.text + (a.fix ? " To put it back, run: " + a.fix : "");
          else txt = (a.name || a.machine_id) + ": " + a.alert;
          ul.appendChild(el("li", txt));
        }
      }
    } catch (e) {}
  }
  loadAlerts();
  async function refreshMachines() {
    try {
      const r = await fetch("/v1/summary", { cache: "no-store" });
      if (!r.ok) return;
      const d = await r.json();
      const machines = (d.machines || []);
      const sel = $("machine");
      if (!sel) return;
      const selected = sel.value;
      sel.replaceChildren();
      const allOpt = document.createElement("option");
      allOpt.setAttribute("value", "");
      allOpt.textContent = "All machines";
      sel.appendChild(allOpt);
      for (const m of machines) {
        const opt = document.createElement("option");
        opt.setAttribute("value", m.id);
        opt.textContent = m.name || m.id;
        sel.appendChild(opt);
      }
      sel.value = selected;
      const es = $("e-machine");   // the entry form's own Mac choice: every Mac in the machines table, by its name
      if (es) {
        const chosen = es.value || selected;
        es.replaceChildren();
        const none = document.createElement("option");
        none.setAttribute("value", "");
        none.textContent = "Mac in the filter above, if any";
        es.appendChild(none);
        for (const m of machines) {
          const o = document.createElement("option");
          o.setAttribute("value", m.id);
          o.textContent = m.name || m.id;
          es.appendChild(o);
        }
        es.value = chosen;
      }
    } catch (e) {}
  }
  refreshMachines();
  const period = $("period");
  if (period) period.addEventListener("change", () => { open.clear(); details.clear(); load(); });
  const machine = $("machine");
  if (machine) machine.addEventListener("change", () => {
    const es = $("e-machine");
    if (es && machine.value) es.value = machine.value;
    open.clear(); details.clear(); load();
  });
  setInterval(async () => {
    await load();
    await loadAlerts();
  }, 60000);
})();
""".strip() + '\n' + now_js()


def style_block():
    """The page's inline <style> block as a string."""
    return (
        '<style>\n'
        '  :root { --paper: #e9efec; --card: #f6f9f7; --ink: #12211d; --muted: #4d625b; --rule: #a9bbb4; --bad: #9b2c2c; --warn: #b7791f;\n'
        '          --gpu: #2b5f86; --sandbox: #6d4a8f; --other: #c08a2e; --idle: #cbd8d2; --sealed: #0b6b57; --waiting: #8a5a00; --missing: #a32727;\n'
        '          --warn-bg: #f6ecd4; --banner-bg: #f3dede; --serif: "Iowan Old Style", "Palatino Linotype", Palatino, Charter, Georgia, serif; }\n'
        '  * { box-sizing: border-box; }\n'
        '  body { margin: 0; background: var(--paper); color: var(--ink); font: 17px/1.55 var(--serif); font-variant-numeric: lining-nums; }\n'
        '  main { max-width: 66rem; margin: 0 auto; padding: 2.25rem 1.25rem 4rem; }\n'
        '  a { color: var(--ink); text-underline-offset: .2em; }\n'
        '  h1 { font-size: 2.4rem; line-height: 1.1; margin: 0; font-weight: 600; letter-spacing: -.01em; }\n'
        '  h2 { font-size: 1.3rem; margin: 0 0 .75rem; font-weight: 600; }\n'
        '  h3 { font-size: 1.15rem; margin: 0 0 .5rem; font-weight: 600; }\n'
        '  section { margin-top: 2.5rem; }\n'
        '  .top { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .25rem 1rem; }\n'
        '  .top nav a { display: inline-block; padding: .35rem .5rem; }\n'
        + GR.style() + SHU.style() +
        '  .meta { color: var(--muted); font-size: .9rem; margin: .5rem 0 0; max-width: 42rem; }\n'
        '  .banner { margin: 1rem 0 0; padding: .7rem 1rem; border-left: 4px solid var(--bad); background: var(--banner-bg); }\n'
        '  .banner[hidden] { display: none; }\n'
        '  .picker { display: flex; flex-wrap: wrap; align-items: baseline; gap: .5rem 1rem; margin-top: 1.25rem; }\n'
        '  .picker select { font: inherit; background: var(--card); color: var(--ink); border: 2px solid var(--ink); border-radius: 0; padding: .3rem .6rem; min-height: 2.75rem; }\n'
        # The two stream ledgers: a hand-ruled subtraction, single rule above the margin and a double rule under it.
        '  .streams { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(19rem, 100%), 1fr)); gap: 1.25rem; }\n'
        '  .stream { background: var(--card); padding: 1rem 1.25rem 1.1rem 1.4rem; border-left: 6px solid var(--gpu); }\n'
        '  .stream.s-sandbox { border-left-color: var(--sandbox); }\n'
        '  .data { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(13rem, 100%), 1fr)); gap: 1.25rem; }\n'
        '  .dtile { background: var(--card); padding: 1rem 1.25rem 1.1rem 1.4rem; border-left: 6px solid var(--ink); }\n'
        '  .dtile.s-gpu { border-left-color: var(--gpu); } .dtile.s-sandbox { border-left-color: var(--sandbox); }\n'
        '  .dtile.s-gpu h3 { color: var(--gpu); } .dtile.s-sandbox h3 { color: var(--sandbox); }\n'
        '  dl.bytes { margin: .4rem 0 0; } dl.bytes div { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; }\n'
        '  dl.bytes dt { color: var(--muted); } dl.bytes dd { margin: 0; font-size: 1.75rem; line-height: 1.25; font-weight: 600; font-variant-numeric: tabular-nums; }\n'
        '  .stream h3 { color: var(--gpu); } .stream.s-sandbox h3 { color: var(--sandbox); }\n'
        '  dl.sum { margin: 0; font-variant-numeric: tabular-nums; }\n'
        '  dl.sum .line { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 0 1rem; padding: .2rem 0; }\n'
        '  dl.sum dt { color: var(--muted); } dl.sum dd { margin: 0; font-size: 1.15rem; text-align: right; white-space: nowrap; flex: none; margin-left: auto; }\n'
        '  dl.sum dt { min-width: 0; overflow-wrap: anywhere; }\n'
        '  dl.sum .total { margin-top: .35rem; padding-top: .45rem; border-top: 1px solid var(--ink); }\n'
        '  dl.sum .total dt { color: var(--ink); }\n'
        '  dl.sum .total dd { font-size: clamp(1.4rem, 7vw, 2rem); line-height: 1.1; font-weight: 600; border-bottom: 4px double var(--ink); padding-bottom: .1rem; }\n'
        '  dl.figures { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(10.5rem, 100%), 1fr)); gap: .75rem; margin: 0; }\n'
        '  dl.figures div { background: var(--card); padding: .6rem .9rem; border-top: 3px solid var(--ink); }\n'
        '  dl.figures dt { color: var(--muted); font-size: .85rem; } dl.figures dd { margin: 0; font-size: 1.3rem; font-variant-numeric: tabular-nums; }\n'
        '  .ledger { background: var(--card); padding: 1rem 1.25rem 1.1rem 1.4rem; border-left: 6px solid var(--ink); max-width: 34rem; }\n'
        '  dl.figures .net dd { display: inline-block; font-weight: 600; border-bottom: 4px double var(--ink); }\n'
        '  .scroll { overflow-x: auto; }\n'
        '  .scroll { overflow-x: auto; }\n'
        '  table { width: 100%; border-collapse: collapse; background: var(--card); font-variant-numeric: tabular-nums; }\n'
        '  caption { text-align: left; padding: .5rem .75rem; color: var(--muted); font-size: .9rem; }\n'
        '  th, td { text-align: left; padding: .5rem .75rem; border-bottom: 1px solid var(--rule); font-weight: 400; white-space: nowrap; }\n'
        '  thead th { font-size: .85rem; color: var(--muted); border-bottom-color: var(--ink); }\n'
        '  td.num, th.num { text-align: right; }\n'
        '  tr.voided td { color: var(--muted); text-decoration: line-through; }\n'
        '  .toggle, .more { font: inherit; color: var(--ink); background: none; border: 0; padding: .25rem .25rem .25rem 0; cursor: pointer; min-height: 2.25rem; }\n'
        '  .toggle::before { content: ""; display: inline-block; width: 0; height: 0; margin-right: .55rem; vertical-align: .08em;\n'
        '                    border-left: .45em solid currentColor; border-top: .3em solid transparent; border-bottom: .3em solid transparent; }\n'
        '  .toggle[aria-expanded="true"]::before { transform: rotate(90deg); }\n'
        '  tr.day.open th, tr.day.open td { border-bottom-color: transparent; background: color-mix(in srgb, var(--ink) 4%, var(--card)); }\n'
        '  tr.detail > td { background: color-mix(in srgb, var(--ink) 4%, var(--card)); padding: .25rem .75rem 1.25rem; white-space: normal; border-bottom: 2px solid var(--ink); }\n'
        '  .daydetail { display: grid; gap: 1rem; }\n'
        '  .more { text-decoration: underline; text-underline-offset: .2em; justify-self: start; }\n'
        '  table.inner { background: var(--card); font-size: .92rem; } table.inner caption { padding-left: 0; }\n'
        '  .timeline { margin: .5rem 0 0; }\n'
        '  .strip { display: flex; height: 2.5rem; border: 1px solid var(--ink); background: var(--card); }\n'
        '  .seg { flex: 1 1 0; min-width: 0; }\n'
        '  .s-gpu.seg, .key.s-gpu { background: var(--gpu); } .s-sandbox.seg, .key.s-sandbox { background: var(--sandbox); }\n'
        '  .s-other.seg, .key.s-other { background: var(--other); } .s-idle.seg, .key.s-idle { background: var(--idle); }\n'
        '  .s-gap.seg, .key.s-gap, .s-none.seg { background: repeating-linear-gradient(135deg, transparent 0 3px, var(--rule) 3px 4px); }\n'
        '  .ticks { display: flex; justify-content: space-between; color: var(--muted); font-size: .8rem; margin-top: .2rem; font-variant-numeric: tabular-nums; }\n'
        '  .legend { display: flex; flex-wrap: wrap; gap: .25rem 1.25rem; list-style: none; margin: .5rem 0 0; padding: 0; font-size: .9rem; }\n'
        '  .key { display: inline-block; width: .9rem; height: .9rem; margin-right: .4rem; vertical-align: -.1em; border: 1px solid var(--ink); }\n'
        '  .alerts ul { margin: 0; padding-left: 1.2rem; color: var(--muted); }\n'
        # The rack of Macs: one ruled table inside a card. --cols is shared by the head row, each row and the band under it,
        # so the band starts under "Current model" and the total sits under "Today".
        '  .now { margin-top: 1.5rem; } .nlead { margin: 0 0 .75rem; max-width: 46rem; } .nlead:empty, .nmsg:empty, .rtotal:empty { display: none; }\n'
        '  .nnet { margin: 0 0 .75rem; padding: .55rem .9rem; max-width: 52rem; border-left: 4px solid var(--waiting); background: var(--warn-bg); }\n'
        '  .nnet[hidden], .rackbox[hidden], .udetail[hidden] { display: none; }\n'
        '  .nmsg { margin: .6rem 0 0; font-weight: 600; } .nmsg.bad { color: var(--missing); }\n'
        '  .rackbox { --pad: 1rem; --gap: 1rem; --ctl: 6.5rem; --end: calc(var(--ctl) + var(--gap)); --small: var(--fs-small, .875rem);\n'
        '             --cols: minmax(0, 1.1fr) minmax(0, 1.1fr) minmax(0, 1.05fr) minmax(0, 1.4fr) minmax(0, .95fr) 8rem;\n'
        '             background: var(--card); border: 1px solid var(--rule); border-radius: 8px; overflow: hidden;\n'
        '             font-family: var(--sans, system-ui, -apple-system, "Segoe UI", sans-serif); font-variant-numeric: tabular-nums lining-nums; }\n'
        '  .rack { list-style: none; margin: 0; padding: 0; }\n'
        '  .rhead, .unit { display: grid; grid-template-columns: minmax(0, 1fr) var(--ctl); }\n'
        '  .rh-in, .rack .uhead, .uband { display: grid; grid-template-columns: var(--cols); column-gap: var(--gap); }\n'
        '  .rhead { align-items: end; color: var(--muted); font-size: var(--small); line-height: 1.3; border-bottom: 1px solid var(--ink); }\n'
        '  .rh-in { align-items: end; padding: .6rem var(--gap) .5rem var(--pad); } .rh-ctl { padding: .6rem var(--pad) .5rem 0; } .rh-earn, .c-earn { text-align: right; }\n'
        '  .unit + .unit, .fam { border-top: 1px solid var(--rule); } .rhead + .fam { border-top: 0; }\n'
        '  .fam { padding: .5rem var(--pad) .55rem; background: color-mix(in srgb, var(--ink) 4%, var(--card)); } .fam p { margin: 0; }\n'
        '  .fam-h { color: var(--muted); font-size: var(--small); } .fam-h strong { color: var(--ink); font-size: 1rem; font-weight: 650; } .fam-note { font-size: var(--small); max-width: 46rem; text-wrap: pretty; }\n'
        '  .rack .uhead { width: 100%; min-height: 0; padding: .8rem var(--gap) .8rem var(--pad); align-items: start; text-align: left; font: inherit; font-weight: 400; line-height: 1.4;\n'
        '                 color: var(--ink); background: none; border: 0; border-radius: 0; cursor: pointer; }\n'
        '  .rack .uhead:hover { background: color-mix(in srgb, var(--ink) 4%, transparent); } .rack .uhead:focus-visible { outline-offset: -3px; }\n'
        '  .c { display: block; min-width: 0; overflow-wrap: anywhere; }\n'
        '  .rack .lab { position: absolute; width: 1px; height: 1px; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; }\n'
        '  .uname { display: block; position: relative; padding-left: 1.1rem; font-weight: 650; } .c-who .usub { padding-left: 1.1rem; }\n'
        '  .uname::before { content: ""; position: absolute; left: 0; top: .42em; border-left: .45em solid currentColor; border-top: .3em solid transparent; border-bottom: .3em solid transparent; }\n'
        '  .uhead[aria-expanded="true"] .uname::before { transform: rotate(90deg); }\n'
        '  .usub { display: block; color: var(--muted); font-size: var(--small); line-height: 1.4; text-wrap: pretty; }\n'
        '  .umodel { display: block; font-weight: 650; } .umodel.quiet { font-weight: 400; color: var(--muted); }\n'
        '  .uact { display: flex; align-items: baseline; gap: .4rem; } .uact.bad { color: var(--missing); font-weight: 600; }\n'
        '  .uclient { display: block; } .uclient.bad { color: var(--waiting); font-weight: 600; }\n'
        '  .unotice { display: block; } .unotice-i { display: block; color: var(--waiting); margin-top: 2px; } .unotice-i.bad { font-weight: 600; }\n'
        '  .ulocal { color: var(--ink); } .ulocal-t { font-weight: 600; color: var(--waiting); }\n'
        '  .light { flex: none; width: .55rem; height: .55rem; border-radius: 50%; box-shadow: inset 0 0 0 1.5px var(--muted); }\n'
        '  .light.l-sealed { background: var(--sealed); box-shadow: none; } .light.l-waiting { background: var(--waiting); box-shadow: none; } .light.l-missing { background: var(--missing); box-shadow: none; }\n'
        '  .umeter { display: flex; align-items: center; gap: .5rem; min-height: 1.4rem; } .mnum { min-width: 2.4rem; text-align: right; font-weight: 650; }\n'
        '  .mtrack { flex: 1 1 auto; max-width: 8rem; height: .5rem; border-radius: 2px; background: var(--idle); overflow: hidden; } .mfill { display: block; height: 100%; }\n'
        '  .m-db { background: var(--gpu); } .m-sbx { background: var(--sandbox); }\n'
        '  .sbx-live { display: contents; }\n'
        '  .sbx-now { display: flex; flex-wrap: wrap; align-items: center; gap: .35rem; min-height: 1.4rem; }\n'
        '  .spill { display: inline-block; padding: .05rem .5rem; border-radius: 999px; font-size: var(--small); font-weight: 600; border: 1px solid currentColor; color: var(--muted); }\n'
        '  .spill.on { color: var(--sandbox); background: color-mix(in srgb, var(--sandbox) 12%, transparent); } .spill.warn { color: var(--waiting); }\n'
        '  .uearn-n { display: block; font-size: 1.25rem; line-height: 1.12; font-weight: 650; } .uearn-n.quiet { font-size: 1rem; line-height: 1.4; font-weight: 400; color: var(--muted); }\n'
        '  .uctl { padding: .25rem var(--pad) .5rem 0; } .uctl .unoctl { padding-top: .55rem; }\n'
        '  .rack .usw { display: inline-flex; align-items: center; gap: .5rem; min-height: 2.75rem; padding: 0; font: inherit; font-weight: 400; color: var(--ink); background: none; border: 0; border-radius: 6px; cursor: pointer; }\n'
        '  .usw-track { position: relative; flex: none; width: 2.5rem; height: 1.5rem; border-radius: 1rem; border: 1.5px solid var(--muted); background: var(--card); }\n'
        '  .usw-thumb { position: absolute; top: 3px; left: 3px; width: calc(1.5rem - 9px); height: calc(1.5rem - 9px); border-radius: 50%; background: var(--muted); }\n'
        '  .usw[aria-checked="true"] .usw-track { background: var(--sealed); border-color: var(--sealed); } .usw[aria-checked="true"] .usw-thumb { background: var(--card); transform: translateX(1rem); }\n'
        '  .usw[aria-busy="true"] { opacity: .6; cursor: progress; } .usw-t { min-width: 1.6rem; }\n'
        '  .uband { grid-column: 1; padding: 0 var(--gap) .85rem var(--pad); } .uband p { margin: 0; max-width: 46rem; text-wrap: pretty; }\n'
        '  .uband-in { grid-column: 2 / -1; padding: .5rem .85rem .55rem; border-left: 4px solid var(--muted); border-radius: 0 6px 6px 0; background: color-mix(in srgb, var(--ink) 4%, transparent); }\n'
        '  .ueta { font-weight: 650; } .uwhy { font-size: var(--small); }\n'
        '  .b-pending .uband-in { border-left-color: var(--waiting); background: var(--warn-bg); } .b-pending .ueta { color: var(--waiting); }\n'
        '  .b-stuck .uband-in { border-left-color: var(--missing); background: var(--banner-bg); } .b-stuck .ueta { color: var(--missing); }\n'
        '  .udetail { grid-column: 1 / -1; display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); gap: 0 2.5rem; padding: .2rem var(--pad) 1.1rem calc(var(--pad) + 1.1rem);\n'
        '             border-top: 1px solid var(--rule); background: color-mix(in srgb, var(--ink) 3%, var(--card)); }\n'
        '  .udetail p { margin: .3rem 0; } .rack .dh { margin: .85rem 0 .3rem; font-size: 1rem; line-height: 1.35; font-weight: 650; }\n'
        '  .cands { list-style: none; margin: 0; padding: 0; } .cands li { display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 1rem; padding: .3rem 0; border-top: 1px solid var(--rule); }\n'
        '  .cv { text-align: right; font-weight: 600; } .cb { grid-column: 1 / -1; color: var(--muted); font-size: var(--small); }\n'
        '  .utrace svg { display: block; width: 100%; height: 2.75rem; overflow: visible; }\n'
        '  .tr-w { stroke: var(--gpu); stroke-width: 1.5; stroke-linejoin: round; } .tr-inf { fill: var(--sealed); opacity: .22; } .tr-sbx { fill: var(--sandbox); opacity: .8; }\n'
        '  .nbar { height: .5rem; border-radius: 2px; background: var(--idle); overflow: hidden; } .nfill { height: 100%; background: var(--gpu); }\n'
        '  .nrows { margin: 0; } .nrows div { display: grid; grid-template-columns: 7.5rem minmax(0, 1fr); gap: .75rem; padding: .15rem 0; }\n'
        '  .nrows dt { color: var(--muted); } .nrows dd { margin: 0; overflow-wrap: anywhere; } .nrows .bad dd { color: var(--missing); }\n'
        '  .rtotal { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; margin: 0; max-width: none; padding: .7rem var(--end) .85rem var(--pad); border-top: 1px solid var(--ink); }\n'
        '  .rt-day { display: block; color: var(--muted); font-size: var(--small); } .rt-fig { flex: none; text-align: right; }\n'
        '  .rt-n { display: inline-block; font-size: 1.25rem; line-height: 1.12; font-weight: 650; border-bottom: 3px double var(--ink); } .rt-fig .usub { margin-top: .2rem; }\n'
        # Between phone and full width: two tiers per Mac, each figure under its own label, the switch on its own line.
        '  @media (max-width: 72rem) { .rackbox { --end: var(--pad); } .rhead { display: none; } .unit { grid-template-columns: minmax(0, 1fr); }\n'
        '    .rack .uhead { grid-template-columns: minmax(0, 1fr) minmax(0, 1.3fr) minmax(0, 1.3fr) 8rem; grid-template-areas: "who now rec earn" "who use sbx earn";\n'
        '                   row-gap: .7rem; padding-right: var(--pad); }\n'
        '    .c-who { grid-area: who; } .c-now { grid-area: now; } .c-rec { grid-area: rec; } .c-use { grid-area: use; } .c-sbx { grid-area: sbx; } .c-earn { grid-area: earn; }\n'
        '    .rack .lab { position: static; display: block; width: auto; height: auto; margin: 0; overflow: visible; clip: auto; white-space: normal; color: var(--muted); font-size: var(--small); }\n'
        '    .uband { display: block; order: 2; padding: 0 var(--pad) .6rem calc(var(--pad) + 1.1rem); }\n'
        '    .uctl { order: 3; display: flex; align-items: center; gap: .75rem; min-height: 2.75rem; padding: 0 var(--pad) .4rem calc(var(--pad) + 1.1rem); } .uctl .unoctl { padding: 0; }\n'
        '    .udetail { order: 4; } }\n'
        # Phone: the Mac and its money on top, then one labelled line per figure.
        '  @media (max-width: 44rem) { .rackbox { --pad: .8rem; }\n'
        '    .rack .uhead { grid-template-columns: minmax(0, 1fr) auto; grid-template-areas: "who earn" "now now" "rec rec" "use use" "sbx sbx"; row-gap: .6rem; }\n'
        '    .c-now, .c-rec, .c-use, .c-sbx { display: grid; grid-template-columns: 7rem minmax(0, 1fr); column-gap: .75rem; align-items: start; padding-left: 1.1rem; }\n'
        '    .c-now > .lab, .c-rec > .lab, .c-use > .lab, .c-sbx > .lab { grid-column: 1; grid-row: 1 / span 4; line-height: 1.3; padding-top: .2rem; }\n'
        '    .c-now > :not(.lab), .c-rec > :not(.lab), .c-use > :not(.lab), .c-sbx > :not(.lab) { grid-column: 2; }\n'
        '    .mtrack { max-width: none; } .uctl { justify-content: space-between; }\n'
        '    .udetail { grid-template-columns: minmax(0, 1fr); padding-left: var(--pad); } .nrows div { grid-template-columns: 6.5rem minmax(0, 1fr); } }\n'
        '  @media (prefers-reduced-motion: no-preference) { .udetail.fresh { animation: ureveal .18s ease-out; } .usw-thumb, .uname::before { transition: transform .15s ease-out; }\n'
        '    @keyframes ureveal { from { opacity: 0; transform: translateY(-4px); } to { opacity: 1; transform: none; } } }\n'
        '  .notset { color: var(--bad); }\n'
        '  .entry-form { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: .5rem 1rem; padding: 1rem 1.25rem; background: var(--card); border-left: 6px solid var(--ink); max-width: 34rem; margin-bottom: .75rem; }\n'
        '  .entry-form label { font-size: .85rem; color: var(--muted); grid-column: 1; }\n'
        '  .entry-form input, .entry-form select { font: inherit; background: var(--paper); color: var(--ink); border: 2px solid var(--ink); border-radius: 0; padding: .3rem .6rem; min-height: 2.25rem; grid-column: 2; }\n'
        '  .entry-form button { grid-column: 1 / -1; justify-self: start; }\n'
        '  .add { font: inherit; color: var(--ink); background: var(--card); border: 2px solid var(--ink); border-radius: 0; padding: .4rem .8rem; cursor: pointer; }\n'
        '  .void { font: inherit; color: var(--bad); background: none; border: 0; padding: .25rem .25rem .25rem 0; cursor: pointer; }\n'
        '  .sr { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }\n'
        '  a:focus-visible, input:focus-visible, select:focus-visible, button:focus-visible { outline: 3px solid var(--ink); outline-offset: 2px; }\n'
        '  @media (max-width: 40rem) { main { padding: 1.25rem .75rem 3rem; } th, td { padding: .4rem .5rem; } table { font-size: .9rem; }\n'
        '    dl.sum .total dd { font-size: 1.6rem; } }\n'
        '  @media (prefers-reduced-motion: no-preference) { .toggle::before { transition: transform .15s ease-out; } .picker select { transition: background .12s; } }\n'
        '</style>\n'
    )
