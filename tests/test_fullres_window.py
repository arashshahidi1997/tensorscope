"""Full-resolution (un-decimated) window slicing — the "inspect one event at
high resolution" backend (adversarially-approved minimal v1).

Two guarantees, plus a non-regression check on the normal decimation path:

  1. ``downsample=NONE`` is *truly* full-rate: even when the window is wide
     enough that the P2 LOD re-slice would normally swap in a coarse precomputed
     level, a NONE request bypasses LOD and returns the EXACT raw sample count.
  2. ``downsample=NONE`` is *bounded*: a window above ``MAX_FULLRES_SAMPLES``
     raises ValueError (→ HTTP 400) so a frontend bug can't OOM the server.
  3. The normal ``downsample=MINMAX`` path is unaffected — still LOD-eligible
     and still decimates to the point budget.
"""
from __future__ import annotations

import numpy as np
import pytest
import xarray as xr

from tensorscope.server.models import (
    DownsampleMethod,
    SelectionDTO,
    TensorSliceRequestDTO,
)
from tensorscope.server.state import (
    MAX_FULLRES_SAMPLES,
    apply_slice_request,
    downsample_time_axis,
)

FS = 1000.0


def _tensor(n: int, n_ch: int = 4) -> xr.DataArray:
    """A (time, channel) tensor of ``n`` samples at ``FS`` Hz."""
    t = np.arange(n) / FS
    rng = np.random.default_rng(0)
    data = rng.normal(0.0, 1.0, size=(n, n_ch)).astype(np.float64)
    return xr.DataArray(
        data, dims=("time", "channel"),
        coords={"time": t, "channel": np.arange(n_ch)}, attrs={"fs": FS},
    )


def _lod_provider(da: xr.DataArray):
    """A P2-style LOD ladder over ``da`` (ascending resolution), mirroring
    ServerState._get_lod_levels so we can prove LOD does / doesn't engage."""
    time_len = int(da.sizes["time"])
    levels = []
    for target in (4_000, 16_000, 64_000):
        if target >= time_len:
            continue
        levels.append((target, downsample_time_axis(da, target, DownsampleMethod.MINMAX)))
    return lambda: levels


def _req(
    downsample: DownsampleMethod,
    t0: float,
    t1: float,
    max_points: int = 2_000,
    view_type: str = "timeseries",
):
    return TensorSliceRequestDTO(
        view_type=view_type,
        selection=SelectionDTO(time=t0, freq=0.0, ap=0, ml=0),
        time_range=[t0, t1],
        max_points=max_points,
        downsample=downsample,
    )


def test_downsample_none_returns_exact_raw_sample_count_bypassing_lod() -> None:
    """A wide window that WOULD trigger LOD for minmax must, under NONE, return
    every raw sample in the window (LOD bypassed, no decimation)."""
    n = 120_000  # > 4 * max_points and > top LOD level → LOD would normally fire
    da = _tensor(n)
    lod = _lod_provider(da)

    # Sanity: with minmax, this window IS LOD-eligible (and decimated).
    # Keep < MAX_FULLRES_SAMPLES so the NONE cap doesn't fire (separate test).
    t0, t1 = 5.0, 45.0  # 40 s window = 40_000 raw samples (< 60_000 cap)
    expected_window_n = int(da.sel(time=slice(t0, t1)).sizes["time"])
    assert expected_window_n > 4 * 2_000  # LOD guard would trip for minmax

    # timeseries view IS in the LOD-eligible set, so this is the case that
    # proves the NONE guard bypasses LOD: full window count, not the LOD level.
    out = apply_slice_request(
        da, _req(DownsampleMethod.NONE, t0, t1, view_type="timeseries"), lod_provider=lod
    )
    assert int(out.sizes["time"]) == expected_window_n

    # Contrast: same window + lod under minmax DOES engage LOD / decimate, so the
    # count drops well below the full window. (Confirms LOD really would fire.)
    out_mm = apply_slice_request(
        da, _req(DownsampleMethod.MINMAX, t0, t1, view_type="timeseries"), lod_provider=lod
    )
    assert int(out_mm.sizes["time"]) < expected_window_n

    # And on a view with no z-score *display* transform (raster), the NONE values
    # are the literal raw window — no decimation envelope applied.
    out_raw = apply_slice_request(da, _req(DownsampleMethod.NONE, t0, t1, view_type="raster"))
    raw = da.sel(time=slice(t0, t1))
    assert int(out_raw.sizes["time"]) == expected_window_n
    # Compare label-aligned (raster may transpose dim order) — same raw samples.
    np.testing.assert_array_equal(
        np.asarray(out_raw.transpose("time", "channel").values),
        np.asarray(raw.values),
    )


def test_downsample_none_over_cap_raises() -> None:
    """A NONE window above MAX_FULLRES_SAMPLES must raise ValueError (→ 400)."""
    n = MAX_FULLRES_SAMPLES + 50_000
    da = _tensor(n)
    # Whole-tensor window = n samples > cap.
    t0 = 0.0
    t1 = float(da.coords["time"].values[-1])
    with pytest.raises(ValueError, match="full-resolution window too large"):
        apply_slice_request(da, _req(DownsampleMethod.NONE, t0, t1))


def test_downsample_none_at_cap_is_allowed() -> None:
    """A window exactly at the cap is permitted (boundary is strict >)."""
    da = _tensor(MAX_FULLRES_SAMPLES)
    t0 = 0.0
    t1 = float(da.coords["time"].values[-1])
    out = apply_slice_request(da, _req(DownsampleMethod.NONE, t0, t1))
    assert int(out.sizes["time"]) == MAX_FULLRES_SAMPLES


def test_minmax_path_unaffected_still_decimates_via_lod() -> None:
    """The normal minmax request still engages LOD / decimates to the budget,
    and is NOT subject to the full-res cap."""
    n = 120_000
    da = _tensor(n)
    lod = _lod_provider(da)
    t0, t1 = 5.0, 55.0
    budget = 2_000

    out = apply_slice_request(
        da, _req(DownsampleMethod.MINMAX, t0, t1, max_points=budget), lod_provider=lod
    )
    # Decimated down toward the budget — far fewer than the ~50_000 raw samples.
    raw_window_n = int(da.sel(time=slice(t0, t1)).sizes["time"])
    assert int(out.sizes["time"]) < raw_window_n
    assert int(out.sizes["time"]) <= 2 * budget
