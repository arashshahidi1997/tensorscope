# ADR-0012: ML-major grid flatten convention (channel = ml·n_ap + ap)

## Title

Standardize the grid↔channel flatten and the channel-mask flat id on the
**ML-major** convention — `channel = ml_idx * n_ap + ap_idx`, the natural
C-order of the canonical `(time, ML, AP)` layout — matching cogpy's native iEEG
grid, and serve grids dim-order-robustly with numpy (no `xr.stack`/`unstack`).

## Status

**Accepted** — 2026-06-09. Implemented backend + frontend; gated tsc · frontend
497 · backend 707. Live `/verify-ui` on the long-file iEEG app owed (jsdom can't
render canvas). Refines [ADR-0010](./0010-channel-native-canonical-geometry.md)
(channel-native canonical) by fixing the flatten/major-minor direction.

## Context

A real 16×16 iEEG grid surfaced two coupled bugs: the spatial map looked
**transposed** and **channel masking targeted the wrong cells**.

Root cause — two convention systems that never met:

- **cogpy serves grids ML-major.** `ieeg_io.from_file(grid=True)` returns
  `dims=("time","ML","AP")` with `channel = ml*n_ap + ap` (verified in cogpy
  source: `arr.reshape((n_time, n_ml, n_ap))`). ML = display columns, AP = rows.
  The server stores this **as-is** — `validate_and_normalize_grid` (which would
  reorder) is **not** called on the served path.
- **Everything downstream assumed AP-major** `(time, AP, ML)`, `channel =
  ap*n_ml + ml`: `core.schema`, the channel-mask (`_apply_channel_mask_nan`),
  the raster flatten (`stack(channel=("AP","ML"))`), and every frontend flat-id
  (`ap*nML + ml`).

On a `(time, AP, ML)` tensor the two happen to agree on the cell; on the real
`(time, ML, AP)` data, `_apply_channel_mask_nan` built a `(n_ap, n_ml)` mask and
**positionally** `reshape`d it onto the `(ML, AP)` axes — scrambling AP↔ML. A
square grid hides it; a non-square grid does not (proven:
`tests/test_channel_mask.py::test_mask_ml_major_and_dim_order_robust`).

Owner calls (2026-06-09): (1) the data convention is **ML major, AP minor**;
(2) prefer numpy over `xr.stack`/`unstack` on hot/flatten paths (the MultiIndex
is slow and obscures the flatten order — it was an accomplice to the drift).

## Decision

1. **Canonical grid order = `(time, ML, AP)`; flat channel id = `ml*n_ap + ap`**
   (natural C-order of `(ML, AP)`). `validate_and_normalize_grid` now normalizes
   to `(time, ML, AP)`; `flatten_grid_to_channels` / `to_channel_native` flatten
   ML-major **via numpy** (`transpose("time","ML","AP")` + `reshape(t, -1)`), no
   `stack`. Per-channel coords: `ML = repeat(ml, n_ap)`, `AP = tile(ap, n_ml)`.
2. **`_apply_channel_mask_nan` is ML-major AND dim-order-robust** — it builds the
   `(ML, AP)` mask and places it onto the tensor's real ML/AP axes by label
   (`dims.index`), so it is correct whether the served tensor is `(…, ML, AP)` or
   `(…, AP, ML)`. No positional reshape.
3. **Frontend flat-id flipped to `ml*nAP + ap`** everywhere it is a *channel id*:
   `maskStore` (row/col/interior toggles — `toggleRow(.., nAP, nML)`,
   `toggleCol(.., nAP)`), `MaskPanel`, `ChannelGridRenderer` (cell map / mask
   lookup / `hitTest`), `SpatialMap`/`PSDSpatial`/`Propagation*` views,
   `colorRange.unmaskedCellRange(.., nAP, ..)`, `probeLayout.buildRegionResolver(..,
   nAP)`, `TimeseriesSliceView` region lookup. **Display indices are NOT flat ids
   and stay** — canvas `x = ml·cellW, y = ap·cellH`, and the ImageData buffer
   offset `(ap·nML + ml)·4` (row=ap, col=ml) are display/buffer math, untouched.

## Consequences

- Masking lands on the correct electrode and the spatial map orients correctly on
  real `(time, ML, AP)` iEEG grids; square-grid tests no longer hide swaps.
- The mask is robust to either spatial dim order, so a future normalize (or its
  absence) can't reintroduce the scramble.
- The raster/channel flatten drops `xr.stack` for a numpy reshape — faster and
  the order is explicit at the call site.
- **Wire-coordinated change:** the mask flat-id is a frontend↔backend contract;
  both ends flipped together. Persisted masks from before this change
  (`localStorage tensorscope:masks:v1`) carry AP-major ids and will mask the
  transposed cells until cleared — acceptable (masks are per-session scratch).
- Display/ImageData indices intentionally diverge from the channel id; the
  distinction is commented at each site to prevent a future "consistency" sweep
  from wrongly flipping them.

## Alternatives considered

- **Normalize at load to AP-major `(time, AP, ML)`** (1-line transpose, smallest
  diff, existing code "just works"): rejected — it contradicts the data's native
  ML-major convention and keeps `stack`/`unstack`.
- **Minimal mask-only patch** (make `_apply_channel_mask_nan` label-correct, leave
  the AP-major-vs-ML-major mismatch): rejected — leaves the impedance mismatch and
  the channel-native order disagreeing with the physical file order.
