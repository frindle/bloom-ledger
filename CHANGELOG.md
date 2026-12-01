# Changelog

## Unreleased (share-ready)

- Sandbox payments are now placed on the exact Mac that served them. The Mac archiver reads the `receipt_asserted attempt_id=...` lines of the Sandbox agent's log (`~/DarkbloomSandbox/agent/agent.log`, and `~/.darkbloom/sandbox-agent.log` from older installs) and ships only those ids; a payment whose `job_id` is `sandbox:sbx_<attempt id>` goes to the Mac that logged the id. The timing guess from the Sandbox job counts stays as the fallback, and each placed payment records which method decided it. Payments already in the ledger are moved as soon as their Mac's logs arrive (the first archive run after updating sends the whole log). Rerun the client installer on each Mac.
- Optional lines for a daily digest email (`BLOOM_DIGEST_URL`, token file `secrets/digest_token`, `BLOOM_DIGEST_TZ`): yesterday's local day for all Macs and each Mac (hours, GPU and Sandbox time, requests, tokens, Sandbox runs, kWh, earnings as a percent of the 7-day average, never amounts), posted after midnight and again before 05:00; a Mac that went quiet or did no paid work is flagged at the top.
- Optional copy to InfluxDB 2.x for Grafana (`BLOOM_INFLUX_URL`, `BLOOM_INFLUX_ORG`, `BLOOM_INFLUX_BUCKET`, token file `secrets/influx_token`): per-minute power, hourly earnings per Mac, kind and model, and every status snapshot. The first start copies all history; changes are sent again so Influx settles to the ledger's totals. Off by default; `doctor` reports it.
- Each machine record now has its own business use (Depreciation page, "Business use"): mixed use counts only that Mac's paid Darkbloom and Sandbox time; dedicated counts 100% less the minutes your own work ran on it, and applies to a lease too; leased stays 100%. Before this, every owned Mac was depreciated at the fleet's combined paid-time share and every lease at 100%. Recorded business use by year still overrides. Leased machines now show on the Depreciation page.
- Home page now opens with a row per Mac showing what it is doing now (serving, idle, loading, offline), a one-hour power trace and what it earned today after power. Each Mac sends a small allowlisted status snapshot every minute through a new `bloom-now` LaunchAgent (`POST /v1/status/now`, `GET /v1/status/now`); the server keeps only the latest per Mac and marks it offline after 3 minutes. The old "Machine log" heading on /log is now "Archive health". Rerun the client installer on each Mac to add the agent.
- Mac installer needs nothing else on the Mac: without Homebrew it downloads macmon (pinned release, SHA-256 checked) into the client folder, and without Python 3.9+ it downloads a standalone Python 3.12 the same way. `--uninstall` removes both. The BloomGauge question also finds `BloomGauge Beta.app`.
- Mac sampler: network bytes now come from a one-shot nettop snapshot every 5 s instead of one long-running nettop, which on macOS 27 used about 1.4 CPU cores on every Mac. A connection that opens and closes between two snapshots is no longer counted (Darkbloom bytes were within 5% in a 3-minute comparison).
- First-run `/setup`, `/login`, `/status`; login required for changes by default.
- `doctor` for the server and each Mac, with a fix for every failure.
- Docker compose with a named volume, healthcheck, non-root, amd64 and arm64.
- Mac-hosted server via launchd (`deploy/mac`), guided client installer with uninstall.
- Days, months, periods, "today", the earnings chart and invoice months are now UTC, matching Darkbloom. The time zone setting only applies time-of-use electricity prices. Earnings and power are stored by timestamp and re-cut on the fly, so figures near day edges move by up to the old zone's UTC offset. Nothing stored is rewritten: settings rows (`since`), manual entries and `daily-push.json` keep the calendar day they were saved with, so one made near local midnight can sit a day off the UTC data, and the push on the day of the switch can repeat or skip one day.
- `/v1/status`: `timezone` is now the accounting-day zone (always `UTC`); the zone chosen at setup is in the new `rate_timezone`.
- `DAILY_PUSH_HOUR` is now an hour of the UTC day (it used to be local time), and the push reports the previous UTC day. Set it again if you relied on a local hour.
- Personal defaults removed: time zone, start dates and in-service date are settings; existing installs are migrated automatically and keep their values.
- Pairing accepts hostnames, Tailscale addresses and https.
- Export API is off by default (`BLOOM_ENABLE_EXPORT_API`); existing installs keep it.
- Refreshed light and dark UI that works on phones.
- BloomGauge is an optional integration, off by default.
- End-to-end smoke test and CI.
- Scoped API keys (Settings, API keys page, or `scripts/connect-app.sh`) let another app add, void and attach receipts to entries; entries take an optional `ref` so retries are safe.
