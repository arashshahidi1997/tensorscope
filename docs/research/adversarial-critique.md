# Adversarial critique — `refactor/contract-v2-phase1` recent shipping

**Author:** outside reviewer (Claude Opus, adversarial role)
**Date:** 2026-05-16
**Scope:** seven commits 2b9e605..acc0e69 plus `docs/research/build-vs-buy-survey.md`
**Stance:** skeptical. The orchestrating Claude has been collaborative; this report is the counterweight.

---

## TL;DR

A lot of motion. Not a lot of shipped reviewer value.

- **`acc0e69` (Bokeh gestures + crosshair) is half-built scaffolding sold as a feature.** Box-select drag is a vocabulary entry with no handler. The hover inspector is in `Inspector` type and tests, but no UI surface and no painter. The cross-view crosshair is one-directional: heatmap publishes, timeseries only subscribes. That's three out of three claimed sub-features that are dead weight.
- **G4–G9 were six agent-spawned tasks executed in ~75 minutes.** Four of the six task notes admit tests weren't actually run. The commit (`dec0bc1`) is +12k LoC of mixed concerns — review workflow features stuffed in alongside contract-v2 wiring, channel masking, propagation movie, and audit fixes. Reading the diff to verify any one feature requires unraveling four others.
- **`writeFingerprint` + 2s auto-save** is a 30-line, FNV-hashed, content-addressed dirty-tracking system for a "v0 single-user only" feature. Reviewer hasn't asked for autosave. The dirty UI uses `Math.max(1, |local - disk|)` which is an admission that the system can't actually count unsaved diffs.
- **Contract-v2's 10–13× wire reduction is measured at the wire, not at the user.** The "Open before commit" section of `project_contract_v2_phase1.md` lists "canvas doesn't blank during cursor drag" as still-needing-validation. The user-perception evidence is "all four wired views produce visually identical output to v1" — same outcome, smaller bytes, no proof anyone noticed the drag got smoother.
- **G7 (anatomical labels) ships a reader, an API endpoint, an overlay painter, a region resolver, and zero data.** There is no `probe_layout.json` anywhere on disk — not in `data/demo/`, not in `data/demo2/`, not as a test fixture outside `tmp_path`. The acceptance criterion ("with the audit bundle + a hand-written probe-layout sidecar") presumes the reviewer fabricates the input. As shipped, this is a stub with tests.
- **G9 (parquet export + atomic write + path-traversal guard + auto-save loop) is yak shave.** A JSON download button would have met the brief (`validated_events.parquet`) for a single-user local-storage decision set with hundreds of rows. The atomic-write + parquet/CSV fallback + 403/405 path-traversal handling is system-engineering rigor at a scale the system doesn't have.

What I'd cut, redo, or abandon is at the bottom.

---

## 1. `acc0e69` — Bokeh-style gestures + crosshair: UX cosplay

### Claim vs. reality

The commit message says: "one active drag tool, one active scroll tool, zero-or-more inspectors. Mirrors the Bokeh interactivity contract."

What actually shipped:

| Vocabulary | Status |
|---|---|
| `drag: pan` | wired in `useChartTools` and `useHeatmapGestures` |
| `drag: box_zoom` | wired |
| `drag: box_select` | **dead** — no canvas binds it differently from `box_zoom`; `useChartTools.ts:33-35` openly comments "`box_select` falls through to 'zoom' until the timeseries view grows a selection-region overlay (follow-up)." `useHeatmapGestures.ts:7` mirrors this. The `s` keyboard shortcut (`useGestureShortcuts.ts:48-50`) flips a state nobody reads. |
| `scroll: wheel_zoom` / `off` | wired |
| `inspector: crosshair` | publishes from heatmap canvases only; subscribes everywhere. See "one-way crosshair" below. |
| `inspector: hover` | **fully dead** — exists only in `gestureStore.ts:18` (type), `gestureStore.test.ts:37-58` (tests). Grep for `"hover"` in `ChartToolbar.tsx`: zero matches. No UI surface, no tooltip painter, no consumer. |

So two out of five drag/scroll modes and one of two inspectors are vocabulary-only. The user clicks `box_select` in the toolbar (oh wait — they can't, the toolbar doesn't even render a `box_select` button; `ChartToolbar.tsx` only has the pan/box_zoom/wheel/crosshair/Y-mode/reset buttons). They press `s`. The state changes. Nothing visible happens. They've learned a key binding that does nothing.

### The one-way crosshair

`grep -rn "useHoverStore"` returns: `hoverStore.ts` defines it, `CrosshairOverlay.tsx` subscribes, `useHeatmapGestures.ts:285-300` publishes from canvas mousemove. **Nobody else publishes.**

`TimeseriesSliceView.tsx` does not import `useHoverStore` and does not push hover position from its uPlot `mousemove`. The commit message acknowledges this: "Dropped into Spectrogram + PSDHeatmap (publishers + subscribers) and Timeseries (subscriber-only for v1; uPlot mousemove publishing is a follow-up)."

The shipped behavior: hovering the spectrogram draws a crosshair on the timeseries. Hovering the timeseries draws nothing on the spectrogram. This is **half a feature** sold as cross-view linking. The crosshair line on the timeseries is also the **only** observable difference from before this commit, because:

- The Bokeh-style "single shared tool" reorganization is invisible to a user who already had pan/zoom on both views (they did — `useChartTools` and `useHeatmapGestures` existed).
- Replacing two independent toggles with one shared toggle is at best a quality-of-life nicety. At worst it's a regression: the user can no longer pan a heatmap while leaving timeseries on box_zoom. Was that a workflow anyone had? Was anyone asking?

### What the tests actually cover

`gestureStore.test.ts` has six tests, all pure store contract:
- `setDrag` replaces.
- `setScroll` replaces.
- `toggleInspector` stacks.
- `toggleInspector` is its own inverse.
- `setInspectorEnabled` idempotent.

Zero tests assert that setting `drag: box_select` does anything to a canvas. Zero tests assert that the `hover` inspector renders anything. Zero tests assert that hovering the timeseries publishes hover to the heatmap. The tests prove the Zustand store is a working Zustand store.

### Verdict on `acc0e69`

**UX cosplay.** The vocabulary is in place — but vocabulary you can't use is worse than not having it, because it teaches the user the wrong mental model. They press `s` and learn the app is broken. They look for the `box_select` button and don't find one. They hover the timeseries expecting the heatmap to highlight and it doesn't. Every promise the new toolbar makes is either incomplete or false.

This commit ships **value: a horizontal crosshair line on the timeseries while you hover the spectrogram.** That's it. Everything else is scaffolding. The honest commit would have been "feat: heatmap-hover crosshair on timeseries (one-way)" with ~80 lines of diff. Instead it's 459 +/- 18, a new global store, a persisted preference for the inspector list, and a key-shortcut hook for things that don't work.

The 1-line keybind tip in the toolbar `title` strings is the worst part — "Box zoom (b) — drag to zoom a region" trains the user to look for `s` to box-select, which does nothing. **Pull `s` out of the keymap until the canvas does something with it.** Better: remove `box_select` and `hover` from the type union until they exist.

---

## 2. G1–G9 cadence: throw-everything-at-the-wall confirmed

### The timeline

Task notes were created at 01:27 on 2026-05-12. Completion stamps:

| Task | Completed | Elapsed from creation |
|---|---|---:|
| G4 (event-average view) | 01:48:43 | ~21 min |
| G5 (detector overlay) | 02:03:38 | ~36 min |
| G6 (notes/tags) | 02:13:53 | ~46 min |
| G7 (anatomy labels) | 02:26:35 | ~59 min |
| G8 (PSD event lock) | 02:32:32 | ~65 min |
| G9 (validation export) | 02:43:52 | ~76 min |

**Six features in 76 minutes, executed by background agents.** Then bundled into one +12,242-line commit (`dec0bc1`) that also dragged in contract-v2 frontend wiring, channel masking, propagation movie, and audit fixes "with the prior-session in-flight work that's been accumulating."

### What the per-task agent notes admit

From the "Recent agent activity" log embedded in `CLAUDE.md`:

- G6: "the sandbox blocked every variant of `vitest`/`npm test` invocation."
- G6/G7 (test patches): "could not run tests in this session." Code "reviewed manually."
- G7: "the sandbox blocked `pixi run frontend-test` and `pixi run frontend-build` in this session, so the new tests and the typecheck are unverified by execution."
- G8: "sandbox blocked `pixi run frontend-test` / `pixi run pytest`." 
- G9: "sandbox blocks `pixi run pytest`" — "the new tests are written but unverified by execution."

That's **four of six features** where the agent wrote tests it never executed. The orchestrator landed them anyway. The test-patches sub-commit (`dec0bc1`) then fixes six bugs that surfaced when the tests *did* finally run on a machine that could execute pytest:

- tags lost on parquet round-trip (numpy.ndarray not matching `isinstance(x, (list, tuple))`)
- notes coming back as the literal string `"nan"`
- IEEE 754 float-comparison failure at exactly the window boundary
- jsdom's `canvas.getContext("2d") === null` crashing the fallback path (×2 — same bug shipped twice)
- 405 vs 400 because FastAPI routes %2F before the handler runs

These are exactly the bugs "I didn't run the tests" produces: type assumptions, off-by-epsilon errors, environment-dependent contracts. Five of six are trivial fixes. Their existence is the evidence that the test-writing was performative, not actually validating the implementation.

### Quality vs surface

Per-feature line counts in the commit:

- `EventAverageView.tsx`: 414 lines (G4)
- `coincidence.ts` + tests: 138 + 196 (G5)
- `AnnotationPopover.tsx` + tests: 148 + 149 (G6)
- `probeLayout.ts` + tests + Python loader + router: 85 + 65 + 101 + 23 (G7)
- `ExportDecisionsControls.tsx` + event_review router + tests: 231 + 294 + 240 (G9)

These are not throwaway. Each one is a real, well-structured file with a typed DTO and a paired test. The contention isn't quality of *individual* files. The contention is:

1. **They don't compose.** G5's coincidence overlay puts markers on the timeseries; G6's annotation popover lives in a new floating element; G7's region labels modify the channel-label strip; G8's PSD lock changes the slice request; G9's auto-save runs out-of-band. Each feature ships its own state slice. The integration story — "what is the reviewer's loop, and how do these features chain in it" — was never designed. You can verify this: there is no document at `docs/design/event-review-workflow.md` that explains how G3 + G5 + G6 + G7 + G8 + G9 combine into a coherent task flow. There are six separate per-feature design docs. The orchestrator outsourced *each feature* but didn't design *the whole*.

2. **They duplicate primitives.** `EventAverageView` (414 LoC) has its own canvas painter. `ChannelGridRenderer` has its own. `Hypnogram` has its own. `SpectrogramView` has its own. The audit's build-vs-buy survey notes this: "the canvas painters are NOT the cost center... ~1000 lines total." That's only true because each new view ships ~200 more lines. After G4 the count is closer to 1500. After G10 it'll be 1700. There's no shared 2D-canvas-with-colormap base class. Every agent that spawns a view writes the colormap blit from scratch.

3. **The commit was the problem, not just the features.** Bundling six review-workflow features with contract-v2-phase1 frontend wiring, channel masking, propagation movie, and "audit fixes" into one 102-file commit makes the diff unreviewable. You cannot bisect "did the contract-v2 worker decode regress timeseries fps" past this commit without unraveling six unrelated UX experiments. The orchestrator chose convenience over reviewability. This is a real cost when contract-v2 hits a perf regression in 3 weeks.

### Verdict on G1–G9

Not throw-everything-at-the-wall in the sense that the individual code is sloppy — it isn't. It is throw-everything-at-the-wall in the sense that:

- **There was no integration design.** Six parallel agents produced six islands.
- **The tests are paper.** Four of six task notes admit tests were not run before "done."
- **The commit was monolithic** to absorb prior-session debt that should have been committed separately.
- **The user value per hour of agent work** is far below what the line count suggests, because each feature requires a missing piece (G7 needs a sidecar file, G5 needs multiple detector streams the demo doesn't have, G4 needs enough detected events to average over, G9 needs persistence the audit shows isn't wanted as auto-save).

A thoughtful in-house build would have shipped G3 (keyboard event review, the actual workflow primitive) and stopped to use it for a week. Then prioritized from real friction. The 76-minute parallel-agent sprint replaced that with breadth-first speculation.

---

## 3. `writeFingerprint` + 2s auto-save (G9 follow-up)

### What it is

`fingerprintScope` (eventReviewStore.ts:101–136) is a 32-bit FNV-1a hash over `{event_id, status, notes, tags}` of all decisions in a `(tensor, stream)` scope, sorted by event id for order-independence, excluding `decidedAt`. Used by `ExportDecisionsControls.tsx` to render a "N unsaved" badge and gate a `setTimeout(2000)` auto-save.

### Why it's wrong

**Auto-save is a feature decision, not an implementation detail.** The G3 task doc says event review is keyboard-driven (`y/n/m/u`). The G9 task doc says the export is `validated_events.parquet`. The auto-save loop was the *agent's* idea, not the spec's. It's the kind of thing an agent volunteers because "saving is hard, let's solve dirty tracking." But:

- The reviewer pressing `y` 50 times in 30 seconds gets 1 POST after the burst ends. Fine.
- The reviewer pressing `y` once, leaving the room for an hour, has decision saved 2 seconds later. Fine.
- The reviewer making 10 corrections over 5 minutes triggers ~10 POSTs of the full scope, each writing the entire parquet file atomically. **Not** fine for any disk this lives on — it's churn for no benefit.
- The reviewer accidentally pressing `n` instead of `y` on event 247 has the wrong decision auto-flushed to disk before they can `j` back and fix it. **There is no undo.** With an explicit Save button, the reviewer's mental model is "I committed when I clicked Save." With auto-save, there is no commit boundary.

**The dirty count is fake.** Line 275–277:
```ts
const unsavedCount = isDirty
  ? Math.max(1, Math.abs(localCount - disk.n))
  : 0;
```
The component cannot actually count diffs — the fingerprint is a hash, not a set. So when the user edits 5 existing decisions without adding or removing any, `localCount - disk.n == 0` and the badge reads "1 unsaved" (the `Math.max(1, ...)` floor). When the user adds 3 new decisions, `Math.abs(3) == 3`. When the user adds 5 and removes 5, `0`, badge reads "1 unsaved." The UI is lying about the number to the reviewer. This is the kind of detail that a one-day implementation slips. A two-day implementation either keeps a real diff set or doesn't show a number at all.

**Reload-rehydration is racy.** Lines 144–198 of `ExportDecisionsControls.tsx`:
- Mount: GET `/events/{stream}/decisions`.
- If local store empty AND server has data → `replaceScope` from server.
- If local non-empty AND server non-empty AND fingerprints match → mark clean.
- Otherwise → assume dirty.

There is no real conflict resolution. If you opened the app on machine A, made 100 decisions, hit auto-save; then opened on machine B (different localStorage), made 50 different decisions; B's mount sees server has data, replaces local-empty with server, dirty=clean. **B has just lost its 50 decisions** silently — no, wait, B is local-non-empty (50), server (100), fingerprints differ → "dirty" — then auto-save fires after 2 seconds and **overwrites the 100 on disk with the 50 from B.** The "v0 single-user only" comment in the file is the author admitting they know.

This is the kind of code that produces an issue report two weeks from now ("the auto-save ate my 4 hours of review work"). The fix is: **don't auto-save.** A `Save` button is honest. The reviewer presses it. The reviewer knows what's saved.

### Verdict on `writeFingerprint`

Real reviewers want an explicit save button. The fingerprint + debounce + Math.max(1, ...) badge is premature optimization (engineering complexity to fix a problem nobody had) compounded with premature lying (a UI counter that doesn't count). **Cut both.** Replace with a `Save` button and a "Last saved 4 min ago · 312 decisions" status row.

If you really want autosave later, the right shape is `replaceScope`-style staging on the server (write to `.tmp.{client-id}.parquet`, merge on read) — but that's contract design, not 2-second `setTimeout`s. Don't ship this version.

---

## 4. Contract-v2 wire reduction: measured how?

### The claim

`project_contract_v2_phase1.md`:
- timeseries 2 s: 21.8 MB → 2.07 MB (10.58×)
- spectrogram_live 8 s: 56.2 MB → 4.22 MB (13.32×)
- psd_live: 13.6 MB → 1.29 MB (10.57×)
- "All beat the design doc's ≥5× target."

These are byte counts on the wire. Good — those are real and tractable.

### What's missing

The same memory file under "Open before commit":
- "canvas doesn't blank during cursor drag (optimistic-render via `keepPreviousData` + sticky refs)"
- "worker decode keeps main thread <16 ms during pan"
- "all four wired views produce visually identical output to v1"

These three were still **open before commit** at the time of that snapshot. The first two are the only things a *reviewer* would notice: drag fluidity and frame budget. The third is non-regression. Wire bytes per se are something only devtools knows.

There is no `docs/research/contract-v2-perceptual-eval.md`. There is no "I drove the audit bundle for 20 minutes with v2 on and v2 off and the drag felt X% smoother." There is a `[contract-v2] worker decode {viewType}: M ms` log line in the console. That's instrumentation, not evaluation.

### The harder question

The transport survey settled the *direction* (Arrow IPC, labeled record batches, worker decode, gzip/zstd middleware). The contract-v2 doc executes that direction. **For dense ECoG with 16×16 grids and short windows, the slice payloads were "21.8 MB → 2.07 MB."** That's the wire. The bottleneck on a local machine against a localhost FastAPI server with React Query keepPreviousData is **not the wire**. It's:

1. Server slice + Arrow encode time on the Python side (latency before bytes leave).
2. Browser-side decode and the re-render that triggers.
3. Selection store → query key invalidation → fetch fan-out across multiple views.

The 10× wire reduction will reliably help two scenarios:
- Network-bound deployments (gamma2 → laptop over the lab LAN — verifiable).
- High-iteration drag where the reviewer is generating 30+ requests/second (verifiable but probably not the actual workflow).

The 10× wire reduction will NOT help two scenarios:
- localhost-against-FastAPI, which is the demo. Bytes are fast over loopback.
- Long sessions where the slow part is the Python-side multitaper PSD, not the wire.

**The right benchmark for "did the reviewer notice"** is a side-by-side: v1 on vs v2 on, recorded with the same scripted interaction (e.g., navigator drag for 10 seconds, count dropped frames). Take that delta and ratio it against the developer-week cost of Phase 1. That number is the ROI. Without it, the 10–13× headline is engineering theater — true and impressive on the dimension it measures, not the dimension the user cares about.

To be fair: contract-v2 *also* unblocks Phase 2 (dim-generic selection) and the audit's F-numbered findings. That's real architectural progress. The critique isn't "Phase 1 was wrong." It's "the wire ratio is being used to justify the work as if it directly buys reviewer experience, and it doesn't directly buy that — it buys it conditionally, and the conditions weren't measured."

### Verdict on contract-v2 measurement

Wire benchmarks ✓. Perception benchmarks ✗. Run a 15-minute scripted interaction trace with v2 off vs v2 on. If the dropped-frame delta on the gamma2→laptop path is >10%, the work paid back at the user. If it's <2%, the win is architectural-only — and that's a different (smaller) justification.

---

## 5. G7 — anatomy labels: a feature for a file that doesn't exist

### The code

- `src/tensorscope/core/probe_layout.py`: 101 LoC loader for a `probe_layout.json` sidecar.
- `src/tensorscope/server/routers/probe_layout.py`: 23 LoC GET endpoint.
- `frontend/src/api/probeLayout.ts`: 85 LoC `buildRegionResolver` (flat-id + channel maps + palette).
- `frontend/src/api/probeLayout.test.ts`: 65 LoC.
- Spatial map overlay + timeseries channel-label suffix wired through `ChannelGridRenderer` and `TimeseriesSliceView`.
- 138 LoC of backend tests (`tests/test_probe_layout.py`) — all using `tmp_path`-created fixtures.

### What's actually present on disk

```
$ find /storage2/arash/projects/tensorscope -name probe_layout.json
(no results)
$ ls data/demo/
brainstates.nc  events.parquet  manifest.json  signal.nc  spectrogram.nc
$ ls data/demo2/
sub-test_ses-test_task-pre_*  # iEEG BIDS bundle, no probe_layout
```

No demo data ships with a probe-layout sidecar. The task's acceptance criterion is honest about this: *"With the audit bundle + a hand-written probe-layout sidecar, the spatial map renders distinct region shading."* Translation: someone (the reviewer? the lab? the agent in a future task?) is supposed to hand-write the sidecar.

This means the **as-shipped** behavior of G7 is: nothing visible changes. The `EMPTY_RESOLVER` sentinel (`probeLayout.ts:43-48`) gates every overlay path. The timeseries label suffix is appended only when `regionByChannel.size > 0`. Without a sidecar present, the user gets the same UI they had before G7.

### So what did we ship?

A complete reader, API, frontend resolver, palette generator, and three rendering integrations — for a feature that requires an input artifact that doesn't exist. The agent built the second half of a bridge. The first half (write a `probe_layout.json` for `data/demo/` so the demo *shows* the feature) takes ~30 minutes. It wasn't done.

Worse, the task doc says "If the design doc is incomplete, file a follow-up and ship the trivial loader." So the agent shipped the loader and didn't file the follow-up. The probe-layout sidecar generation tool — the thing a real lab needs to convert their channel map + atlas labels into a sidecar — does not exist. Without that tool, this feature is unreachable for non-trivial datasets.

### Verdict on G7

**Stub, dressed as a feature.** The audit task is "done" because the code lands. The user value is zero until somebody writes a probe-layout sidecar generator and a demo fixture. **Either ship the demo fixture in this same patch, or don't mark G7 done.** The right next step is a `tools/make_probe_layout.py` that consumes a channel-to-region CSV and writes the sidecar, plus a fixture in `data/demo/probe_layout.json`. Without that, the audit log is misleading.

---

## 6. G9 — validation export: yak shave for v0

### What ships

- POST `/events/{stream}/decisions` → parquet write (CSV fallback).
- GET `/events/{stream}/decisions` → read back.
- Atomic write via `.tmp` + `os.replace`.
- Safe-name regex on stream name to prevent path traversal.
- 403 when dataset_dir is None (in-memory case).
- 404 when stream doesn't exist.
- Tags survive parquet's `np.ndarray` round-trip (bug fix from the missed test run).
- Notes survive parquet's `NaN` semantics (another bug fix).
- 405 from FastAPI path normalization for %2F (yet another).
- `ExportDecisionsControls` UI: button, status row, dirty indicator, auto-save loop, reload-rehydration.

### What the brief actually asked for

From the issue: "validated_events.parquet" export. That's a file format and a payload. A 30-line endpoint that takes a JSON body and writes it via `pd.DataFrame.to_parquet` would have met the brief. The reviewer's expected interaction is "I'm done; export." Click button. File on disk.

### What got built instead

- A parquet preferred / CSV fallback layered IO module.
- Atomic write — defensible if you expect concurrent writers, which a single-user single-browser-tab `v0` doesn't have.
- Path-traversal hardening — defensible for a multi-tenant network service. This server is `tensorscope serve <one-file>`.
- Auto-save loop with content-addressed dirty tracking (see §3).
- Reload-rehydration with synthetic-fingerprint comparison.

Each individual line is well-written. Together they're 525 LoC of `event_review.py` + `ExportDecisionsControls.tsx` for a feature whose v0 spec is "save the decisions." This is the agent showing its homework. None of it is wrong; most of it is unwarranted at this scale.

### What it costs

The same hour spent on auto-save + atomic write could have shipped: a real conflict-resolution story (which the file admits doesn't exist), the probe-layout sidecar generator that G7 needs, or the cross-flow integration design for G3+G5+G6 that nobody wrote. Pick any one — bigger user value than NaN-safe parquet round-trips.

### Verdict on G9

The path-traversal guard and atomic write are **correctness theater** at this scale. The auto-save is **the wrong feature** (see §3). The parquet/CSV fallback is fine. **What I'd actually have shipped:** a 30-line endpoint, a Save button, a "no decisions yet" empty state, and a follow-up task to do conflict resolution properly when a multi-client story is real.

---

## 7. `useGestureStore` with 4 categories — over-engineered

### The four "categories"

The store's design (from `gestureStore.ts:13-31`):
1. `drag` — one active (`pan` | `box_zoom` | `box_select`).
2. `scroll` — one active (`wheel_zoom` | `off`).
3. `inspectors` — zero-or-more (`crosshair` | `hover`).

### Why this is Bokeh-shaped — and why that's wrong here

Bokeh's tool taxonomy serves a real use case: **embedded analytics dashboards** where different audiences need different sets of interactions. Bokeh ships a `BoxSelectTool`, `LassoSelectTool`, `PolySelectTool`, `TapTool`, `WheelPanTool`, `WheelZoomTool`, `HoverTool`, `CrosshairTool`, etc. — because different deployed plots want different combinations. The category model exists so plot authors can write `tools="pan,box_zoom,hover"` and have the right exclusivity rules apply.

**TensorScope is one application built by one team.** There is no plot-author / plot-consumer distinction. There is no "this view needs lasso, that view needs box_select" requirement. The full set of gestures the app actually uses today:

- click to seek
- drag to pan or box-zoom (one mode, user-toggleable)
- wheel to zoom (toggleable on/off)
- hover to show a crosshair line on synchronized views

That's it. Four behaviors. The `box_select` is a future hypothetical. The `hover` inspector is undefined ("vocabulary in place but the canvas backends need the corresponding gesture implementations"). The shared cross-view tool state — pan picked here applies everywhere — is a Bokeh idiom that *might* be valuable for TensorScope or might be a regression (per §1).

The Bokeh-shaped store costs:
- A new persisted preference (`localStorage["tensorscope:gestures"]`).
- A new keyboard shortcut hook (`useGestureShortcuts`) for shortcuts that mostly don't work yet.
- Lossy bridges in `useChartTools.ts:33-41` and `useHeatmapGestures.ts:8-16` that convert the rich type back to "pan or zoom, wheel zoom on/off" because the actual handlers don't care about the distinction. Those bridges are the smell: when the rich type only serializes back to a binary, the rich type is overkill.

### Verdict on `useGestureStore`

**Collapse it.** Two pieces of state: `mode: "pan" | "zoom"` and `wheelZoom: boolean` and `crosshair: boolean`. Three booleans / one-of-two enum. Save it in the same `useAppStore` that already has the brainstate toggle. Lose the persisted preference; user preference for "did I pan or zoom" doesn't deserve persistence — it's a per-session intent. The Bokeh model is a future-proofing answer to a forecast (multi-developer gesture vocab) the codebase doesn't have.

---

## 8. Commit cadence is misleading the timeline

### What the log shows

7 `feat:` and 12 `fix:` commits over 2026-04-25 → 2026-05-16 (3 weeks). On the surface, healthy.

Drilling in:
- `dec0bc1` (G4-G9 + assorted) is +12,242 LoC. One commit. Six features.
- `3ef6531` (G1 filtered band) admits in its message: "this commit bundles prior-session in-flight work in models.py / state.py / appStore.ts / styles.css / WorkspaceMain.tsx / TimeseriesSliceView.tsx (channel masking, propagation movie, contract-v2…)"
- `2b9e605` (keyboard event review) admits "styles.css carries 200 lines of unrelated prior-session diffs that need their own triage commit." That triage commit didn't happen; they just got absorbed.

So the 7 `feat:` commits are actually closer to 15–20 features and chunks if you split by intent. **The cadence is doing exactly the opposite of what good cadence does.** Good cadence is small commits that bisect cleanly. The actual cadence is big commits that bundle multiple agents' output to absorb session-floor debt.

This pattern has a predictable cost:

- A perf regression bisects to `dec0bc1` and you have no way to attribute it to G4 vs G7 vs channel masking vs contract-v2 frontend wiring.
- A bug surfaces in styles.css and the git-blame points to `2b9e605` which has nothing to do with CSS.
- A future agent reading the log to learn what was tried sees seven `feat:` lines and thinks the project shipped seven features. The reality is closer to "the project shipped two coherent features (G1, G2), one feature bundle (G4-G9, with mixed quality), and one piece of UX scaffolding (acc0e69)."

### Verdict on cadence

The team / agent is presenting more shipped surface than is real. The commit messages are accurate about feature names. The implication that each commit is a discrete reviewable unit is false. **The fix is to land prior-session debt as its own commits before starting the next feature.** This is hygiene the orchestrator skipped to keep the visible cadence high.

---

## 9. On the build-vs-buy survey

The survey is mostly correct and I'm going to push back on two things only.

### Where I agree with it

- **Stealing ephyviewer's epoch-encoder UX wholesale** for G3+G6+G9. The survey's right. The current G3 implementation (j/k/y/n/m/u with localStorage) is a half-built ephyviewer. The right next move is read their code, replicate the modal, ship.
- **Stealing MNE-Qt-Browser's channel viewport state machine for G2.** Same reason. We're rediscovering an answer they wrote down.
- **Adopting TanStack Table + react-window for `EventTableView`.** I'd promote this to the *top* of the action list, not third. After G3+G5+G6+G7+G8+G9, the EventTableView is 532 LoC of bespoke virtualization-less rendering. It will not scale to 1000 events. Replacing it pays back in two weeks of reviewer friction avoided.
- **Skipping Plotly / ECharts / Bokeh as renderers.** Right call. Bundle cost without architectural fit.
- **Datashader skip.** Right call at this scale.

### Where the survey is wrong

**The NWB-export + Neurosift Plan A is overstated.** The survey says "one week of ETL" to "off-load 80% of G1–G9." Two problems:

1. **NWB is not as cheap as one week.** A proper NWB writer for a TensorScope session has to serialize: raw ElectricalSeries, derived processed tensors as ProcessingModule, per-detector event streams as TimeIntervals with dynamic columns for reviewer decisions, per-event metadata, brain-state intervals. The first ElectricalSeries is a half-day. The DAG-aware export ("write the post-CMR-post-notch tensor as a `ProcessingModule` linked to the raw") is genuinely hard because NWB's processing-module model is rigid and the audit-bundle pipelines don't natively serialize. The team's prior work on `core/pipeline/replay.py` is the right primitive but is currently aimed at *replaying* a pipeline, not at *materializing* it to NWB. Realistic estimate: 2–3 weeks.

2. **Neurosift doesn't give back what we lost.** The survey acknowledges this but understates it: "no accept/reject status workflow → reviewer manually annotates a 'rejected' column." That's the entire G3+G6+G9 workflow gone. The reviewer would type "rejected" into a free-form notes field 800 times. That's not a feature equivalent; it's a regression. The right read is **Neurosift can serve the "show this dataset to a collaborator who's never seen TensorScope" use case** — a useful but distinct thing — not "off-load 80% of G1-G9." It off-loads close to 0% of the structured review workflow.

The strategic recommendation in §4.2 — "scope down event-review to 'good enough that the reviewer can do a first pass in TensorScope before exporting to NWB for the second pass in Neurosift'" — is the right framing. **The 80% off-load number is wrong by a factor of ~3-4.** Realistically: NWB export is worth doing as a complementary surface (~15% off-load of the *passive viewing* use case, 0% of the structured curation use case). Build it. Don't expect it to obviate G1-G9.

### What the survey misses

**The actual decision the team should be making.** The survey's Open Questions §5 are framed at the right level but the answer Question 1 ("is fully replace Neuroscope2 a goal?") deserves is harder than the survey says. The honest answer is: **the project is mid-pivot.** The original mission ("the live-transform exploration surface for xarray-typed neural data, with pair-mode for Python-driven workflows") was about *building hypotheses interactively*. The G1-G9 work is reviewer ergonomics for *validating* hypotheses other people built. Those are different products. Both are reasonable products. They share little code beyond the slice/Arrow plumbing.

The team should pick one. If it's interactive hypothesis-building (the differentiator), G3-G9 is mostly the wrong roadmap. If it's reviewer-grade validation, G3-G9 is the right roadmap and contract-v2's wire optimization is mostly the wrong roadmap (because validation use cases tolerate higher latency than interactive use cases). The orchestrating Claude has been letting both happen in parallel, which means neither gets done with focus.

---

## What I'd actually cut / redo / abandon

### Cut

- `acc0e69`'s `box_select` drag tool and `hover` inspector type-union entries. Vocabulary you can't use teaches the wrong mental model.
- The `s` keyboard shortcut. It does nothing observable; remove until the canvas binds it.
- The `useGestureStore` 4-category model. Collapse to `{mode, wheelZoom, crosshair}` in `useAppStore`. Drop the persisted preference.
- The auto-save loop in `ExportDecisionsControls`. Replace with a `Save` button. Drop `fingerprintScope` from the production codepath (keep the function for the eventual real diff-tracking).
- The path-traversal safe-name regex in `event_review.py`. Single-tenant local server; this is correctness theater. Replace with a runtime assertion that fails loudly.
- The "1 unsaved" `Math.max(1, ...)` floor. The number is lying. Show nothing, or show a real count.

### Redo

- **G7 (anatomy labels) — ship the demo fixture in the same patch.** Write `tools/make_probe_layout.py` that takes a CSV. Write `data/demo/probe_layout.json` so the feature is reachable from the demo. Otherwise mark the task `partial` not `done`.
- **The `dec0bc1` commit.** It should have been six commits, each behind its own feature flag. The retroactive fix is to write a `docs/log/agent-activity-debrief-dec0bc1.md` that re-attributes the LoC to features so future bisection has hope.
- **Contract-v2 measurement.** Run a 15-minute scripted interaction with v2 on vs v2 off, on the realistic deployment topology (gamma2 → laptop, not localhost). Record dropped frames. Publish to `docs/research/contract-v2-perceptual-eval.md`. If the win is <10% perceived, mark Phase 1 as architectural-only and stop selling the 10–13× ratio as user value.
- **The cross-view crosshair.** Wire timeseries → heatmap publishing. Right now the feature is half a feature. Either ship it both ways or revert to view-local crosshair (which the views already had via uPlot's built-in cursor).

### Abandon

- **The implicit "fully replace Neuroscope2" goal.** The survey's framing is right: this project doesn't have a moat in event-review ergonomics. Stop sinking agent-weeks into reproducing ephyviewer's epoch-encoder. Ship G3+G5 well; treat G4/G6/G7/G8/G9 as exploratory until the user reports actual friction.
- **The Bokeh-as-design-vocabulary framing for gestures.** Bokeh's tool taxonomy serves multi-developer/multi-consumer plots. TensorScope is one app. Use first principles.
- **The "background agent sprint" cadence for UX features.** It produces real code that doesn't compose. Save the parallel-agent pattern for genuinely independent work (e.g., adding format support for N file types) where lack of composition is fine. Sequence the UX work; integrate as you go.

---

## What to keep doing

To be fair — and because the user asked for a deliberate verdict:

- **G1 (filtered-band overlay) and G2 (channel viewport scroll) are real wins.** They unblock the audit bundle (NS2-equivalent feature parity at modest cost). Keep them.
- **G3 (keyboard event review) is the right primitive.** `j/k/y/n/m/u` + persist-to-localStorage is the floor of any reviewer workflow. Keep.
- **The contract-v2 architectural payoff (dim-generic selection, ViewDef registry, worker decode) is real even if the wire-byte headline is overstated.** Keep executing Phases 2/3.
- **Pair-mode and the live transform DAG are the moat.** The survey is right that nothing else has this. Spend more agent time here, less on event-review ergonomics.

The pattern: the team is good at the architectural work (which is where the moat is) and is being pushed by the orchestrator into UX feature work (which is where the prior art is). The fix is mostly social: push the orchestrator to be more selective about which review-workflow features to spawn agents for. The current cadence is producing surface, not value.
