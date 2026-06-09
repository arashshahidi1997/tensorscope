"""Lazy/memmap raw-recording serving (Neuroscope2 model, no dask).

A large `.lfp` is served as a plain ``np.memmap`` (marked ``_lazy_source``) so the
server reads only the visible window from disk, instead of computing the whole
recording into RAM and building a full-tensor LOD pyramid. These tests pin that a
lazy (memmap-backed) tensor:
  - is detected (`_is_lazy`),
  - has its int window cast to float and slices through the real server path
    without forcing a full compute,
  - serves the navigator from the cheap precomputed overview, and
  - never builds the LOD pyramid (the multi-minute cold-start on big files).
"""
from __future__ import annotations

import os
import tempfile

import numpy as np
import xarray as xr

from tensorscope.server.models import SelectionDTO, TensorSliceRequestDTO
from tensorscope.server.state import _is_lazy, create_server_state

FS = 1250.0


def _lazy_grid_tensor(n_t: int = 300_000, n_ml: int = 4, n_ap: int = 4):
    """A raw int16 ``np.memmap``-backed (time, ML, AP) DataArray + navigator
    overview — mirrors what `cli._load_lfp(lazy=True)` produces (NO dask)."""
    path = tempfile.mktemp(suffix=".dat")
    mm = np.memmap(path, dtype="int16", mode="w+", shape=(n_t, n_ml, n_ap))
    mm[:] = (np.random.default_rng(0).standard_normal((n_t, n_ml, n_ap)) * 100).astype("int16")
    mm.flush()
    data = np.memmap(path, dtype="int16", mode="r").reshape(n_t, n_ml, n_ap)
    tensor = xr.DataArray(
        data, dims=("time", "ML", "AP"),
        coords={"time": np.arange(n_t) / FS, "ML": np.arange(n_ml), "AP": np.arange(n_ap)},
        attrs={"fs": FS, "_lazy_source": True},
    )
    stride = max(1, n_t // 5_000)
    ov = np.asarray(data[::stride], dtype="float32")
    tensor.attrs["_nav_overview"] = xr.DataArray(
        ov, dims=("time", "ML", "AP"),
        coords={"time": np.arange(ov.shape[0]) * stride / FS,
                "ML": np.arange(n_ml), "AP": np.arange(n_ap)},
        attrs={"fs": FS / stride},
    )
    return tensor, path


def test_lazy_tensor_is_detected() -> None:
    tensor, path = _lazy_grid_tensor()
    try:
        assert _is_lazy(tensor)  # via the _lazy_source marker
        assert isinstance(tensor.data, np.memmap)  # raw memmap, not dask
        assert not _is_lazy(tensor.attrs["_nav_overview"])  # in-RAM overview
    finally:
        os.unlink(path)


def test_lazy_slices_serve_without_full_compute_or_pyramid() -> None:
    tensor, path = _lazy_grid_tensor()
    try:
        state = create_server_state(tensor, tensor_name="signal")
        dur = tensor.sizes["time"] / FS

        # Navigator (full session) — served via the overview; returns bytes and
        # does NOT crash on the internal lazy-source attrs reaching the encoder.
        nav = TensorSliceRequestDTO(
            view_type="navigator", selection=SelectionDTO(time=10, freq=0, ap=0, ml=0),
            time_range=[0.0, dur], max_points=800, downsample="minmax",
        )
        assert len(state.tensor_slice_v2_bytes("signal", nav)) > 0

        # Timeseries window — int16 memmap window cast to float, full-rate
        # envelope, no crash.
        ts = TensorSliceRequestDTO(
            view_type="timeseries", selection=SelectionDTO(time=10, freq=0, ap=0, ml=0),
            time_range=[10.0, 20.0], max_points=2560, downsample="minmax",
        )
        assert len(state.tensor_slice_v2_bytes("signal", ts)) > 0

        # The whole point: a lazy tensor must NEVER build the full-tensor LOD
        # pyramid (the multi-minute cold-start that makes long files unusable).
        assert not state._lod_cache, "lazy tensor must not build the LOD pyramid"
    finally:
        os.unlink(path)


def test_lazy_tensor_shared_not_materialized_across_sessions() -> None:
    """Per-session ``deepcopy(template_state)`` must SHARE a lazy/memmap tensor,
    never clone it. ``copy.deepcopy`` of an ``np.memmap`` reads the whole file
    into RAM (measured ~1.9 GB for a 1 GB recording), so cloning per session
    would OOM non-``--pair`` mode. The buffer is read-only ⇒ sharing is safe.
    """
    from copy import deepcopy

    tensor, path = _lazy_grid_tensor()
    try:
        state = create_server_state(tensor, tensor_name="signal")
        src = state.app_state.tensors.get("signal").data
        assert isinstance(src.data, np.memmap)

        clone = deepcopy(state)
        clone_src = clone.app_state.tensors.get("signal").data
        # Same DataArray instance AND same backing memmap buffer — not a copy
        # that materialised the file into RAM.
        assert clone_src is src
        assert clone_src.data is src.data
        assert np.shares_memory(clone_src.data, src.data)
    finally:
        os.unlink(path)


def test_eager_tensor_still_deep_copied_per_session() -> None:
    """The lazy-sharing carve-out must NOT leak into ordinary in-RAM tensors:
    an eager tensor is still independently deep-copied per session so writes in
    one session can't bleed into another."""
    from copy import deepcopy

    eager = xr.DataArray(
        np.zeros((100, 4), dtype="float32"),
        dims=("time", "channel"),
        coords={"time": np.arange(100) / FS, "channel": np.arange(4)},
        attrs={"fs": FS},
    )
    state = create_server_state(eager, tensor_name="signal")
    src = state.app_state.tensors.get("signal").data
    clone_src = deepcopy(state).app_state.tensors.get("signal").data
    assert clone_src is not src
    assert not np.shares_memory(clone_src.data, src.data)


def test_lazy_oversized_window_raises_instead_of_oom(monkeypatch) -> None:
    """A view whose window exceeds the lazy read cap must raise a clean error
    (→ HTTP 400) BEFORE reading/casting — never materialise the whole file and
    OOM-kill the worker. Verified with a tiny cap so the test stays small/fast."""
    import pytest

    import tensorscope.server.state as state_mod

    monkeypatch.setattr(state_mod, "MAX_LAZY_WINDOW_CELLS", 1_000)
    tensor, path = _lazy_grid_tensor(n_t=300_000)  # ~4.8 M cells ≫ the tiny cap
    try:
        state = create_server_state(tensor, tensor_name="signal")
        req = TensorSliceRequestDTO(
            view_type="timeseries", selection=SelectionDTO(time=5, freq=0, ap=0, ml=0),
            time_range=[0.0, 300_000 / FS], max_points=2560, downsample="minmax",
        )
        with pytest.raises(ValueError, match="too large"):
            state.tensor_slice_v2_bytes("signal", req)
    finally:
        os.unlink(path)
