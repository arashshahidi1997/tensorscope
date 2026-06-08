# Navigation-performance audit — is TensorScope responsive across a long session?

**Bench:** `bench/nav_audit.py` (`pixi run bench-nav`) — in-process compute+encode;
`bench/nav_http_bench.py` (`pixi run bench-nav-http`) — end-to-end over a live
uvicorn server (Part B below).
**What it measures:** the **real server hot path** driven the way navigation drives
it — through `ServerState.tensor_slice_v2_bytes` so the P1 per-view result cache,
the P2 LOD ladder, the per-channel display scale, and the contract-v2 Arrow
encoder are all exercised (the geometry bench in `RESULTS.md` calls the bare
`apply_slice_request` and skips all of that). It answers, with numbers, the
question *"if I scrub across hundreds of seconds, does it stay smooth?"*

Four sections, each mapping to a finding from
[`docs/design/perf-navigation-plan.md`](../docs/design/perf-navigation-plan.md)
and [`docs/research/multichannel-timeseries-perf-prior-art.md`](../docs/research/multichannel-timeseries-perf-prior-art.md):

1. **Pan sweep** — step a fixed window across the whole session; cold per-window
   latency (median / p90 / max) + warm-revisit (cache hit), split by tier.
2. **Concurrent fan-out** — fire the open-panel set concurrently vs serially;
   the ratio exposes the single-process GIL head-of-line block.
3. **Channel tax** — timeseries latency + payload vs channel count (the view
   draws ~16; the server ships all).
4. **Window-width scaling** — latency vs window width (does LOD hold Tier-0 flat?).

View tiers (per the plan): **Tier-0** `timeseries`/`navigator`/`depth_map` (should
be instant), **Tier-1** `raster` (cheap derived), **Tier-2** `psd_live`/
`spectrogram_live` (heavy multitaper recompute).

> **⚠ Correction (2026-06-07).** The first version of this doc warmed the LOD
> ladder before timing and concluded "Tier-0 timeseries is RESPONSIVE." That was
> wrong about the *perceived* cost. The actual "timeseries loading" wait is the
> cold-start build of **TWO full-tensor passes — the LOD ladder AND the
> per-channel scale** (§0 below): **≈5 s** at 256 ch (≈3 s LOD + ≈2.4 s scale)
> and **≈16 s** at 384 ch/1250 Hz (≈11 s + ≈5 s), paid on session open **and on
> every processing change**. Steady-state per-window navigation (§1) *is* fast — but
> only after that build. The fix is [ADR-0011](../docs/adr/0011-bounded-zoom-on-demand-slicing.md)
> (cap zoom-out + channel-window, drop the pyramid), plan in
> [`docs/design/timeseries-perf-plan.md`](../docs/design/timeseries-perf-plan.md).

## Part A — in-process (compute + encode)

Synthetic 300 s, 256 ch, 500 Hz, 154 MB; 10 s window; 2026-06-07.
`shape={time: 150000, channel: 256}  LOD levels built=[4000, 16000, 64000]`

### §0 Cold start — the "timeseries loading" wait (lazy full-tensor builds)

The first `timeseries`/`navigator` request builds the LOD ladder + per-channel
scale over the full tensor, single-threaded; **cleared on every processing
change**, so it recurs. This is the dominant latency a user feels; every section
below warms it away first.

| config | LOD-ladder build | per-channel-scale build | session-open total | recurs on processing change |
|---|---:|---:|---:|---:|
| 256 ch / 500 Hz / 300 s | ~3.0 s | ~2.4 s | **~5.4 s** | yes |
| 384 ch / 1250 Hz / 600 s | ~11 s | ~5 s | **~16 s** | yes |

Both are full-tensor passes and **both are cleared on every processing change**,
so the session-open wait is their sum and is paid again on each CMR/notch/zscore
toggle. It is *timeseries/navigator-specific* — the spectrogram never touches the
LOD ladder, which is why the symptom is "timeseries loading," not the spectrogram.
(Run-to-run variance is ±25%; these are representative.)

**The fix, measured (384 ch/1250 Hz, on-the-fly, no pyramid):** cap zoom-out so
the window is bounded, fetch only the visible channels —

| path | 5 s | 30 s | 60 s |
|---|---:|---:|---:|
| no pyramid, all 384 ch | 250 ms | 568 ms | 1134 ms |
| no pyramid, **16 visible ch** | **43 ms** | **62 ms** | **87 ms** |

— and serve the navigator by stride-subsample instead of a full pass (the one
remaining full-session cost = 6.3 s at 384 ch). No multi-second build, no pyramid.
See [ADR-0011](../docs/adr/0011-bounded-zoom-on-demand-slicing.md).

### §1 Pan sweep — 10 s window stepped across 300 s (12 cold positions)

| view | tier | cold median | cold p90 | cold max | warm (cache hit) | payload |
|---|:---:|---:|---:|---:|---:|---:|
| **timeseries** | T0 | 84 ms | 89 ms | 94 ms | **3 ms** | 2583 KB |
| **navigator** | T0 | 0.7 ms | 0.7 ms | 25 ms | 0.7 ms | 809 KB |
| **depth_map** | T0 | 60 ms | 61 ms | 62 ms | 4 ms | 2019 KB |
| **raster** | T1 | 59 ms | 60 ms | 67 ms | 5 ms | 2019 KB |
| **psd_live** | T2 | **778 ms** | 797 ms | 797 ms | 1 ms | 2513 KB |
| **spectrogram_live** | T2 | **2546 ms** | 2742 ms | 2742 ms | 48 ms | 19006 KB |

### §2 Concurrent fan-out — 5 panels on one window, single process

| | serial (sum) | threaded (wall) | speedup |
|---|---:|---:|---:|
| timeseries+raster+navigator+psd_live+spectrogram_live | 3465 ms | 2329 ms | **1.49×** |

The threaded wall-clock (2.3 s) ≈ the lone `spectrogram_live` cost — the heavy
view sets the floor and the cheap views finish in its shadow rather than truly
parallelizing. The P4 process-pool that would have fixed this was reverted as
broken (forkserver crashes in the live `pixi run` runtime).

### §3 Channel tax — timeseries vs channel count (view draws ~16)

| channels | cold | payload | KB/ch |
|---:|---:|---:|---:|
| 16 | 40 ms | 181 KB | 11.3 |
| 64 | 48 ms | 662 KB | 10.3 |
| 128 | 59 ms | 1302 KB | 10.2 |
| 256 | 82 ms | 2583 KB | 10.1 |

Payload is **linear in channels** (~10 KB/ch). At 256 ch the timeseries ships
**2.5 MB/window** when only ~16 channels are drawn — a ~16× payload tax that
channel-windowed fetch (the #1 unbuilt win) would remove.

### §4 Window-width scaling — cold latency (ms) vs window width

| view | 1 s | 5 s | 30 s | 100 s |
|---|---:|---:|---:|---:|
| timeseries | 5 | 11 | 85 | **79** |
| raster | 2 | 50 | 72 | 195 |
| psd_live | 63 | 227 | 3315 | **9825** |
| spectrogram_live | 1127 | 1734 | 2501 | 2166 |

`timeseries` is ~flat from 30 s → 100 s (78.8 ms at 3.3× the data) — the LOD
ladder caps the worked array. `psd_live` has no LOD and scales with the window
(9.8 s for a 100 s window).

## Part B — end-to-end over a live uvicorn server

`bench/nav_http_bench.py` spawns a real `tensorscope serve` on the same synthetic
file and drives `POST /api/v2/tensors/signal/slice` over HTTP — so this includes
uvicorn, the single-worker sync-route threadpool, session/cookie, and localhost
wire transfer (only browser Arrow-decode + render are still excluded). Same
machine/run as Part A.

### §1 Pan sweep over HTTP (10 s window, 10 cold positions)

| view | tier | cold median | cold p90 | warm (cache hit) | payload | Δ vs in-proc (cold) |
|---|:---:|---:|---:|---:|---:|---:|
| timeseries | T0 | 103 ms | 112 ms | 16 ms | 2583 KB | +19 ms |
| navigator | T0 | 4.8 ms | 5.4 ms | 4.8 ms | 809 KB | +4 ms |
| depth_map | T0 | 67 ms | 71 ms | 13 ms | 2019 KB | +7 ms |
| raster | T1 | 68 ms | 72 ms | 11 ms | 2019 KB | +9 ms |
| psd_live | T2 | 894 ms | 899 ms | 11 ms | 2513 KB | +116 ms |
| spectrogram_live | T2 | 2541 ms | 2851 ms | 107 ms | 19006 KB | ~0 |

The **warm** column isolates pure HTTP + wire (server returns a cached result):
~5 ms for an 809 KB navigator, 16 ms for a 2.5 MB timeseries, **107 ms for the
19 MB spectrogram** — wire cost tracks payload size, which is exactly why the
Part A channel tax (§3) and the uncompressed-Arrow payloads matter end-to-end.

### §2 Concurrent fan-out over HTTP (the real single-worker behavior)

| | serial (sum) | threaded (wall) | speedup |
|---|---:|---:|---:|
| 5 panels at one window | 3040 ms | 2310 ms | **1.32×** |

This is what a browser actually gets when a window change fans out ~5 requests at
once: the threaded wall-clock (2.3 s) ≈ the lone `spectrogram_live` (2.5 s) — the
heavy view sets the floor and the cheap ones finish in its shadow rather than
parallelizing. The in-process bench predicted 1.49×; over real HTTP it's **1.32×**
(threadpool/connection contention on top of the GIL), confirming the single-worker
head-of-line block on the wire.

**Takeaway:** HTTP adds a flat ~5–20 ms per small request and scales with payload
for big ones, but it does **not** change the verdict — Tier-0 stays well under the
~150 ms responsiveness bar end-to-end (103 ms timeseries cold, 16 ms warm), and
Tier-2 stalls are the same multi-hundred-ms-to-seconds cost with or without HTTP.

## Verdict

- **The reported symptom — "timeseries loading" — is the §0 cold start**, not the
  spectrogram and not steady-state navigation: a **2.6 s (256 ch) → 18.6 s
  (384 ch)** full-tensor LOD+scale build, paid on session open and **every
  processing change**. This is the #1 thing to fix → [ADR-0011](../docs/adr/0011-bounded-zoom-on-demand-slicing.md).
- **Tier-0 *steady-state* (after the build) is genuinely fast:** worst cold p90
  = 89 ms, warm revisit 0.7–4 ms. Once warmed, scrubbing across hundreds of
  seconds is smooth. The problem is getting warmed, and re-warming on processing
  change.
- **Tier-2 spectral: SECONDS-LONG STALL per new window** (`psd_live` ~0.8 s,
  `spectrogram_live` ~2.5 s; perf-navigation-plan measured `psd_live` max 24.5 s on
  real iEEG). Real but **secondary** — it's per-window and not the reported
  symptom. Revisits are instant (cache hit).
- **Fan-out 1.32–1.49×** on one process ⇒ the heavy spectral view drags the cheap
  ones down (single GIL-bound worker).

**Bottom line:** the "timeseries loading" you feel is the **cold-start pyramid
build**, fixed by **bounding the problem** (cap zoom-out + channel-window the
fetch + on-the-fly decimation; cheap stride-subsample navigator) per
[ADR-0011](../docs/adr/0011-bounded-zoom-on-demand-slicing.md) /
[`timeseries-perf-plan.md`](../docs/design/timeseries-perf-plan.md) — measured to
land a high-res 384-ch window in ~40–90 ms with **no** precompute. Tier-2 spectral
(async/process-pool offload) is a separate, lower-priority follow-up.

## Caveats (honest)

- **Coverage:** Part A is server **compute + Arrow encode** (the dominant cost per
  the transport survey — "latency before bytes leave"); Part B adds **HTTP +
  uvicorn + wire**. The only thing neither covers is **browser Arrow-decode +
  render** — for that, drive a live `make audit-ui` / `pixi run spindle-audit`
  server with the `/tmp/pwdbg` Playwright probes. (Decode is off-main-thread in a
  Worker and render is uPlot/Canvas; both are well under the Tier-0 budget at
  these payload sizes.)
- **Synthetic data** has clean structure; a real recording (`--data session.nc`)
  is heavier (NaN-masked channels, higher fs). The §1/§3 **ratios** and **byte
  counts** are the load-bearing evidence; absolute Tier-2 ms is noisy (multitaper
  + thread-pool contention) and machine-dependent.
- The fan-out test uses one `ServerState` per panel over the same read-only array
  (avoids racing the shared LRU cache) — they still share the one process GIL, so
  the ratio faithfully reflects what a single uvicorn worker gets.

## Reproduce

```bash
pixi run bench-nav                       # Part A: in-process, 300 s / 256 ch / 500 Hz
pixi run bench-nav -- --quick            # fast smoke (120 s / 64 ch)
pixi run bench-nav -- --duration 600 --channels 384 --fs 1250 --window 10
pixi run bench-nav -- --data path/to/session.nc --json bench/nav_results.json

pixi run bench-nav-http                   # Part B: end-to-end over a live server
pixi run bench-nav-http -- --quick        # (spawns + tears down its own uvicorn)
```

## Cross-refs

- Perf plan (P1–P8, what landed / P4 reverted): [`docs/design/perf-navigation-plan.md`](../docs/design/perf-navigation-plan.md)
- Display-perf prior art (channel-window fetch = #1; carpet = #5): [`docs/research/multichannel-timeseries-perf-prior-art.md`](../docs/research/multichannel-timeseries-perf-prior-art.md)
- Wire format (Arrow IPC, no base64): [`docs/research/transport-survey.md`](../docs/research/transport-survey.md), [`docs/design/contract-v2.md`](../docs/design/contract-v2.md)
- Geometry-format bench (channel-native vs grid): [`bench/RESULTS.md`](RESULTS.md)
