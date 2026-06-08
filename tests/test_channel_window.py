"""Channel-windowed timeseries fetch (ADR-0011 Phase 1).

The frontend draws only ~16 channels but historically fetched all of them; the
fix is to send ``channels=[visible band]`` so the server slices + decimates only
those. The server primitive (``request.channels`` → ``isel(channel=…)``) already
exists; these tests lock the two properties Phase 1 relies on:

  1. ``channels`` returns exactly the requested subset (right coords, right data).
  2. The per-channel display scale — computed over ALL channels — **aligns by
     label** to a channel subset, so a windowed channel keeps its
     window-independent amplitude (the contract `zscore_offset` documents).
"""
from __future__ import annotations

import numpy as np
import xarray as xr

from tensorscope.server.models import SelectionDTO, TensorSliceRequestDTO
from tensorscope.server.state import (
    apply_slice_request,
    compute_channel_scale,
    zscore_offset,
)

FS = 1000.0


def _ramp_amplitude_tensor(n_ch: int = 8, n: int = 4000) -> xr.DataArray:
    """``n_ch`` channels where channel k has amplitude ∝ (k+1) — so each channel
    has a DISTINCT robust scale, making a mis-aligned scale observable."""
    t = np.arange(n) / FS
    rng = np.random.default_rng(0)
    cols = [
        (k + 1) * np.sin(2 * np.pi * 5 * t) + rng.normal(0, 0.01, n)
        for k in range(n_ch)
    ]
    data = np.stack(cols, axis=1).astype(np.float64)
    return xr.DataArray(
        data, dims=("time", "channel"),
        coords={"time": t, "channel": np.arange(n_ch)}, attrs={"fs": FS},
    )


def _raster_req(channels=None, max_points=100_000) -> TensorSliceRequestDTO:
    return TensorSliceRequestDTO(
        view_type="raster",
        selection=SelectionDTO(time=1.0, freq=0.0, ap=0, ml=0),
        time_range=[0.0, 2.0],
        max_points=max_points,
        channels=channels,
    )


def test_channels_returns_exactly_the_requested_subset() -> None:
    da = _ramp_amplitude_tensor()
    want = [5, 6, 7]
    full = apply_slice_request(da, _raster_req())
    sub = apply_slice_request(da, _raster_req(channels=want))

    # The subset has exactly the requested channels, in order.
    assert list(np.asarray(sub.coords["channel"].values)) == want
    assert full.sizes["channel"] == 8

    # And the subset's data equals the corresponding rows of the full fetch
    # (same windowing + decimation, just fewer channels) — no off-by-one.
    full_sub = full.sel(channel=want)
    np.testing.assert_allclose(np.asarray(sub.values), np.asarray(full_sub.values))


def test_full_channel_scale_aligns_by_label_to_a_subset() -> None:
    """A scale computed over ALL channels must normalize a channel subset exactly
    as a pre-subset scale would — i.e. channel k is divided by scale[k], not by
    some wrong channel. This is what makes channel-windowing safe with the
    window-independent display scale (`zscore_offset` docstring / fix #2)."""
    da = _ramp_amplitude_tensor()
    center, scale = compute_channel_scale(da)  # full 8-channel (center, scale)

    # Channel k's scale should track its amplitude ∝ (k+1).
    s = np.asarray(scale.values)
    assert s[7] > s[0]  # sanity: distinct per-channel scales

    want = [5, 6, 7]
    sub = da.isel(channel=want)
    out_full_scale = zscore_offset(sub, center=center, scale=scale)
    out_pre_subset = zscore_offset(
        sub, center=center.sel(channel=want), scale=scale.sel(channel=want)
    )
    # Passing the FULL-channel scale to a 3-channel slice == passing the
    # pre-subset scale: xarray aligned by label, no mis-normalization.
    np.testing.assert_allclose(
        np.asarray(out_full_scale.values), np.asarray(out_pre_subset.values)
    )


def test_timeseries_channel_window_runs_with_full_scale() -> None:
    """End-to-end shape check: a timeseries request with a channel window and a
    full-channel display scale returns exactly the windowed channels."""
    da = _ramp_amplitude_tensor()
    center, scale = compute_channel_scale(da)
    req = TensorSliceRequestDTO(
        view_type="timeseries",
        selection=SelectionDTO(time=1.0, freq=0.0, ap=0, ml=0),
        time_range=[0.0, 2.0],
        max_points=2000,
        channels=[2, 3, 4, 5],
    )
    out = apply_slice_request(da, req, channel_scale=(center, scale))
    assert out.sizes["channel"] == 4
    assert list(np.asarray(out.coords["channel"].values)) == [2, 3, 4, 5]
