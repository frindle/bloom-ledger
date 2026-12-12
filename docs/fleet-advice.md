# Fleet advice: current vs recommended model, utilization, automatic switching

The ledger tells you, for each Mac, which Darkbloom model it is serving now, which model it should be serving, why,
and how long until it is corrected. It also shows how busy each Mac is, so Macs with the same chip can be compared.
Automatic switching is optional, off by default, and has to be turned on in two places: on the Mac (installer flag)
and in the ledger (per Mac).

The ledger does not need BloomGauge. It reads Darkbloom's public network feeds itself. The recommendation approach
follows BloomGauge 1.36.63 (MIT, Copyright 2026 Andrew Serrao): earnings evidence first, network demand second, memory
fit as a hard limit, and a minimum dwell before moving again.

The ledger never switches a Mac that something else is choosing models for, and never one that serves more than one
model. It still shows its recommendation for such a Mac. See "When the ledger leaves a Mac alone" below.

## How the recommendation is chosen

1. Memory fit is a hard limit: the model must need no more than 75% of the Mac's memory, and the Mac must have the
   catalog's minimum memory for it.
2. When the Mac reports which models are on its disk, only those are recommended. A better-paid model that is not
   downloaded is named in `why`.
3. The model with the highest median earnings for the Mac's chip wins, if at least 3 Macs with that chip reported it.
4. Models within 10% of the top count as a tie. The model the Mac already serves wins a tie; otherwise the one with
   more requests queued per warm provider.
5. A move must gain at least 20% and at least $0.02 a day. A Mac that already serves the best model keeps every model
   it serves. A Mac that serves several models is taken to earn what its best-paid one does.

No recommendation is made (`recommended` is empty, `match` is null and `why` says so) when Darkbloom's numbers have
not loaded or are more than two hours old, or when the Mac's chip is not known. The chip comes from the Mac's status
post (`status.host.chip`); for a Mac with an older client it is read from the Mac's description in Settings
("M4 Max", "M5 Ultra").

Set `BLOOM_NETWORK_FEEDS=0` to stop the ledger fetching Darkbloom's numbers; there is then no advice.

## Where the data comes from

| Signal | Source | Refresh |
| --- | --- | --- |
| What each chip earns on each model (median $ per Mac-day; the per-chip figures cover `by_chip_window`, 24 hours) | `GET https://api.darkbloom.dev/v1/stats` → `model_earnings.models[].by_chip[]` | 15 min |
| Demand right now (queued, no free provider, providers warm) | `GET /v1/models/capacity` | 2 min |
| Model sizes and minimum memory | `GET /v1/models/catalog` → `total_size_bytes`, `min_ram_gb` | 6 h |
| Busy share | `power_minutes` (`tokens_delta`, `sandbox_jobs`) | as shipped |
| Chip, memory, models on disk and the memory each needs, control state | the Mac's status post (`status.host.chip`, `status.memory`, `status.local_models`, `status.control`) | 1 min |

A fetch that fails does not count as a fetch. The last good copy stays in use with its own time, the error is recorded,
and the feed is tried again after 10 minutes (sooner for a feed that refreshes more often), not a whole period later.

The Mac keeps the answer of `darkbloom models list` for 6 hours, so a normal status post does not wait for that
command. It asks again after 15 minutes when the list came back empty or lacks a model the Mac serves, and always
right before a switch. One post carries at most 32 models, the ones the Mac serves first, with ids of at most 80
characters (a longer id is left out, not cut). The client keeps the whole post under 12,000 bytes; the ledger refuses a
post over 16,384 bytes with 413 and accepts the next one that fits.

Not built yet: this Mac's own earnings per model (`basis` is always `network`), the `use` fields `earned_micro_per_day`,
`tokens_per_h`, `peer`, `vs_peer` and `vs_family`, and `families[].spread` and `note`. The page leaves those out when
they are missing.

## GET /v1/status/now additions

Each entry in `machines[]` keeps its existing fields (`machine_id`, `name`, `chip`, `received_at`, `age_s`, `stale`,
`status`, `today`) and gains `advice` and `use`. The top level gains `fleet`.

```json
{
  "advice": {
    "current": ["qwen3.5-35b-a3b"],
    "recommended": ["gemma-4-26b-qat-4bit"],
    "match": false,
    "names": {"qwen3.5-35b-a3b": "Qwen 3.5 35B", "gemma-4-26b-qat-4bit": "Gemma 4 26B"},
    "why": "Gemma 4 26B pays M5 Ultra Macs a median $4.47 a day (108 Macs in the last 24 hours). Qwen 3.5 35B pays $0.16.",
    "gain_micro_per_day": 4310000,
    "basis": "network",
    "candidates": [
      {"model": "gemma-4-26b-qat-4bit", "micro_per_day": 4465440, "basis": "network", "fits": true, "on_disk": true},
      {"model": "qwen3.5-35b-a3b", "micro_per_day": 160000, "basis": "network", "fits": true, "on_disk": true}
    ],
    "control": "auto",
    "eta": {"state": "waiting", "text": "Switches once the current requests finish", "seconds": null}
  },
  "use": {
    "window_h": 24,
    "minutes": 1380,
    "busy_frac": 0.38,
    "sandbox_frac": 0.12,
    "sandbox_jobs_now": 1,
    "earned_micro_per_day": 3900000,
    "tokens_per_h": 410000,
    "peer": {"chip": "Apple M5 Ultra", "model": "gemma-4-26b-qat-4bit", "median_micro_per_day": 4465440, "machines": 108},
    "vs_peer": 0.87,
    "vs_family": 0.92
  }
}
```

- `advice.current` is what Darkbloom is serving now. `recommended` is what the ledger would serve. `match` is true
  when they are the same set.
- `advice.why` is one plain sentence. It is always present when `match` is false.
- `advice.basis`: `network` (only Darkbloom's public numbers). `this_mac` and `blend` are reserved.
- `advice.candidates[].fits` and `on_disk` are null when the Mac did not report its memory or its models.
- `advice.control`: `auto` (the ledger will correct it), `off` (advice only), or `unavailable` (the Mac has not opted
  in, or its client is too old).
- `advice.eta.state` is one of:
  - `ok`: current matches recommended. No ETA.
  - `off`: automatic switching is off for this Mac. `text` says how to turn it on.
  - `dwell`: waiting out the minimum time on the current model. `seconds` counts down.
  - `waiting`: waiting for the Mac to be idle (requests in flight, a model loading, the local queue holding the GPU).
  - `switching`: the Mac is loading the new model now. `seconds` is the expected time left.
  - `blocked`: cannot correct automatically (not on disk, does not fit, the last switch failed, or one of the reasons
    in "When the ledger leaves a Mac alone"). `text` says why.
  - `offline`: the Mac has not reported recently.
- `use.busy_frac` is the share of the window's reported minutes in which Darkbloom produced tokens.
  `sandbox_frac` is the same for Sandbox jobs. `sandbox_jobs_now` is the Mac's own current count, from the same post
  as everything else in the row, so the row never contradicts itself; it can be `null` (no reading), and when the Sandbox
  agent's reading is old it gives the sampler's jobs count instead. The view also has a top-level `sandbox_now`. `sandbox_now.fresh` is true when the Sandbox agent's
  own reading is at most 180 s old (its age when the Mac posted plus the age of the post); an older reading gives no
  jobs, slots or mode, and every page treats it as "not reporting".
- `GET /v1/now/sandbox` is the small version the pages poll every 5 s while visible: `{"at", "fresh_s": 180, "machines":
  [{"machine_id", "jobs", "fresh", "linux_used", "linux_total", "macos_used", "macos_total", "mode", "age_s"}]}`, one row
  per Mac, from the stored snapshots only. The Mac's client posts at least every 60 s and also when the Sandbox agent's
  `status.json` changes (launchd `WatchPaths`), so the figures are a few seconds old, not up to about 77 s.
- `use.vs_peer` is this Mac's earnings per day divided by the network median for its chip on its current model.
  `use.vs_family` is the same against the best Mac with the same chip in your own fleet (1.0 = the best one).
  Either is null when there is nothing to compare against.

```json
"fleet": {
  "network": {"ok": true, "as_of": 1796094259, "error": null},
  "families": [
    {"chip": "Apple M5 Ultra", "machines": ["studio-a", "studio-b"], "spread": 0.18,
     "note": "studio-b earned 18% less per day than studio-a this week on the same model."}
  ]
}
```

## POST /v1/fleet/control

Body `{"machine_id": "studio-a", "mode": "auto" | "off"}`. Writes are guarded like every other settings write.
Returns `{"ok": true, "mode": "auto", "advice": {"control": "auto"}}`. Off is the default for every Mac. `auto` is refused
with 409 for a Mac whose last status post does not say `control.enabled` (it was not installed with `--auto-switch`);
`off` is always accepted. An unknown machine is 404. The setting is stored in the `fleet_control` table.

## The Mac side

The status post reply carries the target when the ledger wants a change and the Mac is set to `auto`:

```json
{"ok": true, "target": {"id": "3f9c…", "models": ["gemma-4-26b-qat-4bit"], "why": "…", "need_gb": 20.1}}
```

The ledger sends it only while Darkbloom's numbers are fresh, the recommended model fits, and none of the reasons in
"When the ledger leaves a Mac alone" applies.

The Mac acts on it only when automatic switching was turned on at install time
(`install.sh --auto-switch`, which writes `control.json` next to the client). Before switching it checks:

- no request running or waiting, no model loading (from Darkbloom's own state file)
- the Mac serves at most one model
- Darkbloom's own autopilot is off or paused
- BloomGauge's Manager is known to be off
- the target model is on disk (from `darkbloom models list`) and fits in memory
- at least 30 minutes since the last switch (there is no daily cap)
- after a failed switch, a one-hour back-off

Building the status snapshot takes a while. So when every check passes, the Mac reads Darkbloom's state file,
BloomGauge's answer and `darkbloom models list` again and runs every check a second time, immediately before the
command. If it cannot look again, it does not switch.

It switches with `darkbloom switch --model …`, which applies the selection without a restart. It never runs
`darkbloom start`, never passes `--force`, and never edits `provider.toml`. `bloom-now.py --print` shows what would
happen and runs nothing. Each post reports `status.control`:

```json
"control": {"enabled": true, "state": "waiting", "waiting_for": "requests in flight",
            "target": ["gemma-4-26b-qat-4bit"], "last": {"at": "2026-11-30T21:04:00Z", "outcome": "switched",
            "models": ["qwen3.5-35b-a3b"], "seconds": 212}, "on_disk": ["gemma-4-26b-qat-4bit", "qwen3.5-35b-a3b"],
            "slots": 2}
```

## When the ledger leaves a Mac alone

The ledger sends no target, and the Mac refuses one, in three cases. The recommendation is still shown, and
`advice.eta.text` says which case applies.

- **The Mac serves more than one model.** `darkbloom switch` replaces every model a Mac serves, and the target is a
  single model, so a Mac serving two would be cut down to one. `waiting_for`: "serving more than one model".
- **Darkbloom's own autopilot is on.** It is on when it is enabled and not paused, by `provider.toml`
  (`backend.model_autopilot.enabled`, `backend.model_autopilot.paused`) or by the daemon's state file
  (`autopilot_state`); either one saying so is enough. Pause it on that Mac (`darkbloom autopilot pause`) or turn it
  off to let the ledger switch. `waiting_for`: "Darkbloom autopilot on".
- **BloomGauge's Manager is not known to be off.** The Mac always asks BloomGauge, over loopback on that Mac only,
  whether its Manager is set to pick the model. Only two answers count as off: BloomGauge says its automatic mode is
  `off`, or nothing is listening on BloomGauge's port. An answer of "on" stops the switch
  (`waiting_for`: "BloomGauge is choosing this Mac's model"), and so does anything else: an error page, no answer in
  time, a reply that cannot be read, a value the client does not know, or a client too old to ask
  ("BloomGauge did not say whether it is choosing").

Two programs never move the same Mac back and forth: choose one of them per Mac. A Mac whose client predates this
check gets no target until its client is updated (the hourly self-update does that).

## Shadow mode: what automatic switching would have done

Shadow mode is a dry run of automatic switching. It is on for every Mac, needs no opt-in and never switches anything:
it sends no `target`, writes nothing to `fleet_control` and never touches a Mac's `control.json`. It only reads the
status each Mac already posts. `BLOOM_SHADOW=0` turns it off.

On every status post the ledger replays one step of the real decision for that Mac, as if it had been choosing the
Mac's model since shadow started, and records:

- the time;
- the model the ledger would pick, and why (the median rate for the Mac's chip, whether it fits in memory, whether it
  is on the Mac's disk);
- the model the Mac is really serving (BloomGauge's choice, where BloomGauge runs);
- the model the ledger's dry run would be serving by now, and whether that differs from the one served.

The dry run uses the same code and the same limits as real switching: the tie band and minimum gain in "How the
recommendation is chosen" apply to the model the ledger would have the Mac on, and a simulated switch waits for the
Mac's next post, an idle Mac, a model that is on disk and fits, and 30 minutes since the last simulated switch. It
assumes what it cannot know: that you opted the Mac in and set it to `auto`, that BloomGauge's Manager is off, that a
switch never fails, and that the Mac is as busy as it really was.

The dry run also leaves a Mac alone where real switching would: while the Mac serves more than one model, or has
Darkbloom's own autopilot on. For that time the dry run's side is the model the Mac served, so the two sides agree, and
the record says why (`latest.blocked`: "serving more than one model" or "Darkbloom autopilot on"). When the reason
ends, the dry run chooses again from the model the Mac is on.

### The comparison

`GET /v1/fleet/shadow` returns, per Mac and in total, for the last 24 hours, the last 7 days and since shadow started
(`windows["24h" | "7d" | "all"]`):

| Field | Meaning |
| --- | --- |
| `hours`, `agree_pct` | Time compared, and the share of it when the dry run was on the model the Mac served |
| `rated_hours` | The part of `hours` the estimates cover: time when Darkbloom publishes a median for both sides' models on that chip |
| `actual_micro` | What the ledger recorded for paid inference jobs in that time. Per Mac it is matched, not reported (`actual_estimated`) |
| `served_est_micro` | Median-priced estimate (shown as "As served, median-priced"; not earnings): the models the Mac served, priced at Darkbloom's median for its chip |
| `ledger_est_micro` | Median-priced estimate ("Ledger's picks, median-priced"; not earnings): the models the dry run chose, priced the same way |
| `diff_micro`, `diff_pct` | `ledger_est_micro` minus `served_est_micro` |
| `ledger_switches`, `served_switches` | Switches the dry run made, and switches the Mac really made |
| `ledger_down_s`, `ledger_down_micro`, `served_down_s`, `served_down_micro` | The load time charged for those switches, already taken off the two estimates |
| `assumed_switches` | Switches charged the assumed load time because no measurement was available |

Each Mac also has `latest` (the newest record) and `recent` (the last few records, joined while the answer stays the
same). The home page shows the same numbers under "Shadow vs BloomGauge".

Both estimates use Darkbloom's public medians, the same numbers the recommendation uses, so they compare the choice of
model and not what your Macs really earn. A Mac that earns more than the median (often about three times) shows
estimates far below `actual_micro`. A Mac serving several models is priced as its best-paid one, the figure the real
decision weighs a move against. Read `diff_pct` as the size of the difference; `actual_micro` is the only figure that is
real money.

The home page also shows, per Mac and in total, "Real vs median": `actual_micro` divided by `served_est_micro` (n/a when
either is zero). "As served, scaled to real" and "Ledger's picks, scaled to real" are the two estimates multiplied by that
ratio, so they sit on the same scale as Inference earned. The ratio is computed in the page, not returned by the API. The
difference and its percentage stay unscaled, at median prices, as the basis of the comparison.

Switch downtime: a switch on either side is charged the time each newly loaded model takes to load, at the rate of the
set of models switched to. The time is the one Darkbloom measured on that Mac (the client reads `autopilot_state.load_history` from
`~/.darkbloom/daemon-state.json`, read only, and sends it as `load_s` with `status.local_models`). Where there is no
measurement the charge is an assumed 60 seconds. The ledger has no switch history of its own to measure from, and the
time Darkbloom's router takes to send requests to a newly loaded model is not counted.

Time when a Mac was not reporting, Darkbloom was not running or no model was served counts for neither side. While
Darkbloom's numbers are more than two hours old the dry run makes no switch, as real switching would not, and the
estimates use the last numbers that loaded.

The detail (records, 15-minute totals and switches) is kept for 8 days. Once an hour, on a Mac's status post, that
Mac's older rows are added to a running total per Mac (`shadow_total`) and then removed, so the tables stay small and
the figures since shadow started do not change. `keep_s` in the reply is that period in seconds.

## Turning it on

1. Update the ledger. Recommendations appear on the home page within a minute; nothing switches yet. Shadow mode
   starts on its own, so you can compare first and switch later.
2. On each Mac that should switch on its own, run the installer again with `--upgrade --auto-switch`.
3. If BloomGauge runs on that Mac, turn its Manager's automatic mode off there. If Darkbloom's own autopilot is on,
   pause it or turn it off (`darkbloom autopilot pause`).
4. On the home page, turn on "Automatic switching" for that Mac.

Before deploying an update: a Mac already set to "Automatic switching" (a `fleet_control` row with `mode = 'auto'`)
starts switching as soon as the ledger runs the new version. Check that list first and turn off any Mac that should
not switch yet.
