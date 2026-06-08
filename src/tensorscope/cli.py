"""Minimal TensorScope CLI for the extracted core package."""

from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path

import numpy as np
import xarray as xr
import uvicorn

from tensorscope import __version__
from tensorscope.core.layout import LayoutManager
from tensorscope.core.probe_layout import (
    ProbeLayout,
    find_probe_layout_sidecar,
    load_probe_layout,
)
from tensorscope.server.app import create_app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tensorscope", description="TensorScope core tools")
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print TensorScope version and exit.",
    )

    sub = parser.add_subparsers(dest="cmd", required=False)
    sub.add_parser("presets", help="List available layout presets")
    sub.add_parser("info", help="Show package status")
    serve = sub.add_parser("serve", help="Launch the Phase 2 API for a NetCDF DataArray")
    serve.add_argument("data_path", type=Path, help="Path to a NetCDF data array or dataset")
    serve.add_argument("--tensor-name", default="signal", help="Registered tensor name")
    serve.add_argument("--host", default="127.0.0.1", help="Bind host")
    serve.add_argument("--port", type=int, default=8000, help="Bind port")
    serve.add_argument(
        "--pair",
        action="store_true",
        help="Enable agent-pairing mode (all clients share one session).",
    )
    return parser


def _cmd_presets() -> int:
    manager = LayoutManager()
    for name in manager.preset_names():
        preset = manager.get_preset(name)
        print(f"{preset.name}: {preset.description}")
    return 0


def _cmd_info() -> int:
    print(f"TensorScope {__version__}")
    print("Status: Phase 2 API contract implemented")
    print("Frontend migration is not implemented in this repo yet.")
    return 0


# Above this on-disk size, a raw recording is served LAZILY (raw np.memmap,
# windows read on demand) instead of loaded whole into RAM — the Neuroscope2
# model (fseek/fread). A 137-min, 256-ch iEEG file is ~5 GB int16: eager load +
# the full-tensor LOD pyramid stall for minutes; lazy keeps RAM ~0 and reads only
# the visible window. NOTE: no dask — a plain memmap reads exactly the window's
# bytes; dask chunking would over-read whole chunks (and strided reads the file).
_LFP_LAZY_BYTES = 3 * 1024**3
# Coarse whole-session overview points for the navigator (read strided straight
# from the memmap — instant). Stored on the lazy array's attrs as `_nav_overview`.
_NAV_OVERVIEW_POINTS = 6_000


def _memmap_grid(path: Path) -> tuple[np.ndarray, float, int]:
    """Raw int16 ``np.memmap`` of a Neuroscope/BIDS grid recording, reshaped to
    (time, ML, AP) — the SAME element order ``ieeg_io`` produces, but a plain
    memmap (no dask). Returns ``(data, fs, n_time)``."""
    from cogpy.io.ieeg_io import load_ieeg_metadata

    meta = load_ieeg_metadata(path)
    n_ap, n_ml = int(meta.nrow), int(meta.ncol)
    n_ch = n_ap * n_ml
    mm = np.memmap(path, dtype=meta.dtype, mode="r")
    n_time = int(mm.size // n_ch)
    # (time, channel) col-major → (time, ML, AP), matching ieeg_io grid order.
    data = mm.reshape(n_time, n_ch).reshape(n_time, n_ml, n_ap)
    return data, float(meta.fs), n_time


def _nav_overview(data: np.ndarray, fs: float, ml_vals, ap_vals) -> xr.DataArray:
    """Cheap whole-session navigator overview: every Nth sample read straight
    from the memmap (reads only the strided bytes). Small in-RAM (time, ML, AP)."""
    n_time = data.shape[0]
    stride = max(1, n_time // _NAV_OVERVIEW_POINTS)
    ov = np.asarray(data[::stride], dtype=np.float32)
    return xr.DataArray(
        ov, dims=("time", "ML", "AP"),
        coords={"time": np.arange(ov.shape[0]) * stride / fs, "ML": ml_vals, "AP": ap_vals},
        attrs={"fs": fs / stride},
    )


def _load_lfp(path: Path, lazy: bool | None = None) -> xr.DataArray:
    """Load a raw .lfp/.dat grid recording.

    ``lazy`` (auto when the file exceeds ``_LFP_LAZY_BYTES``): back the array with
    a plain ``np.memmap`` (NO dask) so the server reads only the visible window
    from disk — the Neuroscope2 ``fseek``/``fread`` model — instead of computing
    the whole recording into RAM. The eager path (small files) computes into RAM.
    """
    from cogpy.io import ieeg_io

    if lazy is None:
        lazy = path.stat().st_size > _LFP_LAZY_BYTES
    print(f"Loading LFP binary{' (lazy/memmap)' if lazy else ''}: {path}")
    # cogpy builds dims/coords/geometry (cheap — memmaps + wraps, never computed
    # here). Eager path keeps cogpy's array; lazy path reuses only its coords/attrs.
    da = ieeg_io.from_file(path, grid=True, as_float=(not lazy))
    if not lazy:
        da = da.astype("float32").compute()
        print(f"  shape={da.shape}, dims={da.dims}")
        return da
    # Lazy: swap cogpy's dask data for a raw int16 memmap (windows read on demand;
    # the slice path casts each window to float). dask never touches served data.
    data, fs, _ = _memmap_grid(path)
    mmda = da.copy(data=data)  # raw memmap + cogpy's coords/attrs/dims
    mmda.attrs["_lazy_source"] = True
    try:
        mmda.attrs["_nav_overview"] = _nav_overview(
            data, fs, da.coords["ML"].values, da.coords["AP"].values
        )
        ov_ok = True
    except Exception as exc:  # noqa: BLE001
        print(f"  (navigator overview unavailable: {exc})")
        ov_ok = False
    print(f"  shape={tuple(mmda.shape)}, dims={mmda.dims}  (raw memmap, no dask; "
          f"windows read on demand, RAM ~0; navigator overview={'yes' if ov_ok else 'no'})")
    return mmda


def _load_dataarray(path: Path) -> xr.DataArray:
    # Handle raw .lfp / .dat binary files with BIDS sidecars
    if path.suffix in (".lfp", ".dat"):
        return _load_lfp(path)

    # If path is a directory, look for a .lfp or .nc file inside
    if path.is_dir():
        lfp_files = list(path.glob("*.lfp"))
        if lfp_files:
            return _load_lfp(lfp_files[0])
        nc_files = list(path.glob("*.nc"))
        if nc_files:
            path = nc_files[0]
        else:
            raise ValueError(f"No .lfp or .nc files found in {path}")

    try:
        return xr.load_dataarray(path)
    except Exception:
        dataset = xr.load_dataset(path)
        if len(dataset.data_vars) == 1:
            return next(iter(dataset.data_vars.values()))
        if "ieeg" in dataset.data_vars:
            return dataset["ieeg"]
        raise ValueError(f"Expected a single DataArray in {path}, found {list(dataset.data_vars)}")


def _load_nc_as_dataarray(path: Path) -> xr.DataArray:
    """Load a .nc file as a DataArray, handling both DataArray and single-var Dataset."""
    try:
        return xr.load_dataarray(path)
    except Exception:
        ds = xr.load_dataset(path)
        if len(ds.data_vars) == 1:
            return next(iter(ds.data_vars.values()))
        raise ValueError(f"Expected a single DataArray in {path}, found {list(ds.data_vars)}")


def _load_probe_layout(data_path: Path) -> ProbeLayout | None:
    """Try to load a probe-layout sidecar next to (or inside) the data path."""
    sidecar = find_probe_layout_sidecar(data_path)
    if sidecar is None:
        return None
    try:
        layout = load_probe_layout(sidecar)
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: could not load probe layout from {sidecar.name}: {exc}")
        return None
    print(f"Loaded probe layout: {layout.n_channels} electrodes ({sidecar.name})")
    return layout


def _load_brainstates(data_path: Path) -> xr.DataArray | None:
    """Try to load brainstates from a sibling file or parent directory."""
    # If data_path is a directory, look for brainstates.nc inside it
    if data_path.is_dir():
        bs_path = data_path / "brainstates.nc"
    else:
        # Look for brainstates.nc next to the data file
        bs_path = data_path.parent / "brainstates.nc"
    if bs_path.exists():
        try:
            return _load_nc_as_dataarray(bs_path)
        except Exception:
            pass
    return None


def _load_events(data_path: Path) -> EventRegistry | None:
    """Try to load events from parquet files in the data directory."""
    import pandas as pd

    from tensorscope.core.events import EventRegistry, EventStream

    search_dir = data_path if data_path.is_dir() else data_path.parent
    parquet_files = sorted(search_dir.glob("*.parquet"))
    if not parquet_files:
        return None

    registry = EventRegistry()
    for pf in parquet_files:
        try:
            df = pd.read_parquet(pf)
            name = pf.stem  # e.g. "events" from "events.parquet"
            # Detect time column
            time_col = "t" if "t" in df.columns else "time" if "time" in df.columns else None
            if time_col is None:
                continue
            # Ensure event_id column exists
            if "event_id" not in df.columns:
                df["event_id"] = range(len(df))
            registry.register(EventStream(name, df, time_col=time_col))
            print(f"Loaded events: {name} ({len(df)} events from {pf.name})")
        except Exception as exc:
            print(f"Warning: could not load events from {pf.name}: {exc}")
    return registry if registry.list() else None


def _load_bundle(data_path: Path) -> tuple[dict[str, xr.DataArray], xr.DataArray | None, EventRegistry | None]:
    """Load a directory as a TensorScope bundle.

    Returns (tensors_dict, brainstates, events_registry).
    """
    tensors: dict[str, xr.DataArray] = {}

    # Load all .nc files except brainstates
    for nc_file in sorted(data_path.glob("*.nc")):
        if nc_file.stem == "brainstates":
            continue
        try:
            da = _load_nc_as_dataarray(nc_file)
            name = nc_file.stem
            tensors[name] = da
            print(f"Loaded tensor: {name} {da.dims} {da.shape}")
        except Exception as exc:
            print(f"Warning: could not load {nc_file.name}: {exc}")

    # Fall through to raw binary recordings (Neuroscope / BIDS iEEG) when the
    # directory has no .nc tensors — the same files the single-file loader
    # (`_load_dataarray`) already accepts. Prefer the LFP-rate `.lfp` over the
    # raw `.dat` (a 30 kHz `.dat` is huge in RAM; the `.lfp`/`.eeg` sibling is
    # the analysis-rate file you actually navigate).
    if not tensors:
        bins = sorted(data_path.glob("*.lfp")) or sorted(data_path.glob("*.dat"))
        for binp in bins:
            try:
                da = _load_lfp(binp)
                tensors[binp.stem] = da
                print(f"Loaded tensor: {binp.stem} {da.dims} {da.shape}")
            except Exception as exc:
                print(f"Warning: could not load {binp.name}: {exc}")

    if not tensors:
        raise ValueError(
            f"No .nc, .lfp, or .dat tensor files found in {data_path}"
        )

    brainstates = _load_brainstates(data_path)
    events = _load_events(data_path)

    return tensors, brainstates, events


def _port_is_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _choose_port(host: str, preferred_port: int, max_attempts: int = 100) -> int:
    if preferred_port == 0:
        return 0
    for port in range(preferred_port, preferred_port + max_attempts):
        if _port_is_available(host, port):
            return port
    raise OSError(
        f"Could not find an available port on {host} in range "
        f"{preferred_port}-{preferred_port + max_attempts - 1}"
    )


def _cmd_serve(data_path: Path, tensor_name: str, host: str, port: int, pair: bool = False) -> int:
    probe_layout = _load_probe_layout(data_path)
    # Review-decision exports (G9) land next to the dataset. For a single
    # .nc file, the parent directory is the canonical sidecar location.
    dataset_dir = data_path if data_path.is_dir() else data_path.parent
    if data_path.is_dir():
        tensors, brainstates, events = _load_bundle(data_path)
        if brainstates is not None:
            print(f"Loaded brainstates: {brainstates.dims} {brainstates.shape}")
        app = create_app(
            tensors, tensor_name=tensor_name, events_registry=events,
            brainstates=brainstates, probe_layout=probe_layout,
            dataset_dir=dataset_dir, pair_mode=pair,
        )
    else:
        data = _load_dataarray(data_path)
        brainstates = _load_brainstates(data_path)
        events = _load_events(data_path)
        if brainstates is not None:
            print(f"Loaded brainstates: {brainstates.dims} {brainstates.shape}")
        app = create_app(
            data, tensor_name=tensor_name, events_registry=events,
            brainstates=brainstates, probe_layout=probe_layout,
            dataset_dir=dataset_dir, pair_mode=pair,
        )
    if pair:
        print("Agent-pairing mode: all clients share one session.")
    chosen_port = _choose_port(str(host), int(port))
    if chosen_port != int(port):
        print(f"Port {port} is in use on {host}; using {chosen_port} instead.")
    # uvicorn only prints the bind address (e.g. 0.0.0.0), which is not a usable
    # URL. Print a clickable one: on a remote desktop (ThinLinc/VNC) open the
    # localhost link in a browser ON the server; the hostname link works from
    # other machines when bound to 0.0.0.0.
    _bind = str(host)
    _local = "localhost" if _bind in ("0.0.0.0", "::", "") else _bind
    print("\n" + "=" * 60)
    print(f"  Open the TensorScope web app:  http://{_local}:{chosen_port}")
    if _bind in ("0.0.0.0", "::"):
        try:
            print(f"  (from another machine:        http://{socket.gethostname()}:{chosen_port})")
        except Exception:  # noqa: BLE001
            pass
    print("=" * 60 + "\n", flush=True)
    uvicorn.run(app, host=str(host), port=chosen_port)
    return 0


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    parser = _build_parser()
    ns = parser.parse_args(args)

    if ns.version:
        print(__version__)
        raise SystemExit(0)

    if ns.cmd == "presets":
        raise SystemExit(_cmd_presets())
    if ns.cmd == "info":
        raise SystemExit(_cmd_info())
    if ns.cmd == "serve":
        raise SystemExit(
            _cmd_serve(
                data_path=ns.data_path,
                tensor_name=str(ns.tensor_name),
                host=str(ns.host),
                port=int(ns.port),
                pair=bool(ns.pair),
            )
        )

    parser.print_help()
    raise SystemExit(0)


if __name__ == "__main__":
    main()
