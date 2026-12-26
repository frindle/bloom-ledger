# bloom-ledger

A small self-hosted ledger for people who run Darkbloom on Macs. It keeps a private, tamper-evident record of what each Mac earned and how much power it used, shows it on a clean dashboard, alerts you when a Mac goes quiet, and works out a tax-year summary (income, power cost, depreciation).

- Reads Darkbloom's files and API. By default it never changes anything Darkbloom owns. Only if you install a Mac with `--auto-switch`, `--auto-restore`, `--auto-recover`, `--remote-actions` or `--sandbox-heal` (all off unless you ask) does its client run a few of Darkbloom's own commands (see "Settings check" and "Control panel"). Every Mac also runs three read-only system lookups to report how it can be reached (`scutil --get LocalHostName`, `ifconfig`, `netstat`).
- Everything stays on your network. No cloud account, no telemetry.
- Python standard library only. One container or one launchd service.

## What you need

| Piece | Where it runs | Needs |
|---|---|---|
| Server | Any machine that stays on: a Docker host (amd64 or arm64), or one of your Macs | Docker with Compose v2 and git, or on a Mac: git and Python 3.9+ (`xcode-select --install` gives you both) |
| Client | Each Mac that runs Darkbloom | macOS, Python 3.9+, Darkbloom already running, same network (or VPN) as the server |

BloomGauge is **not** required (see "Optional: BloomGauge"). Port 8787 must be free on the server (change it with `BLOOM_PORT`, see Troubleshooting).

## 1. Start the server

### Option A: Docker (any machine)

```sh
git clone https://github.com/frindle/bloom-ledger.git && cd bloom-ledger
docker compose up -d --build
```

The first build takes a minute or two. Then open `http://localhost:8787/setup` (on another computer use the server's network address instead of `localhost`, for example `http://192.168.1.20:8787/setup`). Check health any time:

```sh
docker compose ps                                           # should say "healthy"
docker compose exec bloom-ledger python3 /app/server.py doctor
```

Optional settings go in a file named `.env` next to `compose.yaml` (copy `.env.example`). Nothing is needed to start.

### Option B: host it on one of your Macs

```sh
git clone https://github.com/frindle/bloom-ledger.git && cd bloom-ledger
sh deploy/mac/install-server.sh          # --port 8787 --data DIR are optional
```

It starts at login and restarts if it stops. **Keep the `bloom-ledger` folder where it is**: the service runs the code from it. Remove it with `sh deploy/mac/uninstall-server.sh` (your data is kept unless you add `--delete-data`).

## 2. Finish setup in the browser

Open `/setup`. It takes three short steps: create a login, set your time zone and electricity price (optional), name your first Mac. It then shows one command to paste on that Mac and waits for data to arrive. Visiting the home page of a brand-new server sends you there by itself.

First setup from your own network needs no code. A browser that reaches the server from outside the local network is asked for a one-time setup code, printed in the server log on the line "Setup code" (`docker compose logs bloom-ledger`, or `~/Library/Application Support/bloom-ledger-server/logs/server.log` on a Mac install; also the file `setup-code` in the data folder). It stops working once the login exists, and setup can never be run again after that.

On a server that already holds history, the setup page shows your time zone and price fields empty: leave them empty to keep what you have. A change made there applies from today on. Tick "Apply to past days too" only if you want past figures recalculated.

The command it shows uses the address you opened the page with. If that was `localhost`, the command only works on the server itself: to add a different Mac, open `/setup` (or Machines) using the server's network address and copy the command from there.

## 3. Add each Mac

On the Mac, paste the command `/setup` (or Machines) shows you:

```sh
curl -fsSL http://<server>:8787/install.sh | sh -s -- --pair <code>
```

The installer checks it can reach the server, installs a small background client, stores the machine token in your login Keychain, installs `macmon` with Homebrew if you have it (for power readings), runs `bloom-doctor`, and tells you exactly what to fix if anything is wrong. It is safe to run again (get a fresh code first: Machines > New token). The code works once and expires after 30 minutes.

To remove the client from a Mac: `curl -fsSL http://<server>:8787/install.sh | sh -s -- --uninstall`. That removes the background jobs, the client folder, the Keychain token and the pairing file. Darkbloom's own files are never touched; the not-yet-sent copy in `~/.darkbloom/ledger-spool` is kept unless you add `--delete-data`. Remove the Mac from the ledger's list with Machines > Remove.

Flags: `--server URL`, `--earnings`, `--replace-old`, `--bloomgauge` / `--no-bloomgauge`. The client only **reads** Darkbloom's folder.

Adding a brand-new Mac from a fresh box (power settings, Darkbloom install, machine, hardware cost, first checks)? Follow [docs/SETUP-NEW-MAC.md](docs/SETUP-NEW-MAC.md).

## Pages

Home (earnings, power, cost per day) - Status (is every Mac reporting, with a fix for each problem) - Autopilot (what Darkbloom's Autopilot loaded or unloaded on each enrolled Mac, and whether the change earned anything; estimates only, `GET /v1/autopilot/journal`. A verdict is "unknown" when the change time is uncertain, the earnings archive does not reach the end of the window, or earnings have no owner worked out; a window is "pending" until the clock and the archive have both passed its end) - Day log - Tax - Settings (add or revoke a Mac, phone alerts via Pushover, API keys) - Accounting and Depreciation settings. Light and dark follow your system; the Theme button overrides it.

## Earnings minus electricity per model

The accounting page has a "By model" table: for each model a Mac served, what it earned, the metered electricity it used, the net, and the dollars earned per kWh. `GET /v1/accounting/models?period=month&today=YYYY-MM-DD&machine=ID` returns the same (the arguments of `/v1/accounting/summary`; read-only, same sign-in). Each metered minute's Wh and its price (the rate schedule in Settings, exactly as the summary prices it) is shared among that Mac's Darkbloom job payments that fall in the minute, in proportion to their completion tokens (at least 1 per job). A minute on the Sandbox stream goes to a "sandbox" row (with the Sandbox payments), a minute that served tokens but had no job payment in that same minute to "serving, unattributed" (payments land a little after the work; it is shown and counted in the totals, never called idle, and not charged to the next payment), any other minute with no job payment to "idle" (or "other" when your own work ran), and base rewards to a "base" row with no power. A job paid in a Sandbox minute keeps its earnings but takes none of that minute's power. The rows add up to the summary's earnings and metered power cost for the same period and Mac. While the rate schedule is not set (or a minute falls outside it), power and net are null, shown as not set, never 0. When the energy branch's `request_energy` table has rows, each metered minute is shared out once, in this order: a Sandbox minute goes to "sandbox" and an own-work minute with no job payment to "other"; then each job payment in the minute takes its token share as above, unless its own request (same job id, same Mac, same model) was measured, on any day; then measured requests take their measured energy from what is left, split over the minutes they ran by seconds of overlap and scaled down together when they want more than is left; the rest is idle (or "serving, unattributed"). So no row goes negative and no Wh is counted twice; where the measurement and the estimate disagree, what is left in the minute decides. A request is left out when it is contended, partial (its energy is known to miss part of the request) or sandbox (the Sandbox VM's load is in its energy), has no energy, crosses a UTC midnight, or runs in a minute without a good reading. A model's day on a Mac counts as measured only when it has requests that day, none was left out, and every job payment of that model on that Mac that UTC day is tied by job id (same Mac, and the request's model is the payment's) to a request that was not left out, on any day (a payment with no request row, from before the sampler ran or while it was down, keeps the whole day estimated); otherwise all of its payments that day keep the estimate, so none loses its energy. Daily reports add up to the report of their range. The response, page and digest say `measured`, `estimated`, or `mixed` when a period has both. Otherwise it is an estimate: payments land a little after the work, so a minute's tokens and its payments can differ, and the split is by tokens, not by watts drawn per model. Bookkeeping estimates, not tax advice.

## Troubleshooting

Run `doctor` on the server (above) and `python3 "$HOME/Library/Application Support/bloom-ledger/client/bloom-doctor.py"` on a Mac. Each failure prints a `fix:` line. Common ones:

- "port is already allocated" (Docker) or "port 8787 is already in use" (Mac): something else uses 8787. Put `BLOOM_PORT=8788` in `.env` and run `docker compose up -d` again, or use `--port 8788` with the Mac script.
- "Cannot connect to the Docker daemon": start Docker Desktop (or the Docker service) and rerun.
- "Ledger is reachable" fails: the Mac cannot see the server. Use the server's local address or name, same network or VPN.
- "Ledger accepts this Mac's token" fails: make a new pairing code on Machines and rerun the installer.
- "pairing failed" in the installer: the code was already used or is older than 30 minutes. Make a new one in Machines > New token.
- Forgot the password: Docker: `docker compose exec bloom-ledger python3 /app/server.py reset-admin`. Mac server: `BLOOM_DATA="$HOME/Library/Application Support/bloom-ledger-server" PYTHONPATH=lib:ingest python3 ingest/server.py reset-admin` from the project folder. Then open `/setup`.
- Five wrong passwords lock the login for a minute; wait and try again.

Sandbox jobs appear within a few seconds. The Mac's `bloom-now` job runs every 60 seconds and also when the Sandbox agent's `status.json` changes (a launchd `WatchPaths` entry that `install.sh` writes where the add-on is installed, and that the hourly self-update adds to an older install; launchd does the watching, so nothing extra runs on the Mac). Only a change to what the ledger shows (mode, session, jobs, slots, updating, disks) triggers an extra run; the agent's own rewrite every 30 seconds with the same figures does not, so a Mac posts about once a minute as before. Runs less than 5 seconds apart post once. The Status page's Sandbox card and the home page's Sandbox column poll `GET /v1/now/sandbox` every 5 seconds while the tab is visible. A Sandbox reading older than 180 seconds counts as "not reporting" everywhere.

## Settings you can change (environment)

See `.env.example`. Notable: `BLOOM_PORT`, `BLOOM_LEDGER_LAN_URL`, `BLOOM_TIMEZONE` (electricity time-of-use prices only; days and months are always UTC), `BLOOM_AUTH` (`off` only on a trusted network), `BLOOM_ENABLE_EXPORT_API`, `ALERT_WEBHOOK_URL`, Pushover keys, `DAILY_PUSH_HOUR` (an hour of the UTC day, default 9). Older variable names still work.

## Settings check

Each Mac reports a short allowlist of its settings with its status: the cache write limit, the auto-update and auto-restart switches, memory reserve, idle timeout, model slots, autopilot on or paused, private-only, local mode and whether the local bind is "loopback" or "other" (never the address), plus the Sandbox worker slots, storage limit, provider-hold mode, agent sessions and, when present, the numbers and switches of its direct egress section. They come from `~/.config/darkbloom/provider.toml` (set `BLOOM_PROVIDER_TOML` to use another file) and the Sandbox `agent.json` and `status.json`. Names, paths, URLs, hashes and model lists are never read into the report.

By default the ledger only reads these files. It never writes `provider.toml` or any Sandbox file and never runs a `darkbloom` command; for a setting that has drifted it shows the command for you to run on the Mac. Reading the Sandbox direct-egress settings, once your Sandbox add-on has them, means running `darkbloom-sandbox` with no arguments (its usage text) and then its read-only `direct-egress status --json`, at most once per 10 minutes.

**Auto-recover (opt-in, off by default).** Install a Mac with `--auto-recover` (or put `"auto_recover": true` in `control.json` next to the client). On a Mac enrolled in Darkbloom Autopilot it runs a plain `darkbloom restart` when the provider has been stopped by accident (process gone but its launch agent loaded and enabled; a `darkbloom stop` is never undone), has stopped writing `daemon-state.json` for 2 minutes, or runs without a coordinator connection, each only after 5 quiet minutes. It acts in the active and paused phases, and in waiting and shadow only where BloomGauge is not installed; never while Autopilot is transitioning or recovering, an Autopilot, update, restart or switch command is running, Darkbloom's update lock is held, or a hold marker is up. There is no restart cap; after the first try it waits 15, 30, then 60 minutes between tries while the trouble lasts and resets after 30 healthy minutes. Restarts share the history of auto-restore and remote actions. After the second failed try the ledger raises a `provider-recover-failed` alert. While a Mac is enrolled in Autopilot, auto-restore leaves the settings Autopilot owns alone and the remote actions "Keep models loaded" and "Unload models after idle time" answer `skipped:autopilot`.

**Auto-restore (opt-in, off by default).** Install a Mac with `--auto-restore` (this writes `control.json` next to the client), then switch it on for that Mac in Settings, under "Settings check" (the ledger only sends work to a Mac that allows it in `control.json`). With both on, the Mac's client runs Darkbloom's own CLI commands from one table to put pinned settings back, and nothing else:

| Setting | Command (argv list, never a shell string) | Restart |
|---|---|---|
| `cache.daily_write_gb` (0 to 10000) | `darkbloom cache set --daily-write-gb N` | yes |
| `provider.auto_update` | `darkbloom autoupdate enable` or `disable` | no |
| `backend.idle_timeout_mins` (0 to 10080) | `darkbloom idle keep-loaded` (0) or `darkbloom idle unload-after N` | no |
| `backend.model_autopilot.paused` | `darkbloom autopilot pause` or `resume` | no |
| `egress.down_mbps`, `up_mbps`, `daily_gb`, `monthly_gb` (all four together) | `darkbloom-sandbox direct-egress caps ...` | no |
| `egress.schedule_enabled` back to off | `darkbloom-sandbox direct-egress schedule off` | no |

The Sandbox rows are used only when `darkbloom-sandbox` with no arguments prints a usage text that mentions `direct-egress`; otherwise the attempt is reported as `skipped:sandbox-too-old` and asked again after 6 hours. A setting that needs a restart is followed by one `darkbloom restart` (it drains accepted requests first). Never run: `darkbloom start`, `stop`, `update`, `report`, `local`, `cluster`, `uninstall`, `logout`, `unenroll`, any `--force`, any other `darkbloom-sandbox` command, and nothing edits `provider.toml` or a Sandbox file. Turning direct egress itself back on is not automatic; the alert says to do it in Darkbloom Sandbox, and so do the other Sandbox settings (slots, storage, hold policy).

Guards, all required: the client re-checks every value against the table (it never trusts the reply); for a setting that needs a restart the Mac is idle (fresh daemon state, no request running or waiting, no model loading) and no Sandbox job is running; at most one attempt per setting per 6 hours; after a failed attempt every setting waits 1 hour; at most one provider restart per hour; and nothing within 30 minutes of a model switch. The last attempt (`ok`, `failed` or `skipped:<reason>`) shows under the Mac, and a setting that failed twice in a row raises a `settings-restore-failed` alert.

Nothing is checked until you choose. Open Machines, then "Settings" under the Mac, and press "Keep these settings" to pin what it reports now. "Use on all Macs" pins one setting's value on every Mac that reports it; "Stop checking" removes a pin. When a Mac no longer matches, Status lists an alert such as "cache.daily_write_gb is 4, you pinned 2", with the fix command when one is known (the settings in the table below have one; for the rest it says to change them in Darkbloom Sandbox). Darkbloom applies `provider.toml` changes at its next restart, so a just-changed file can show the new value before the running daemon uses it. A Mac whose client is too old to report settings is skipped; update its client.

## Control panel

On Settings, under "Control panel", each Mac has a block with a Screen Sharing link and, on a Mac you allowed it on, buttons for the everyday Darkbloom and Sandbox actions, so you do not need a terminal.

**Actions are off unless you opt in, twice.** Install the Mac with `--remote-actions` (this writes `"remote_actions": true` to `control.json` next to the client), then press "Turn on" for that Mac in the Control panel. You queue an action on the ledger; it goes to the Mac in the reply to its next status post (up to a minute); the Mac checks it again against one table (`lib/bloom_actions.py`) and runs it, then reports `ok`, `failed`, `rejected` or `skipped:<reason>` with the seconds it took. Never the command's output. One action waits per Mac at a time, and one that no Mac picks up within 10 minutes is dropped. Each command is an argv list, never a shell string, with a 60 second timeout.

**Sandbox self-heal is off unless you opt in on the Mac.** Install it with `--sandbox-heal` (or put `"sandbox_heal": true` in `control.json` next to the client; there is no switch on the ledger, Settings only shows the state). The client then watches the Sandbox agent's local files on its existing 60-second run (no extra job or process) and reports open alerts in the status post; the ledger lists them under Alerts and pushes each new one to your phone once (the Mac's name first), repeats at most every 6 hours while it stays open, and sends one short "cleared" push. It does two things: recovers Sandbox slots that need it (only with 0 jobs, at most 2 tries a day, 30 minutes apart, never inside a maintenance marker `~/.darkbloom/sandbox-maintenance.json` or 30 minutes after a version change), and re-enrolls the Mac with `darkbloom sandbox setup --yes --no-browser` when App Attest has failed with no session since for 5 minutes (one at a time, 30 minutes apart, at most 6 a day; a run still alive after 30 minutes is called stuck, raises an alert and stops hiding the other alerts). You get the approval link as a push; you tap Approve. It never uses `--force`, never starts or touches the Darkbloom provider, and never reports, uninstalls or pauses anything. Its maintenance marker carries the owner `bl-autofix` or `bl-reenroll` and it clears only a marker with its own owner. If the per-Mac claim `~/.darkbloom/sandbox-healer.json` (`{"healer": "bin"|"ledger"|"bloomgauge"}`) names another healer, or cannot be read, the client only detects and reports (no slot recovery, no re-enroll), and `--sandbox-heal` refuses to install; with no claim file nothing changes.

| Action | Runs | Guard |
|---|---|---|
| restart | `darkbloom restart` | one restart per hour, shared with auto-restore (Darkbloom drains requests first); asks "Run restart on <Mac>?" first |
| autopilot-pause / autopilot-resume | `darkbloom autopilot pause` / `resume` | none |
| idle-keep-loaded | `darkbloom idle keep-loaded` | none |
| idle-unload-after N (1 to 10080 minutes) | `darkbloom idle unload-after N` | none |
| cache-limit N (0 to 10000 GB) | `darkbloom cache set --daily-write-gb N`, then `darkbloom restart` | the same restart limit; asks first |
| autoupdate-on / autoupdate-off | `darkbloom autoupdate enable` / `disable` | none |
| sandbox-pause / sandbox-resume | `darkbloom-sandbox pause` / `resume` | none |
| sandbox-schedule-off | `darkbloom-sandbox schedule off` | none |

Nothing else can be run, by any input: not `darkbloom start`, any `--force`, `stop`, `uninstall`, `logout`, `unenroll`, `update`, `report`, `local`, `cluster`, or `switch` (model switching stays with auto-switch), nothing about payouts, withdrawals, wallets or keys, no file is edited, and no Sandbox `install`, `managed-disk`, `provider-hold` or slot, cache or workspace sizing. The server rejects any other name and the client rejects it again. `bloom-doctor` prints whether remote actions are on.

**Screen Sharing.** Each Mac reports how it can be reached, so you type nothing: its `.local` name (for example `mac-1.local`), its home network address, its VPN address if it has one, and whether Screen Sharing is on (something listening on TCP port 5900). The ledger shows "Screen Sharing (home)" and, with a VPN address, "Screen Sharing (away)" as `vnc://` links; if Screen Sharing is off it says to turn it on in System Settings > General > Sharing. The addresses are never logged. If the detected home address is wrong for you, type your own in the box under the links; it replaces the detected one. Opens the Screen Sharing app on a Mac. Choose High Performance in the app for the smoothest picture (both Macs need Apple silicon). Browsers can't run High Performance mode.

**Clamshell.** If a Mac runs [Clamshell](https://github.com/frindle/clamshell), type the https address of its web client (its Cloudflare Tunnel hostname, or the LAN name its certificate is for, such as `https://mac-1.example.com`) in the "Clamshell address" box under that Mac. The ledger then shows a "Clamshell" link that opens the Mac in a browser on any device, at home or away. The address must start with `https://`: Clamshell's browser client needs a secure page to sign in. It is empty by default and never logged.

## SSD write watch

With Darkbloom Autopilot loading, evicting and downloading models by itself, internal SSD writes are watched per Mac. Each SSD sample also carries what wrote since the previous sample: `dbk_written` (processes running from `Darkbloom.app` or `DarkbloomSandbox.app`), `user_written` (every process the client's user can read), `swapout_bytes` (vm_stat "Swapouts" times the page size) and `top_writers` (the 3 biggest processes as `name=bytes`, executable basename only). They come from libproc (`proc_pid_rusage`, keyed by pid and start time, so a reused pid or a restart never counts negative or twice). The client is a one-shot job, so it keeps its baseline in `~/.darkbloom/ssd-attrib.json` (mode 0600; the uninstall removes it); the first sample sets the baseline only, and any failure leaves the fields empty. Old clients that do not send them still ingest. The ledger keeps them as nullable `ssd_samples` columns and copies them to Influx on `bloom_ssd`.

Alert `ssd-write-surge` opens when 2 hours in a row each write more than max(25 GB, 4 times the median hour of the previous 7 days), or when a UTC day writes more than max(250 GB, 2 times the median day of the previous 7 days). With under 2 days of history only the floors apply. It is one alert per episode and closes after 6 quiet hours. The text gives the GB and the shares from Darkbloom, swap, other user processes and the rest (system), and the top writers. Settings in `.env`: `BLOOM_SSD_SURGE_HOUR_GB`, `BLOOM_SSD_SURGE_HOUR_X`, `BLOOM_SSD_SURGE_DAY_GB`, `BLOOM_SSD_SURGE_DAY_X`, `BLOOM_SSD_SURGE_QUIET_H` (a value that is not a number in range is ignored). `GET /v1/ssd` gives each Mac an `attribution` split for today and the last 7 days. Process counters are logical writes, so shares are scaled down when they add up to more than the SSD itself saw.

## SSD wear forecast

SSD wear forecast (home page, per Mac): days to 100% and the date, expected wear after 3 years, and the write rate today, over 7 days and over 30 days. The drive reports wear in whole percents, so a Mac's own TB per 1% is measured from one wear step to a later one (it needs two steps; one step alone can make a healthy drive look nearly worn out). Until then the forecast borrows the measured TB written per 1% of wear from any Mac that has one, scaled by drive size, and the page labels it an estimate from other Macs' measured wear; with no such Mac it says so. To also see the expected wear on a lease end date, set `BLOOM_SSD_LEASE_END` in `.env` as `machine_id=YYYY-MM-DD` pairs separated by commas (machine ids, not display names; unreadable pairs are ignored).

## Request energy

Each Mac measures the energy of every Darkbloom request it serves, so you can compare what a model costs to run with what it earns. While a request is running, the sampler (`bloom-power-log.py`, read-only toward Darkbloom) reads `~/.darkbloom/daemon-state.json` every 0.5 s and samples macmon every 0.5 s (every second when idle). Each macmon interval's watts times its length is shared equally among the requests running in it; the sampler writes one row per request to `~/.darkbloom/power/requests-YYYY-MM.csv`, the archiver uploads it, and the ledger stores it in the `request_energy` table:

- `energy_j`: whole-system joules. `gpu_j`: the same for macmon's GPU power. `incr_j`: the part above the idle baseline, the median system watts over the last 10 minutes of samples with no running request, no load transition, none of your own work and no unreadable daemon state (blank until one exists).
- `start_ts`, `end_ts`: epoch seconds, from the request's first sight minus its elapsed time to its last sight. `samples`, `max_concurrency`, `output_tokens`: intervals credited, most requests running at once, last token count seen.
- `flags`: `partial` (part of the request was not measured: it was already running when first seen, macmon went quiet for more than 5 s, or the sampler stopped), `short` (seen in one read only), `contended` (your own work ran during it, so the energy is not all Darkbloom's), `sandbox` (a Darkbloom Sandbox VM ran during it, so its load is in the energy), `estimated` (part of the energy is from before the request was first seen, credited from its start time).
- `job_id`: the paid entry for the request, matched after each ingest. First by prefix (the entry's `job_id` starts with the request's `ref`, same Mac or not yet placed, within an hour); if that never fits, by the same Mac and model, an entry created 5 s before to 60 s after the request ended, completion tokens from the request's count up to that count plus what it generates in one second plus 2 (the count trails the final one), and only when exactly one entry fits. A row still unmatched an hour after its end, once earnings that late are in, is not retried. One entry is never given to two rows. Which Mac an entry belongs to is the ledger's usual attribution, so the fallback never uses an entry the ledger has not placed on that Mac. `server.py doctor` shows, per Mac, the request rows of the last 24 h, the matched share and which rule matched.

## Fan speeds and fan alerts

Each Mac's client reads its fan speeds from the Apple SMC (through IOKit, with the Python standard library) and sends them with the status post: per fan the rpm, the target the Mac asked for, the fan's minimum and maximum, and its mode. It is read only: the only SMC commands it sends are read-key and key-info, never the write command, so it cannot change a fan. It needs no root and no sudo, runs no other program and installs nothing; a Mac without fans, or a read that fails or takes more than a few seconds, sends nothing for that minute. The ledger keeps at most one sample per Mac per 60 seconds for 30 days (`fan_samples`), shows each Mac's latest fans in `GET /v1/status/now` (`fans`), and the doctor prints one line per Mac with its latest rpm, percent of maximum and how old it is, or why there is none.

With the Influx copy on, each sample is also written as measurement `bloom_fans`, tags `machine` and `fan`, fields `rpm`, `target`, `min`, `max` and `pct` (rpm as a percent of max, only when max is known) as floats and `mode` as an integer. A point is written when the sample arrives.

Alerts (each opens once per episode, per fan where it names a fan, and clears when the condition is gone):

- `fan-low`: a fan under the floor in two stored samples in a row at least 60 seconds apart. The floor is per Mac: under Settings, in the Mac's panel, "Alert when a fan runs below this percent of its maximum" (stored as `fan_min_pct`, for example `60`, a percent of that fan's maximum rpm). Empty means no `fan-low` alert for that Mac. The text names the Mac, the fan, its rpm and its percent.
- `fan-stalled`: rpm under 100 while the target is over 500, in two samples in a row. Always on.
- `fans-missing`: a Mac that stored fan samples in the last 24 hours and is still posting status has stored none for 15 minutes (its fan sampler broke). Always on.

## Optional: tag your own work on a Mac (local work)

When something other than Darkbloom keeps a Mac busy (your own model runs, a local-endpoint client), the sampler flags those minutes as local work. The home page shows "Local work running" with the kinds of process while it happens, and how many hours of it ran today (UTC). The Tax page's "Machine time" section splits each Mac's measured minutes, per month and for the year, into paid Darkbloom, Sandbox, local work (business, personal, unclassified) and idle, and suggests a business-use percent: (paid Darkbloom + Sandbox + business local work) / measured minutes, shown as the Darkbloom part plus the other-business part. The Depreciation page has a button per year that fills the suggestion into the Business use by year box; nothing is saved until you save. The other-business share of depreciation belongs on that business's return, not the Darkbloom return; confirm with your CPA.

Own requests are found by their connection to Darkbloom's local API. Its address is read from `~/.darkbloom/local.json` (`base_url`), else 127.0.0.1:8000; set `BLOOM_DBK_LOCAL_PORT` in the client's environment to force the port. When that API is bound to the Mac's LAN address, any established inbound connection from a non-loopback peer (your job queue on another machine) counts as own work, recorded as `local-endpoint-client:lan-peer`; the peer's address is never stored. `BLOOM_QUEUE_LANES` (comma list, default `darkbloom`) names the queue lanes in your `BLOOM_QUEUE_STATE` file that run on this Mac.

To say what local work was for, set `BLOOM_LOCAL_WORK_LOG` in the client's environment to a JSONL file you append to, one interval per line (epoch seconds, UTC):

```json
{"start": 1790000000, "end": 1790003600, "purpose": "business", "label": "batch job"}
{"start": 1790010000, "end": 1790012000, "purpose": "personal"}
```

`purpose` is `business` or `personal`; `label` is optional (80 characters kept). Lines that do not fit are skipped. The client ships new lines like its other logs, and the server keeps the intervals per Mac. A local-work minute inside a business interval counts as business, inside a personal one as personal (personal wins if both cover it), and with no interval as unclassified. On the Depreciation page, each Mac's "Untagged local work counts as" setting (unclassified by default, or business, or personal) says how unclassified minutes count. With no log and the default setting every existing figure is unchanged, and the stored business use is never changed for you.

## Optional: copy to InfluxDB (Grafana)

Set `BLOOM_INFLUX_URL`, `BLOOM_INFLUX_ORG` and `BLOOM_INFLUX_BUCKET` in `.env`, put a token that can write that bucket in the secrets folder as `influx_token`, and restart. The first start copies all history, then every change follows within a minute or so. Measurements (tag `machine`): `bloom_power` (one point per Mac-minute: watts, energy split, tokens, Sandbox jobs, state), `bloom_earned` (per Mac, kind and model per UTC hour: `micro_usd`, `usd`, `count`, `tokens`), `bloom_status` (each Mac's status snapshot, about once a minute: state, serving model, memory) and `bloom_ssd` (each SSD sample, one per Mac per 4 minutes or more: `bytes_written`, `boot` and the SSD's health fields). The ledger's database stays the record; Influx gets a copy that is rewritten when the ledger's figures change, so a payment the ledger moves to another Mac is never counted twice. Status points wait in the ledger while Influx is down. `doctor` shows whether the copy is working.

Darkbloom provider metrics: each Mac's `bloom-now` job, after its Now post, reads the provider's Prometheus `/metrics` (address from `--bind` and `--port` in the provider LaunchAgent, default 127.0.0.1 and 8000; the provider's local token goes only to that request) and posts the text to `POST /v1/status/metrics` with the machine token (body up to 64 KiB). A provider that is down is skipped silently. The ledger writes every sample to measurement `darkbloom_metrics`: tag `machine` plus the sample's labels (a label named `machine` or `time`, or starting with `_`, is renamed `label_...`; empty labels are left out), the sample name as a float field, one timestamp (the receive time) per post. Nothing goes into the ledger's database. At most 2000 samples, 16 labels per sample (keys up to 64 and values up to 200 characters) and one stored post per Mac per 50 s (a quicker post gets 200 and is not queued); malformed lines, NaN and infinite values and anything over a cap are skipped and counted in one log line per post, and a post with no sample is a 400. With Influx off the post is checked and dropped.

## Optional: lines for a daily digest email

Set `BLOOM_DIGEST_URL` in `.env` and put the receiver's token in the secrets folder as `digest_token`. After local midnight (00:20, again at 04:40 for late uploads) the ledger posts yesterday's figures to `<url>/api/digest-lines` as `{"app": "bloom", "day", "lines", "needs_you"}` with `Authorization: Bearer <token>`: a totals line (earnings as a percent of the 7-day average, tokens, paid of logged hours, kWh) and one short line for the Macs ("Name paid h/logged h", joined with " · "). No amounts, so a line never trips the receiver's privacy check. When the electricity rate is set and a model does not cover its power, or earns under 2x it over at least 100 Wh, one "Check:" line names it. A Mac that logged under half the day (when it usually logs more), or logged all day but did no paid work, gets a line at the top and sets `needs_you`. Days are local: `BLOOM_DIGEST_TZ`, else `BLOOM_TIMEZONE`, else `TZ`, else UTC; match the receiver's clock. `doctor` shows the last pass sent.

## Backup and update

Back up the Docker volumes `bloom-data` and `bloom-keys` (or the data folder on a Mac). Check what exists with `docker volume ls`.

**Update, new install (started with `docker compose up`):** `git pull && docker compose up -d --build`. The database migrates itself.

**Update, install made with `./update.sh` (a `.env` that names `BLOOM_DATA_DIR` and friends, for example on Unraid):** run `./update.sh`. Your data stays in the folders named in `.env`; nothing is copied or moved. `./update.sh` is also safe to run twice. (A plain `git pull && docker compose up -d --build` also keeps those folders now, because compose reads them from `.env`.)

**Update, server on a Mac:** `git pull && sh deploy/mac/install-server.sh` (it restarts the service, data is kept). Macs running the client update themselves by rerunning their install command with a fresh code.

## Connect another app

Another app on your network can add cost entries without a browser login by using an API key.

1. Open **Settings**, then **API keys** (`/settings/api-keys`), type a label and press **Create key**. The full key (it starts with `blk_`) is shown once; copy it then. The server stores only a hash. **Revoke** removes a key at any time.
2. The app sends it as a header: `Authorization: Bearer blk_...`.

Or skip the browser: on the Docker host, from this checkout, run `scripts/connect-app.sh <label> <env-file> [VAR_NAME]`. It creates a key (replacing any older key with the same label), writes `VAR_NAME=<key>` into that app's env file (default name `BLOOM_LEDGER_TOKEN`; a backup is saved next to it) and never prints the key. `python3 /app/bloom_keys.py list` and `revoke --label <label>` run inside the container.

A key can only call these routes, and every other route refuses it with 403:

- `POST /v1/accounting/entries` adds an entry; `POST /v1/accounting/entries/void` voids one; `POST /v1/accounting/entries/<id>/receipt` attaches a receipt.
- `GET /v1/settings` returns the machine list, to pick a `machine_id`.

An unknown or revoked key gets 401. Add an optional `"ref"` (up to 100 characters) to an entry so a retry cannot create it twice: posting a `ref` that is already live returns 200 with `{"id": <existing id>, "existing": true}` and adds nothing. After an entry is voided, its `ref` can be used again.

Keep keys off the public internet like the rest of this service, and use one key per app.

## Optional: phone notifications (Pushover)

Open **Settings**, **Notifications (Pushover)**, and paste your Pushover app token and user key (each is 30 letters and digits). They are kept on the server in `pushover.json` (mode 0600) and are never shown again: the page only says "Saved <date>", with **Replace**, **Clear** and **Send test notification**. Keys saved here win; the `PUSHOVER_TOKEN` and `PUSHOVER_USER` environment variables are only a fallback when nothing is saved.

- **Daily earnings push**: once a day, as before, using whichever keys apply. On Mondays it adds a line with the link when $100 or more can be withdrawn from Darkbloom.
- **Alerts**: each time an alert opens that was not open on the previous check (every 5 minutes), one push is sent: the title is the alert kind and the Mac's name, the body is the alert text. Alerts that clear send nothing, and alerts already open when the server starts are not announced. At most 10 alert pushes an hour. Turn them off with the **Send alerts** checkbox. `ALERT_WEBHOOK_URL` works as before.
- **From a Mac's scripts**: `POST /v1/notify` sends a push without the script holding the Pushover keys. It uses the Mac's own upload token (the one `bloom-ship` uses):

```
curl -sS -X POST "$BLOOM_INGEST_URL/v1/notify" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"title": "Backup finished", "message": "All good", "priority": 0}'
```

`title` is 1 to 100 characters, `message` 1 to 1000, `priority` (optional) -1, 0 or 1. The Mac's display name is added to the title unless it is already there. Each Mac may send 30 an hour (`429` after that). `503 {"error": "pushover not configured"}` means no keys are saved or set. The title and message are never logged.

## Optional: models share (weights on another Mac)

For a Mac whose Darkbloom model weights live on another Mac's shared folder. Off unless you install with `--models-share`. The example values below (192.0.2.x, 198.51.100.x, `libmac`, `modelreader`) are made up.

How it mounts: `/sbin/mount_smbfs -o nobrowse //USER:PASSWORD@HOST/SHARE MOUNTPOINT` (macOS's own NetFS login does not work against every library Mac). The mount point is a folder your user owns, not under /Volumes; it is kept at mode 0555 while nothing is mounted, so nothing can land on the Mac's own disk under it. With `read_only` true the option is `-o rdonly,nobrowse`.

Known trade-off: the password is in mount_smbfs's argument list while it mounts, so another local process could read it then. Normally that is well under a second, but a mount_smbfs that hangs and is killed can stay stuck in the kernel with its argument list visible for longer; that is why the job backs off for 5 minutes after a hung mount and why the account must be a share-only account that can do nothing else (read-only to everything but its own subfolder). The password is otherwise never in a log, the state file, the status post, an alert or an error.

One-time steps:

1. On the library Mac: turn on File Sharing and share the volume. Run `./install.sh --upgrade --share-library /Volumes/YourShare` once; it writes the marker file `.bloom-ledger-share-id` and prints its id. For a writable share, give each Mac its own subfolder (for example an APFS clone of the library cache) that only the share account may write; two Macs never write the same subfolder.
2. Put the password in the login Keychain of the user who runs the job, as an internet password with access for `/usr/bin/security` (so the LaunchAgent reads it with no prompt): `security add-internet-password -a modelreader -s 198.51.100.2 -r "smb " -l libmac -T /usr/bin/security -w` (it asks for the password; repeat per address text, `-s 192.0.2.10` and so on). The Keychain item is matched on that address text. Without the access entry, the read pops a dialog on a headless Mac; the job treats that as `keychain_denied` after a short timeout and backs off.
3. On each Mac: `./install.sh --upgrade --models-share --share-server libmac --share-user modelreader --share-name SHARE --share-mount /path/to/mountpoint --share-subdir hf-cache --share-marker ID [--share-read-only] [--share-address 198.51.100.2]`. `--share-address` (repeatable, up to 4; an IPv4 address or a host name) adds addresses the Bonjour name does not give, such as a Thunderbolt point-to-point address; an address reached through a Thunderbolt port ranks first.
4. Once the share shows as up in the doctor, run these two by hand (the job never does): `darkbloom models location <mount_point>/<weights_subdir>`, then `darkbloom restart`. The doctor compares `darkbloom models location`'s effective location with that path and prints the two commands when they differ.

States: `up`, `down` (library Mac not found), `remounting`, `needs_password` (no saved item for any address), `keychain_denied` (the login Keychain is locked or refused the read: tried again every 15 minutes; if the read hangs, the likely cause is that the item's access list lacks `/usr/bin/security`, a dialog may be on the headless screen, and no secret is read again until you fix the item and run the command the doctor prints, which is `bloom_models_share.py --reset-keychain-hold` run with the Python the job itself uses, never a bare `/usr/bin/python3`, which opens an install dialog on a Mac without the Command Line Tools; it says whether the hold was cleared), `denied` (the share refused the account), `wrong_marker`, `disabled`. The job runs every 30 s. If `darkbloom autopilot status --json` is not in the expected shape, or fails on three runs in a row, downloads are left on and the doctor and the ledger say `downloads: unknown`. While the share is gone the job pauses Autopilot (only if you had it on) and turns Autopilot downloads off (recording their limits); when the share is back it resumes both, with the same limits. A pause you make yourself while ours is in place is resumed by us too (it cannot tell them apart); a pause that was already in place is never touched. Turning the feature off while our hold is in place restores everything once.

First use on a headless Mac: macOS asks the Darkbloom provider once for network volume access. The job only detects an unanswered prompt (read-only, from the unified log) and alerts; open Screen Sharing and click Allow once. It never answers the prompt.

## Optional: BloomGauge

Nothing here needs BloomGauge. If it runs on a Mac and its Manager is picking the model, the ledger's own automatic switching stays out of the way on that Mac (see docs/fleet-advice.md). If you use it, tick the box in `/setup`, answer yes in the Mac installer, or set `BLOOM_BLOOMGAUGE=1`. Status shows "optional: not set up" until then, and that is never counted as a problem.

## Privacy and security

Writes require login. Reads are open on your network, so do not expose the port to the internet without a reverse proxy or tunnel with its own login. Secrets are never logged.

## Developing

See CONTRIBUTING.md. Tests: `PYTHONPATH=lib python -m pytest ingest`.

Licence: MIT (see LICENSE).
