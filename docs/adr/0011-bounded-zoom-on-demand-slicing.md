# ADR-0011: Bounded-Zoom On-Demand Slicing (drop the LOD pyramid)

## Title

Make timeseries navigation fast by **bounding the problem** — cap maximum
zoom-out, fetch only the visible channels, and decimate the bounded window on the
fly — instead of precomputing an extensive multi-resolution LOD pyramid.

## Status

**Proposed** — 2026-06-07. Diagnosis is measured (`bench/nav_audit.py` §0 +
inline probes); the decision is not yet implemented. Supersedes the LOD-ladder
portion of [ADR-0008](./0008-propagation-playback.md)/the perf-navigation-plan
P2 ladder if Accepted.

## Context

The perceived **"timeseries loading"** latency is *not* the spectrogram and *not*
steady-state per-window navigation. Measured against the real hot path
(`ServerState.tensor_slice_v2_bytes`):

- The first `timeseries`/`navigator` request lazily builds, **in-process over the
  full tensor**, the LOD ladder (`_get_lod_levels`, `_LOD_LEVELS = (4_000,
  16_000, 64_000)`) **and** the per-channel display scale (`_get_channel_scale`) —
  two **separate full-tensor passes**. Measured cold-start (LOD + scale): **~5.4 s**
  at 256 ch/500 Hz/300 s (≈3.0 s + ≈2.4 s); **~16 s** at 384 ch/1250 Hz/600 s
  (≈11 s + ≈5 s). Steady-state *after* the build is fine (81–195 ms/window).
- The ladder is **cleared on every processing change** (`set_processing` →
  `_lod_cache.clear()` / `_channel_scale_cache.clear()`), so the multi-second wait
  **recurs** on each CMR/notch/zscore toggle.
- The deep levels (esp. 64 k) exist only to make **wide, zoomed-out** windows
  cheap; building the 64 k level dominates the cost.
- The min/max envelope loop is **already optimal** for multichannel — a
  `reduceat`-vectorized rewrite is ~3× *slower* (`state.py:1812`, documented +
  `tests/test_downsample_vectorized.py`). So the build cost is *architectural*,
  not a loop to fix.

Two product constraints (owner, 2026-06-07): **(1)** the main trace need not show
the whole session at once — we can cap maximum zoom-out; **(2)** what matters is
the **high-resolution** view, not a full-session overview at full fidelity.

**Domain rationale — the cap is a spec, not a compromise.** TensorScope exists to
observe oscillatory events whose timescales are inherently bounded; the useful
window is set by the phenomenon, and the fine end sets the *resolution* (ripples
need full-rate to show cycles):

| phenomenon | band | event / period | useful window | resolution |
|---|---|---|---|---|
| Ripples | 100–250 Hz | ~50–100 ms | 0.1–1 s (zoom in) | **full-rate** |
| Gamma bursts | 30–100 Hz | brief | 0.2–2 s | near full-rate |
| Spindles | 11–16 Hz | 0.5–2 s | 1–5 s | moderate |
| Slow / delta | 0.5–4 Hz | 0.25–2 s | 2–10 s | low |
| Infraslow | 0.01–0.1 Hz | 10–100 s | 30–~120 s | low (envelope) |

Everything fits in **~60 s**; only the bottom edge of infraslow (≲0.02 Hz) wants
more. Macro structure above that (NREM/REM cycles, whole-night staging) is the
**navigator + hypnogram's** job, not the trace. So `W_max ≈ 60 s` is a domain
requirement, and "bounded window" means *full-rate when zoomed in, light
on-the-fly envelope at 60 s* — not low resolution.

Measured consequences of those constraints (`bench/nav_audit.py` inline, 384 ch/
1250 Hz/600 s):

| path | 5 s win | 30 s win | 60 s win |
|---|---:|---:|---:|
| on-the-fly, **no pyramid**, all 384 ch | 250 ms | 568 ms | 1134 ms |
| on-the-fly, **no pyramid**, **16 visible ch** | **43 ms** | **62 ms** | **87 ms** |

The only residual full-session cost is the **navigator** overview (one coarse
pass = 6.3 s on the 384-ch tensor) — because it alone must touch every sample.

## Decision

1. **Cap maximum zoom-out** of the main timeseries to a bounded window `W_max` —
   **default 60 s** (covers every target oscillation incl. most infraslow),
   **configurable up to ~2–5 min** for the slowest infraslow. The **navigator +
   hypnogram** stay the whole-session orientation/jump surface; the trace owns the
   bounded-timescale view. Even at the 5-min ceiling, channel-windowed on-the-fly
   stays cheap — no pyramid needed.
2. **Channel-window the timeseries fetch** — send only the visible channel range
   (the view draws `N_VISIBLE = 16`). The server already supports
   `sliced.isel(channel=…)` (`state.py:1391`); add a `channel_range` to the
   request DTO and plumb the channel viewport into it.
3. **Decimate the bounded window on the fly** per request (the existing min/max
   envelope). **Drop the precomputed multi-level LOD ladder** for timeseries —
   it's unnecessary once the window is bounded and the channels are windowed.
4. **Make the navigator cheap without a pyramid**: stride-subsample to its ~800-pt
   budget (read every *N*-th sample) instead of min/max-enveloping all samples;
   *or* precompute the single coarse overview once at ingest (a tiny array, not a
   pyramid).
5. **Compute the per-channel display scale from a subsample** (or fold it into the
   navigator pass), not a full-tensor pass.

## Consequences

- **+** Eliminates the 2.6–18 s cold-start wait and its recurrence on every
  processing change — the actual reported symptom.
- **+** High-res window (visible channels) renders in **tens of ms**, bounded so
  it never degrades with session length.
- **+** Far simpler than a Zarr multiscale pyramid + ingest pipeline: mostly
  *deletions* in `state.py` + a `channel_range` param + a cheap navigator path.
- **~** Capping zoom-out is **not really a constraint** — it matches the target
  phenomena (≤60 s) and the field's own tools (phy, NeuroScope2, mne-qt-browser
  all navigate bounded windows). The trace owns the bounded view; the navigator +
  hypnogram own macro structure. Only the slowest infraslow touches the
  configurable ceiling.
- **−** A stride-subsampled navigator *thumbnail* can miss sub-stride spikes in
  the **overview** (acceptable for orientation; the high-res view stays faithful
  via min/max).
- **−** Browser-side decode/render of the visible channels still applies;
  channel-window shrinks it too, but the end-to-end client cost is **unmeasured**
  (needs the Playwright `/tmp/pwdbg` path).

## Alternatives rejected

- **Extensive multiscale LOD pyramid baked into a Zarr native format + ingest
  precompute + materialize-on-commit** (the earlier proposal in this thread).
  Overkill once zoom-out is bounded. Revisit *only* if a full-fidelity
  whole-session overview at any zoom, or remote/cloud datasets, become goals.
  Keep as a documented future option, not now.
- **Vectorize the decimation loop** — already measured ~3× slower for multichannel
  (`state.py:1812`).
- **Persist the LOD cache to disk** — helps the recurrence but not the first
  build, and keeps the pyramid machinery we're trying to delete.

## Prior art (this is how the field's tools already work)

The bounded-window, slice-on-demand model is not novel — it's how the mature ephys
trace viewers operate; TensorScope is the outlier for having built a multi-level
pyramid at all:

- **phy** — reads `get_traces(interval)` per bounded interval, full-rate, **no
  pyramid, no precompute** (relies on the window being short). This decision is
  essentially "be phy," plus light coarse-end decimation + channel-windowing, with
  the data resident server-side (so the slice is cheaper than phy's per-move disk
  read).
- **mne-qt-browser** — bounded/paginated window, on-the-fly min/max envelope, whole
  signal in RAM. Same slice-on-demand shape.
- **NeuroScope2** — also bounds the window, but gets its cheap data from a
  **precomputed downsampled file** (`.eeg`/`.lfp`) it memmaps. We *decline* that
  precompute because (a) TensorScope's input is already at LFP/analysis rate (the
  `.eeg` equivalent) and (b) bounded + channel-windowed makes on-the-fly decimation
  cheap enough that a precomputed LOD file buys nothing.

## Open questions (gate Accepted)

- `W_max` **default = 60 s, configurable up to ~2–5 min** (resolved by the domain
  table above); remaining sub-question is only whether the ceiling is per-dataset
  vs global.
- Navigator: live **stride-subsample** (zero format change) vs **tiny ingest
  precompute** (instant on huge sessions, needs an ingest/sidecar).
- Does channel-window need a small **context band** (a few neighbours beyond the
  visible 16) for smooth scroll, or strictly the visible set?

## Related docs

- Bench + evidence: [`bench/nav_audit.py`](../../bench/nav_audit.py) (§0
  cold-start), [`bench/NAV_RESULTS.md`](../../bench/NAV_RESULTS.md)
- Implementation plan: [`docs/design/timeseries-perf-plan.md`](../design/timeseries-perf-plan.md)
- The ladder this would drop: [`docs/design/perf-navigation-plan.md`](../design/perf-navigation-plan.md) (P2)
- Prior art: [`docs/research/multichannel-timeseries-perf-prior-art.md`](../research/multichannel-timeseries-perf-prior-art.md) (#1 channel-window, #3 the loop), [`docs/research/transport-survey.md`](../research/transport-survey.md)
- [ADR-0010](./0010-channel-native-canonical-geometry.md) — channel-window aligns with channel-native geometry.
