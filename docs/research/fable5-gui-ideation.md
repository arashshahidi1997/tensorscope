# Fable-5 Pass B — Live Feature Exploration & GUI Ideation

**Date:** 2026-09-16 · Companion to [fable5-design-audit.md](fable5-design-audit.md) (Pass A).
**Method:** the app was RUN, not read — headless chromium (`/tmp/pwdbg/passb*.mjs` via the repo's node 22) against `http://127.0.0.1:5173` (Vite, live src), backend on `:8000` serving REAL sub-01/ses-04 data via a throwaway launcher (below). Every "works/broken" claim cites a screenshot in `assets/` or a request log captured in-page. Headless caveat: scroll *feel* and animation smoothness are flagged "needs human confirm" where applicable, not asserted.

## Session under test

Launcher: `pixecog/code/scratch/tensorscope_paired_probes_THROWAWAY.py` (DO NOT COMMIT; left running on `:8000` in pair mode). It uses pixecog's validated `find_lfp` + `ttl_offset_s` (path resolution + TTL alignment) and serves:

| tensor | shape | clock | slab |
|---|---|---|---|
| `ecog` | (750001, 16, 16) @1250 Hz | session (TTL-anchored) | t = [1000, 1600] s |
| `neuropixels` | (1500001, 212)+depth @2500 Hz | **local** (= session + 27.84 s) | t = [1027.84, 1627.84] s |

`ttl_offset_s("01","04") = 27.8400 s`; stamped as `time_offset_s = −27.84` on the NPX tensor via `prepare_linear_probe` (sign per `manifest_assemble/assemble_events.py`: npx shifted t = t_raw − offset). The NPX time coord was deliberately NOT pre-shifted, to observe whether TensorScope consumes the attr. Events: 4 real manifest streams (ripple_npx_hpc_global_pool, spindle_ieeg_cortex, slowwave_ieeg_cortex, spindle_npx_cortex) — session clock.

Env caveats hit on the way (worth recording):
- `utils.io.load_lfp` is **unusable from tensorscope's env**: it passes `units=` to `cogpy` readers, but the env pins ecogpy v0.2.0 whose `from_file()` lacks that kwarg — and no pixecog env has FastAPI. Traces are therefore served in raw counts (display is per-channel scaled, so views are unaffected; cross-modal µV comparison would not be).
- The first (non-pair) server instance **died silently mid-probing** after several browser sessions. Each new session deep-copies ~2 GB of eager tensors + rebuilds LOD per session; exact kill cause unconfirmed (no traceback), but pair mode (one shared session) eliminated it. Multi-tab usage on eager multi-GB sessions is fragile — consistent with Pass-A F11.

---

## PART 1 — What actually works vs. what the code claims

| # | Feature | Code/docs claim | **Driven result** | Evidence |
|---|---|---|---|---|
| 0 | First contact | — | App opens at t=0, window [0,1] s — **outside the data** ([1000,1600]): Spatial Map shows ERROR badge, all views spin on an empty window; no init-from-data-bounds | [passB-00](assets/passB-00-baseline-first.png) |
| 1a | Cold load | P1–P3 landed; ADR-0011 diagnosis 2.6–18 s | Nav strip (first timeseries payload) after **24.5 s**; window change then settled in **23 s** (all panels). Warm (pair-shared session) loads are seconds | probe log `NAV_STRIP_AFTER_S 24.5` |
| 1b | Windowed nav (mouse/inputs) | Time/Window inputs, duration presets, navigator | **Works**: inputs commit on Enter, presets 10 ms–5 m, navigator strip + full-extent trace render | [passB-01](assets/passB-01-window1080.png) |
| 1c | Keyboard nav | Arrows = cursor nudge by sample ([App.tsx:272-283](../../frontend/src/App.tsx)) | **Neuroscope-fluid it is not**: 5× ArrowRight moved the cursor **4 ms**; Shift identical (5 samples); **no key pans the window at all** (PageDown/d/f/ArrowDown no-ops); `]` produced no visible channel change in our run | probe `CURSOR t0->t1->t2` |
| 1d | Trace fidelity at zoom | LOD only when full-rate "dwarfs the budget" (state.py:585-595) | **Broken in practice**: at a 10 s window the client fetched a **192 s LOD tile [1184,1376] at max_points=1536 ≈ 8 samples/s** — a 12 Hz spindle is unrenderable; at 2 s the trace was ~20 dots/channel. Full rate only arrives via event-inspect (`downsample:none`) | `timeseries:minmax:mp1536:[1184,1376]` ; [passB-02](assets/passB-02-ripple-tf.png) trace row |
| 1e | Min/max envelope | Server emits min/max pairs (state.py:2055) | Pairs are drawn as a **dot-markered zigzag line**, not a filled band — bursts read as noise, not envelope (Pass-A F6 confirmed live) | [passB-01](assets/passB-01-window1080.png) |
| 2 | Ripple-band TF (100–250 Hz) | A1 shipped; "ripples viewable with fast mtm" | **Plumbing works**: sidebar F<sub>min</sub>/F<sub>max</sub> → `spectrogram_live(f100-250)` on the **neuropixels** tensor → 200 OK, axis re-ranges, canvas paints. **But**: (i) 2 s × 212 ch = **7.55 s** compute (sync, GIL); (ii) raising F<sub>min</sub> before F<sub>max</sub> fires a transient `fmin>fmax` request → **422** + error badge (per-field commits, no atomic apply); (iii) effective window stayed **1.0 s** despite Window(s)=0.25 shown in the sidebar — a 60 ms ripple is smeared invisible. Viewable ≠ usable without a profile | [passB-02](assets/passB-02-ripple-tf.png); `SPEC_NETS …:7554ms:200`, `…f100-30…:422` |
| 3a | Event review list | EventTable + j/k + property filters | **Dead on arrival by default**: list is window- AND channel-scoped — server filters by selection AP/ML ([events.py:139-142](../../src/tensorscope/server/routers/events.py)); default cell (0,0) → `?ap=0&ml=0` returns **[]** while the same window unfiltered returns **171 spindles**. All of Next/Prev/Inspect/,/. are silently inert; panel says "No events in current window" with no jump-to-events affordance | curl pair `[] vs 171`; [passB-03a](assets/passB-03a-events-tab.png) |
| 3b | Inspect-event v1 | Unverified render (handoff 2026-06-09) | **Works, and well** — once the hidden channel gate is passed (clicked the detecting cell AP=1/ML=10 on the spatial map): Inspect → `downsample:"none"`, mp60000, window reframed to 1.34 s in **816 ms**, full-res trace + event-span shading + "Focus: AP=1 ML=10" chip. `,`/`.` step only within the cell-scoped list (here: 1 event → nowhere to step) | [passB-03b](assets/passB-03b-inspected.png); `timeseries:none:mp60000:816ms` |
| 4 | Propagation playback | ADR-0008 movie default, live-verified 2026-06-03 | **Unreachable in the default layout**: the `propagation_frame` pill is active yet no panel renders (no slot in the default grid — silent no-op). In "Signal + Space" the panel + full controls appear (Player/Movie/Event/Strip/Tiled, viridis, ▶). Pressing ▶: frame checksum and t-overlay **unchanged over ~11 s** — stalled preload or broken playback; **needs human confirm** | probe `PROP_FRAMES` identical ×3; [passB-05a](assets/passB-05a-signal-space.png) |
| 5 | Probe lanes (ECoG+NPX) | Track C shipped + verified | **Renders end-to-end on real dual-probe data**: ECoG traces + spatial map / NPX depth-map (depth×time image) + NPX traces / both spectrograms, one shared cursor, per-panel tensor selects; settled ~24 s. **But the lanes are NOT time-aligned** — see below | [passB-05b](assets/passB-05b-probe-lanes.png) |
| 5b | Clock alignment | `time_offset_s` "stamped … for the slice path to consume later" ([assemble.py:48-49](../../src/tensorscope/io/assemble.py)) | **Data-dead, confirmed live**: grep shows `time_offset_s` exists ONLY in io/assemble.py — `apply_slice_request` never reads it. Both lanes display the identical session-time axis while the NPX tensor's samples there are physiology from **27.84 s earlier**; the (TTL-shifted) event streams disagree with the (unshifted) NPX trace by the same amount. The display *looks* aligned and is silently wrong — worst failure mode for ambition D | launcher log `time_offset_s=-27.84`; [passB-05b](assets/passB-05b-probe-lanes.png) equal axes |
| 6 | App health under drive | Invariant 4: hot paths out of React | Persistent **"Maximum update depth exceeded" loop in `SpatialMapSliceView`** (component stack captured) on every run; pair-mode SSE echo once left **cursor 1479.6 outside window [1269.8, 1329.8]** (Pass-A F1's dual-ownership, live); PSD Spatial renders near-black with one saturated pixel (outlier-dominated color scale) | probe `MAXDEPTH` stack; [passB-03a](assets/passB-03a-events-tab.png) |

---

## PART 3 — High-value GUI proposals (ranked)

Scoring = scientific payoff toward A/B/C/D × leverage ÷ effort. Everything below is grounded in a Part-1 row or a Pass-A finding; polish-for-polish was killed.

### 1. Time-aligned ECoG ⇄ NPX lanes: consume `time_offset_s` + a probe-sync control + a shared physical playhead — **the seed idea, developed fully**

- **Problem.** Probe lanes render (Part-1 #5) but are silently misaligned by 27.84 s on real data (Part-1 #5b): `prepare_linear_probe` stamps `time_offset_s` and its own docstring promises "for the slice path to consume later" (assemble.py:48-49), yet the attr appears nowhere in `server/`. Events (TTL-shifted) and the NPX trace (unshifted) contradict each other on screen. A coupling scientist would compute nonsense without any visual warning.
- **Interaction.** (a) Nothing — alignment is not a gesture; with the offset consumed, the existing shared cursor is simply *correct*: scrub either lane, both show the same physical instant. (b) A compact "⛓ sync" popover on each NPX-routed panel header (next to the existing tensor `<select>`): shows the active offset (`−27.84 s · from loader`), an editable nudge field (for sub-second refinement, e.g. from `utils.clock_align.ecog_npix_group_delay`), and a "probes locked" indicator in the topbar beside the pair badge. (c) The playhead in every lane renders a small `t=…s (session)` readout — one number, same in all lanes, so alignment is *provable* at a glance instead of assumed.
- **Plugs into.** Server: the time-window branch of `apply_slice_request` ([state.py:1140-1152](../../src/tensorscope/server/state.py)) — translate `time_range` session→local by the tensor's `time_offset_s` before `.sel`, re-stamp the returned time coord back to session (+offset), exactly the recipe already written in [neuropixels-multiprobe.md §Phase 2](../design/neuropixels-multiprobe.md); the attr is already stamped by [assemble.py:92](../../src/tensorscope/io/assemble.py). Client: panel-header chrome in `ViewPanel`/`WorkspaceMain` (the tensor select is already there), offset value surfaced via tensor meta. A `PUT /tensors/{name}/sync` for the nudge is already specced (Phase 2).
- **Effort/risk.** **M** (server leg is small and test-friendly: slice a synthetic offset tensor, assert coord round-trip; UI leg is chrome). Main risk: navigator/window clamps and event-window queries must use session time uniformly — audit every `time_range` consumer once (they all funnel through `_prepare_slice`).
- **Ambition/payoff.** **D** (and C, since cross-probe coupling is meaningless unaligned). This converts the flagship multi-probe feature from *demo-correct* to *scientifically correct* — highest payoff-per-line in the whole list, and it unblocks the neuropixels-multiprobe Phase-2 spec that has been "planned" since May.

### 2. NeuroScope2 keyboard transport: window paging, zoom keys, hold-to-glide

- **Problem.** Ambition A promises "fluid keyboard-driven windowed navigation"; the app has **zero** window-pan keys — arrows nudge the cursor 0.8 ms/press (Part-1 #1c: 5 presses = 4 ms), so traversing a 10 s window needs ~12,500 keypresses. All real paging is mouse-only (navigator drag / retyping Time).
- **Interaction.** NeuroScope2/phy-standard transport: `←/→` pan by ½ window (Shift = full window), `+/−` (or `w/s`) zoom 2× about the cursor (clamped to `MAX_WINDOW_S`), `Home/End` jump to recording bounds, `g` focus the Time input; key-repeat gives hold-to-glide. Cursor-sample-stepping moves to `Alt+arrows` (it is the *inspect* gesture, not the *travel* gesture).
- **Plugs into.** A sibling of [useTimeCursorShortcuts.ts](../../frontend/src/components/views/useTimeCursorShortcuts.ts) (same isTypingTarget guard) calling `selectionStore.setTimeWindow` (already clamps, [selectionStore.ts:95-107](../../frontend/src/store/selectionStore.ts)); the existing time-overscan buffer (`useTimeNavigation.overscanBuffer`) makes ±½-window pans render from cache with **zero refetch** — the perf work for glide is already done, only the keys are missing.
- **Effort/risk.** **S** (one hook + keymap doc). Risk: key collisions with the event-review map (j/k/y/n/m/u) — keep a single registry.
- **Ambition/payoff.** **A.** The single cheapest step toward "Neuroscope-class agility"; also the natural companion to idea 1 (paging both lanes in lock-step). *Glide smoothness needs human confirm on ThinLinc.*

### 3. Resolution honesty: full-rate guarantee at narrow windows, filled min/max band at wide ones, and a visible display-rate badge

- **Problem.** Two sides of one coin, both observed. (i) At a 10 s window the trace was fetched as a 192 s LOD tile at 1536 points → **~8 samples/s rendered**; at 2 s, ~20 dots/channel (Part-1 #1d) — spindles (11–16 Hz) and ripples are *invisible in the trace at exactly the windows the domain table in ADR-0011 prescribes for them*, unless the user discovers event-inspect. (ii) At wide windows the min/max pairs render as marker-cluttered zigzag, not an envelope (Part-1 #1e; Pass-A F6).
- **Interaction.** The user does nothing — the trace is simply trustworthy: below a px-per-sample threshold the view shows the filled min/max **band** (uPlot `bands` between a min-series and max-series, NeuroScope2 "Range" style); once `window×fs` fits the pixel budget it switches to true full-rate lines (markers off). A small badge in the trace header states the truth: `▁▂ envelope (LOD 64k)` / `— full rate`. Fixing (i) is a fetch-policy correction: the LOD-tile snap must never select a level coarser than the *visible* window's own budget (`makeDefaultSliceRequest`/tile-snap in [queries.ts:573ff](../../frontend/src/api/queries.ts)) — the server already serves full-rate windows up to `MAX_FULLRES_SAMPLES=60_000`.
- **Plugs into.** Server already emits per-bucket min/max pairs (`downsample_time_axis`, [state.py:2055-2156](../../src/tensorscope/server/state.py)) — no wire change; `TimeseriesSliceView` series-building (`components/views/TimeseriesSliceView.tsx`, where the decimated payload is currently mapped to plain lines); the existing "showing 16 of N channels" banner is the badge's home.
- **Effort/risk.** **M**. Risk: uPlot band styling across 16 stacked z-scored channels needs per-channel offset bands — prototype on the navigator (single channel) first.
- **Ambition/payoff.** **A + B.** This is the difference between "the viewer draws something" and "a burst *looks like* a burst at overview zoom" — the core NeuroScope2 property the whole longfile effort exists for.

### 4. Un-dead the event-review entry: channel-scope toggle, jump-to-nearest, and an honest empty state

- **Problem.** The review pipeline (list → j/k → inspect → y/n) starts **silently dead**: window+channel scoping with default cell (0,0) yields an empty list while 171 events sit in the window (Part-1 #3a, `[] vs 171` at the API); "No events in current window" offers no way out; nothing says *why* it's empty. Inspect itself is excellent once reachable (816 ms full-res, Part-1 #3b) — the front door is the problem.
- **Interaction.** (a) Scope control in the Events panel: `[All channels ▾ | @ AP1·ML10]` — **default All**; per-channel scoping becomes an explicit filter chip (and the spatial-map click sets it, as today). (b) When the windowed list is empty: "171 events outside this window → **Jump to nearest**" button (re-centers via the existing `recenterWindowOn`). (c) `,`/`.` fall back to nearest-event-outside-window instead of going inert.
- **Plugs into.** Server: `get_event_window` already treats ap/ml as optional ([events.py:128-142](../../src/tensorscope/server/routers/events.py)) — the client just stops sending them unless the filter chip is on (`api/client.ts` events call); `EventTableView` empty-state block (line ~353) and `useEventNavigation` for nearest-jump; counts for "N outside window" come from the stream meta already shown ("5914 total · 1.10–6485.55s").
- **Effort/risk.** **S**. Risk: "All channels" on 930k-row streams needs the existing `min_events`/pagination guard — the pooled streams (4.6k) are the review targets anyway.
- **Ambition/payoff.** **C.** Event review is the front door to every coupling question (co-occurrence starts as "show me spindles around this ripple"); today that door is locked by an invisible default.

### 5. One-click SO/Spindle/Ripple profiles with atomic, compute-honest parameter commits

- **Problem.** Ripple TF is *plumbed* but practically unusable by hand (Part-1 #2): the band lives behind a collapsed sidebar section; setting two fields fired a transient invalid request (422 + error badge); the effective mtm window silently stayed 1.0 s so the 212 Hz / z=20 ripple was invisible in a correct 100–250 Hz panel; and each field commit costs a 7.5 s recompute. The A2 profile values are already Tier-3-decided in [oscillation-coupling-plan.md](../design/oscillation-coupling-plan.md) (ripple: spec 80–300 Hz, ~0.6 s window).
- **Interaction.** Three toolbar buttons on the TF panel: `SO · Spindle · Ripple`. One click sets band preset + specFmin/Fmax/nperseg/window duration together and issues **one** request (batch the store commits; never emit fmin>fmax transients — validate the pair before fetch). The panel badge already reports effective win/overlap — keep it, it was honest when nothing else was.
- **Plugs into.** `appStore` spectrogram fields + setters ([appStore.ts:291-304](../../frontend/src/store/appStore.ts)), `BAND_PRESETS` (:190), duration presets in the nav strip; `ChartToolbar` for the buttons; A2's `OSC_PROFILES` spec is written — this is its minimal, mtm-only cut (wavelet stays Track B, per the Pass-A F4 sequencing note: ship profiles with an mtm fallback or reorder B first).
- **Effort/risk.** **S–M**. Risk: none structural; the 7.5 s/compute wall remains (Pass-A F8) — profiles reduce *recomputes*, not compute.
- **Ambition/payoff.** **B.** Turns "theoretically viewable" into "one click and the ripple is a blob at 212 Hz."

### 6. Start where the data is: bounds-aware session init

- **Problem.** First contact with a real (non-zero-origin) recording is an error screen: selection t=0 / window [0,1] s against data [1000,1600] → ERROR badge + empty spinners until the user finds the Time input (Part-1 #0). Every new collaborator/tab pays this.
- **Interaction.** On tensor activation with no persisted position: cursor ← data start, window ← min(10 s, extent), navigator box visible; Time input clamps to bounds with a tooltip instead of silently requesting a void.
- **Plugs into.** `initFromDTO` / `hasInitialized` in [selectionStore.ts:217-236](../../frontend/src/store/selectionStore.ts) (the init leg already exists — it just never consults tensor meta); tensor time bounds are in the meta the app already fetches.
- **Effort/risk.** **S**. Risk: interplay with URL-restore and pair-echo — initialize only when neither supplies a position.
- **Ambition/payoff.** **A** (first-contact usability on exactly the long files ambition A targets).

### 7. Stop the `SpatialMapSliceView` render loop (hygiene gate for everything above)

- **Problem.** A "Maximum update depth exceeded" setState loop in `SpatialMapSliceView` fires continuously (component stack captured in every probe; Part-1 #6) — a live Invariant-4 violation burning main-thread frames under all other views, plausibly contributing to the 20 s+ settles, and once co-occurring with the cursor-outside-window incoherence.
- **Interaction.** None — it's a fix, listed here because no GUI proposal above can be judged for smoothness while a background render loop is running.
- **Plugs into.** `SpatialMapSliceView.tsx` (stack points at its effect around line 29's component frame); likely a size/selection effect writing state it depends on. Add the missing dep-array or ref-gate; assert clean console in `/verify-ui`.
- **Effort/risk.** **S**; regression risk low with the existing store tests.
- **Ambition/payoff.** Cross-cutting; also the cheapest credibility win for the "hot paths out of React" invariant.

---

## Verification debts created by this pass

- Propagation ▶ playback did not visibly advance in ~11 s headless (Part-1 #4) — distinguish stalled-preload vs broken with a human eye or a longer probe; the mode/colormap controls themselves are present and correct.
- Scroll/glide *feel* (ideas 2, 3) needs a human on the real ThinLinc path (remote-rendering bottleneck per project memory).
- The paired-probe server is left running on `:8000` (pair mode) with Vite on `:5173`; relaunch recipe is in the launcher docstring. `kill: make kill-ui` + `pkill -f tensorscope_paired_probes`.
