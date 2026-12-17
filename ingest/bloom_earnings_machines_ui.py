"""The "Earnings by Mac" section of the home page: markup, style and inline script (no external assets).

Reads /v1/earnings/machines: a 7/30/90-day total per Mac, and a table of each day's earnings per Mac (newest first, last 30 days
shown, the rest behind a button). Figures that rest on a match rather than on Darkbloom's own machine id are marked as estimates."""


def section_html():
    return (
        '  <section aria-labelledby="mach-h"><h2 id="mach-h">Earnings by Mac</h2>\n'
        '    <p id="mach-note" class="meta" role="status"></p>\n'
        '    <div class="scroll"><table class="days"><caption class="meta">Total per Mac</caption><thead id="mach-tot-head"></thead>'
        '<tbody id="mach-tot"></tbody></table></div>\n'
        '    <details class="graph-table"><summary>Each day, per Mac</summary>\n'
        '      <div class="scroll"><table class="days"><thead id="mach-day-head"></thead><tbody id="mach-days"></tbody></table></div>'
        '</details>\n'
        '  </section>\n'
    )


def script_js():
    return r"""(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const usd = m => "$" + (m / 1e6).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  function cell(tag, text, cls, scope) {
    const c = document.createElement(tag);
    c.textContent = text;
    if (cls) c.className = cls;
    if (scope) c.scope = scope;
    return c;
  }
  function head(el, first, names) {
    const tr = document.createElement("tr");
    tr.append(cell("th", first, "", "col"));
    for (const n of names) tr.append(cell("th", n, "num", "col"));
    el.replaceChildren(tr);
  }
  function draw(d) {
    const ms = d.machines;
    if (!ms.length) { $("mach-note").textContent = "No earnings yet."; return; }
    const names = ms.map(m => m.name);
    $("mach-note").textContent = d.basis === "estimate"
      ? "Darkbloom reports earnings for the whole account. Base rewards are exact per Mac; paid jobs are matched to the Mac that was working at the time, so figures marked ~ are estimates."
      : "Every figure is exact per Mac.";
    head($("mach-tot-head"), "Period", names);
    $("mach-tot").replaceChildren(...["7", "30", "90"].map(n => {
      const tr = document.createElement("tr");
      tr.append(cell("th", "Last " + n + " days", "", "row"));
      for (const m of ms) {
        const t = d.totals[n][m.id];
        tr.append(cell("td", (t.estimated_micro ? "~" : "") + usd(t.earned_micro), "num"));
      }
      return tr;
    }));
    head($("mach-day-head"), "Day (UTC)", names);
    $("mach-days").replaceChildren(...d.days.slice().reverse().map(day => {
      const tr = document.createElement("tr");
      tr.append(cell("th", day.date, "", "row"));
      for (const m of ms) {
        const v = day.machines[m.id];
        tr.append(cell("td", day.date < m.first_day ? "n/a" : (v.estimated_micro ? "~" : "") + usd(v.earned_micro), "num"));
      }
      return tr;
    }));
  }
  async function load() {
    try {
      const r = await fetch("/v1/earnings/machines", { cache: "no-store", signal: AbortSignal.timeout(30000) });
      if (!r.ok) throw new Error("HTTP " + r.status);
      draw(await r.json());
    } catch (e) {
      $("mach-note").textContent = "Can't load earnings by Mac.";
    }
    setTimeout(load, 300000);
  }
  load();
})();"""
