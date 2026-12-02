"""Synchronous HTTP client for the agent-pairing API."""

from __future__ import annotations

import base64
import glob
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import xarray as xr

from tensorscope.core.events.model import EventStream
from tensorscope.pairing.wire import dataarray_to_payload, dataframe_to_b64

DEFAULT_HOST = "http://127.0.0.1:8000"


class PairContext:
    """Thin wrapper over the tensorscope HTTP API for paired-agent workflows.

    Use against a server launched with ``tensorscope serve --pair`` so that
    the agent's mutations are visible in the browser session.
    """

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        *,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        ui_url: str | None = None,
    ):
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.Client(base_url=host.rstrip("/"), timeout=timeout)
            self._owns_client = True
        # The browser UI (vite dev server) usually lives on a DIFFERENT port
        # than the API `host` — remember it so screenshot() needs no url arg.
        self.ui_url = ui_url

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "PairContext":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ── reads ────────────────────────────────────────────────────────────
    def list_tensors(self) -> list[dict[str, Any]]:
        resp = self._client.get("/api/v1/tensors")
        resp.raise_for_status()
        return resp.json()

    def list_events(self) -> list[dict[str, Any]]:
        resp = self._client.get("/api/v1/events")
        resp.raise_for_status()
        return resp.json()

    def read_selection(self) -> dict[str, Any]:
        resp = self._client.get("/api/v1/selection")
        resp.raise_for_status()
        return resp.json()

    def read_viewport(self) -> dict[str, Any]:
        resp = self._client.get("/api/v1/viewport")
        resp.raise_for_status()
        return resp.json()

    def read_ui(self) -> dict[str, Any]:
        """Snapshot what the pair session currently shows.

        Returns ``{rev, selection, viewport, active_tensor, visible_channels,
        active_views, display}``. ``rev`` increments on every state change.
        The browser pushes its local pans/zooms and tensor switches back to
        the server, so ``viewport`` / ``active_tensor`` reflect what the user
        actually sees, not just what the agent last set.
        """
        resp = self._client.get("/api/v1/pair/ui")
        resp.raise_for_status()
        return resp.json()

    # ── mutations ────────────────────────────────────────────────────────
    def add_tensor(
        self,
        name: str,
        data: xr.DataArray,
        *,
        source: str | None = None,
        transform: str = "signal",
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = {
            "name": name,
            "payload": dataarray_to_payload(data),
            "source": source,
            "transform": transform,
            "params": params or {},
        }
        resp = self._client.post("/api/v1/tensors", json=body)
        resp.raise_for_status()
        return resp.json()

    def add_track(self, name: str, data: "xr.DataArray") -> dict[str, Any]:
        """Register a context track (1-D ``(time,)``): categorical (integer
        codes + ``state_names`` attr — e.g. a brainstate/sleep-stage band) or
        scalar (e.g. speed). A categorical track named ``"brainstate"`` also
        powers the hypnogram strip and brainstate overlays."""
        body = {"name": name, "payload": dataarray_to_payload(data)}
        resp = self._client.post("/api/v1/tracks", json=body)
        resp.raise_for_status()
        return resp.json()

    def set_layout(
        self,
        *,
        grid_layout: str | None = None,
        panel_tensors: dict[str, str] | None = None,
        row_weights: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Set the view-grid preset and/or per-panel tensor routing.

        ``grid_layout``: "default", "signal_space", "spectral", "events" or
        "probe_lanes" (ECoG + Neuropixels lanes on a shared time axis).
        ``panel_tensors`` maps slot ids to tensor names, e.g.
        ``{"timeseries": "ecog_grid", "depth_map": "npix",
        "timeseries_npx": "npix", "spectrogram_npx": "npix"}``.
        ``{}`` clears the routing; ``None`` leaves it untouched.
        """
        resp = self._client.put(
            "/api/v1/pair/layout",
            json={
                "grid_layout": grid_layout,
                "panel_tensors": panel_tensors,
                "row_weights": row_weights,
            },
        )
        resp.raise_for_status()
        return resp.json()

    def set_event_filter(
        self, where: str | None = None, state: str | None = None
    ) -> dict[str, Any]:
        """Persist an event filter: event_average uses it, and next/prev_event
        default to it (explicit per-call where/state still win). No args =
        clear. Same semantics as next_event's where/state."""
        resp = self._client.put(
            "/api/v1/pair/event_filter", json={"where": where, "state": state}
        )
        resp.raise_for_status()
        return resp.json()

    def set_band(
        self, lo_hz: float | None = None, hi_hz: float | None = None
    ) -> dict[str, Any]:
        """Band-filter overlay on the timeseries rows (e.g. 0.5–4 slow waves,
        120–250 ripples); call with no args to turn it off."""
        resp = self._client.put(
            "/api/v1/pair/band", json={"lo_hz": lo_hz, "hi_hz": hi_hz}
        )
        resp.raise_for_status()
        return resp.json()

    def set_time_offset(self, tensor: str, offset_s: float) -> dict[str, Any]:
        """View ``tensor`` shifted by ``offset_s`` on the shared time axis
        (0 clears). Event-align two days:
        ``set_time_offset("pair ses-14", t14_event - t10_event)`` — the
        ses-14 lane then shows its event in the same window as ses-10's.
        """
        resp = self._client.put(
            f"/api/v1/pair/time_offset/{tensor}", json={"offset_s": offset_s}
        )
        resp.raise_for_status()
        return resp.json()

    def set_time_axis(self, mode: str = "event") -> dict[str, Any]:
        """Timeseries x ticks: "event" shows t − cursor on every lane (0 =
        the stepped event, day lanes included); "absolute" restores raw
        recording seconds."""
        resp = self._client.put("/api/v1/pair/time_axis", json={"mode": mode})
        resp.raise_for_status()
        return resp.json()

    def set_sidebar(self, tab: str) -> dict[str, Any]:
        """Point the user's sidebar at a tab: "explore", "graph", "tensors",
        "events" (the event table) or "pipeline"."""
        resp = self._client.put("/api/v1/pair/sidebar", json={"tab": tab})
        resp.raise_for_status()
        return resp.json()

    def screenshot(
        self,
        path: str,
        *,
        url: str | None = None,
        width: int = 1600,
        height: int = 900,
        wait_ms: int = 8000,
        executable: str | None = None,
    ) -> dict[str, Any]:
        """Save a PNG of the live UI (round-2 friction 5) — no playwright needed.

        Drives the Chromium that playwright already cached (or any
        chrome/chromium on PATH) in one-shot headless screenshot mode.
        ``wait_ms`` is a REAL-time render budget: the page gets that long to
        load, fetch slices and paint, then the capture fires. (A virtual-time
        budget would never expire on this app — the open SSE /stream keeps
        virtual time pending, which hung the first implementation.)

        ``url`` defaults to ``self.ui_url`` (pass ``ui_url=...`` at
        construction — the vite port, e.g. ``http://localhost:8702``, NOT the
        API port). Override the browser binary with ``executable=`` or the
        ``TENSORSCOPE_CHROMIUM`` env var.
        """
        target = url or self.ui_url
        if not target:
            raise ValueError(
                "no url: pass screenshot(url=...) or PairContext(ui_url=...) "
                "(the vite UI port, not the API port)"
            )
        exe = executable or os.environ.get("TENSORSCOPE_CHROMIUM") or _find_chromium()
        if exe is None:
            raise RuntimeError(
                "no chromium found: set $TENSORSCOPE_CHROMIUM, pass executable=..., "
                "or install one (a playwright browser cache under "
                "~/.cache/ms-playwright works)"
            )
        out = Path(path).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        png = _cdp_screenshot(
            str(exe), str(target), width=int(width), height=int(height), wait_ms=int(wait_ms)
        )
        out.write_bytes(png)
        return {
            "path": str(out),
            "url": str(target),
            "width": int(width),
            "height": int(height),
            "bytes": out.stat().st_size,
        }

    def add_events(
        self,
        name: str,
        events: pd.DataFrame | EventStream,
        *,
        time_col: str = "t",
        id_col: str = "event_id",
        start_col: str | None = None,
        end_col: str | None = None,
        style: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register an event stream on the paired session.

        ``start_col`` / ``end_col`` name the interval-boundary columns; they
        are renamed to the viewer's span convention (``t_start`` / ``t_end``)
        so the timeseries shades each event's [start, end] interval. Columns
        already named ``t0/t1``, ``event_start/event_end``, ``t_start/t_end``,
        ``start_time/end_time``, ``onset/offset`` (or a ``duration`` column)
        are picked up without this. Explicit naming matters for dual-clock
        data (e.g. ``t_start_ecog`` vs ``t_start_npx``): the viewer never
        guesses which clock to shade.
        """
        if isinstance(events, EventStream):
            df = events.df
            time_col = events.time_col
            id_col = events.id_col
        else:
            df = events
        if start_col is not None or end_col is not None:
            rename: dict[str, str] = {}
            if start_col is not None:
                rename[str(start_col)] = "t_start"
            if end_col is not None:
                rename[str(end_col)] = "t_end"
            missing = [c for c in rename if c not in df.columns]
            if missing:
                raise ValueError(f"start_col/end_col not in DataFrame: {missing}")
            df = df.rename(columns=rename)
        body = {
            "name": name,
            "df_b64": dataframe_to_b64(df),
            "time_col": time_col,
            "id_col": id_col,
            "style": style,
        }
        resp = self._client.post("/api/v1/events", json=body)
        resp.raise_for_status()
        return resp.json()

    def set_selection(
        self,
        *,
        time: float | None = None,
        freq: float | None = None,
        ap: int | None = None,
        ml: int | None = None,
        channel: int | None = None,
        follow_with_window_s: float | None = None,
    ) -> dict[str, Any]:
        """Mutate the cursor selection.

        Parameters
        ----------
        follow_with_window_s
            When set, the server also updates the viewport to a window of this
            width centered on the new ``time``. The browser settle order is
            ``selection_changed`` first, then ``viewport_changed`` — matching
            the SSE contract documented in
            ``docs/log/issue/issue-arash-20260508-142724-956601.md``.
        """
        current = self.read_selection()
        for key, value in (
            ("time", time), ("freq", freq), ("ap", ap), ("ml", ml), ("channel", channel),
        ):
            if value is not None:
                current[key] = value
        params: dict[str, Any] | None = None
        if follow_with_window_s is not None:
            params = {"follow_with_window_s": float(follow_with_window_s)}
        resp = self._client.put("/api/v1/selection", json=current, params=params)
        resp.raise_for_status()
        return resp.json()

    def set_viewport(
        self,
        *,
        t_lo: float | None = None,
        t_hi: float | None = None,
        t_center: float | None = None,
        t_window: float | None = None,
    ) -> dict[str, Any]:
        """Pan / frame the visible time window.

        Supply either ``(t_lo, t_hi)`` directly or ``(t_center, t_window)``
        for the centered convenience form (``t_lo = t_center - t_window/2``,
        ``t_hi = t_center + t_window/2``). Publishes ``viewport_changed``
        on the SSE bus on success.
        """
        body: dict[str, Any] = {}
        if t_lo is not None:
            body["t_lo"] = float(t_lo)
        if t_hi is not None:
            body["t_hi"] = float(t_hi)
        if t_center is not None:
            body["t_center"] = float(t_center)
        if t_window is not None:
            body["t_window"] = float(t_window)
        resp = self._client.put("/api/v1/viewport", json=body)
        resp.raise_for_status()
        return resp.json()

    def set_window(self, width_s: float) -> dict[str, Any]:
        """Set the visible-window WIDTH, keeping the current center.

        Center preference: current viewport midpoint → current cursor → 0.
        """
        vp = self.read_viewport().get("time_range")
        if vp is not None:
            center = (float(vp[0]) + float(vp[1])) / 2.0
        else:
            center = float(self.read_selection().get("time") or 0.0)
        return self.set_viewport(t_center=max(0.0, center), t_window=float(width_s))

    # ── UI controls (pair-mode; frictions 2/3/5/6) ───────────────────────
    def set_display(
        self,
        tensor: str,
        *,
        mode: str = "native",
        offset: float | None = None,
        gain: float = 1.0,
        center: bool = True,
    ) -> dict[str, Any]:
        """Per-tensor timeseries display (friction 2).

        ``mode="native"``: traces in data units (µV), optionally per-channel
        centered, stacked ``offset`` µV apart (default ≈2× the median robust
        channel scale). ``mode="zscore"``: legacy per-channel z-score with
        ``offset`` z-units of stacking (default 3.0).
        """
        body = {"mode": mode, "offset": offset, "gain": gain, "center": center}
        resp = self._client.put(f"/api/v1/pair/display/{tensor}", json=body)
        resp.raise_for_status()
        return resp.json()

    def set_channels(self, channels: list[int] | None) -> dict[str, Any]:
        """Choose which timeseries rows show, top→bottom (friction 3).

        Flat channel ids in display order; ``None`` restores default paging.
        """
        resp = self._client.put(
            "/api/v1/pair/channels",
            json={"channels": [int(c) for c in channels] if channels is not None else None},
        )
        resp.raise_for_status()
        return resp.json()

    def set_views(self, views: list[str] | None) -> dict[str, Any]:
        """Choose which view panels are active (friction 5).

        Explicit allow-list of view ids (e.g. ``["timeseries", "navigator"]``;
        others: ``spectrogram_live``, ``psd_heatmap``, ``psd_curve``,
        ``psd_spatial``, ``spatial_map``, ``hypnogram`` …). Hidden panels run
        no queries — spectrogram/PSD stop computing. ``None`` ⇒ all views on.
        """
        resp = self._client.put("/api/v1/pair/views", json={"views": views})
        resp.raise_for_status()
        return resp.json()

    def set_active_tensor(self, name: str) -> dict[str, Any]:
        """Switch the tensor the workspace renders (friction 6).

        When the current viewport falls outside the new tensor's time range,
        the server reframes to the start of its range (same window width) so
        the panel never goes blank. Call ``set_views`` AFTER this — switching
        tensors resets the views allow-list client-side.
        """
        resp = self._client.put("/api/v1/pair/active_tensor", json={"name": name})
        resp.raise_for_status()
        return resp.json()

    def set_event_streams(self, streams: list[str] | None) -> dict[str, Any]:
        """Choose which event streams overlay the timeseries (draw order).

        All named streams get pinned (markers + event table); the first
        becomes the active table stream. ``None`` releases agent control and
        keeps the user's own pin set. Unknown names → 400 listing them.
        """
        resp = self._client.put(
            "/api/v1/pair/event_streams",
            json={"streams": [str(s) for s in streams] if streams is not None else None},
        )
        resp.raise_for_status()
        return resp.json()

    def next_event(
        self,
        stream: str,
        *,
        window_s: float | None = None,
        wrap: bool = False,
        where: str | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        """Step the cursor to the next event of ``stream`` and follow with the viewport.

        Returns ``{stepped, event_id, time, n_events, n_matching, selection,
        viewport}``. With no later (matching) event, ``stepped`` is False and
        the view is untouched — unless ``wrap=True``, which jumps to the first
        matching event.

        ``where`` filters by attributes — a pandas ``DataFrame.query``
        expression over the stream's columns, e.g.
        ``"dg_over_ca1 < 2 & above_h & -90 <= phase <= 0"`` (pandas ``in`` is
        membership, not a range — use chained comparison). ``state`` keeps
        only events inside that brainstate's intervals (needs a
        ``brainstate`` track), e.g. ``state="NREM"``.
        """
        return self._event_step(stream, "next", window_s, wrap, where, state)

    def prev_event(
        self,
        stream: str,
        *,
        window_s: float | None = None,
        wrap: bool = False,
        where: str | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        """Step the cursor to the previous matching event of ``stream``
        (wrap → last match). Same ``where``/``state`` filter as next_event."""
        return self._event_step(stream, "prev", window_s, wrap, where, state)

    def _event_step(
        self,
        stream: str,
        direction: str,
        window_s: float | None,
        wrap: bool = False,
        where: str | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            "/api/v1/pair/event_step",
            json={
                "stream": stream,
                "direction": direction,
                "window_s": window_s,
                "wrap": wrap,
                "where": where,
                "state": state,
            },
        )
        resp.raise_for_status()
        return resp.json()


def _cdp_screenshot(
    exe: str, url: str, *, width: int, height: int, wait_ms: int
) -> bytes:
    """Capture a page via the DevTools protocol (CDP).

    The one-shot ``--screenshot`` CLI mode never captures while any network
    connection is still pending — and the pair UI holds an SSE ``/stream``
    open forever, so both ``--virtual-time-budget`` and ``--timeout`` hang or
    skip the write. CDP sidesteps that: navigate, give the page ``wait_ms``
    REAL milliseconds to fetch and paint, then ``Page.captureScreenshot``.
    """
    try:
        from websockets.sync.client import connect  # bundled with uvicorn[standard]
    except ImportError as exc:  # pragma: no cover — env without websockets
        raise RuntimeError(
            "screenshot needs the 'websockets' package (it ships with "
            "uvicorn[standard]; pip install websockets)"
        ) from exc

    import json as _json
    import threading as _threading
    import time as _time
    import urllib.request as _url

    profile = tempfile.mkdtemp(prefix="tscope-shot-")
    proc = subprocess.Popen(
        [
            exe,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--hide-scrollbars",
            f"--user-data-dir={profile}",
            f"--window-size={width},{height}",
            "--remote-debugging-port=0",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # The ws endpoint is announced on stderr: "DevTools listening on ws://…".
        ws_browser = None
        deadline = _time.monotonic() + 30.0
        assert proc.stderr is not None
        while _time.monotonic() < deadline:
            line = proc.stderr.readline()
            if not line:
                if proc.poll() is not None:
                    raise RuntimeError("chromium exited before DevTools came up")
                continue
            if "DevTools listening on" in line:
                ws_browser = line.split("DevTools listening on", 1)[1].strip()
                break
        if not ws_browser:
            raise RuntimeError("no DevTools endpoint within 30 s")
        # Keep draining stderr in the background: once we stop reading, a
        # chatty chromium fills the 64 KB pipe and BLOCKS on write — the
        # browser then stalls and every CDP call times out (that env-specific
        # "TimeoutError after 60 s" failure mode).
        _threading.Thread(
            target=lambda: [None for _ in iter(proc.stderr.readline, "")],
            daemon=True,
        ).start()
        port = ws_browser.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[1]

        # Find the page target's own ws endpoint.
        with _url.urlopen(f"http://127.0.0.1:{port}/json", timeout=10) as resp:
            targets = _json.loads(resp.read().decode("utf-8"))
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            raise RuntimeError("no page target on the DevTools endpoint")

        with connect(page["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024) as ws:
            msg_id = 0

            def call(method: str, params: dict | None = None) -> dict:
                nonlocal msg_id
                msg_id += 1
                ws.send(_json.dumps({"id": msg_id, "method": method, "params": params or {}}))
                while True:
                    try:
                        reply = _json.loads(ws.recv(timeout=60))
                    except TimeoutError as exc:
                        raise RuntimeError(
                            f"CDP {method}: no reply within 60 s"
                        ) from exc
                    if reply.get("id") == msg_id:
                        if "error" in reply:
                            raise RuntimeError(f"CDP {method}: {reply['error']}")
                        return reply.get("result", {})

            call("Page.enable")
            call("Page.navigate", {"url": url})
            _time.sleep(max(wait_ms, 0) / 1000.0)
            shot = call("Page.captureScreenshot", {"format": "png"})
        return base64.b64decode(shot["data"])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


def _find_chromium() -> str | None:
    """Locate a usable chromium: the playwright cache first (newest build),
    then common PATH names."""
    cache = Path.home() / ".cache" / "ms-playwright"
    # Prefer the headless shell: the one-shot --screenshot mode is reliable
    # there, while the full chromium build intermittently hangs or skips the
    # write under a fresh --user-data-dir on this class of host.
    patterns = (
        str(cache / "chromium_headless_shell-*" / "chrome-headless-shell-linux*" / "chrome-headless-shell"),
        str(cache / "chromium-*" / "chrome-linux*" / "chrome"),
    )
    for pattern in patterns:
        for c in sorted(glob.glob(pattern), reverse=True):
            if os.access(c, os.X_OK):
                return c
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def get_context(
    host: str = DEFAULT_HOST, *, timeout: float = 30.0, ui_url: str | None = None
) -> PairContext:
    """Open a paired session against a running ``tensorscope serve --pair``."""
    return PairContext(host, timeout=timeout, ui_url=ui_url)
