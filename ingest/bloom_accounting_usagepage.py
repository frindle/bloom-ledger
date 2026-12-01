"""The "Machine time" section of the /tax page: per Mac, per month and for the year, where its measured minutes went (paid
Darkbloom, Sandbox, local work by purpose, idle) and the business use those minutes suggest. Loads /v1/accounting/usage in the
browser. The suggestion is shown only; the depreciation page has the button that fills it into the business-use field.
Bookkeeping, not tax advice."""

SECTION = """<section id="machine-time"><h2>Machine time</h2>
<p>Minutes with a power reading, by what the Mac was doing. Local work is your own work on the Mac (flagged by the sampler); its purpose comes from the optional local-work log, and the per-Mac setting on the <a href="/settings/depreciation">depreciation page</a> says how untagged minutes count.</p>
<div id="usage-macs"></div>
<p id="usage-note"></p></section>"""


def usage_script():
    """JavaScript (no <script> tags) for the Machine time section: fills #usage-macs for the year chosen in #year."""
    return """
(function () {
  var COLS = [["month", "Month"], ["measured", "Measured"], ["darkbloom", "Paid Darkbloom"], ["sandbox", "Sandbox"],
    ["local_business", "Local, business"], ["local_personal", "Local, personal"], ["local_unclassified", "Local, unclassified"], ["idle", "Idle"]];
  function pct(bp) { return (bp / 100).toFixed(2) + "%"; }
  function cell(tag, text) { var e = document.createElement(tag); e.textContent = text; return e; }
  function row(tag, name, c) {
    var tr = document.createElement("tr");
    COLS.forEach(function (col) { tr.appendChild(cell(col[0] === "month" ? "th" : tag, col[0] === "month" ? name : String(c[col[0]]))); });
    return tr;
  }
  function suggestion(m) {
    var s = m.suggested, p = document.createElement("p");
    if (!s) { p.textContent = "No measured minutes this year, so no suggested business use."; return p; }
    p.textContent = "Suggested business use " + pct(s.total_bp) + ": Darkbloom and Sandbox " + pct(s.darkbloom_bp) + " plus other business " +
      pct(s.other_business_bp) + ". Saved for the year: " + (m.current_bp == null ? "not set" : pct(m.current_bp)) +
      ". Nothing is saved from here; the depreciation page has a button that fills the suggestion in for you to save.";
    return p;
  }
  function load() {
    var year = document.getElementById("year").value, box = document.getElementById("usage-macs");
    fetch("/v1/accounting/usage?year=" + year).then(function (r) { return r.json(); }).then(function (d) {
      box.textContent = "";
      d.machines.forEach(function (m) {
        var h = document.createElement("h3"), t = document.createElement("table"), head = document.createElement("tr");
        h.textContent = m.name + " (untagged local work counts as " + m.untagged_local_work + ")";
        COLS.forEach(function (c) { head.appendChild(cell("th", c[1])); });
        t.appendChild(head);
        Object.keys(m.months).forEach(function (k) { t.appendChild(row("td", k, m.months[k])); });
        t.appendChild(row("td", "Year", m.year));
        box.appendChild(h); box.appendChild(t);
        if (m.year.unverified) { var w = document.createElement("p"); w.textContent = "Local work may be overstated: " + m.year.unverified + " of its minutes came from a client that did not record which process was busy, so macOS background work may be counted."; box.appendChild(w); }
        box.appendChild(suggestion(m));
      });
      if (!d.machines.length) { box.textContent = "No machine minutes this year."; }
      document.getElementById("usage-note").textContent = d.note;
    });
  }
  document.getElementById("year").addEventListener("change", load);
  load();
})();
"""
