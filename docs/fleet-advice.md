# Fleet advice: current vs recommended model, utilization, automatic switching

The ledger tells you, for each Mac, which Darkbloom model it is serving now, which model it should be serving, why,
and how long until it is corrected. It also shows how busy each Mac is, so Macs with the same chip can be compared.
Automatic switching is optional, off by default, and has to be turned on in two places: on the Mac (installer flag)
and in the ledger (per Mac).

The ledger does not need BloomGauge. It reads Darkbloom's public network feeds itself. The recommendation approach
follows BloomGauge 1.36.63 (MIT, Copyright 2026 Andrew Serrao): earnings evidence first, network demand second, memory
fit as a hard limit, and a minimum dwell before moving again.

## Where the data comes from

| Signal | Source | Refresh |
| --- | --- | --- |
| What each chip earns on each model (median $ per Mac-day, 7 days) | `GET https://api.darkbloom.dev/v1/stats` → `model_earnings.models[].by_chip[]` | 15 min |
| Demand right now (queued, no free provider, providers warm) | `GET /v1/models/capacity` | 1 min |
| Model sizes and minimum memory | `GET /v1/models/catalog` → `total_size_bytes`, `min_ram_gb` | 6 h |
| What this Mac earned on each model | the ledger's `earnings` table (`model`, `source_machine`) | live |
| Which model each Mac had loaded, minute by minute | `now_history`, written from each Mac's status post | 1 min |
| Busy share | `power_minutes` (`tokens_delta`, `sandbox_jobs`) | as shipped |
| Models on disk, memory, control state | the Mac's status post (`status.control`, `status.host`) | 1 min |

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
    "why": "Gemma 4 26B pays M5 Ultra Macs a median $4.47 a day (108 Macs this week). Qwen 3.5 35B pays $0.16.",
    "gain_micro_per_day": 4310000,
    "basis": "network",
    "candidates": [
      {"model": "gemma-4-26b-qat-4bit", "micro_per_day": 4465440, "basis": "network", "fits": true, "on_disk": true},
      {"model": "qwen3.5-35b-a3b", "micro_per_day": 160000, "basis": "blend", "fits": true, "on_disk": true}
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
- `advice.basis`: `network` (only Darkbloom's public numbers), `this_mac` (this Mac's own earnings), or `blend`.
- `advice.control`: `auto` (the ledger will correct it), `off` (advice only), or `unavailable` (the Mac has not opted
  in, or its client is too old).
- `advice.eta.state` is one of:
  - `ok`: current matches recommended. No ETA.
  - `off`: automatic switching is off for this Mac. `text` says how to turn it on.
  - `dwell`: waiting out the minimum time on the current model. `seconds` counts down.
  - `waiting`: waiting for the Mac to be idle (requests in flight, a model loading, the local queue holding the GPU).
  - `switching`: the Mac is loading the new model now. `seconds` is the expected time left.
  - `blocked`: cannot correct automatically (not on disk, does not fit, the last switch failed). `text` says why.
  - `offline`: the Mac has not reported recently.
- `use.busy_frac` is the share of the window's reported minutes in which Darkbloom produced tokens.
  `sandbox_frac` is the same for Sandbox jobs. `sandbox_jobs_now` is the Mac's own current count, from the same post
  as everything else in the row, so the row never contradicts itself.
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
{"ok": true, "target": {"id": "3f9c…", "models": ["gemma-4-26b-qat-4bit"], "why": "…"}}
```

The Mac acts on it only when automatic switching was turned on at install time
(`install.sh --auto-switch`, which writes `control.json` next to the client). Before switching it checks, from
Darkbloom's own state file:

- no request running or waiting, no model loading, no add-on hold
- the target model is on disk and fits in memory next to what stays loaded
- at least 30 minutes since the last switch, and no more than 6 switches a day
- a configured "defer" lock (for example a local job queue that borrows the GPU) is not held
- after a failed switch, a one-hour back-off

It switches with `darkbloom switch --model …`, which applies the selection without a restart. It never runs
`darkbloom start`, never passes `--force`, and never edits `provider.toml`. Each post reports `status.control`:

```json
"control": {"enabled": true, "state": "waiting", "waiting_for": "requests in flight",
            "target": ["gemma-4-26b-qat-4bit"], "last": {"at": "2026-11-30T21:04:00Z", "outcome": "switched",
            "models": ["qwen3.5-35b-a3b"], "seconds": 212}, "on_disk": ["gemma-4-26b-qat-4bit", "qwen3.5-35b-a3b"],
            "slots": 2}
```
