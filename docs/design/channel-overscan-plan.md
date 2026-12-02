# Channel-overscan: re-enable the channel-window fetch without the scroll regression

**Status:** Proposed — 2026-06-09. Implements ADR-0011 Phase 1 (channel-windowed
fetch), which is coded but **disabled** (`CHANNEL_WINDOW_ENABLED = false`,
[WorkspaceMain.tsx:276](../../frontend/src/components/views/WorkspaceMain.tsx#L276))
because windowing the fetch turned instant client-side channel scroll into a
per-scroll server refetch.

## Why (the regression, diagnosed)

ADR-0011 Phase 1 sends `channels=[visible 16-channel band]` so the server slices +
decimates only the drawn channels instead of all 256/384. The server primitive
(`request.channels → isel(channel=…)`) exists and is locked by
[tests/test_channel_window.py](../../tests/test_channel_window.py) (subset
correctness + the per-channel display scale aligning **by label** to the subset).

But enabling it regressed UX: `computeChannelWindow(total, firstChannel, N)` keys
the fetch on `firstChannel`, so every `[` / `]` scroll step (which previously just
re-sliced the already-loaded full channel set **client-side**) became a new query
key → a **server round-trip per scroll step**. The server is faster *per window*,
but the scroll *felt* laggy because each step now waits on the network.

## The fix: lift the proven time-overscan pattern onto the channel axis

This is **exactly** the problem time-pan already solved (P7). The visible time
window pans inside a 2× **overscan buffer** held in a `ref`; a fresh fetch fires
only when the gesture *leaves* the loaded buffer
([useTimeNavigation.ts:142-150](../../frontend/src/components/views/useTimeNavigation.ts#L142-L150),
helpers `overscanBuffer` / `isWithinLoadedBuffer`). Channel scroll gets the same
treatment: **fetch a wider channel band than is drawn, slice the visible 16
client-side, refetch only when scroll leaves the loaded band.**

This is also the NeuroScope2 navigation model (CellExplorer `NeuroScope2.m`,
verified from source — see `reference_neuroscope2_navigation.md`): NS2 keeps the
window's samples loaded and reads only the newly-exposed sliver on pan
("intelligent windowing"). NS2 itself reads **all** channels per window and
selects a display subset client-side; channel-windowing the *fetch* is a
TensorScope-specific transfer/decode optimization, so overscan is what reconciles
the two — fetch a generous channel band, scroll within it locally.

## Design

### Frontend — channel buffer (mirror of the time buffer)

Add to `queries.ts` (next to `computeChannelWindow`), unit-tested like
`overscanBuffer`/`isWithinLoadedBuffer`:

```ts
// Discrete-index analogue of overscanBuffer. Returns the [start, end) channel
// band to FETCH — wider than the N drawn channels by `overscan` rows on each
// side — clamped to [0, total]. Returns null when windowing is pointless
// (total ≤ nVisible + 2·overscan ⇒ just fetch all).
export function channelOverscanBand(
  total: number, firstChannel: number, nVisible: number,
  overscan = CHANNEL_OVERSCAN,   // e.g. nVisible (a full extra screen each side)
): { start: number; end: number; channels: number[] } | null

// True when [first, first+nVisible) is fully inside the loaded band — scroll
// needs no refetch.
export function isWithinChannelBand(
  firstChannel: number, nVisible: number, band: { start: number; end: number },
): boolean
```

In `WorkspaceMain` (replacing the disabled `CHANNEL_WINDOW_ENABLED` block): hold
the loaded band in a `useRef`, recomputed only when `isWithinChannelBand` is
false — identical control-flow to `bufferRef` in `useTimeNavigation`. Pass the
band's `channels` to the fetch (`channelWindow.channels`) and the band's `start`
to the view so `TimeseriesSliceView` slices the visible `[firstChannel,
+N_VISIBLE)` out of the loaded band client-side. The view already accepts a
`channelWindow={start,total,channels}` prop and slices relative to it
([TimeseriesSliceView.tsx:476-493](../../frontend/src/components/views/TimeseriesSliceView.tsx#L476-L493))
— it just needs `start` = band start, not the visible first channel, and the
local slice offset = `firstChannel − band.start`.

### Backend — already done

`request.channels → isel(channel=…)` exists; `compute_channel_scale` /
`zscore_offset` align the per-channel display scale **by label** so a windowed
channel keeps its window-independent amplitude (locked by
`tests/test_channel_window.py`). No backend change needed for the eager path.

## Interactions to respect (don't regress these)

1. **Lazy/memmap cap.** A wider channel band × the (already 2×-overscanned) time
   buffer multiplies the windowed cell count. Verify `band_width × time_buffer ×
   fs` stays under `MAX_LAZY_WINDOW_CELLS` (64 M); if a generous overscan can
   breach it, clamp `CHANNEL_OVERSCAN` adaptively (derive from
   `MAX_LAZY_WINDOW_CELLS / (time_samples)`), and prefer narrowing channel
   overscan over time overscan (time-pan is the more frequent gesture).
2. **Scale-by-label.** Keep passing the *full*-tensor channel scale; the subset
   must index it by channel **label**, never positional — the existing test pins
   this; a band that starts mid-tensor would silently mis-scale if sliced
   positionally.
3. **Query-key stability.** The fetch key must be the **band** (`start,end`), not
   `firstChannel` — that is the whole point. A scroll within the band must NOT
   change the key (the bug being fixed).
4. **Decode cost.** Decoding a wider band each refetch is more work per fetch but
   far fewer fetches; net win as long as the band is bounded (≈3·N_VISIBLE, not
   "all"). Don't let overscan grow to the full channel count or it degenerates to
   today's ship-everything.

## File-level change list

- `frontend/src/api/queries.ts` — add `channelOverscanBand` + `isWithinChannelBand`
  (+ `CHANNEL_OVERSCAN` const). Keep `computeChannelWindow` or fold it in.
- `frontend/src/api/queries.test.ts` — band math, clamp at edges, the "pointless ⇒
  null" case, "scroll within band reuses, scroll past it recomputes".
- `frontend/src/components/views/WorkspaceMain.tsx` — replace the
  `CHANNEL_WINDOW_ENABLED=false` block with the `useRef`-held band; pass
  `channelWindow={band}`.
- `frontend/src/components/views/TimeseriesSliceView.tsx` — slice the visible band
  at `firstChannel − band.start` (today it assumes `channelWindow.start ==
  firstChannel`).
- (maybe) `useWorkspaceData.ts` — thread the band's `channels` to the request,
  unchanged contract.

## Verification (owed — needs the live app)

jsdom can't render canvas, so the win is **scroll feel**, not a unit assertion.
On the live app (`/verify-ui` on `:5173`, or the spikesort long-file launcher):

1. `[` / `]` scroll **within** the band → **no** network request (check
   `browser_network_requests`); trace updates instantly.
2. Scroll **past** the band edge → exactly **one** refetch, then smooth again.
3. Channel amplitudes are stable across the refetch boundary (scale-by-label).
4. On the 256-ch long file: first-window fetch transfers ~N_VISIBLE+overscan
   channels, not 256 — confirm payload size dropped (the ADR-0011 Phase-1 goal).

## Out of scope

- The min/max "Range" filled-band plot style (separate toggle; NS2 Style 2).
- Spectral-view channel windowing (psd_live / spectrogram_live keep full set).
- Adaptive `MAX_WINDOW_S` (handoff item #5).
