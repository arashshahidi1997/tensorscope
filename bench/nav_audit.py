"""Navigation-performance audit: is TensorScope responsive across a long session?

This benchmarks the *real server hot path* for a long recording (hundreds of
seconds) the way navigation actually drives it — through ``ServerState`` so the
P1 per-view result cache, the P2 LOD ladder, the per-channel display scale, and
the contract-v2 Arrow encoder are all exercised (the bare ``apply_slice_request``
in ``bench_geometry_format.py`` skips those). It answers, with numbers, the
question "if I scrub across 300 s, does it stay smooth?".

It measures the four things that decide that answer (see
``docs/design/perf-navigation-plan.md`` and
``docs/research/multichannel-timeseries-perf-prior-art.md``):

  §1 PAN SWEEP   — step a fixed-width window across the whole session; report the
                   cold per-window latency distribution (median / p90 / max) and
                   the warm-revisit (cache-hit) latency, split by view tier:
                     Tier-0  timeseries, navigator, depth_map  (should be instant)
                     Tier-1  raster                            (cheap derived)
                     Tier-2  psd_live, spectrogram_live        (heavy recompute)
  §2 FAN-OUT     — fire a realistic open-panel set concurrently (models uvicorn's
                   single-process sync-route threadpool) vs serially; the ratio
                   exposes GIL head-of-line blocking (the P4 process-pool that
                   would have fixed this was reverted as broken).
  §3 CHANNELS    — timeseries latency + payload bytes at 16 / 64 / 128 / 256 ch;
                   quantifies the "server ships all channels even though the view
                   draws 16" tax (the #1 unbuilt win — channel-windowed fetch).
  §4 WINDOW      — latency vs window width (1 / 5 / 30 / 100 s); shows the LOD
                   ladder holding Tier-0 ~flat while Tier-2 scales with the window.

Run:
    PYTHONPATH=src pixi run python bench/nav_audit.py            # default synthetic
    PYTHONPATH=src pixi run python bench/nav_audit.py --quick    # fast smoke
    PYTHONPATH=src pixi run python bench/nav_audit.py \
        --duration 600 --channels 384 --fs 1250 --window 10
    PYTHONPATH=src pixi run python bench/nav_audit.py --data path/to/session.nc

Or via the pixi task:  pixi run bench-nav   /   pixi run bench-nav -- --quick
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import xarray as xr

from tensorscope.server.models import (
    PsdParamsDTO,
    SelectionDTO,
    SpectrogramLiveParamsDTO,
    TensorSliceRequestDTO,
)
from tensorscope.server.state import create_server_state

TENSOR = "signal"

# View tiers (per the perf-navigation-plan). Tier-0 should be instant; Tier-2 is
# the inherently-heavy recompute that gates everything on one process.
TIER0 = ["timeseries", "navigator", "depth_map"]
TIER1 = ["raster"]
TIER2 = ["psd_live", "spectrogram_live"]
ALL_VIEWS = TIER0 + TIER1 + TIER2

# A realistic "open panels while scrubbing" set for the fan-out test.
PANEL_SET = ["timeseries", "raster", "navigator", "psd_live", "spectrogram_live"]

# Per-view point budgets mirroring frontend makeDefaultSliceRequest / queries.ts.
MAX_POINTS = {
    "timeseries": 2560,   # ~1280px viewport * 2 samples/px
    "navigator": 800,
    "raster": 2000,
    "depth_map": 2000,
}


# ── Synthetic long-session generator ──────────────────────────────────────
def make_session(duration_s: float, n_ch: int, fs: float, seed: int = 0) -> xr.DataArray:
    """A long linear-probe recording: (time, channel) + per-channel ``depth``.

    Slow oscillation + theta + per-channel noise — realistic enough that the
    spectral views do real work; latency is dominated by shape, not values. The
    ``depth`` coord makes it a linear probe (``geometry_kind == 'linear'``) so the
    ``depth_map`` carpet view is valid alongside the time views."""
    rng = np.random.default_rng(seed)
    n = int(round(duration_s * fs))
    t = np.arange(n) / fs
    phases = rng.uniform(0, 2 * np.pi, n_ch)
    osc = (
        np.sin(2 * np.pi * 0.7 * t)[:, None] * 60.0          # slow wave
        + np.sin(2 * np.pi * 8.0 * t[:, None] + phases[None, :]) * 40.0  # theta
    )
    noise = rng.normal(0.0, 15.0, (n, n_ch))
    data = (osc + noise).astype(np.float32)
    return xr.DataArray(
        data,
        dims=("time", "channel"),
        coords={
            "time": t,
            "channel": np.arange(n_ch),
            "depth": ("channel", np.linspace(0.0, 3840.0, n_ch)),
        },
        attrs={"fs": float(fs)},
    )


def load_session(path: Path, var: str | None) -> xr.DataArray:
    """Load a real recording from NetCDF; pick a data var; ensure an ``fs`` attr."""
    obj = xr.open_dataarray(path) if var is None else xr.open_dataset(path)[var]
    if isinstance(obj, xr.Dataset):  # open_dataarray on a multi-var file → fall back
        obj = obj[list(obj.data_vars)[0]]
    da = obj.load()
    if "fs" not in da.attrs and "time" in da.coords:
        tv = np.asarray(da["time"].values, dtype=float)
        if tv.size > 1:
            da.attrs["fs"] = float(1.0 / np.median(np.diff(tv)))
    return da


# ── Request construction ──────────────────────────────────────────────────
def make_request(
    view: str, window: tuple[float, float], *, nyquist: float
) -> TensorSliceRequestDTO:
    sel = SelectionDTO(time=window[0], freq=10.0, ap=0, ml=0)
    if view == "psd_live":
        return TensorSliceRequestDTO(
            view_type=view, selection=sel, time_range=window, psd_params=PsdParamsDTO()
        )
    if view == "spectrogram_live":
        fmax = float(min(100.0, nyquist * 0.8))
        return TensorSliceRequestDTO(
            view_type=view, selection=sel, time_range=window,
            spectrogram_live_params=SpectrogramLiveParamsDTO(nperseg_s=1.0, fmax_hz=fmax),
        )
    return TensorSliceRequestDTO(
        view_type=view, selection=sel, time_range=window,
        max_points=MAX_POINTS.get(view, 2000), downsample="minmax",
    )


def _ms(state, view: str, window: tuple[float, float], nyquist: float) -> tuple[float, int]:
    """One real slice→encode round-trip. Returns (elapsed_ms, payload_bytes)."""
    req = make_request(view, window, nyquist=nyquist)
    t0 = time.perf_counter()
    payload = state.tensor_slice_v2_bytes(TENSOR, req)
    return (time.perf_counter() - t0) * 1e3, len(payload)


def _windows(duration_s: float, win_s: float, n: int) -> list[tuple[float, float]]:
    """``n`` non-overlapping-ish windows stepped across [0, duration]."""
    span = max(0.0, duration_s - win_s)
    if n <= 1 or span <= 0:
        return [(0.0, win_s)]
    return [(round(span * i / (n - 1), 4), round(span * i / (n - 1) + win_s, 4)) for i in range(n)]


def _fmt(v: float) -> str:
    return f"{v:>9.1f}" if v < 10000 else f"{v / 1000:>8.1f}k"


# ── §0 Cold start (the cost the rest of the bench deliberately warms away) ──
def cold_start(da, duration_s, win_s, nyquist, results) -> None:
    """The first-load cost: the LOD ladder + per-channel scale are built lazily,
    in-process, over the FULL tensor, on the first timeseries/navigator request —
    and CLEARED on every processing change. This is the dominant 'timeseries
    loading' latency a user actually waits on; every other section warms it first.
    """
    print("=" * 86)
    print("§0  COLD START — lazy full-tensor builds on the FIRST timeseries/navigator "
          "request")
    print("-" * 86)
    full = (0.0, duration_s)
    w = (duration_s * 0.3, duration_s * 0.3 + win_s)
    w2 = (duration_s * 0.5, duration_s * 0.5 + win_s)

    # (1) LOD ladder build — fresh state, first navigator (full session always
    #     dwarfs the budget so the ladder always builds). This is the session-open
    #     wait, shared by timeseries + navigator.
    st = create_server_state(da, tensor_name=TENSOR)
    t = time.perf_counter()
    st.tensor_slice_v2_bytes(TENSOR, make_request("navigator", full, nyquist=nyquist))
    lod_ms = (time.perf_counter() - t) * 1e3
    # (2) per-channel display scale — built on the first *timeseries* (LOD now warm).
    t = time.perf_counter()
    st.tensor_slice_v2_bytes(TENSOR, make_request("timeseries", w, nyquist=nyquist))
    scale_ms = (time.perf_counter() - t) * 1e3
    # (3) processing-change rebuild — toggling CMR/notch/zscore clears the LOD +
    #     scale caches, so the next navigation pays the full build AGAIN.
    st._lod_cache.clear()
    st._channel_scale_cache.clear()
    st._view_result_cache.clear()
    t = time.perf_counter()
    st.tensor_slice_v2_bytes(TENSOR, make_request("navigator", full, nyquist=nyquist))
    rebuild_ms = (time.perf_counter() - t) * 1e3

    print(f"  session-open LOD-ladder build (navigator):   {lod_ms:>9.0f} ms")
    print(f"  first-timeseries per-channel scale build:    {scale_ms:>9.0f} ms")
    print(f"  processing-change LOD rebuild (recurs!):     {rebuild_ms:>9.0f} ms")
    print("\n  ⇒ this is the 'timeseries loading' wait. It is paid on session open AND\n"
          "    after every CMR/notch/zscore toggle. §1 below WARMS it away — those\n"
          "    numbers are steady-state, NOT first load.")
    results["cold_start"] = {"lod_build_ms": lod_ms, "channel_scale_ms": scale_ms,
                             "processing_rebuild_ms": rebuild_ms}


# ── §1 Pan sweep ──────────────────────────────────────────────────────────
def pan_sweep(da, duration_s, win_s, positions, nyquist, results) -> None:
    print("\n" + "=" * 86)
    print(f"§1  PAN SWEEP (STEADY-STATE, LOD pre-warmed) — window {win_s:g}s across "
          f"{duration_s:g}s ({positions} cold-window positions)")
    print("-" * 86)
    print(f"{'view':<18}{'tier':<7}{'cold med':>10}{'cold p90':>10}{'cold max':>10}"
          f"{'warm':>9}{'KB':>9}")
    state = create_server_state(da, tensor_name=TENSOR)
    full = (0.0, duration_s)
    for view in ALL_VIEWS:
        tier = "T0" if view in TIER0 else ("T1" if view in TIER1 else "T2")
        # Tier-2 is slow → fewer positions; navigator always reads the full span.
        n = positions if view not in TIER2 else max(4, positions // 2)
        wins = [full] * n if view == "navigator" else _windows(duration_s, win_s, n)
        try:
            # Warm the lazy LOD ladder / channel-scale once so the swept numbers
            # are steady-state per-window cost, not a one-time build.
            _ms(state, view, wins[0], nyquist)
            state._view_result_cache.clear()  # but keep results COLD per window
            colds, kb = [], 0
            for w in wins:
                ms, nbytes = _ms(state, view, w, nyquist)
                colds.append(ms)
                kb = nbytes / 1024
            warm_ms, _ = _ms(state, view, wins[0], nyquist)  # immediate revisit = cache hit
            colds_sorted = sorted(colds)
            p90 = colds_sorted[min(len(colds) - 1, int(0.9 * len(colds)))]
            med = statistics.median(colds)
            print(f"{view:<18}{tier:<7}{_fmt(med)}{_fmt(p90)}{_fmt(max(colds))}"
                  f"{_fmt(warm_ms)}{kb:>9.0f}")
            results["pan"][view] = {
                "tier": tier, "cold_median_ms": med, "cold_p90_ms": p90,
                "cold_max_ms": max(colds), "warm_ms": warm_ms, "payload_kb": kb,
            }
        except Exception as exc:  # noqa: BLE001
            print(f"{view:<18}{tier:<7}  ERROR: {type(exc).__name__}: {exc}")
            results["pan"][view] = {"error": f"{type(exc).__name__}: {exc}"}
    print("\n  cold = first visit to a new window (recompute); warm = immediate "
          "revisit (P1 cache hit).\n  navigator reads the full session every time.")


# ── §2 Concurrent fan-out (GIL head-of-line blocking) ─────────────────────
def fanout(da, duration_s, win_s, nyquist, results) -> None:
    print("\n" + "=" * 86)
    print(f"§2  CONCURRENT FAN-OUT — {len(PANEL_SET)} panels on one window: "
          f"serial vs threaded")
    print("-" * 86)
    # One ServerState per panel over the SAME (read-only) array: avoids racing the
    # shared LRU cache while still sharing the one process GIL — so the ratio
    # measures real CPU parallelism, exactly what uvicorn's single worker gets.
    states = {v: create_server_state(da, tensor_name=TENSOR) for v in PANEL_SET}
    warm_w = (0.0, win_s)
    for v in PANEL_SET:  # warm LOD/scale so timing is pure compute
        _ms(states[v], v, warm_w, nyquist)
        states[v]._view_result_cache.clear()
    w_serial = (duration_s * 0.40, duration_s * 0.40 + win_s)
    w_thread = (duration_s * 0.60, duration_s * 0.60 + win_s)

    t0 = time.perf_counter()
    for v in PANEL_SET:
        _ms(states[v], v, w_serial, nyquist)
    serial_ms = (time.perf_counter() - t0) * 1e3

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(PANEL_SET)) as ex:
        list(ex.map(lambda v: _ms(states[v], v, w_thread, nyquist), PANEL_SET))
    thread_ms = (time.perf_counter() - t0) * 1e3

    ratio = serial_ms / thread_ms if thread_ms else float("nan")
    print(f"  panels:        {', '.join(PANEL_SET)}")
    print(f"  serial  (sum): {serial_ms:>8.0f} ms")
    print(f"  threaded(wall):{thread_ms:>8.0f} ms")
    print(f"  speedup:       {ratio:>8.2f}x   "
          f"({'GIL-serialized — heavy view blocks the rest' if ratio < 1.6 else 'real parallelism from GIL-releasing numpy/FFT'})")
    results["fanout"] = {"serial_ms": serial_ms, "threaded_ms": thread_ms, "speedup": ratio}


# ── §3 Channel-count tax ──────────────────────────────────────────────────
def channel_scaling(da, duration_s, win_s, nyquist, results) -> None:
    n_ch = da.sizes["channel"]
    counts = [c for c in (16, 64, 128, 256, 384) if c <= n_ch] or [n_ch]
    print("\n" + "=" * 86)
    print(f"§3  CHANNEL TAX — timeseries latency + payload vs channel count "
          f"(view draws ~16; server ships all)")
    print("-" * 86)
    print(f"{'channels':<12}{'cold ms':>10}{'payload KB':>14}{'KB/ch':>10}")
    wins = _windows(duration_s, win_s, 6)
    results["channels"] = {}
    for c in counts:
        sub = da.isel(channel=slice(0, c))
        state = create_server_state(sub, tensor_name=TENSOR)
        _ms(state, "timeseries", wins[0], nyquist)  # warm LOD
        state._view_result_cache.clear()
        colds, kb = [], 0
        for w in wins:
            ms, nbytes = _ms(state, "timeseries", w, nyquist)
            colds.append(ms)
            kb = nbytes / 1024
        med = statistics.median(colds)
        print(f"{c:<12}{med:>10.1f}{kb:>14.0f}{kb / c:>10.2f}")
        results["channels"][c] = {"cold_median_ms": med, "payload_kb": kb}


# ── §4 Window-width scaling ───────────────────────────────────────────────
def window_scaling(da, duration_s, nyquist, results) -> None:
    widths = [w for w in (1.0, 5.0, 30.0, 100.0) if w < duration_s]
    views = ["timeseries", "raster", "psd_live", "spectrogram_live"]
    print("\n" + "=" * 86)
    print("§4  WINDOW-WIDTH SCALING — cold latency vs window width (LOD should "
          "hold Tier-0 ~flat)")
    print("-" * 86)
    header = f"{'view':<18}" + "".join(f"{str(int(w)) + 's':>10}" for w in widths)
    print(header)
    state = create_server_state(da, tensor_name=TENSOR)
    results["window"] = {}
    for view in views:
        row, cells = f"{view:<18}", {}
        for w in widths:
            win = (duration_s * 0.3, duration_s * 0.3 + w)
            try:
                _ms(state, view, win, nyquist)  # warm
                state._view_result_cache.clear()
                ms, _ = _ms(state, view, win, nyquist)
                row += f"{ms:>10.1f}"
                cells[w] = ms
            except Exception as exc:  # noqa: BLE001
                row += f"{'ERR':>10}"
                cells[w] = f"{type(exc).__name__}"
        print(row)
        results["window"][view] = cells
    print("  (ms per view; flat across widths ⇒ LOD/decimation is doing its job)")


# ── Verdict ───────────────────────────────────────────────────────────────
def verdict(results) -> None:
    print("\n" + "=" * 86)
    print("VERDICT")
    print("-" * 86)
    pan = results.get("pan", {})

    def worst(views, key="cold_p90_ms"):
        vals = [pan[v][key] for v in views if v in pan and key in pan[v]]
        return max(vals) if vals else float("nan")

    t0 = worst(TIER0)
    t2 = worst(TIER2, "cold_median_ms")
    fan = results.get("fanout", {}).get("speedup", float("nan"))
    cs = results.get("cold_start", {})
    lod = cs.get("lod_build_ms", float("nan"))
    print(f"  COLD START (LOD build, session-open):{lod:>8.0f} ms  "
          f"→ {'fine' if lod < 300 else 'NOTICEABLE WAIT' if lod < 2000 else 'MULTI-SECOND WAIT'}"
          f"  ← the 'timeseries loading' you feel; recurs on every processing change")
    print(f"  Tier-0 navigation (warm, worst p90): {t0:>8.1f} ms  "
          f"→ {'RESPONSIVE' if t0 < 150 else 'SLUGGISH' if t0 < 600 else 'SLOW'}  (only AFTER the cold build)")
    print(f"  Tier-2 spectral   (worst median cold):{t2:>8.0f} ms  "
          f"→ {'fine' if t2 < 300 else 'multi-100ms stall' if t2 < 1500 else 'SECONDS-LONG STALL'}")
    print(f"  Fan-out speedup (one process):       {fan:>8.2f}x  "
          f"→ {'parallel' if fan >= 1.6 else 'GIL-serialized (heavy view blocks cheap ones)'}")
    print("\n  Bottom line: scrubbing with Tier-0 panels is "
          f"{'smooth' if t0 < 150 else 'laggy'}; with the spectral panels open, "
          f"each new window {'is cheap' if t2 < 300 else 'stalls (close them while scrubbing, or fix Tier-2 offload + channel-windowed fetch)'}.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, help="real NetCDF recording (default: synthetic)")
    ap.add_argument("--var", type=str, default=None, help="data var name if --data is a Dataset")
    ap.add_argument("--duration", type=float, default=300.0, help="synthetic session length (s)")
    ap.add_argument("--channels", type=int, default=256, help="synthetic channel count")
    ap.add_argument("--fs", type=float, default=500.0, help="synthetic sample rate (Hz)")
    ap.add_argument("--window", type=float, default=10.0, help="navigation window width (s)")
    ap.add_argument("--positions", type=int, default=12, help="pan-sweep window count")
    ap.add_argument("--json", type=Path, help="also write machine-readable results here")
    ap.add_argument("--quick", action="store_true", help="fast smoke (short/narrow)")
    args = ap.parse_args()

    if args.quick:
        args.duration, args.channels, args.fs, args.positions = 120.0, 64, 250.0, 6

    if args.data:
        da = load_session(args.data, args.var)
        src = f"{args.data.name}"
    else:
        da = make_session(args.duration, args.channels, args.fs)
        src = "synthetic"

    duration_s = float(da.sizes["time"] / da.attrs["fs"])
    nyquist = float(da.attrs["fs"]) / 2.0
    win_s = min(args.window, duration_s / 2)
    from tensorscope.server.state import _LOD_LEVELS
    lod = [t for t in _LOD_LEVELS if t < da.sizes["time"]]

    print(f"\nTensorScope navigation audit  —  source: {src}")
    print(f"shape={dict(da.sizes)}  fs={da.attrs['fs']:g}Hz  duration={duration_s:.0f}s  "
          f"RAM={da.nbytes / 1e6:.0f}MB  LOD levels built={lod}")

    results: dict = {
        "meta": {"source": src, "shape": dict(da.sizes), "fs": float(da.attrs["fs"]),
                 "duration_s": duration_s, "ram_mb": da.nbytes / 1e6,
                 "window_s": win_s, "lod_levels": lod},
        "pan": {},
    }
    cold_start(da, duration_s, win_s, nyquist, results)
    pan_sweep(da, duration_s, win_s, args.positions, nyquist, results)
    fanout(da, duration_s, win_s, nyquist, results)
    if "channel" in da.dims:
        channel_scaling(da, duration_s, win_s, nyquist, results)
    window_scaling(da, duration_s, nyquist, results)
    verdict(results)

    if args.json:
        args.json.write_text(json.dumps(results, indent=2))
        print(f"\nwrote {args.json}")
    print()


if __name__ == "__main__":
    main()
