# Fable-5 Design Audit — TensorScope

**Date:** 2026-09-16 · **Auditor:** cold external spec-and-design audit (read-only)
**Tree audited:** branch `feat/longfile-neuroscope`, working tree (tip `3e647d4` + uncommitted frontend changes)
**Method:** breadth pass over ADR-0001..0012, architecture docs, `docs/prompts/roadmap.md`, all `docs/design/*.md` frontier specs, `docs/research/adversarial-critique.md`, and the three newest handoffs; then depth pass opening source for every Critical/Major finding. Every load-bearing `file:line` below was opened in this audit (either directly or by a verification subagent whose citation I re-checked when the finding is Critical/Major).

This audit deliberately does **not** restate `docs/research/adversarial-critique.md` (gesture-vocabulary dead code, bundled non-bisectable commits, contract-v2 wire measurement vs UX, G7 data-less anatomy labels, G9 over-engineering, mission pivot). Where a finding touches ground that document covered, it is marked ALREADY-DOCUMENTED.

---

## A. Executive Verdict

The design is **coherent at the decision layer and increasingly incoherent at the seams between decisions**. Accepted ADRs (0007, 0008, 0010, 0012) are genuinely implemented — geometry and time-transport are in the best shape of anything audited. But the frontier is drifting: code has quietly implemented half of a *Proposed* ADR (0011), silently *decided* the open gate of another (0009 — pairing is de facto bidirectional in code today), and the vision doc still mandates the pyramid the codebase is deleting.

The deeper problem: **all four ambitions live on long files, and the long-file (lazy) path is a second-class fork** that switches off processing, `event_average`, and LOD — and leaves `/events/detect` and the transform DAG un-guarded, so one detector click on a memmapped recording OOMs the worker the lazy path exists to protect.

Three highest risks:
1. Lazy-path fork: coupling (C) and filtered viewing (B) are unavailable or lethal on exactly the multi-GB recordings the ambitions target.
2. ADR-0009's "open gate" is already closed in code as bidirectional, with none of the echo/last-writer-wins protocol the ADR says bidirectional requires.
3. Single GIL-bound sync process with the only spec'd remedies (P4 pool) reverted — the wall that multi-probe (D) and wide-window spectral (B) hit together.

---

## §3 Verification one-liners (claims from the brief — verified before spending effort)

| # | Claim | One-line verdict |
|---|-------|------------------|
| (a) | roadmap pyramids vs ADR-0011 | **Still open, and worse than documented**: roadmap.md:150 still mandates pyramids; code simultaneously builds the ladder for eager tensors ([state.py:61](../../src/tensorscope/server/state.py#L61), :595) and bypasses it for lazy (:593); vision never reconciled → Finding F5. |
| (b) | AP×ML → ADR-0010 → ADR-0012 compose | **Resolved in code**: ML-major everywhere ([schema.py:16](../../src/tensorscope/core/schema.py#L16), state.py:1549, maskStore.ts:36, ChannelGridRenderer.ts:149 with display-offset correctly distinguished at :152); no AP-major stragglers found. |
| (c) | Feature-space deferred cleanly | **Clean**: zero feature-space code in `frontend/src`; inspect-event v1 fully present (`inspectWindow.ts`, `selectionStore.inspectMode`), render unverified (see F11). |
| (d) | contract-v2 migration real or debt trap | **Both**: wire-format v2 is real and complete; Phase 2 (dim-generic selection/registry) never started — v1 `SelectionDTO` ([models.py:19-28](../../src/tensorscope/server/models.py#L19)) and `_VIEW_REGISTRY` ([state.py:74-84](../../src/tensorscope/server/state.py#L74)) live → F7. |
| (e) | Channel-window disabled; overscan plan fixes it | **Confirmed / spec-only**: `CHANNEL_WINDOW_ENABLED = false` ([WorkspaceMain.tsx:277](../../frontend/src/components/views/WorkspaceMain.tsx#L277)); `channel-overscan-plan.md` has **zero** corresponding code (grep for channelOverscan/CHANNEL_OVERSCAN across frontend/src: empty; only the *time* overscan buffer exists in `useTimeNavigation.ts`). |
| (f) | Ripples unviewable, TF hardwired 0.5–30 Hz | **Stale**: A1 plumbing landed — `ExploreTabContent.tsx` fmin/fmax/nperseg inputs → `spectrogram_live_params` (useWorkspaceData.ts:299-305); the 30 Hz is now only a *default* ([models.py:271](../../src/tensorscope/server/models.py#L271), appStore.ts:292). Residual risk is feasibility/sequencing, not plumbing → F4, F8. |
| (g) | ADR-0009 pairing direction not encoded in code | **Claim is false**: bidirectional is de facto encoded — every `PUT /selection` is published ([selection.py:36](../../src/tensorscope/server/routers/selection.py#L36)) and `pairingStream.ts` applies incoming `selection_changed`/`viewport_changed` into the Zustand store → F1. |
| (h) | Coupling *metrics* unspec'd | **Confirmed**: zero PAC/comodulogram/co-occurrence anywhere in `src/`; only tensor-returning `triggered_*` transforms (builtins.py:874-959) and the `event_average` *view* — which refuses lazy sources (state.py:559-562) → F2/F3 and the C scorecard. |

---

## B. Findings (severity-ranked)

### CRITICAL

---

#### F1 — ADR-0009's "open gate" is already closed in code, silently, as bidirectional
**Type:** spec-vs-code · **Confidence: High** · **GENUINELY NEW**

ADR-0009 (Proposed) says the pairing direction is the crux that gates acceptance:

> "Pairing direction — the crux: Observe-only (Python reads browser) or bidirectional (Python can drive browser)? … Bidirectional needs last-writer-wins/echo protocol; client no longer unconditionally authoritative. **Must be decided before Accepted.**" (docs/adr/0009, Open Questions)

The code has already decided. Every selection PUT is broadcast:

- [routers/selection.py:36](../../src/tensorscope/server/routers/selection.py#L36): `state.publish("selection_changed", updated.model_dump())` (and `:47` for `viewport_changed`)

and the browser **applies** incoming external state to its own navigation store:

- [pairingStream.ts:64-72](../../frontend/src/api/pairingStream.ts#L64): `case "selection_changed": … useSelectionStore.getState().initFromDTO(msg.payload);`
- and `viewport_changed → setTimeWindow(…)` a few lines below.

Any Python client that PUTs `/api/v1/selection` **drives the browser today**. That is bidirectional pairing — shipped without the echo/LWW protocol the ADR itself says bidirectional requires. Meanwhile the browser still round-trips its *own* navigation through the same endpoint ([App.tsx:98](../../frontend/src/App.tsx#L98): `mutationFn: (payload) => api.updateSelection(payload)`), so in `--pair` mode two clients write and subscribe to the same channel with only an "onSuccess reconciles on mismatch" heuristic between them and an echo loop.

**Why it matters (A, and everything downstream):** ADR-0009 has been "Proposed, gated" since 2026-06-04 — 3.5 months — and it gates perf-navigation-plan D-NAV and the removal of the selection round-trip from the hot path (ambition A's fluid navigation). But the gate is fiction: reality already picked an answer. Every month the gate stays "open," code accretes around the undocumented answer and the eventual decision gets more expensive to change.

**Recommendation:** Write the one-page closure now: either (i) accept bidirectional, spec the origin-tag/echo-suppression protocol, and demote the browser's own PUT to the debounced fire-and-forget publish ADR-0009 already designed; or (ii) choose observe-only and delete the two `pairingStream` write-backs. Either is a day of work; the current state is the only wrong option.

---

#### F2 — `/events/detect` and the transform DAG have no lazy guard: one click OOMs the worker on long files
**Type:** spec-vs-code / gap · **Confidence: High** · **GENUINELY NEW**

The longfile hardening (commit `b50379b`, ADR-0011 context) carefully guards every *slice* path against full-tensor materialization of a memmap:

- processing: [state.py:533-546](../../src/tensorscope/server/state.py#L533) — "A lazy/memmap recording cannot run the full-tensor processing pipeline… OOM-killing the single worker (the exact failure lazy serving exists to avoid — the other lazy guards cover LOD, the windowed read cap, and the channel-scale, **but not this path**)"
- `event_average`: [state.py:551-562](../../src/tensorscope/server/state.py#L551) — clean 400
- LOD: state.py:593; windowed-read cap: state.py:1161

But the guard coverage stops at the slice layer. The detection endpoint hands the **full tensor** to cogpy with no check:

- [routers/events.py:84-88](../../src/tensorscope/server/routers/events.py#L84): `node = state.get_node(body.tensor_name); data = node.data; stream = detector.detect(data, body.params)`

`cogpy_ripple`/`cogpy_spindle`/`cogpy_burst` bandpass + envelope the whole array (CLAUDE.md documents `_ensure_fs` + bandpass), which materializes the entire multi-GB memmap into RAM — the *named* failure mode, reachable from a UI button. `grep -n "_is_lazy\|lazy"` across `routers/events.py`, `routers/transforms.py`, `routers/dag.py`, `routers/processing.py` returns **nothing**: the transform/DAG execution path (which also consumes `node.data` full-tensor) is equally unguarded.

**Why it matters (A + C):** Ambition C's workflow is *detect events → measure coupling*. On the 137-minute iEEG file the branch was validated against, step 1 kills the server. The lazy path's OOM-hardening is only as strong as its least-guarded endpoint.

**Recommendation:** Immediate: add the same `_is_lazy → 400` refusal to `/events/detect` and transform/DAG execution (an hour of work, symmetrical with state.py:551). Real fix: windowed/chunked detection (cogpy detectors over bounded blocks with overlap-and-stitch) — which is also the first brick of F3.

---

#### F3 — The lazy path is a second-class citizen, and all four ambitions live on long files
**Type:** gap / internal coherence · **Confidence: High** · **NEW framing** (individual limits are documented in code comments/handoffs; the *convergence* is not)

On a memmap-backed recording, verified in code, TensorScope loses:

| Capability | Status on lazy | Evidence |
|---|---|---|
| Processing (CMR/notch/bandpass/z-score) | unavailable, non-fatal note | state.py:533-546 |
| `event_average` (the one coupling view) | 400 | state.py:551-562 |
| Event **detection** | un-guarded OOM (F2) | routers/events.py:84-88 |
| Transforms / DAG (PSD, triggered_*) | un-guarded full-tensor read | routers/transforms.py, dag.py (no lazy refs) |
| LOD ladder | bypassed (by design) | state.py:593 |

What remains is raw-trace windowed viewing plus per-window spectral. But: ambition A is Neuroscope2 agility *on long files*; B's band views want notch/bandpass processing; C's coupling analysis needs detection + triggered averages *on the recordings where the physiology is* — nobody studies SO↔spindle↔ripple coupling on a 5-minute demo tensor. ADR-0011 waves at this in one parenthetical ("Windowed lazy processing is future work — ADR-0011", state.py:541) but **no design doc specs windowed processing, windowed detection, or windowed epoch-stacking**. Invariant 7 ("chunked or windowed rather than full-tensor", invariants.md §7) is currently satisfied by the lazy path only in the read direction; every compute feature violates or refuses it.

**Why it matters:** This is the single wall between the current architecture and the stated bar. The eager path has the features and can't hold the data; the lazy path holds the data and doesn't have the features.

**Recommendation:** Write the missing spec — "longfile compute parity": (1) guard rails now (F2), (2) windowed detection (block + overlap stitch; cogpy detectors are causal-ish filters, this is standard), (3) windowed `event_average` (epoch reads are *already* bounded windows around event times — it is the most tractable of the three and the one C needs first), (4) on-window processing (apply notch/CMR to the fetched window only, accepting edge effects, exactly what NeuroScope2 does).

---

### MAJOR

---

#### F4 — The two committed sequencing docs contradict each other, and the decided ripple profile is unimplementable in the order one of them prescribes
**Type:** spec-vs-spec / sequencing · **Confidence: High** · **GENUINELY NEW**

Side by side:

> `roadmap-coupling-tooling.md:43-49`: "4. **Track A2/A3 — viewing profiles** … ~$10. 5. **Track B — wavelet TF** … ***Optional, last.*** … Dependencies: A1 → A-profiles; C is independent (biggest); E* independent; **B independent**."

> `oscillation-coupling-plan.md:277-283`: "Track A (profiles): A1 → A2 → A3 (A1 foundational; **ripple profile needs B**) … Recommended order: **B then A then C.**"

And the Tier-3 *decided* profile values bind the ripple profile to the wavelet method:

> `oscillation-coupling-plan.md:262`: "Ripple = 100–250 Hz, spec 80–300 Hz, window ~0.6 s, **wavelet**, detector `cogpy_ripple`."

No wavelet/CWT code exists anywhere in `src/` (verified: grep for `cwt|wavelet` finds only ghostipy-multitaper references). So an implementer following `roadmap-coupling-tooling.md` (A2/A3 at step 4, B "optional, last" at step 5) reaches the ripple profile with `method="wavelet"` decided and unbuildable — and must guess: silently substitute mtm (contradicting a "don't re-litigate" Tier-3 decision), stub the profile, or pull B forward mid-batch. This is precisely the "underspecified enough that an implementer guesses wrong" failure mode, in an explicitly agent-decomposed pipeline (§4.4 of the vision).

**Why it matters (B):** Ripple-band viewing is ambition B's headline; the profile is its one-click path.

**Recommendation:** One-line fix in either doc: amend the Tier-3 ripple profile to "mtm (short nperseg) until B lands, then wavelet" — or move B ahead of A2/A3 in roadmap-coupling-tooling and delete "B independent."

---

#### F5 — Code implements half of a *Proposed* ADR while the vision doc mandates its opposite; both models now coexist in the tree
**Type:** spec-vs-vision + spec-vs-code (governance) · **Confidence: High** · Core tension ALREADY-DOCUMENTED (§3a, ADR-0011 itself); the code-ahead-of-status and dual-model state are NEW

The contradiction the brief flagged, verified verbatim:

> `docs/prompts/roadmap.md:148-152`: "Must support: chunked loading, **level-of-detail / multiresolution pyramids**, lazy derivation, explicit coordinate transforms."

> `docs/adr/0011:85`: "**Drop the precomputed multi-level LOD ladder** for timeseries" — Status (0011:9-12): "the decision is **not yet implemented**."

Except it *is* partly implemented, while the ADR is still Proposed:

- `MAX_WINDOW_S = 60` clamp shipped ([selectionStore.ts:95](../../frontend/src/store/selectionStore.ts#L95)) — ADR-0011 decision #1;
- lazy tensors bypass the pyramid entirely (state.py:593: "lazy/memmap: no full-tensor pyramid (Neuroscope2)") with a strided navigator overview (state.py:1118) — decisions #3/#4;
- meanwhile the eager path still builds the full `_LOD_LEVELS = (4_000, 16_000, 64_000)` ladder (state.py:61, :595) that ADR-0011 wants deleted.

So the tree holds **both** navigation models simultaneously, the ADR's status line is false, roadmap.md was never reconciled (no mention of any zoom cap; confirmed by search), and Invariant 8 ("docs updated in the same work stream", invariants.md §8) is violated twice over. For an agent-driven codebase where fresh sessions orient from these documents, a Proposed-but-half-shipped ADR and a MUST-level vision mandate pointing the other way is how the next autonomous batch re-introduces the pyramid or deletes the wrong half.

**Recommendation:** Accept ADR-0011 formally (its open questions have answers written into them already), annotate roadmap.md §4.3 ("superseded for the main trace by ADR-0011; pyramids remain out"), and schedule the eager-path ladder deletion or explicitly document the eager/lazy dual model as intended.

---

#### F6 — Ambition A's signature visual — the min/max "range" band — has no spec and no renderer
**Type:** gap · **Confidence: High** · Intent ALREADY-DOCUMENTED (handoff-20260609 next-steps, NeuroScope2 memory); the absence of any spec is the finding

The server already produces the right data: `downsample_time_axis` emits a true per-feature min/max envelope, two points per bucket (state.py:2055-2156). The frontend draws those interleaved extrema as a **plain zigzag line** — `TimeseriesSliceView.tsx` contains no band/fill/envelope rendering (verified: every `band`/`fill` hit is the bandpass-overlay feature or gain-fill math; uPlot's `bands`/fill API is unused). NeuroScope2's "Range" style — the filled band that makes oscillation bursts *visible at overview zoom* (ambition A, verbatim) — does not exist, and no design doc specs it: not ADR-0011 (which is about *fetching*), not timeseries-perf-plan, not multichannel-display-fixes. Unspecified: band-vs-line switching threshold (px-per-sample?), interaction with gain modes and the bandpass overlay, and whether the wire format should mark min/max pairs explicitly rather than relying on interleaving convention.

**Why it matters (A):** This is the one line-item of ambition A that is pure product surface — everything else (bounded zoom, memmap reads) shipped. Without it, overview zoom on decimated data shows aliased-looking zigzag, the exact failure NeuroScope2's Range style exists to avoid.

**Recommendation:** Half-page spec + a uPlot `bands` (or paths-builder) implementation; the data contract already delivers pairs, so this is frontend-only.

---

#### F7 — Contract-v2 Phase 2 stalled: the dim-generic core was the point, and the hardcoded axes are still load-bearing
**Type:** spec-vs-code (verification of §3d, with new consequence) · **Confidence: High**

Phase 1 (wire) is real: v2 encoder, worker decode, parity tests — done, and Phase-5-style v1 extractor cleanup happened. But the migration's *architectural* half never started:

- `SelectionDTO` is still `{time, freq, ap, ml, channel}` with `extra="forbid"` ([models.py:19-28](../../src/tensorscope/server/models.py#L19)) — the frontend now fills it with **dummies** (`selection: { time: 0, freq: 0, ap: 0, ml: 0, channel: null }` in `makeEventAverageRequest`, queries.ts:907-914), the classic signature of a vestigial contract that can't be deleted;
- `_VIEW_REGISTRY` remains a hand-keyed `dict[frozenset[str], list[str]]` ([state.py:74-84](../../src/tensorscope/server/state.py#L74)) that has kept accreting rows exactly as contract-v2.md predicted — `(time, channel)`, `(time, axis)` for trajectories — instead of the Phase-2 `required_dims` rules;
- `TensorSliceRequestDTO` axes are enumerated per-name (`time_range/freq_range/ap_range/ml_range/channels`, models.py:399-417).

**Why it matters (D, and Invariant 6):** Multi-probe shipped by *slot-name convention* (`timeseries_npx` overrides) on top of this; every new geometry (depth probes per ADR-0010, multi-shank, future 2-D NP) means another hand-edit of the frozenset table and another dummy-filled selection shape. The registry-model invariant (invariants.md §6) is drifting in exactly the "scattered conditionals" direction it warns about. This is a debt trap not because v1 remains, but because everything new keeps being *built on* v1's shape while Phase 2 sits "Proposed" — each addition raises the migration cost.

**Recommendation:** Either schedule Phase 2 before the next geometry-bearing feature, or formally descope it (amend contract-v2.md) and accept the enumerated-axes model as permanent — the worst option is the current implicit "later."

---

#### F8 — One GIL-bound sync process is the shared wall for B and D, and every spec'd remedy has been reverted or shelved
**Type:** scale-risk · **Confidence: High** · Diagnosis ALREADY-DOCUMENTED (perf-navigation-plan.md:22-39); the *status* — no live plan owns this — is the finding

Verified: slice routes are sync `def` ([routers/tensors.py:78-84](../../src/tensorscope/server/routers/tensors.py#L78)), so Starlette runs them on its threadpool where the GIL serializes CPU-bound numpy/cogpy work; `grep run_in_executor|threadpool` in `server/` finds nothing but the SSE queue. The remedies:

- P4 (process-pool offload for psd/spectrogram) — **implemented and reverted** (perf batch A, 2026-06-04);
- multichannel-display #4 (threadpool + request priority) — spec'd "highest risk, isolate," never built;
- roadmap-coupling-tooling.md:61 defers P4 as "only for wide-window heavy compute."

Then ambition D shipped: probe-lanes mode multiplies per-window requests (two lanes × timeseries/spectrogram/depth views), and the tracks handoff already measured the consequence — "HTTP/1.1 conn starvation delays lanes ~40 s on heavy sessions" (project memory, context-tracks). Ambition B's wide-window `spectrogram_live` at 60 s × 256 ch is "seconds, single GIL-bound worker" by the project's own account (handoff-20260609:65). These now compound: one wide spectral request head-of-line-blocks both probes' lanes. No currently-live spec owns concurrency; the deferral rationale ("narrow review fine") predates multi-probe shipping.

**Why it matters (B + D):** "No multi-second stalls" (bar A) fails precisely when B and D are used together — the coupling workflow this is all for.

**Recommendation:** Reopen the smallest slice of #4: `run_in_threadpool` is already implicit; the missing piece is the **priority lane** (bounded semaphore for expensive views so Tier-0 window slices never queue behind spectral) plus process-pool for the two spectral view types only. Re-derive P4's revert reason first — the revert is undocumented in the design corpus.

---

### MINOR

---

#### F9 — The two window caps don't compose for high-rate data
**Type:** spec-vs-code / scale-risk · **Confidence: High** · Partially ALREADY-DOCUMENTED (handoff-20260609 lists "adaptive MAX_WINDOW_S / MAX_LAZY_WINDOW_CELLS" as a next step; the failure mode is spelled out here)

Client cap is duration-based (`MAX_WINDOW_S = 60`, selectionStore.ts:95); server cap is cell-based (`MAX_LAZY_WINDOW_CELLS = 64_000_000`, state.py:73, enforced at :1161 as a 400). They agree only for LFP-rate data: 60 s × 2 kHz × 256 ch ≈ 30.7 M ✓, but 60 s × 30 kHz × 384 ch (Neuropixels AP band, ambition D's other probe) ≈ 691 M → every zoom-out past ~5.5 s is a 400 "zoom in" the client had no way to predict, since the clamp is fs/channel-blind. The client has `fs` and channel count in tensor meta; the clamp should be derived (`min(MAX_WINDOW_S, cells_budget/(fs·n_ch))`). Same fs-blindness in miniature: `MAX_INSPECT_WIDTH_S = 8` is documented safe only to ~7 kHz (inspectWindow.ts:28-34) and will 400 against `MAX_FULLRES_SAMPLES = 60_000` (state.py:66) on AP-band data.

---

#### F10 — Canvas verification is a treadmill, not a gate
**Type:** gap (process/architecture) · **Confidence: High** · Constraint ALREADY-DOCUMENTED (CLAUDE.md jsdom gotcha); the systemic pattern is the finding

Three consecutive handoffs each *owe* a `/verify-ui` pass (20260606: freq-stick "fixed in CODE, NOT headless-confirmed" + canvas pass owed; 20260607: same two items still owed; 20260609: "Inspect-event v1 rendering is UNVERIFIED"). Features ship render-unverified serially and the debt rolls forward — the owed list is growing, not shrinking. The pieces for an automated gate exist (playwright MCP, `/verify-ui` drawn-pixel probes, `make audit-ui` headless launch) but nothing specs a repeatable visual-regression suite (golden screenshots per view against the demo dataset, run as a release gate). For a canvas-heavy app whose stated verification story is "a human must eyeball it," this is the difference between the ambitions being *demonstrable* and being *believed*.

---

#### F11 — Invariant 7 vs the eager default: the invariant describes the exception
**Type:** internal coherence · **Confidence: Med** · GENUINELY NEW (small)

Invariant 7: "interactive views should request slices, windows, chunks, or reduced summaries **instead of materializing entire recordings by default**" (invariants.md §7). The default (eager) path materializes the entire recording at load, caches a second full-tensor processed copy (`_processed_cache`), and builds full-tensor LOD + channel-scale passes; ADR-0009 even cites "the app is single-user and **RAM-resident**" as an enabling fact. Only the lazy path honors the invariant — and it loses the feature set (F3). Not a bug, but the invariant should say what is actually held sacred (bounded *interactive* reads? bounded *per-request* work?) so future ADRs stop citing it and its negation simultaneously.

---

#### F12 — `event_average`'s epoch reads are already windowed; the lazy refusal is broader than the algorithm requires
**Type:** gap (opportunity) · **Confidence: Med** · GENUINELY NEW

The lazy 400 at state.py:551-562 justifies itself by "stacks epochs from across the WHOLE recording." But each epoch is a *bounded lag-window read at an event time* — on a memmap that is exactly the access pattern the lazy path is good at (N events × small windows, each within a per-read cap). The genuinely full-tensor part is the mask NaN-fill, which could be applied per-epoch. This is the cheapest real step toward ambition C on long files and could cut F3's scope: windowed `event_average` needs no new abstraction, only a bounded-epoch loop and a per-epoch cap check. (Not verified to the line inside `_slice_event_average`'s stacker — hence Med.)

---

## C. Ambition-Reachability Scorecard

| Ambition | Status | Single biggest threat |
|---|---|---|
| **A — Neuroscope2-class long-file agility** | 🟡 **Yellow** | The lazy fork (F3): bounded-zoom memmap serving works and is live-validated, but the "range" band is unbuilt (F6), channel windowing is disabled pending a spec-only overscan plan (§3e), and filtered viewing is off on lazy files. The *fetch* architecture arrived; the *display and compute* half hasn't. |
| **B — Ripple-band spectral viewing** | 🟡 **Yellow** | Sequencing snarl F4 + compute wall F8. Plumbing is done (fmin/fmax UI → server); mtm to 250 Hz is manually reachable today with a short nperseg. But the decided ripple *profile* requires an unbuilt wavelet path, and wide-window spectral is seconds-per-request on one GIL-bound worker. |
| **C — Quantitative coupling metrics** | 🔴 **Red** | Nothing exists above the tensor layer — no PAC, no co-occurrence, no metric endpoint (§3h, confirmed) — and the ingredients that do exist (`event_average`, detection) are refused or lethal on lazy files (F2/F3/F12). This ambition currently has no architecture, only adjacent views. |
| **D — Multi-probe shared axis** | 🟡 **Yellow** | F8. Per-panel routing shipped and is genuinely wired (stale memory claim corrected); TTL-aligned sessions work. The wall is one process serializing two lanes' worth of requests, plus Phase-2 debt (F7) making every new probe geometry a hand-edit, and cap mismatch (F9) breaking AP-band data. |

---

## D. If You Build One Thing Next

**Write and ship the "longfile compute parity" spec (F3), with F2's guards as its first commit and windowed `event_average` (F12) as its second.**

Rationale over the alternatives: F1's ADR-0009 closure is important but is a *documentation-and-deletion* day, not a build (do it this week regardless); F8's priority lane matters but only bites when B and D are exercised together. F3 is the load-bearing gap: **all four ambitions converge on multi-GB recordings, and that is the one place the architecture currently forfeits its feature set.** The sequence inside the spec pays out incrementally — (1) lazy guards on detect/transforms stop the one-click OOM immediately; (2) windowed epoch-stacking makes `event_average` (the seed of ambition C) work on real recordings with no new abstraction; (3) windowed detection unlocks the detect→filter→couple loop; (4) on-window processing (NeuroScope2's own model — filter what you fetched) restores band viewing on long files. Each step is bounded, test-gated, and none requires resolving any open ADR first.

Secondary actions, in order: close ADR-0009 (F1, one page + two small diffs); reconcile the one-line ripple-profile contradiction before the next ultra-batch runs (F4, five minutes); accept ADR-0011 and annotate roadmap.md (F5, one hour).
