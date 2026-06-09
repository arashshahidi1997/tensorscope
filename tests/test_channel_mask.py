"""Tests for the per-tensor channel-mask feature."""
from __future__ import annotations

import numpy as np
import pytest
import xarray as xr
from fastapi.testclient import TestClient

from tensorscope.io.assemble import prepare_planar_probe
from tensorscope.server.app import create_app
from tensorscope.server.models import (
    ProcessingParamsDTO,
    SelectionDTO,
    SpectrogramLiveParamsDTO,
    TensorSliceRequestDTO,
)
from tensorscope.server.state import (
    _grid_footprint_nanmedian,
    apply_processing,
    apply_slice_request,
    create_server_state,
)


def _make_grid(n_time: int = 800, n_ap: int = 4, n_ml: int = 4, fs: float = 100.0) -> xr.DataArray:
    t = np.arange(n_time) / fs
    rng = np.random.default_rng(13)
    data = rng.normal(0, 1, (n_time, n_ap, n_ml))
    return xr.DataArray(
        data,
        dims=("time", "AP", "ML"),
        coords={"time": t, "AP": np.arange(n_ap), "ML": np.arange(n_ml)},
        attrs={"fs": fs},
    )


def test_mask_ml_major_and_dim_order_robust() -> None:
    """Regression (ADR-0012): the channel-mask flat id is ML-major
    (``channel = ml*n_ap + ap``) and lands on the correct cell regardless of the
    served grid's spatial dim order. A square 4×4 grid hides AP↔ML swaps, so use
    a NON-square grid (n_ap=3, n_ml=4) and serve it both ways. The real iEEG
    loader serves (time, ML, AP); a positional reshape would scramble it."""
    N_AP, N_ML = 3, 4
    fid = 2 * N_AP + 1  # ml=2, ap=1  →  cell (ap=1, ml=2)
    for dims in (("time", "AP", "ML"), ("time", "ML", "AP")):
        shape = (5, N_AP, N_ML) if dims[1] == "AP" else (5, N_ML, N_AP)
        arr = np.zeros(shape)
        for ap in range(N_AP):
            for ml in range(N_ML):
                idx = (slice(None),) + ((ap, ml) if dims[1] == "AP" else (ml, ap))
                arr[idx] = ap * 10 + ml  # value encodes position
        grid = xr.DataArray(
            arr, dims=dims,
            coords={"time": np.arange(5) / 100.0, "AP": np.arange(N_AP), "ML": np.arange(N_ML)},
            attrs={"fs": 100.0},
        )
        req = TensorSliceRequestDTO(
            view_type="spatial_map", selection=SelectionDTO(time=0.0, freq=0.0, ap=0, ml=0),
            time_range=(0.0, 0.05),
        )
        out = apply_slice_request(grid, req, masked_ids=[fid])
        v = out.transpose("AP", "ML").values
        nan_cells = list(zip(*np.where(np.isnan(v))))
        assert nan_cells == [(1, 2)], f"{dims}: masked {nan_cells}, expected [(1, 2)]"


# ── server-state mask storage ────────────────────────────────────────────


def test_set_channel_mask_dedupes_and_sorts() -> None:
    state = create_server_state(_make_grid(), tensor_name="lfp")
    out = state.set_channel_mask("lfp", [3, 1, 1, 0, 5])
    assert out == [0, 1, 3, 5]
    assert state.channel_mask_for("lfp") == [0, 1, 3, 5]


def test_set_channel_mask_drops_empty_keys() -> None:
    state = create_server_state(_make_grid(), tensor_name="lfp")
    state.set_channel_mask("lfp", [1, 2])
    state.set_channel_mask("lfp", [])
    assert state.channel_mask_for("lfp") == []
    assert "lfp" not in state.channel_masks


def test_set_channel_mask_unknown_tensor_raises() -> None:
    state = create_server_state(_make_grid(), tensor_name="lfp")
    with pytest.raises(KeyError):
        state.set_channel_mask("missing", [0])


# ── slice-path: mask NaNs cells in spatial_map output ────────────────────


def test_spatial_map_masked_cells_become_nan() -> None:
    grid = _make_grid()
    state = create_server_state(grid, tensor_name="lfp")
    state.set_channel_mask("lfp", [0, 5])  # (ap=0, ml=0) and (ap=1, ml=1) on 4x4 grid (n_ml=4)

    request = TensorSliceRequestDTO(
        view_type="spatial_map",
        selection=SelectionDTO(time=1.0, freq=0.0, ap=0, ml=0),
        time_range=(0.0, 4.0),
    )
    masked_ids = state.channel_masks.get("lfp", [])
    da = apply_slice_request(grid, request, masked_ids=masked_ids)
    arr = np.asarray(da.values)
    # Decode flat ids back to (ap, ml) pairs — ML-major: channel = ml*n_ap + ap
    n_ap = int(da.sizes["AP"])
    for fid in [0, 5]:
        ml, ap = divmod(fid, n_ap)
        assert np.isnan(arr[ap, ml]), f"expected NaN at ({ap}, {ml})"
    # Non-masked cells stay finite
    assert np.isfinite(arr[3, 3])


# ── slice-path: psd_average uses skipna so non-spatial output stays finite ──


def test_psd_average_time_collapse_is_skipna() -> None:
    """psd_average mean over time uses skipna=True, so masked cells (NaN'd
    across the entire time axis) become NaN in the (AP, ML) output but
    don't poison neighbours."""
    # Pre-compute a (time, AP, ML) tensor that already plays the role of a
    # PSD-style array (psd_average just collapses time, doesn't compute PSD).
    grid = _make_grid()
    request = TensorSliceRequestDTO(
        view_type="psd_average",
        selection=SelectionDTO(time=2.0, freq=0.0, ap=0, ml=0),
        time_range=(0.0, 4.0),
    )
    da = apply_slice_request(grid, request, masked_ids=[5])
    arr = np.asarray(da.values)
    n_ap = int(da.sizes["AP"])
    ml, ap = divmod(5, n_ap)  # ML-major: channel = ml*n_ap + ap
    assert np.isnan(arr[ap, ml])
    assert np.isfinite(arr[0, 0])


# ── slice-path: psd_live FFT zeroes NaN input then NaNs masked output ────


def test_psd_live_masked_channels_output_nan() -> None:
    grid = _make_grid(n_time=2000)
    request = TensorSliceRequestDTO(
        view_type="psd_live",
        selection=SelectionDTO(time=10.0, freq=10.0, ap=0, ml=0),
        time_range=(0.0, 20.0),
    )
    da = apply_slice_request(grid, request, masked_ids=[0, 7])
    arr = np.asarray(da.values)
    n_ap = int(da.sizes["AP"])
    for fid in [0, 7]:
        ml, ap = divmod(fid, n_ap)  # ML-major: channel = ml*n_ap + ap
        assert np.all(np.isnan(arr[:, ap, ml])), f"expected all-NaN PSD at ({ap}, {ml})"
    # Unmasked cells stay finite
    assert np.all(np.isfinite(arr[:, 3, 3]))


# ── slice-path: spectrogram_live FFT handles masked rows ─────────────────


def test_spectrogram_live_masked_channels_output_nan() -> None:
    grid = _make_grid(n_time=4000, fs=1000.0)
    request = TensorSliceRequestDTO(
        view_type="spectrogram_live",
        selection=SelectionDTO(time=2.0, freq=10.0, ap=0, ml=0),
        time_range=(0.0, 4.0),
        spectrogram_live_params=SpectrogramLiveParamsDTO(
            normalize_per_freq_median=False,
        ),
    )
    da = apply_slice_request(grid, request, masked_ids=[2])
    arr = np.asarray(da.values)  # (time, freq, AP, ML)
    n_ap = int(da.sizes["AP"])
    ml, ap = divmod(2, n_ap)  # ML-major: channel = ml*n_ap + ap
    assert np.all(np.isnan(arr[:, :, ap, ml]))
    assert np.all(np.isfinite(arr[:, :, 3, 3]))


# ── slice-path: propagation_movie masks cells across all frames ──────────


def test_propagation_movie_masked_cells_nan_across_frames() -> None:
    grid = _make_grid()
    request = TensorSliceRequestDTO(
        view_type="propagation_movie",
        selection=SelectionDTO(time=2.0, freq=0.0, ap=0, ml=0),
        time_range=(0.0, 4.0),
        n_frames=10,
    )
    da = apply_slice_request(grid, request, masked_ids=[0, 5])
    arr = np.asarray(da.values)  # (time, AP, ML)
    n_ml = int(da.sizes["ML"])
    for fid in [0, 5]:
        ap, ml = divmod(fid, n_ml)
        assert np.all(np.isnan(arr[:, ap, ml]))


# ── masked channels must not leak into spatial smoothing ─────────────────


def _planar_5x5(seed: int = 7) -> xr.DataArray:
    """A 5×5 lattice stored channel-native (planar positions), no AP/ML dims."""
    n = 25
    ap, ml = np.divmod(np.arange(n), 5)
    t = np.arange(40) / 100.0
    rng = np.random.default_rng(seed)
    data = rng.normal(0, 1, (40, n)).astype("float64")
    da = xr.DataArray(
        data, dims=("time", "channel"),
        coords={"time": t, "channel": np.arange(n)}, attrs={"fs": 100.0},
    )
    return prepare_planar_probe(da, x=ml.astype(float), y=ap.astype(float))


def test_grid_footprint_nanmedian_skips_nan() -> None:
    """The NaN-aware footprint median ignores NaN cells and never propagates
    one to a neighbour (scipy's median_filter would)."""
    arr = np.arange(25, dtype=float).reshape(5, 5)
    arr[2, 2] = np.nan  # a masked cell
    out = _grid_footprint_nanmedian(arr, size=3, ap_axis=0, ml_axis=1)
    # No NaN leaks out — every cell's footprint had ≥1 finite neighbour.
    assert np.isfinite(out).all()
    # Interior neighbour (2,1) == nanmedian of its 3×3 footprint.
    assert np.isclose(out[2, 1], np.nanmedian(arr[1:4, 0:3]))


def test_spatial_median_no_leak_from_masked_channel_planar() -> None:
    """A masked (bad) channel's magnitude must not change its neighbour's
    smoothed value on a channel-native probe (k-NN graph median)."""
    probe = _planar_5x5()
    bad = 2 * 5 + 2       # (ap=2, ml=2)
    neighbour = 2 * 5 + 1  # (ap=2, ml=1) — has `bad` in its 3×3 footprint
    params = ProcessingParamsDTO(spatial_median=True, spatial_median_size=3)

    def with_bad(val: float) -> xr.DataArray:
        v = np.asarray(probe.values).copy()
        v[:, bad] = val
        return probe.copy(data=v)

    hi, lo = with_bad(1e6), with_bad(-1e6)
    # Masked → the bad value is fully excluded → neighbour identical either way.
    out_hi = apply_processing(hi, params, masked_ids=[bad])
    out_lo = apply_processing(lo, params, masked_ids=[bad])
    np.testing.assert_allclose(
        out_hi.values[:, neighbour], out_lo.values[:, neighbour]
    )
    # Sanity: unmasked, the bad channel DOES leak → neighbour differs.
    raw_hi = apply_processing(hi, params)
    raw_lo = apply_processing(lo, params)
    assert not np.allclose(raw_hi.values[:, neighbour], raw_lo.values[:, neighbour])


def test_spatial_median_no_leak_from_masked_cell_grid() -> None:
    """Same guarantee on a dense (time, AP, ML) grid (scipy footprint path)."""
    grid = _make_grid(n_time=40, n_ap=5, n_ml=5)
    n_ml = 5
    bad = 2 * n_ml + 2  # flat id of (ap=2, ml=2)
    params = ProcessingParamsDTO(spatial_median=True, spatial_median_size=3)

    def with_bad(val: float) -> xr.DataArray:
        v = np.asarray(grid.values).copy()
        v[:, 2, 2] = val
        return grid.copy(data=v)

    hi, lo = with_bad(1e6), with_bad(-1e6)
    out_hi = apply_processing(hi, params, masked_ids=[bad])
    out_lo = apply_processing(lo, params, masked_ids=[bad])
    # Neighbour (ap=2, ml=1) unaffected by the masked cell's value.
    np.testing.assert_allclose(out_hi.values[:, 2, 1], out_lo.values[:, 2, 1])
    raw_hi = apply_processing(hi, params)
    raw_lo = apply_processing(lo, params)
    assert not np.allclose(raw_hi.values[:, 2, 1], raw_lo.values[:, 2, 1])


def test_mask_change_invalidates_processed_cache_under_spatial_median() -> None:
    """Masks join the processing hash, so a mask change recomputes the cached
    processed tensor and re-runs the (now mask-aware) spatial median."""
    grid = _make_grid(n_time=40, n_ap=5, n_ml=5)
    state = create_server_state(grid, tensor_name="lfp")
    state.set_processing(ProcessingParamsDTO(spatial_median=True, spatial_median_size=3))

    p0 = state._get_processed_tensor("lfp")
    state.set_channel_mask("lfp", [12])  # (ap=2, ml=2)
    p1 = state._get_processed_tensor("lfp")

    assert p1 is not p0  # cache invalidated by the mask change
    # Excluding the masked cell changes its neighbour's smoothed value.
    assert not np.allclose(p0.values[:, 2, 1], p1.values[:, 2, 1])


# ── HTTP endpoint round-trip ─────────────────────────────────────────────


def test_mask_http_round_trip() -> None:
    grid = _make_grid()
    app = create_app(grid, tensor_name="lfp", pair_mode=True)
    client = TestClient(app)

    # Default: empty mask
    r = client.get("/api/v1/masks/lfp")
    assert r.status_code == 200
    assert r.json() == {"tensor": "lfp", "masked_ids": []}

    # Set a mask
    r = client.put("/api/v1/masks/lfp", json={"masked_ids": [3, 1, 1]})
    assert r.status_code == 200
    assert r.json() == {"tensor": "lfp", "masked_ids": [1, 3]}

    # Read back
    r = client.get("/api/v1/masks/lfp")
    assert r.json()["masked_ids"] == [1, 3]

    # Clear via empty list
    r = client.put("/api/v1/masks/lfp", json={"masked_ids": []})
    assert r.json()["masked_ids"] == []


def test_mask_http_unknown_tensor_404() -> None:
    grid = _make_grid()
    app = create_app(grid, tensor_name="lfp", pair_mode=True)
    client = TestClient(app)
    r = client.get("/api/v1/masks/missing")
    assert r.status_code == 404
    r = client.put("/api/v1/masks/missing", json={"masked_ids": [0]})
    assert r.status_code == 404


def test_mask_http_propagates_to_slice_output() -> None:
    """End-to-end: PUT mask, then a spatial_map slice has NaN cells at masked positions."""
    grid = _make_grid()
    app = create_app(grid, tensor_name="lfp", pair_mode=True)
    client = TestClient(app)

    client.put("/api/v1/masks/lfp", json={"masked_ids": [0]})
    r = client.post(
        "/api/v1/tensors/lfp/slice",
        json={
            "view_type": "spatial_map",
            "selection": {"time": 1.0, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
            "time_range": [0.0, 4.0],
        },
    )
    assert r.status_code == 200
    # The Arrow payload would need decoding for a deep check; meta carries
    # enough that we can see the slice succeeded with the same shape.
    body = r.json()
    assert body["view_type"] == "spatial_map"
    assert body["dims"] == ["AP", "ML"]
