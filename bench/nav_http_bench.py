"""End-to-end HTTP navigation bench against a LIVE uvicorn server.

Complements ``bench/nav_audit.py`` (in-process compute+encode) by measuring the
**full server round-trip**: HTTP + uvicorn's single-worker sync-route threadpool +
selection/session + compute + Arrow encode + localhost wire transfer. The only
thing still excluded is browser Arrow-decode + render (that needs the Playwright
``/tmp/pwdbg`` path against ``make audit-ui``).

It is self-contained — it writes the synthetic long session to a temp ``.nc``,
spawns ``python -m tensorscope.cli serve`` as a SEPARATE process (so the server
has its own GIL: a faithful single-worker deployment), drives it over real HTTP
with ``httpx``, then tears the server down. Everything happens inside one
invocation, so there is no lingering "live app" for the harness to SIGTERM.

The headline number is the **concurrent fan-out**: firing the open-panel set at
one window over real HTTP shows whether uvicorn's threadpool parallelizes the
work or the single process GIL-serializes it (the in-process bench predicts the
latter; this confirms it on the wire).

Run:
    PYTHONPATH=src pixi run python bench/nav_http_bench.py            # 300s/256ch
    PYTHONPATH=src pixi run python bench/nav_http_bench.py --quick    # fast smoke
    pixi run bench-nav-http            # (pixi task)  /  -- --quick
"""
from __future__ import annotations

import argparse
import os
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

# bench/ is not a package; the script's own dir is on sys.path[0] so this works.
from nav_audit import (  # noqa: E402
    ALL_VIEWS,
    PANEL_SET,
    TIER0,
    TIER1,
    TIER2,
    _windows,
    make_request,
    make_session,
)


def wait_for_server(base: str, log_path: Path, proc: subprocess.Popen, timeout: float = 90.0) -> None:
    """Poll the tensor-list endpoint until the server answers (or fail loudly)."""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early (code {proc.returncode}):\n{log_path.read_text()[-2000:]}")
        try:
            r = httpx.get(f"{base}/v1/tensors", timeout=2.0)
            if r.status_code == 200:
                return
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
        time.sleep(0.5)
    raise RuntimeError(f"server not ready in {timeout}s (last: {last})\n{log_path.read_text()[-2000:]}")


def post_ms(client: httpx.Client, url: str, view: str, window, nyquist: float):
    """One real HTTP slice round-trip → (elapsed_ms, payload_bytes, status)."""
    body = make_request(view, window, nyquist=nyquist).model_dump(mode="json")
    t0 = time.perf_counter()
    r = client.post(url, json=body)
    ms = (time.perf_counter() - t0) * 1e3
    return ms, len(r.content), r.status_code


def _fmt(v: float) -> str:
    return f"{v:>9.1f}" if v < 100000 else f"{v / 1000:>8.1f}k"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duration", type=float, default=300.0)
    ap.add_argument("--channels", type=int, default=256)
    ap.add_argument("--fs", type=float, default=500.0)
    ap.add_argument("--window", type=float, default=10.0)
    ap.add_argument("--positions", type=int, default=10)
    ap.add_argument("--port", type=int, default=8753)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--keep-data", action="store_true", help="don't delete the temp .nc")
    args = ap.parse_args()
    if args.quick:
        args.duration, args.channels, args.fs, args.positions = 120.0, 64, 250.0, 6

    nyquist = args.fs / 2.0
    win_s = min(args.window, args.duration / 2)

    # 1. Build synthetic long session and write it to a temp NetCDF the CLI can serve.
    da = make_session(args.duration, args.channels, args.fs)
    da.name = "signal"
    tmp = Path(tempfile.gettempdir()) / f"nav_http_bench_{args.channels}ch_{int(args.duration)}s.nc"
    da.to_netcdf(tmp)
    print(f"\nHTTP navigation audit  —  serving {tmp.name}  "
          f"({dict(da.sizes)}, fs={args.fs:g}Hz, {da.nbytes / 1e6:.0f}MB)")

    base = f"http://127.0.0.1:{args.port}/api"
    log_path = Path(tempfile.gettempdir()) / "nav_http_bench_server.log"
    env = {**os.environ, "PYTHONPATH": f"src{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}

    # 2. Spawn the real server in its own process (own GIL = single-worker deployment).
    with open(log_path, "w") as logf:
        proc = subprocess.Popen(
            [sys.executable, "-m", "tensorscope.cli", "serve", str(tmp),
             "--host", "127.0.0.1", "--port", str(args.port)],
            stdout=logf, stderr=subprocess.STDOUT, env=env,
        )
    try:
        wait_for_server(base, log_path, proc)
        with httpx.Client(timeout=180.0, limits=httpx.Limits(max_connections=16)) as client:
            name = client.get(f"{base}/v1/tensors").json()[0]["name"]
            url = f"{base}/v2/tensors/{name}/slice"
            print(f"server up — tensor '{name}', endpoint POST {url}\n")

            # ── §1 PAN SWEEP (end-to-end HTTP) ──────────────────────────────
            print("=" * 86)
            print(f"§1  PAN SWEEP over HTTP — {win_s:g}s window across {args.duration:g}s "
                  f"({args.positions} cold positions)")
            print("-" * 86)
            print(f"{'view':<18}{'tier':<7}{'cold med':>10}{'cold p90':>10}{'cold max':>10}{'warm':>9}{'KB':>9}")
            full = (0.0, args.duration)
            for view in ALL_VIEWS:
                tier = "T0" if view in TIER0 else ("T1" if view in TIER1 else "T2")
                n = args.positions if view not in TIER2 else max(4, args.positions // 2)
                wins = [full] * n if view == "navigator" else _windows(args.duration, win_s, n)
                post_ms(client, url, view, wins[0], nyquist)  # warm LOD/session
                colds, kb, bad = [], 0, 0
                for w in wins:
                    ms, nbytes, st = post_ms(client, url, view, w, nyquist)
                    colds.append(ms); kb = nbytes / 1024; bad += (st != 200)
                warm, _, _ = post_ms(client, url, view, wins[0], nyquist)
                cs = sorted(colds)
                p90 = cs[min(len(cs) - 1, int(0.9 * len(cs)))]
                flag = "  !some non-200" if bad else ""
                print(f"{view:<18}{tier:<7}{_fmt(statistics.median(colds))}{_fmt(p90)}"
                      f"{_fmt(max(colds))}{_fmt(warm)}{kb:>9.0f}{flag}")
            print("\n  cold = HTTP round-trip to a new window; warm = immediate revisit "
                  "(server P1 cache hit, so this ≈ pure HTTP+wire+decode-bytes overhead).")

            # ── §2 CONCURRENT FAN-OUT (real uvicorn threadpool) ─────────────
            print("\n" + "=" * 86)
            print(f"§2  CONCURRENT FAN-OUT over HTTP — {len(PANEL_SET)} panels, one window")
            print("-" * 86)
            for v in PANEL_SET:  # warm each so timing is compute, not LOD build
                post_ms(client, url, v, (0.0, win_s), nyquist)
            w_serial = (args.duration * 0.40, args.duration * 0.40 + win_s)
            w_thread = (args.duration * 0.60, args.duration * 0.60 + win_s)
            t0 = time.perf_counter()
            for v in PANEL_SET:
                post_ms(client, url, v, w_serial, nyquist)
            serial_ms = (time.perf_counter() - t0) * 1e3
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=len(PANEL_SET)) as ex:
                list(ex.map(lambda v: post_ms(client, url, v, w_thread, nyquist), PANEL_SET))
            thread_ms = (time.perf_counter() - t0) * 1e3
            ratio = serial_ms / thread_ms if thread_ms else float("nan")
            print(f"  panels:        {', '.join(PANEL_SET)}")
            print(f"  serial  (sum): {serial_ms:>8.0f} ms")
            print(f"  threaded(wall):{thread_ms:>8.0f} ms")
            print(f"  speedup:       {ratio:>8.2f}x   "
                  f"({'GIL-serialized — one worker, heavy view blocks the rest' if ratio < 1.6 else 'parallel'})")
            print("\n  This is the real single-worker uvicorn behavior a browser sees when a "
                  "window\n  change fans out ~5 view requests at once.")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if not args.keep_data:
            tmp.unlink(missing_ok=True)
    print()


if __name__ == "__main__":
    main()
