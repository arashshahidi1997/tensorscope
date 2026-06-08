# Timeseries-loading performance plan (bounded-zoom, channel-windowed)

**Status:** proposed; diagnosis measured, implementation not started
**Created:** 2026-06-07
**Decision:** [ADR-0011](../adr/0011-bounded-zoom-on-demand-slicing.md)
**Evidence:** [`bench/nav_audit.py`](../../bench/nav_audit.py) (§0 cold-start),
[`bench/NAV_RESULTS.md`](../../bench/NAV_RESULTS.md)
**Supersedes:** the P2 LOD-ladder direction in [`perf-navigation-plan.md`](perf-navigation-plan.md)

## Why (the measured problem)

The "timeseries loading" wait is the **lazy, in-process, full-tensor build** of
the LOD ladder (`_get_lod_levels`) + per-channel scale (`_get_channel_scale`) on
the first `timeseries`/`navigator` request, **cleared on every processing
change**. Steady-state per-window navigation is already fine.

The cold start is **two separate full-tensor passes** — the LOD ladder build and
the per-channel display scale (`_get_channel_scale`) — both cleared on every
processing change:

| config | LOD build | scale build | session-open total | steady-state / window |
|---|---:|---:|---:|---:|
| 256 ch / 500 Hz / 300 s | ~3.0 s | ~2.4 s | **~5.4 s** | 81 ms |
| 384 ch / 1250 Hz / 600 s | ~11 s | ~5 s | **~16 s** | 195 ms |

It is *not* the spectrogram (Tier-2 is per-window and not the reported symptom),
and the decimation loop is already optimal (`state.py:1812`). The cost is the
**pyramid + scale build itself** — the pyramid exists to make wide zoom-out cheap,
and the scale to normalize amplitude; both touch the whole tensor.

## The idea (ADR-0011)

Bound the problem instead of precomputing for it:

- **Cap zoom-out** → the bounded window decimates on the fly, no pyramid needed.
- **Channel-window the fetch** → ship the ~16 visible channels, not 256–384.
- **Cheap navigator** → stride-subsample the one full-session pass (or a tiny
  ingest precompute), no ladder.

Measured target (384 ch/1250 Hz/600 s, on-the-fly, no pyramid, 16 visible ch):
**5 s = 43 ms, 30 s = 62 ms, 60 s = 87 ms** — and **no** cold-start build.

This keeps mne-qt-browser's on-the-fly min/max envelope (what we already do), but
**bounds** it (zoom cap) and **narrows** it (channel-window), and **drops** the
Neuroglancer/HiGlass-style pyramid we don't need because we don't have their zoom
range. (See [`docs/research/multichannel-timeseries-perf-prior-art.md`](../research/multichannel-timeseries-perf-prior-art.md) #1/#3.)

## Phases

Each phase is independently shippable and gated by `pixi run bench-nav`.

### Phase 1 — Channel-window the timeseries fetch (biggest per-window win)

The server already slices channels (`apply_slice_request` →
`sliced.isel(channel=request.channels)`, `state.py:1391`); the gap is the
frontend ships/asks for all channels and slices to 16 *after* decode
(`TimeseriesSliceView.tsx:444,472`).

- **DTO**: add `channel_range: [start, stop] | None` (or reuse `channels`) to
  `TensorSliceRequestDTO` ([`server/models.py`](../../src/tensorscope/server/models.py)).
- **Frontend**: lift the channel-viewport state (`firstChannel`, `N_VISIBLE`) out
  of [`TimeseriesSliceView.tsx`](../../frontend/src/components/views/TimeseriesSliceView.tsx)
  into the request built in
  [`useWorkspaceData.ts`](../../frontend/src/components/views/useWorkspaceData.ts#L142)
  / `makeDefaultSliceRequest("timeseries", …)`
  ([`queries.ts:604`](../../frontend/src/api/queries.ts#L604)) so the fetch asks
  only for the visible band (+ optional small context band — open question).
- **Server**: honour `channel_range` before decimation/scale so the on-the-fly
  envelope and the per-channel scale only touch visible channels.
- **Gate**: `bench-nav` §3 channel tax goes flat; high-res window drops to tens of
  ms (43 ms @ 5 s/16 ch measured). Add a bench knob for `channel_range`.

### Phase 2 — Cap zoom-out + drop the deep ladder + cheap navigator/scale

- **Cap zoom-out** (frontend): clamp window width to `W_max` in the
  duration/zoom setters
  ([`selectionStore.ts`](../../frontend/src/store/selectionStore.ts) `setDuration`
  / `setTimeWindow`; the `TimeScaleBar` presets). The navigator keeps full-session
  scope.
- **Drop the ladder** (server): remove/retire `_LOD_LEVELS` + `_get_lod_levels`
  for timeseries; the bounded-window request decimates on the fly (the existing
  `downsample_time_axis`). Net deletion in
  [`state.py`](../../src/tensorscope/server/state.py) (the P2 path).
- **Navigator** (server): serve its ~800-pt budget by **stride-subsample**
  (`data.isel(time=slice(None, None, stride))`) instead of a full min/max pass —
  near-instant, no full-tensor touch. (Keeps an honest "overview thumbnail"
  contract; min/max stays for the high-res view.)
- **Per-channel scale** (server): compute `_get_channel_scale` from a subsample
  (every *N*-th sample), not the full tensor.
- **Gate**: `bench-nav` §0 cold-start LOD build → near-zero; processing-change
  rebuild → near-zero. Verdict line "COLD START" → `fine`.

### Phase 3 (optional) — tiny ingest precompute for huge sessions

Only if the stride-subsample navigator isn't instant enough on very large
sessions: precompute **one** coarse navigator overview + per-channel stats once at
ingest, stored as a sidecar/attrs (NOT a pyramid). Keeps session-open instant
without the full Zarr-multiscale machinery.

### Follow-up — confirm the client cost (Playwright)

The in-process/HTTP bench can't see browser Arrow-decode + uPlot render. After
Phase 1, drive `make audit-ui` / `pixi run spindle-audit` with the `/tmp/pwdbg`
probes to confirm the channel-windowed high-res view paints fast end-to-end.

## Non-goals / rejected (see ADR-0011)

- Extensive Zarr multiscale pyramid + ingest + materialize-on-commit — overkill
  under bounded zoom; revisit only for full-fidelity whole-session overview or
  remote datasets.
- Vectorizing the decimation loop (measured ~3× slower, `state.py:1812`).

## Acceptance summary

| metric (384 ch/1250 Hz/600 s) | today | after |
|---|---:|---:|
| cold-start "timeseries loading" (LOD + scale) | ~16 s | < ~0.3 s |
| processing-change rebuild | ~16 s | < ~0.3 s |
| high-res window (visible ch) | n/a (ships all) | ~40–90 ms |
| steady-state per window | 195 ms | ~40–90 ms |
