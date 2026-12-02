# Fleet advice: current vs recommended model, utilization, automatic switching

The ledger tells you, for each Mac, which Darkbloom model it is serving now, which model it should be serving, why,
and how long until it is corrected. It also shows how busy each Mac is, so Macs with the same chip can be compared.
Automatic switching is optional, off by default, and has to be turned on in two places: on the Mac (installer flag)
and in the ledger (per Mac).

The ledger does not need BloomGauge. It reads Darkbloom's public network feeds itself. The recommendation approach
follows BloomGauge 1.36.63 (MIT, Copyright 2026 Andrew Serrao): earnings evidence first, network demand second, memory
fit as a hard limit, and a minimum dwell before moving again.

If BloomGauge is running on a Mac, the ledger asks it one thing, on that Mac only: whether its Manager is set to pick
the model. While it is (or while BloomGauge does not answer), the ledger still shows its recommendation but never
switches that Mac, so two programs never move the same Mac back and forth. Choose one of them per Mac.

## How the recommendation is chosen

1. Memory fit is a hard limit: the model must need no more than 75% of the Mac's memory, and the Mac must have the
   catalog's minimum memory for it.
2. When the Mac reports which models are on its disk, only those are recommended. A better-paid model that is not
   downloaded is named in `why`.
3. The model with the highest median earnings for the Mac's chip wins, if at least 3 Macs with that chip reported it.
4. Models within 10% of the top count as a tie. The model the Mac already serves wins a tie; otherwise the one with
   more requests queued per warm provider.
5. A move must gain at least 20% and at least $0.02 a day. A Mac that already serves the best model keeps every model
   it serves.

No recommendation is made (`recommended` is empty, `match` is null and `why` says so) when Darkbloom's numbers have
not loaded or are more than two hours old, or when the Mac's chip is not known. The chip comes from the Mac's status
post (`status.host.chip`); for a Mac with an older client it is read from the Mac's description in Settings
("M4 Max", "M5 Ultra").

Set `BLOOM_NETWORK_FEEDS=0` to stop the ledger fetching Darkbloom's numbers; there is then no advice.

## Where the data comes from

| Signal | Source | Refresh |
| --- | --- | --- |
| What each chip earns on each model (median $ per Mac-day, 7 days) | `GET https://api.darkbloom.dev/v1/stats` → `model_earnings.models[].by_chip[]` | 15 min |
| Demand right now (queued, no free provider, providers warm) | `GET /v1/models/capacity` | 1 min |
| Model sizes and minimum memory | `GET /v1/models/catalog` → `total_size_bytes`, `min_ram_gb` | 6 h |
| Busy share | `power_minutes` (`tokens_delta`, `sandbox_jobs`) | as shipped |
| Chip, memory, models on disk and the memory each needs, control state | the Mac's status post (`status.host.chip`, `status.memory`, `status.local_models`, `status.control`) | 1 min |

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
    "why": "Gemma 4 26B pays M5 Ultra Macs a median $4.47 a day (108 Macs this week). Qwen 3.5 35B pays $0.16.",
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
{"ok": true, "target": {"id": "3f9c…", "models": ["gemma-4-26b-qat-4bit"], "why": "…", "need_gb": 20.1}}
```

The ledger sends it only while Darkbloom's numbers are fresh, the recommended model fits, and BloomGauge's Manager is
not choosing that Mac's model.

The Mac acts on it only when automatic switching was turned on at install time
(`install.sh --auto-switch`, which writes `control.json` next to the client). Before switching it checks, from
Darkbloom's own state file:

- no request running or waiting, no model loading
- BloomGauge, if it is running, says its Manager is not choosing the model
- the target model is on disk (from `darkbloom models list`) and fits in memory
- at least 30 minutes since the last switch (there is no daily cap)
- after a failed switch, a one-hour back-off

It switches with `darkbloom switch --model …`, which applies the selection without a restart. It never runs
`darkbloom start`, never passes `--force`, and never edits `provider.toml`. Each post reports `status.control`:

```json
"control": {"enabled": true, "state": "waiting", "waiting_for": "requests in flight",
            "target": ["gemma-4-26b-qat-4bit"], "last": {"at": "2026-11-30T21:04:00Z", "outcome": "switched",
            "models": ["qwen3.5-35b-a3b"], "seconds": 212}, "on_disk": ["gemma-4-26b-qat-4bit", "qwen3.5-35b-a3b"],
            "slots": 2}
```

## Turning it on

1. Update the ledger. Recommendations appear on the home page within a minute; nothing switches yet.
2. On each Mac that should switch on its own, run the installer again with `--upgrade --auto-switch`.
3. If BloomGauge runs on that Mac, turn its Manager's automatic mode off there.
4. On the home page, turn on "Automatic switching" for that Mac.
