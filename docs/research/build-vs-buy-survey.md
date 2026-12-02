# Build-vs-buy survey — where TensorScope is reinventing wheels

**Status:** survey complete; recommendation-grade
**Author:** agent (drafted 2026-05-16)
**Companion to:** [`transport-survey.md`](transport-survey.md) (wire format), [`issue-arash-20260511-182119-502518.md`](../log/issue/issue-arash-20260511-182119-502518.md) (event-review gaps), [`contract-v2.md`](../design/contract-v2.md)
**Scope:** existing-tool replacements, frontend rendering libraries, backend slice/transform layers, with a verdict on each.

## TL;DR

TensorScope is **not** rebuilding the wire-format / decode / rendering wheel — those are honestly hard and the choices match what mature systems use (Perspective, Neuroglancer, HiGlass converged on the same answer; the transport survey already documented this). What it **is** rebuilding, often unnecessarily:

1. **Event-review ergonomics (G1–G9).** Every gap in the master issue maps to a feature that has shipped in [ephyviewer](https://github.com/NeuralEnsemble/ephyviewer), [MNE-Qt-Browser](https://github.com/mne-tools/mne-qt-browser), or [Neuroscope2](https://cellexplorer.org/interface/neuroscope2/) — three to fifteen years ago. The "we should keep building" answer is correct only if a *web-native, xarray-typed-data, DAG-aware* viewer is the actual differentiator. Lift the *interaction contracts* (key bindings, epoch encoder UX, validated-events export schema) verbatim — there's no novelty there.
2. **Reviewer-grade data ingest path.** Nothing in TensorScope reads NWB / DANDI / Neuropixels native formats. [Neurosift](https://neurosift.app/) already does the "browser-based viewer for NWB" job, and ships with synchronized timeseries+raster+spectrogram+time-intervals views. If we keep TensorScope as the project-internal exploration tool and accept Neurosift for review-grade NWB inspection, the G1–G9 work shrinks to "make our project's outputs writable as NWB and let the reviewer use Neurosift" — a 1-week ETL job instead of a 3-month UI build.
3. **Filtered-band overlay (G1) and event-locked summaries (G4).** [WaveSurfer.js](https://wavesurfer.xyz/) has solved literally this problem for audio: regions plugin + multitrack + envelope display. Not a drop-in (it's mono-y-axis), but the *API shape* for region annotation and per-track overlays is a useful template.
4. **Spike-sorting-curation features (G5: detector overlay, G6: tags/notes, G9: validated export).** [SortingView/figurl](https://github.com/magland/sortingview) + [SpikeInterface-gui](https://github.com/SpikeInterface/spikeinterface-gui) already handle "multi-stream coincidence + accept/reject + persistent curation" for spikes; the analogous LFP-event task is structurally identical. The data model (`(event_id, label, notes, decided_by, decided_at)`) is a published spike-sorting curation schema — don't reinvent it.

What we should **keep building**: the dim-generic xarray contract (§3.2 of contract-v2), the on-the-fly transform DAG (genuinely absent from prior art), pair-mode (driving selection from Python is also genuinely absent), and the slot-based view shell (every other tool ships a Qt MDI or a generic dashboard grid — neither is right for this use case).

What we should **stop building** unless we accept it as a strategic moat: NIH-style event-review ergonomics from scratch, our own version of a "validated parquet export" schema, our own colormap/spectrogram canvas painter when there are five DAG-ready alternatives.

The rest of this document defends each call with concrete pointers and trade-offs.

---

## 1. Existing complete tools

The "could we replace TensorScope entirely?" question. Verdict per tool, then a comparison table.

### 1.1 Drop-in candidates (review workflow)

#### Neurosift — closest competitor

**What it is.** Browser-based NWB visualization, TypeScript+React+Vite (matches our stack), runs entirely client-side or against a remote NWB file via byte-range HTTP. Synchronized ElectricalSeries + raster + spectrogram + TimeIntervals views; loads from DANDI/EMBER/OpenNeuro out of the box. Published in JOSS 2024.

**Why it's tempting.** Same stack as TensorScope. Browser-native. Already has multi-track timeseries with synchronized zoom/pan, which is most of what G2 (channel scroll) wants. Has time-interval rendering, which is most of what G3 (event navigation) wants.

**Where it falls short for *us*:**

| TensorScope need | Neurosift status |
|---|---|
| On-the-fly multitaper PSD with NW/K knobs | No — pre-computed only |
| CMR / notch / spatial-median / zscore pipeline | No — read-only viewer |
| Pair-mode (drive selection from Python) | No (their MCP angle is closer to "let an agent browse a file," not "let a script pin the cursor") |
| Custom slice transform DAG | No |
| 16×16 ECoG grid spatial heatmap | Limited; ElectricalSeries assumes 1-D channel list |
| Accept/reject/maybe per-event with localStorage | No (they have TimeIntervals display, not a review-state model) |
| Custom backend (your FastAPI server) | No — strictly an NWB reader (some HDF5-via-fsspec; not a generic slice API) |
| pyarrow Arrow IPC wire format from a generic server | No — couples to NWB schema |

**Verdict.** **Complementary, not a replacement.** If we adopt NWB as a serialization format for sessions ("save session to NWB" → "open in Neurosift for a second opinion"), Neurosift becomes free additional firepower for the deep-dive review case. But it doesn't address the live-transform-pipeline use case TensorScope is actually designed for.

**Action:** add a `tensorscope export-nwb <session>` round-trip path; document Neurosift as "the other viewer." Cost: ~1 week. Benefit: zero ongoing UI maintenance for the NWB-native review path.

#### ephyviewer (NeuralEnsemble) — closest mature open-source workflow

**What it is.** PyQt + pyqtgraph viewer for "signals, video, events, epochs, spike trains, data tables, time-frequency." Standalone app + library. Loads via Neo's RawIO (Axon, Plexon, Spike2, Tdt, BrainVision, Neuralynx, …). Has an **epoch encoder** for live event annotation — this is exactly what we're building in G1+G3+G6.

**Why it matters.** **Their epoch encoder is the feature we should be cloning verbatim** in design terms:
- Per-channel/per-stream colored bars.
- Click-drag to define epochs; keyboard `1..9` to assign labels.
- Edit/delete with the same modal.
- Save to / load from CSV or NWB.

**Where it falls short for us:** Qt desktop only; no live transform pipeline; no slot-based composable layout; no spatial heatmap for grid recordings; no pair-mode.

**Verdict.** **Not a drop-in** (different deployment model). **Steal the epoch-encoder UX wholesale** — its 4-key-binding modal is the right shape for G3/G6 combined. Steal the validated-events save schema (G9): CSV/NWB-TimeIntervals with `start_time`, `stop_time`, `label`, `tags`, `notes` columns. Don't invent a new shape.

**Action:** treat `ephyviewer/epochviewer.py` and its NWB writeback as the spec for G3/G6/G9. ~½ day of reading their code.

#### MNE-Qt-Browser — battle-tested EEG/MEG/ECoG review surface

**What it is.** PyQtGraph backend for MNE-Python's `Raw.plot()`. Multi-channel time-series with channel scrolling, annotation drawing (`a` toggles annotation mode → click-drag in trace area), bad-channel marking (click channel name), filtered band overlay (via the underlying `Raw.filter()` call), pre/post zoom, projector toggles.

**Why it matters for G2/G3:**
- **Channel viewport scrolling** is the default behavior, not a feature toggle. They paginate at `n_channels` with `PageUp`/`PageDown` and arrow keys. Our G2 spec is rediscovering this — go read [`mne_qt_browser/_pg_figure.py`](https://github.com/mne-tools/mne-qt-browser) for the precise keymap and clamp behavior.
- **Annotation review** is keyboard-driven (`a` enters mode, click-drag creates, `delete` removes). Their annotation panel has the "show only annotations of type X" filter we want for G3.

**Where it falls short:** Qt desktop. Not browser-deployable. Slow with >1000 annotations (their own [issue #161](https://github.com/mne-tools/mne-qt-browser/issues/161)). Doesn't do grid-spatial heatmaps. Doesn't do live transform DAG.

**Verdict.** **Reference implementation for G2 + G3.** Lift their channel-viewport state machine and key bindings. Their annotation-storage API (`mne.Annotations(onset, duration, description)`) is also the wire-format-neutral schema we should adopt for our G9 export.

#### Neuroscope2 (CellExplorer's reimplementation) — the canonical reviewer

**What it is.** MATLAB reimplementation of the venerable NeuroScope, integrated with CellExplorer. The thing the issue author called out by name. Per the search: ripple events highlighted, spike rasters color-coded by cell type, side panel with brain-state overlays, spectrogram, RMS, CSD, behavior. "Substantially faster than the original."

**Why it matters.** This is exactly the bread-and-butter sleep-electrophysiology toolchain. If the project is targeting people who already use Buzsáki-lab tooling, NS2 is the bar — and our G1–G9 issue literally says so.

**Where it falls short for us:** MATLAB. Linear-probe assumptions everywhere. No xarray. No pair-mode. No web deployment.

**Verdict.** **Not a drop-in** (MATLAB barrier) but **adopt the interaction model 1:1** for G1–G3. Specifically:
- Filtered-band overlay = NS2's "show LFP and band-filtered LFP" toggle. Their default presets (delta/theta/spindle/ripple) are the right list, not ours.
- "Event navigation" is their <next-event-of-type> keystroke, not a table. Reconsider the G3 spec — our table-first design is a regression vs theirs.
- Their state-overlay is exactly our hypnogram. We already match here.

#### SpikeInterface-gui + SortingView — only relevant for the curation contract

**SpikeInterface-gui** is Qt desktop, **SortingView** is browser-based (via figurl). Both are spike-sorting curation tools, not LFP review. Direct relevance is zero for *event review*; indirect relevance is high for the **curation data model** (G6, G9):

- Their per-unit `{cluster_id, label ∈ {good, mua, noise}, notes, decided_by, decided_at}` schema is the published reference shape. The G9 "validated-events parquet" should adopt the same columns (`event_id`, `label`, `notes`, `tags`, `decided_at`).
- SortingView's multi-pinned-view layout (raster + waveforms + autocorrelogram, all share a selected-units state) is structurally identical to our pair-mode "drive selection from Python." Confirm: we're not reinventing here, we're hitting the same answer they did — good.

**Verdict.** Steal the curation schema. Otherwise unrelated.

#### Phy — gold-standard cluster curation, irrelevant for LFP review

Same story as SortingView but desktop. Listed only because the prompt asked. **Skip.**

### 1.2 Adjacent tools — not contenders, called out for completeness

| Tool | Relevance | Verdict |
|---|---|---|
| **EEGLab** | MATLAB, scrolling channel viewer with `eegplot`, Vised plugin for events | Workflow-adjacent. Not drop-in. Reference the Vised key bindings if useful. |
| **Brainstorm** | MATLAB MEG/EEG, has artifact-event detection + Hilbert filtering + per-region browsing | Heavyweight; competing with our LFP focus is misaligned. Skip. |
| **Open Ephys GUI / LFP Viewer** | Live acquisition Qt, just shipped v1.0.1 with multi-shank color grouping | Live-acquisition focused. Offline review is awkward. Skip as competitor. Reference their LFP-Viewer plugin if we ever do live ingest. |
| **EDFbrowser / SigViewer** | C++/Qt, EDF-only, scoring/annotation focused | Format-specific. Skip. |
| **ecogvis** (BurkeLab) | PyQt, ECoG-specific, NWB-backed, has signal preprocessing + annotation | **Closest competitor for *our* exact use case (ECoG event review)**. Strongly recommend looking at `ecogvis/ecog_vis.py` for their annotation+filter UX before building G1. |
| **lfp_scroller** (Trumpis) | pyqtgraph + HDF5, multichannel scroll | Minimalist; reference for G2's clamp/step behavior. |
| **Neurotic** | wraps ephyviewer for a turnkey app | Subset of ephyviewer; skip. |
| **NWB Widgets** | Jupyter widgets for NWB; ipywidgets-based | Read-only browsing; not a review workflow. Skip. |
| **Pynapple** | Python analysis library, not a viewer | Already a complementary library, not a tool overlap. |
| **fastplotlib** | jupyter-first, WGPU/pygfx, server-streams-frames-to-client | Real contender for an *embedded notebook* viewer (see §2.7). Not a deployable web app. |
| **Vitessce / Viv** | Spatial single-cell / OME-Zarr microscopy | Unrelated domain. Reference only for deck.gl React composition patterns. |
| **HiGlass** | Genomic multi-scale | Already covered in transport survey; skip. |

### 1.3 The hard question — would NWB-export + Neurosift cover the review workflow alone?

This is the most important question in this survey. Let me answer it bluntly.

**For an outside reviewer doing accept/reject on a fixed detector output: yes, ~80%.** Export the detected events as a `TimeIntervals` table in an NWB file alongside the raw LFP. Push to a kachery URL (or local file). Open in Neurosift. The reviewer gets:
- ElectricalSeries + TimeIntervals synchronized in the browser.
- Click an interval → timeseries auto-scrolls.
- Free-form notes via NWB's TimeIntervals dynamic columns.

What's missing vs. our G1–G9 spec:
- No accept/reject status workflow → reviewer manually annotates a "rejected" column.
- No filtered-band overlay → reviewer needs raw + band-filtered electrical-series as **two** separate NWB groups, which means precomputing the bands.
- No event-locked PSD → not available in Neurosift.
- No detector-comparison overlay → not available.

**For our own lab doing iterative detector tuning: no.** The DAG / live transform / pair-mode story is exactly what's *not* in Neurosift. We need a tool we can keep tuning against.

**Therefore:** keep TensorScope, but invest 1 week in NWB export. The 95% of reviewer-effort that can move off our UI surface should move off. We compete on tuning, not on accept/reject.

---

## 2. Frontend libraries — rendering + interactivity

The audit recommendation is correct that uPlot is right for our scale. The question this section answers: **for the canvas-heatmap views (PSD heatmap, spectrogram_live, spatial map, propagation), and for the not-yet-built event-summary view (G4), is rolling our own Canvas2D the right call, or is there a library we should adopt?**

### 2.1 Library matrix

| Library | Bundle (min+gz) | Perf @ 10⁶ pts | Multi-axis | Custom heatmap | Gesture model | React story | License | Fit for us |
|---|---:|---|---|---|---|---|---|---|
| **uPlot** | ~40 KB | excellent (166k pts in 25 ms) | yes (multiple Y axes) | NO (lines/bars/areas only) | rich (hover/zoom/cursor sync) | manual wrap | MIT | **Keep** for line views |
| **Plotly.js (scattergl/heatmapgl)** | ~3.5 MB (full) | OK to ~1M w/ WebGL; lag complaints in 2.35+ | excellent | yes (heatmap trace) | rich | `react-plotly.js` | MIT | **Skip** — bundle too heavy, opinionated UI |
| **Apache ECharts** | ~1 MB | strong (Canvas + WebGL) | excellent | yes | rich | community wrappers | Apache-2.0 | **Skip** — also heavy, theming we don't want |
| **Bokeh / BokehJS** | ~3 MB | with Datashader: unlimited | excellent | yes | rich, Python-coupled | poor (Panel/HoloViz) | BSD | **Skip** for client UI; **consider** Datashader server-side (§3) |
| **Perspective (FINOS)** | ~3 MB WASM | excellent (virtualized) | partial (its own grammar) | yes | their own (`<perspective-viewer>`) | Custom Elements (works in React) | Apache-2.0 | **Skip** — pivot risk too high; we'd inherit their viewer chrome |
| **HiGlass** | ~1 MB | excellent for tiled data | track-based | yes (with tiles) | their own | PIXI.js wrapped | MIT | **Skip** — coupled to tile pyramid |
| **Neuroglancer** | ~2 MB | excellent for chunked | tied to slice views | WebGL textures | their own | none (vanilla) | Apache-2.0 | **Skip** — coupled to N5/Zarr |
| **deck.gl** | ~600 KB core, +layers | excellent (WebGL2) | flexible | HeatmapLayer (GPU) | gesture model OK | first-class | MIT | **Maybe** for spatial-grid map; see §2.3 |
| **regl** | ~22 KB | bare WebGL | n/a | DIY | DIY | DIY | MIT | **Maybe** as escape hatch; see §2.4 |
| **Vega-Lite** | ~150 KB | poor (SVG/Canvas, no WebGL) | yes | yes | basic | community | BSD | **Skip** — SVG won't survive our point counts |
| **Visx (Airbnb)** | depends (à la carte) | weak | yes | DIY (we'd render Canvas ourselves) | DIY | first-class | MIT | **Skip** — gives us less than we have |
| **Observable Plot** | ~110 KB | weak (SVG) | yes | yes (limited) | basic | community | ISC | **Skip** — SVG-only |
| **Nivo** | ~100s of KB | weak | yes | yes | basic | first-class | MIT | **Skip** — SVG, can't scale |
| **fastplotlib** | n/a (Python) | excellent (WGPU) | yes | yes | rich | Jupyter | Apache-2.0 | **See §2.7** — only relevant if we add a notebook frontend |
| **PyQtGraph / VisPy** | n/a (Python desktop) | excellent | yes | yes | rich | n/a | MIT | **Skip** — desktop only |
| **WaveSurfer.js** | ~50 KB core | strong (Canvas, peaks) | NO (single waveform) | NO | rich (regions/markers/hover plugins) | community | BSD-3 | **Reference** §2.8 for regions API |

### 2.2 Where we are honestly building from scratch

Our existing canvas painters that have a non-trivial cost-to-maintain ratio:

| File | Lines | What it does | Honest alternative |
|---|---:|---|---|
| `PSDHeatmap` Canvas2D | ~150 LoC | inferno LUT + log10 + interpolation | deck.gl `HeatmapLayer` (GPU) **or** keep — it's small enough |
| `SpectrogramView` Canvas2D | ~200 LoC | image-data blit + custom colormap | same |
| `ChannelGridRenderer` (Canvas) | ~250 LoC | AP×ML hexagonal-aspect-aware paint | **no replacement** — this is genuinely our shape |
| `PropagationView` (Canvas, animated) | ~300 LoC | frame-by-frame heatmap + interpolation | deck.gl Layer + frame-step controls, but the data shape is awkward |
| `Hypnogram` Canvas2D | ~150 LoC | step-chart for brain states | uPlot stepped line; ~50 LoC savings |
| `EventTableView` (React) | ~400 LoC (after G3+G5+G6) | scrollable virtualized list w/ chips | **TanStack Table + react-window** — we're slowly re-deriving these |

The pattern: **the canvas painters are NOT the cost center**. They're 1000-ish lines total, change rarely, are well-tested, and don't drag in 3 MB of vendor code. The cost center is the **event-table and review-workflow surface**, which has ballooned across G3+G5+G6 commits. That code is where library help would actually help — see §2.6.

### 2.3 deck.gl — only honestly compelling for SpatialMap

**Pros:**
- GPU heatmap aggregation (50–100 ms for 2048², 5–7 ms for 512²).
- First-class React composition.
- Same `Layer` abstraction handles PSD-spatial, propagation, channel grid → unifies four canvas painters into one rendering primitive.
- Pan/zoom/coordinate transforms come for free.

**Cons:**
- +400 KB bundle (we already ship apache-arrow at ~500 KB, Vite chunking may not save us).
- WebGL float-texture support has gaps (iOS Safari per their docs — we ignore, not our audience).
- We'd port four views, not just one. The migration cost is real.
- HeatmapLayer is *density* aggregation (Gaussian kernel on point clouds), not *2D grid sampling*. For PSDHeatmap (channels × freq) we'd want `BitmapLayer` or a custom `Layer` — less of a win.

**Verdict.** **Promising for SpatialMap + ChannelGrid + Propagation as a single migration.** Not for PSDHeatmap (the data is already a regular grid). Not urgent. If we ever build the "atlas overlay" downstream of ProbeLayout, deck.gl becomes obviously right (multi-layer composition is its core competence). For today: **defer**, revisit when ProbeLayout work starts.

### 2.4 regl — only as a sharp tool for one painful view

Justified only if a specific view is perf-bound on Canvas2D *and* deck.gl is too heavy. None of our current views meet that bar. **Skip.**

### 2.5 Plotly / ECharts / Bokeh — wrong shape

All three are "give us your data, we'll give you a chart" libraries. We have a **transform pipeline + selection store + tight coupling to per-cell coord arrays**, none of which their APIs accommodate cleanly. We'd end up writing our own data layer to feed them (already have one) and our own chrome wrapper (already have one). They'd give us nothing in return except a 1–3 MB bundle cost. **Skip definitively.**

### 2.6 Tables — where the actual library win is

After G3+G5+G6, `EventTableView` does:
- virtualized rendering (currently NOT — we just render everything),
- per-row decoration (status chip, color glyph, coincidence marker),
- multi-column sort,
- filter dropdown,
- inline edit (planned for G6),
- click-to-navigate.

This is **exactly** what TanStack Table + react-window solves. Lines saved: ~250. Bugs prevented: a lot, because virtualization is harder than it looks at 1000+ rows.

**Verdict.** **Adopt `@tanstack/react-table` + `react-window`** for `EventTableView` rewrite as part of G3 v0.1 / G6. This is the single highest-ROI frontend library adoption in the whole survey. Cost: ~1 day. Benefit: smaller surface, virtualization correctness, free column sort/filter.

### 2.7 fastplotlib — only if we add a notebook frontend

WGPU + jupyter, "client-server rendering where images generated on the server are streamed to the client via a jpeg byte stream." Architecturally **the same model as pair-mode but inside a Jupyter cell**. If we ever want "drop a TensorScope viewer into a Jupyter cell, drive it from the kernel," fastplotlib is the answer. Otherwise it's parallel infrastructure.

**Verdict.** **Not now; revisit if Jupyter-embedded review becomes a goal.**

### 2.8 WaveSurfer.js — reference for the regions API, not adoption

It's audio-shaped (one waveform per track, no AP×ML grid, no PSD). But its Regions plugin API is *exactly* the shape of our event-annotation system:

```js
ws.addPlugin(RegionsPlugin.create({
  regions: [{ start, end, color, data: { label, notes } }]
}))
ws.on('region-update-end', region => { /* persist */ })
```

If we built `useEventReviewStore` mimicking this shape, it'd be cleaner than our current per-event-id keyed dict. **Verdict:** reference only, no code adoption.

---

## 3. Backend slice/transform layers

Quick passes — the wire/transport story was already settled by the transport survey.

### 3.1 Datashader

**What it does.** Server-side rasterization of huge datasets into fixed-pixel images. Bokeh / HoloViews / Panel integration is mature. Rasterizes on every pan/zoom.

**Fit for us.** Our windowed-slice + downsampled-timeseries approach is *equivalent* to what Datashader does for line series; we're doing it ourselves in `state.py`'s MINMAX downsampler. Migrating gains nothing for our scale (we have 256 ch × 2 s × 1.25 kHz = 640k points per slice; MINMAX gets us to 2k for the frontend). Datashader becomes a win at 10⁶+ points where dynamic LOD matters — which is exactly the scale the transport survey said we don't have.

**Verdict.** **Skip.** Our hand-rolled MINMAX is correct and an order of magnitude simpler.

### 3.2 DuckDB + Arrow Flight

**What it does.** Columnar OLAP DB + Arrow Flight (gRPC + Arrow IPC streaming). Zero-copy, fast, multi-reader. Standard for the modern data-eng stack.

**Fit for us.** We don't have a multi-reader problem. We have a single-browser-session-against-one-Python-process problem. Arrow Flight gives us zero-copy + concurrent readers + a standard SQL surface — at the cost of a gRPC dependency and a new transport. The existing HTTP+Arrow-IPC path is already zero-copy on the wire (Phase 1 of contract-v2 confirms).

**Verdict.** **Skip until we have a multi-tenant or remote-dataset story.** Note for the future: if "session shared across multiple paired-mode clients" ever lands, Arrow Flight becomes interesting. Not today.

### 3.3 pyarrow-arrow IPC patterns (what we already do)

Apache Arrow's recommended HTTP convention is exactly what contract-v2 §3.1 commits to: `application/vnd.apache.arrow.stream`, raw bytes, no JSON wrap. We're aligned with the published convention (per [arrow#40465](https://github.com/apache/arrow/issues/40465)). No change.

### 3.4 NWB readers (pynwb)

Read/write NWB files. Reading is purely an ingest concern — converting a session to NWB so Neurosift can open it (the Plan A from §1.3) needs `pynwb.NWBHDF5IO` to write `ElectricalSeries`, `LFP`, `TimeIntervals`. Round-trip our derived tensors as NWB `ProcessingModule` entries.

**Verdict.** **Adopt for export only.** ~1 week of work. Cleanly bounded to a single new module (`src/tensorscope/io/nwb_export.py`).

### 3.5 Modin / Vaex

Out-of-core dataframe libraries. We don't have an out-of-core problem (768 MB session fits in RAM by design). **Skip.**

### 3.6 ZarrViewer / N5

Same answer as Neuroglancer in §1: only relevant if we pivot to multi-resolution tiled data. **Skip.**

### 3.7 What pydantic-arrow-style servers buy us

Arrow-IPC over HTTP with a generated Pydantic schema is what contract-v2's `openapi-typescript` codegen path achieves. **We are already adopting this**; the type-drift fix (audit F8) closes the loop. No new library needed; just keep executing on contract-v2 Phase 5.

---

## 4. Specific recommendations — adopt / steal / skip / build

Ranked by cost-vs-benefit. Each row is an action the team should make a yes/no call on.

| # | Action | Cost | Benefit | Verdict |
|---|---|---|---|---|
| 1 | **NWB export path + document Neurosift as the second viewer** | ~1 week | Reviewer ergonomics for free; off-loads 80% of G1–G9 from our UI surface | **Adopt** — biggest cost-vs-benefit on the page |
| 2 | **Steal ephyviewer's epoch-encoder UX + MNE-Annotation schema for G1/G3/G6/G9** | ~½ day reading their code; informs the spec | Avoids 3 round trips of design churn | **Adopt design only** |
| 3 | **Swap `EventTableView` to TanStack Table + react-window** | ~1 day | Virtualization correctness, free column sort/filter, ~250 LoC removed | **Adopt** |
| 4 | **Steal NS2's filtered-band preset list (delta/theta/spindle/ripple/SO) for G1 verbatim** | ~10 min | Less wheel-spinning on what bands matter | **Adopt** |
| 5 | **Steal SpikeInterface curation column schema for G9 export** | ~1 hr to read | Don't invent a schema for `{event_id, label, notes, decided_by, decided_at}` | **Adopt** |
| 6 | **Move channel-viewport state machine to mirror MNE-Qt-Browser** | ~1 hr study | Consistent UX with the field's standard tool | **Adopt design only** |
| 7 | Adopt deck.gl as the unified renderer for SpatialMap + ChannelGrid + Propagation | ~1 week migration | Unifies 3 canvas painters; sets up atlas overlay; +400 KB bundle | **Defer** until ProbeLayout work; revisit then |
| 8 | Adopt fastplotlib for a notebook-embedded viewer | ~1 week | Jupyter-cell embedding; complementary surface | **Defer** until Jupyter pairing is a goal |
| 9 | Adopt DuckDB + Arrow Flight as the transport | ~2 weeks | Multi-reader story; standard SQL surface | **Skip** — premature |
| 10 | Replace Canvas2D heatmaps with regl / Plotly / ECharts | ~1 week / ~2 weeks / ~2 weeks | Marginal at our scale; bundle cost real | **Skip** — keep hand-rolled Canvas2D |
| 11 | Adopt Perspective as the data viewer | ~3 weeks | Heavy chrome we don't want; pivots architecture | **Skip** |
| 12 | Adopt Vega-Lite / Observable Plot / Visx | varies | SVG-rendered; doesn't scale; we'd reimplement on top | **Skip** |
| 13 | Adopt Datashader for server-side rasterization | ~1 week | None at our scale (handle 10⁶ pts; we have 10⁵) | **Skip** |

### 4.1 Where "we should keep building" is the right answer

For the record, the items that are genuinely novel and worth defending in the build column:

| Capability | Why no alternative exists |
|---|---|
| **Live transform DAG** (CMR → notch → spatial median → bandpass → triggered-stats) wired to the slice request | NS2 / Neurosift / ephyviewer all pre-compute. None do this on-demand from a user-edited graph. |
| **Pair-mode** (drive cursor + selection from a Python script while the browser keeps rendering) | SortingView's `figurl` has a shared-state model but it's read-only-from-Python. Ours is full bidirectional. |
| **dim-generic xarray contract** (`SelectionDTOv2` keyed on dim names) | Closest is Neuroglancer's named-coord-spaces, but it's tied to voxel volumes. We're correct to build this. |
| **Slot-based composable shell** with persistent layout + tab-driven sidebar | Generic dashboard libraries (Bokeh/Panel, Plotly Dash) don't do "fixed slots with toggle-in-place visibility." Custom is correct. |
| **Hypnogram + brain-state overlay across all views** | NS2 has hypnogram but doesn't push the state vector through every panel's render. We do. Keep. |
| **PSD live with editable NW/K/fmax knobs from the UI** | Brainstorm/MNE require recomputation in Python. We made it interactive. Keep — this is a real differentiator. |

### 4.2 What the survey says about the project's identity

If you read the comparison column-by-column, TensorScope's positioning sharpens:

- **Not** an NWB viewer (Neurosift owns that).
- **Not** an EEG/EMG annotation surface (MNE-Qt-Browser / EDFbrowser own that).
- **Not** a spike-sorting curation tool (Phy / SortingView own that).
- **Not** a real-time acquisition viewer (Open Ephys owns that).

What it *is*: **the live-transform exploration surface for xarray-typed neural data, with pair-mode for Python-driven workflows.** That's a real niche. The event-review work (G1–G9) is the project drifting *out* of that niche to compete with Neuroscope2. The right move is probably the opposite — invest in NWB round-trip and let Neurosift be the review surface, while keeping TensorScope focused on the niche where it actually has no competition.

This is the strategic question the team should weigh before sinking another month into G4–G9. The technical recommendations above stand either way; the strategic recommendation is: **scope down event-review to "good enough that the reviewer can do a first pass in TensorScope before exporting to NWB for the second pass in Neurosift," not "fully replace Neuroscope2."**

---

## 5. Open questions for the team

1. **Is "fully replace Neuroscope2 for the LFP-event-review case" a goal?** If yes, G1–G9 in full is the right roadmap and we eat the cost of rebuilding ephyviewer's epoch encoder in TypeScript. If no, scope down to G1+G3 (which are cheap) and skip G4–G9 in favor of NWB export.

2. **Is NWB the right neutral format for round-trip?** Tentatively yes (Neurosift speaks it, MNE speaks it, ephyviewer speaks it, even MATLAB tools speak it via the MatNWB binding). The cost is one Python writer module. The alternative (custom parquet schema) would be cheaper but locks reviewers into TensorScope.

3. **Does the team want a Jupyter-embedded viewer?** If yes, fastplotlib should be evaluated seriously. If no, defer.

4. **What's the actual scale of "1000 detected spindles" per session?** The reviewer workflow assumed in G3 is "walk through every one." If the answer is more like "review the top 50 by score + spot-check," the table-driven UI is less critical than a sort/filter front-end (which is the TanStack Table win in §2.6).

---

## 6. Cross-refs

- Issue / G1–G9 master: [`docs/log/issue/issue-arash-20260511-182119-502518.md`](../log/issue/issue-arash-20260511-182119-502518.md)
- G1 spec: [`docs/design/filtered-band-overlay.md`](../design/filtered-band-overlay.md)
- G2 spec: [`docs/design/channel-viewport.md`](../design/channel-viewport.md)
- G3 spec: [`docs/design/event-review.md`](../design/event-review.md)
- G5 spec: [`docs/design/detector-overlay.md`](../design/detector-overlay.md)
- Wire-format survey: [`docs/research/transport-survey.md`](transport-survey.md)
- Contract v2 design: [`docs/design/contract-v2.md`](../design/contract-v2.md)

## 7. Sources

- [Neuroscope2 (CellExplorer)](https://cellexplorer.org/interface/neuroscope2/) — feature reference
- [ephyviewer (NeuralEnsemble)](https://github.com/NeuralEnsemble/ephyviewer) — epoch encoder + Neo RawIO ingest
- [mne-qt-browser](https://github.com/mne-tools/mne-qt-browser) — annotation key bindings + channel viewport
- [Neurosift](https://github.com/flatironinstitute/neurosift) — browser NWB viewer
- [Neurosift JOSS paper (2024)](https://joss.theoj.org/papers/10.21105/joss.06590)
- [SortingView](https://github.com/magland/sortingview) — figurl-based shareable curation
- [SpikeInterface-gui](https://github.com/SpikeInterface/spikeinterface-gui) — Qt curation, replaces Phy
- [Phy](https://phy.readthedocs.io/) — manual cluster curation
- [Open Ephys GUI / LFP Viewer](https://open-ephys.github.io/gui-docs/User-Manual/Plugins/LFP-Viewer.html) — live acquisition viewer
- [ecogvis](https://pypi.org/project/ecogvis/) — ECoG-specific NWB viewer (closest competitor by domain)
- [lfp_scroller](https://github.com/miketrumpis/lfp_scroller) — minimal pyqtgraph LFP scroller
- [EEGLab](https://eeglab.org/) — `eegplot` scroller + Vised annotation plugin
- [Brainstorm](https://neuroimage.usc.edu/brainstorm/) — MEG/EEG MATLAB toolbox
- [EDFbrowser](https://www.teuniz.net/edfbrowser/) / [SigViewer](https://github.com/cbrnr/sigviewer) — EDF EEG annotators
- [Perspective (FINOS)](https://perspective.finos.org/) — WASM analytics + Arrow IPC
- [Plotly.js WebGL traces](https://plotly.com/python/performance/) — scattergl/heatmapgl
- [Apache ECharts](https://echarts.apache.org/en/feature.html) — Canvas+WebGL chart lib
- [Bokeh](https://docs.bokeh.org/) / [Datashader](https://datashader.org/) — Python rasterization stack
- [HiGlass](https://docs.higlass.io/) — multiscale 1D/2D genomic viewer
- [Neuroglancer](https://github.com/google/neuroglancer) — billion-voxel volume viewer
- [deck.gl](https://deck.gl/docs/api-reference/aggregation-layers/heatmap-layer) — GPU layers, React
- [regl](https://github.com/regl-project/regl) — minimal WebGL
- [Vega-Lite](https://vega.github.io/vega-lite/) / [Observable Plot](https://observablehq.com/plot) / [Visx](https://airbnb.io/visx) — declarative + low-level grammars
- [Nivo](https://nivo.rocks/) — React SVG charts
- [fastplotlib](https://github.com/fastplotlib/fastplotlib) — WGPU/pygfx Jupyter plotting
- [PyQtGraph](https://www.pyqtgraph.org/) / [VisPy](https://vispy.org/) — Python desktop plotting
- [WaveSurfer.js](https://wavesurfer.xyz/) — audio waveform + regions plugin (reference for annotation API)
- [Vitessce](https://vitessce.io/) + [Viv](https://github.com/hms-dbmi/viv) — spatial single-cell composable React
- [DuckDB + Arrow Flight](https://medium.com/@hadiyolworld007/duckdb-fastapi-arrow-flight-01943b9ab56b) — modern columnar transport
- [Apache Arrow IPC HTTP conventions](https://github.com/apache/arrow/issues/40465) — wire-format consensus
- [Arrow Flight + FastAPI (FastFlight)](https://pypi.org/project/fastflight/) — production wrapper
- [pynwb](https://pynwb.readthedocs.io/) — NWB I/O for round-trip export
