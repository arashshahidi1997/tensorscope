"""Server-side adapters over TensorScope core models."""

from __future__ import annotations

import asyncio
import time
import base64
import json
import logging
import warnings
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.ipc as pa_ipc
import xarray as xr

from tensorscope.core.events import EventRegistry, EventStream
from tensorscope.core.layout import LayoutManager
from tensorscope.core.probe_layout import ProbeLayout
from tensorscope.core.state import SelectionState, TensorNode, TensorScopeState, Viewport
from tensorscope.core.transforms import TransformCache, TransformExecutor, TransformRegistry, WorkspaceDAG
from tensorscope.core.transforms.builtins import register_builtins
from tensorscope.core.transforms.dag import DAGTensorNode
from tensorscope.core.transforms.model import DerivedTensor
from tensorscope.server.models import (
    CoordSummaryDTO,
    DownsampleMethod,
    ElectrodeDTO,
    ElectrodeLayoutDTO,
    EventStreamMetaDTO,
    EventStyleDTO,
    PairFidelityDTO,
    LayoutDTO,
    PairDisplayDTO,
    PairUiDTO,
    ProbeLayoutDTO,
    ProcessingParamsDTO,
    SelectionDTO,
    StateDTO,
    TensorMetaDTO,
    TensorSliceDTO,
    TensorSliceRequestDTO,
    TensorSummaryDTO,
    ViewportDTO,
)


_INLINE_COORD_LIMIT = 32
# P1: bound on the per-session per-view result cache (LRU). Returning to a
# previously-seen window (scrub back, panel toggle, re-open) serves the cached
# sliced DataArray instead of recomputing the multitaper PSD / spectrogram /
# min-max envelope. ~64 distinct (view, window, params) entries is generous for
# interactive navigation while keeping the per-session footprint bounded.
_VIEW_RESULT_CACHE_MAX = 64
# P2: fixed LOD ladder (target point-counts, ascending = increasing resolution)
# for the Tier-0 time views (timeseries / navigator). A wide zoomed-out window
# slices from the coarsest level whose in-window samples still support the point
# budget, instead of min/max-enveloping a 150k×256 full-rate window every
# request. Levels coarser than the tensor (target >= time length) are skipped.
_LOD_LEVELS: tuple[int, ...] = (4_000, 16_000, 64_000)
# Safety cap on un-decimated (downsample=NONE) time windows. A full-resolution
# timeseries/raster request lets the frontend inspect every sample (e.g. ripples
# 100–250 Hz) but must be bounded so a frontend bug can't request a 600 s
# un-decimated payload and OOM/stall the single-worker server.
MAX_FULLRES_SAMPLES = 60_000
# Safety cap on the windowed element count read from a LAZY (memory-mapped)
# recording, per slice. A lazy .lfp is served Neuroscope-style — only the visible
# window is read from disk — so any single view must stay bounded; a full-session
# (or huge-zoom) read would materialise the whole file into RAM and OOM the single
# worker. 64 M elements ≈ 256 MB float32 worst-case (e.g. ~200 s × 256 ch);
# normal bounded windows (tens of seconds × channels) are far below it. Over → 400.
MAX_LAZY_WINDOW_CELLS = 64_000_000
_VIEW_REGISTRY: dict[frozenset[str], list[str]] = {
    frozenset({"time", "AP", "ML"}): ["timeseries", "spatial_map", "raster", "propagation_frame", "propagation_movie", "navigator", "psd_live", "spectrogram_live", "event_average"],
    frozenset({"time", "channel"}): ["timeseries", "raster", "navigator", "psd_live", "spectrogram_live", "event_average"],
    frozenset({"time", "freq", "AP", "ML"}): ["spectrogram", "psd_spatial"],
    frozenset({"time", "freq", "channel"}): ["spectrogram", "psd_average"],
    # Behavioral position: (time, axis) where axis ∈ {x,y,z}. The trajectory
    # view pivots the long-format slice into a 2-D path; timeseries plots the
    # per-axis traces. No special slice branch — the default path returns the
    # windowed (time, axis) data, which both views consume.
    frozenset({"time", "axis"}): ["trajectory", "timeseries"],
}


@dataclass
class _Subscriber:
    """One SSE subscriber: an asyncio queue plus the loop it lives on."""

    queue: asyncio.Queue
    loop: asyncio.AbstractEventLoop


@dataclass
class ServerState:
    """Single-session mutable server state."""

    app_state: TensorScopeState
    layout: LayoutManager
    events: EventRegistry
    brainstates: xr.DataArray | None = None
    # Generic context tracks (auxiliary, time-aligned strips): categorical bands
    # (brainstate, sleep stage) or scalar traces (speed, EMG). brainstate is
    # registered here as track "brainstate" too — `brainstates` above stays the
    # back-compat slot the /brainstates router reads. See io/tracks.py.
    tracks: dict[str, xr.DataArray] = field(default_factory=dict)
    # G7: per-electrode region annotations loaded from a sidecar JSON file.
    # None when no sidecar accompanied the dataset — the /probe_layout
    # endpoint returns 404 in that case and the frontend renders unchanged.
    probe_layout: ProbeLayout | None = None
    # G9: directory the dataset was loaded from. Used as the destination
    # for review-decision exports (``<dataset_dir>/review/...``). None when
    # the server was constructed from an in-memory DataArray (tests, demos)
    # — review export then returns 403.
    dataset_dir: Path | None = None
    processing: ProcessingParamsDTO = None  # type: ignore[assignment]
    transform_registry: TransformRegistry = None  # type: ignore[assignment]
    _transform_executor: TransformExecutor = None  # type: ignore[assignment]
    _transform_cache: TransformCache = None  # type: ignore[assignment]
    _dag: WorkspaceDAG = None  # type: ignore[assignment]
    _processed_cache: dict = None  # type: ignore[assignment]  # {tensor_name: xr.DataArray}
    _processed_params_hash: str | None = None
    # P1: per-view result cache (LRU). Keyed by (tensor, request, mask, processing)
    # → the post-compute `_prepare_slice` tuple, so a revisited window serves both
    # the v1 and v2 encoders without recomputing. Initialized in __post_init__ so
    # each per-session deepcopy gets its own dict (matches _processed_cache).
    _view_result_cache: OrderedDict = None  # type: ignore[assignment]
    # P2: per-session LOD ladder cache, keyed (tensor, processing_dump, target)
    # → a min/max-envelope decimation of the *processed* full tensor. Built
    # lazily (only when a wide window actually warrants it) and cleared whenever
    # processing changes. Initialized in __post_init__ for deepcopy isolation.
    _lod_cache: dict = None  # type: ignore[assignment]
    # Fix #2: per-session per-channel display scale cache, keyed
    # (tensor, processing_dump) → (center, scale) DataArrays computed ONCE over
    # the full processed tensor so the timeseries z-score is window-independent
    # (amplitude stable across pan/zoom). Cleared whenever processing changes,
    # alongside the LOD ladder. Initialized in __post_init__ for deepcopy isolation.
    _channel_scale_cache: dict = None  # type: ignore[assignment]
    _subscribers: list[_Subscriber] = field(default_factory=list)
    # Long-poll waiters on the rev counter (GET /pair/ui?wait_rev=…): one
    # (loop, future) per held request, resolved from publish() across the
    # sync-route threadpool boundary. Push-equivalent latency through proxy
    # chains that buffer SSE (D4R: the 2 s poll was the tensor-switch blank).
    _rev_waiters: list = field(default_factory=list)
    # Monotonic state-change counter (agent-pairing): bumped on every publish,
    # with or without live subscribers, so a cheap poll of GET /pair/ui can
    # detect changes even when an intermediate proxy buffers the SSE stream.
    _rev: int = 0
    # Agent-pairing UI controls (/pair router): which timeseries rows show
    # (flat channel ids in display order), which view panels are active, and
    # per-tensor display params. None ⇒ frontend defaults apply.
    visible_channels: list[int] | None = None
    active_views: list[str] | None = None
    # Agent-chosen event-stream overlay set (names, draw order). None ⇒ the
    # frontend's own pin state (user-managed, persisted) is left alone.
    event_streams: list[str] | None = None
    display_params: dict[str, PairDisplayDTO] = field(default_factory=dict)
    # Friction 6 (pair round 2): per-tensor fidelity of the last served
    # time-windowed slice (effective fs, decimation vs native, units, display
    # mode) — read back via /pair/ui so a coarse or mis-scaled display is
    # detectable by the driving agent instead of merely looking plausible.
    slice_fidelity: dict[str, PairFidelityDTO] = field(default_factory=dict)
    # Agent-chosen sidebar tab (None = never touched). Friction 2: lets the
    # pair agent surface non-grid panels (the event table lives in a tab).
    sidebar_tab: str | None = None
    # True when the server runs under ``serve --pair`` (shared session).
    # Pair sessions default µV-labelled tensors to the NATIVE display so an
    # agent-fed recording reads in true amplitudes without a set_display per
    # tensor (D4R round 3 #7). Explicit display_params always win.
    pair_mode: bool = False
    # Per-tensor view-time offsets (round 4 #1): slice requests for tensor T
    # read T at [t0+offset, t1+offset] and return time coords shifted back,
    # so another session's tensor can ride the shared axis event-aligned.
    time_offsets: dict[str, float] = field(default_factory=dict)
    # Band-filter overlay (round 5 (b)) + per-row height weights (round 5 (c)).
    band: tuple[float, float] | None = None
    row_weights: dict[str, float] = field(default_factory=dict)
    # Persistent event filter (round-5 retest #1): {"where", "state"} applied
    # to event_average and as the default for event_step (explicit per-call
    # args win). Set via PUT /pair/event_filter; None = off.
    event_filter: dict[str, str | None] | None = None
    # Timeseries x-tick mode (round-5 follow-up): "absolute" | "event".
    time_axis: str = "absolute"
    # Agent-chosen grid preset + per-slot tensor routing (friction 4:
    # multi-tensor layout — e.g. probe_lanes with ecog+npx lanes).
    grid_layout: str | None = None
    panel_tensors: dict[str, str] = field(default_factory=dict)
    # Per-tensor channel masks (flat channel ids: ml*n_ap+ap for grid, or channel idx).
    # Stored as sorted lists rather than sets so deepcopy + JSON round-trip is stable.
    channel_masks: dict[str, list[int]] = field(default_factory=dict)
    # Status from the last processing attempt — surfaced via slice meta so the
    # frontend can flag a silent fallback. Audit F21.
    _processing_errors: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.processing is None:
            self.processing = ProcessingParamsDTO()
        if self._processed_cache is None:
            self._processed_cache = {}
        if self._view_result_cache is None:
            self._view_result_cache = OrderedDict()
        if self._lod_cache is None:
            self._lod_cache = {}
        if self._channel_scale_cache is None:
            self._channel_scale_cache = {}
        if self.transform_registry is None:
            self.transform_registry = TransformRegistry()
            register_builtins(self.transform_registry)
        if self._transform_cache is None:
            self._transform_cache = TransformCache()
        if self._dag is None:
            self._dag = WorkspaceDAG()
            # Seed DAG with source tensors already in the registry.
            for name in self.app_state.tensors.list():
                node = self.app_state.tensors.get(name)
                if node.source is None and not self._dag.has_node(name):
                    self._dag.add_tensor_node(DAGTensorNode(
                        id=name, tensor_id=name, node_type="source",
                    ))
        if self._transform_executor is None:
            self._transform_executor = TransformExecutor(
                self.transform_registry,
                self.app_state.tensors,
                self._transform_cache,
                dag=self._dag,
            )

    def state_dto(self, session_id: str) -> StateDTO:
        return StateDTO(
            session_id=session_id,
            active_tensor=self.app_state.active_tensor,
            selection=SelectionDTO.from_selection(self.app_state.selection),
            viewport=ViewportDTO.from_viewport(self.app_state.viewport),
            layout=self.layout_dto(),
            tensors=[tensor_summary(node) for node in self.iter_nodes()],
            events=[event_stream_meta(stream) for stream in self.iter_events()],
        )

    def iter_nodes(self) -> list[TensorNode]:
        return [self.app_state.tensors.get(name) for name in self.app_state.tensors.list()]

    def iter_events(self) -> list[EventStream]:
        return [self.events.get(name) for name in self.events.list() if self.events.get(name) is not None]

    def get_node(self, name: str) -> TensorNode:
        return self.app_state.tensors.get(name)

    def get_event_stream(self, name: str) -> EventStream | None:
        return self.events.get(name)

    def update_selection(self, selection: SelectionDTO) -> SelectionDTO:
        self.app_state.selection = SelectionState(**selection.model_dump())
        return SelectionDTO.from_selection(self.app_state.selection)

    def update_viewport(self, t_lo: float, t_hi: float) -> ViewportDTO:
        self.app_state.viewport = Viewport(time_range=(float(t_lo), float(t_hi)))
        return ViewportDTO.from_viewport(self.app_state.viewport)

    # ── agent-pairing control surface (/pair router) ─────────────────────
    async def wait_for_rev_change(self, rev: int, timeout_s: float) -> None:
        """Hold until ``_rev`` exceeds ``rev`` or ``timeout_s`` passes.

        Long-poll support for GET /pair/ui: the browser re-issues the request
        as soon as it returns, so an agent action reaches the page within one
        round-trip instead of a poll interval.
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while self._rev <= rev:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            waiter_loop = asyncio.get_running_loop()
            fut: "asyncio.Future[None]" = waiter_loop.create_future()
            entry = (waiter_loop, fut)
            self._rev_waiters.append(entry)
            try:
                await asyncio.wait_for(fut, timeout=remaining)
            except asyncio.TimeoutError:
                return
            finally:
                try:
                    self._rev_waiters.remove(entry)
                except ValueError:
                    pass

    def pair_ui_dto(self) -> PairUiDTO:
        """Snapshot of the agent-drivable UI state + the change counter."""
        avail: list[str] | None = None
        try:
            node = self.get_node(self.app_state.active_tensor)
            avail = list(available_views(node.data))
        except Exception:
            avail = None
        return PairUiDTO(
            rev=self._rev,
            selection=SelectionDTO.from_selection(self.app_state.selection),
            viewport=ViewportDTO.from_viewport(self.app_state.viewport),
            active_tensor=self.app_state.active_tensor,
            visible_channels=(
                list(self.visible_channels) if self.visible_channels is not None else None
            ),
            active_views=list(self.active_views) if self.active_views is not None else None,
            event_streams=list(self.event_streams) if self.event_streams is not None else None,
            display=dict(self.display_params),
            fidelity=dict(self.slice_fidelity),
            sidebar_tab=self.sidebar_tab,
            grid_layout=self.grid_layout,
            panel_tensors=dict(self.panel_tensors),
            available_views=avail,
            time_offsets=dict(self.time_offsets),
            band=self.band,
            row_weights=dict(self.row_weights),
            event_filter=dict(self.event_filter) if self.event_filter else None,
            time_axis=self.time_axis,
        )

    def set_visible_channels(self, channels: list[int] | None) -> list[int] | None:
        """Set which timeseries rows show (flat ids, display order); None resets."""
        if channels is not None:
            channels = [int(c) for c in channels]
            if any(c < 0 for c in channels):
                raise ValueError("channel ids must be >= 0")
        self.visible_channels = channels
        self.publish("channels_changed", {"channels": channels})
        return channels

    def set_active_views(self, views: list[str] | None) -> list[str] | None:
        """Set the active view panels (explicit allow-list); None ⇒ all on."""
        if views is not None:
            views = [str(v) for v in views]
        self.active_views = views
        self.publish("views_changed", {"views": views})
        return views

    def set_active_tensor(self, name: str) -> str:
        """Switch the workspace's active tensor (KeyError → 404 if unknown).

        When the current viewport (or cursor) falls entirely outside the new
        tensor's time range — multi-session reviews where each tensor covers
        a different absolute time span — the view is reframed to the start of
        the new tensor's range, preserving the window width (D4R friction B:
        switching tensors otherwise left a blank panel).
        """
        node = self.app_state.tensors.get(name)  # raises KeyError if missing
        self.app_state.active_tensor = name
        self.publish("active_tensor_changed", {"name": name})

        if "time" not in node.data.coords:
            return name
        tvals = node.data.coords["time"].values
        if tvals.size == 0:
            return name
        tmin, tmax = float(tvals[0]), float(tvals[-1])
        tr = self.app_state.viewport.time_range
        sel_t = float(self.app_state.selection.time)
        view_outside = tr is not None and (float(tr[1]) < tmin or float(tr[0]) > tmax)
        cursor_outside = sel_t < tmin or sel_t > tmax
        if view_outside or (tr is None and cursor_outside):
            width = (float(tr[1]) - float(tr[0])) if tr is not None else 3.0
            width = min(width, max(tmax - tmin, 1e-9))
            lo, hi = tmin, tmin + width
            selection = SelectionDTO.from_selection(self.app_state.selection)
            selection = selection.model_copy(update={"time": max(0.0, (lo + hi) / 2.0)})
            updated = self.update_selection(selection)
            self.publish("selection_changed", updated.model_dump())
            viewport = self.update_viewport(lo, hi)
            self.publish("viewport_changed", viewport.model_dump(mode="json"))
        return name

    def set_pair_layout(
        self,
        grid_layout: str | None,
        panel_tensors: dict[str, str] | None,
        row_weights: dict[str, float] | None = None,
    ) -> None:
        """Set the grid preset and/or per-slot tensor routing (friction 4).

        Unknown tensor names are a ValueError (→ 400) so a typo is loud.
        ``panel_tensors={}`` clears the routing; ``None`` leaves it as is.
        """
        if panel_tensors is not None:
            registered = set(self.app_state.tensors.list())
            for slot, tensor in panel_tensors.items():
                if tensor not in registered:
                    raise ValueError(
                        f"panel_tensors[{slot!r}]: unknown tensor {tensor!r} "
                        f"(registered: {sorted(registered)})"
                    )
            self.panel_tensors = dict(panel_tensors)
        if grid_layout is not None:
            self.grid_layout = str(grid_layout)
        if row_weights is not None:
            self.row_weights = {
                str(k): float(v) for k, v in row_weights.items() if float(v) > 0
            }
        self.publish(
            "layout_changed",
            {
                "grid_layout": self.grid_layout,
                "panel_tensors": dict(self.panel_tensors),
                "row_weights": dict(self.row_weights),
            },
        )

    def set_band(self, lo_hz: float | None, hi_hz: float | None) -> tuple[float, float] | None:
        """Set (both None clears) the timeseries band-filter overlay."""
        self.band = (float(lo_hz), float(hi_hz)) if lo_hz is not None and hi_hz is not None else None
        self.publish("band_changed", {"band": list(self.band) if self.band else None})
        return self.band

    def set_event_filter(
        self, where: str | None, state_name: str | None
    ) -> dict[str, str | None] | None:
        """Persist an event filter for stepping + averaging (both None clears)."""
        if where is None and state_name is None:
            self.event_filter = None
        else:
            self.event_filter = {"where": where, "state": state_name}
        self.publish("event_filter_changed", {"filter": self.event_filter})
        return self.event_filter

    def set_time_offset(self, tensor: str, offset_s: float) -> float:
        """Set (or clear, with 0) a tensor's view-time offset (round 4 #1)."""
        self.get_node(tensor)  # KeyError → 404 on unknown tensor
        off = float(offset_s)
        if off == 0.0:
            self.time_offsets.pop(tensor, None)
        else:
            self.time_offsets[tensor] = off
        self.publish("time_offset_changed", {"tensor": tensor, "offset_s": off})
        return off

    def set_time_axis(self, mode: str) -> str:
        """Switch timeseries x ticks between absolute and event-relative."""
        self.time_axis = str(mode)
        self.publish("time_axis_changed", {"mode": self.time_axis})
        return self.time_axis

    def set_sidebar_tab(self, tab: str) -> str:
        """Point the user's sidebar at a tab (friction 2: event table)."""
        self.sidebar_tab = str(tab)
        self.publish("sidebar_changed", {"tab": self.sidebar_tab})
        return self.sidebar_tab

    def register_track(self, name: str, da: xr.DataArray) -> dict[str, Any]:
        """Register a runtime context track (pair round 2, friction 2).

        Validates the 1-D ``(time,)`` shape; a categorical track named
        ``"brainstate"`` also becomes the session's brainstate source so the
        hypnogram strip and brainstate overlays work for agent-fed sessions
        (the back-compat ``/brainstates`` router reads ``self.brainstates``).
        """
        if tuple(str(d) for d in da.dims) != ("time",):
            raise ValueError(
                f"track {name!r} must be 1-D with dims ('time',), got {tuple(da.dims)}"
            )
        if "time" not in da.coords:
            raise ValueError(f"track {name!r} needs a 'time' coordinate")
        # state_names may arrive as a LIST attr (the natural xarray form);
        # every reader splits a comma string, so normalize here — str() of a
        # list produces "['a', 'b']" garbage labels (D4R round-3 retest #2).
        state_names = da.attrs.get("state_names")
        if isinstance(state_names, (list, tuple)):
            da = da.copy()
            da.attrs = dict(da.attrs)
            da.attrs["state_names"] = ",".join(str(x).strip() for x in state_names)
        kind = track_kind(da)
        if kind == "categorical" and not str(da.attrs.get("state_names", "")).strip():
            raise ValueError(
                f"categorical track {name!r} needs a 'state_names' attr "
                "(comma-separated labels)"
            )
        self.tracks[name] = da
        if name == "brainstate" and kind == "categorical":
            self.brainstates = da
        meta = track_meta(name, da)
        self.publish("tracks_changed", {"name": name, "kind": kind})
        return meta

    def set_event_streams(self, streams: list[str] | None) -> list[str] | None:
        """Set which event streams overlay the timeseries (ValueError → 400).

        Names must exist in the event registry. None releases agent control
        (the browser keeps its current user-pinned set).
        """
        if streams is not None:
            streams = [str(s) for s in streams]
            known = set(self.events.list())
            unknown = [s for s in streams if s not in known]
            if unknown:
                raise ValueError(f"unknown event stream(s): {unknown}")
        self.event_streams = streams
        self.publish("event_streams_changed", {"streams": streams})
        return streams

    def _display_for(self, name: str) -> PairDisplayDTO | None:
        """Effective display params for a tensor: explicit set_display wins;
        in pair mode, a tensor whose ``units`` attr is a voltage defaults to
        the native display (true amplitudes) instead of the z-score stack."""
        explicit = self.display_params.get(name)
        if explicit is not None or not self.pair_mode:
            return explicit
        try:
            units = str(self.get_node(name).data.attrs.get("units", "")).lower()
        except Exception:
            return None
        if units in ("uv", "µv", "mv", "v", "microvolts", "millivolts", "volts"):
            return PairDisplayDTO(mode="native", offset=None, gain=1.0, center=True)
        return None

    def set_display_params(self, tensor: str, params: PairDisplayDTO) -> PairDisplayDTO:
        """Set the per-tensor timeseries display mode (KeyError → 404 if unknown).

        The P1 view cache key includes the display dump, so stale cached
        slices are never served after a change — no cache clear needed.
        """
        self.app_state.tensors.get(tensor)  # raises KeyError if missing
        self.display_params[tensor] = params
        self.publish("display_changed", {"tensor": tensor, "params": params.model_dump()})
        return params

    def subscribe(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop) -> _Subscriber:
        """Register an async subscriber that will receive published events.

        Caller is responsible for invoking ``unsubscribe`` when done.
        """
        sub = _Subscriber(queue=queue, loop=loop)
        self._subscribers.append(sub)
        return sub

    def unsubscribe(self, sub: _Subscriber) -> None:
        try:
            self._subscribers.remove(sub)
        except ValueError:
            pass

    def publish(self, event_type: str, payload: Any) -> None:
        """Broadcast an event to all subscribers. Safe to call from sync routes."""
        self._rev += 1  # poll fallback sees the change even with no SSE subscriber
        # Wake long-poll waiters (cheap no-op when none are held).
        for entry in list(self._rev_waiters):
            waiter_loop, fut = entry
            try:
                waiter_loop.call_soon_threadsafe(_resolve_rev_future, fut)
            except Exception:  # noqa: BLE001 — loop closed; drop the waiter
                try:
                    self._rev_waiters.remove(entry)
                except ValueError:
                    pass
        if not self._subscribers:
            return
        message = {"type": event_type, "payload": payload}
        for sub in list(self._subscribers):
            try:
                sub.loop.call_soon_threadsafe(sub.queue.put_nowait, message)
            except Exception:  # noqa: BLE001
                # Loop closed or queue full — drop the subscriber silently.
                self.unsubscribe(sub)

    def layout_dto(self) -> LayoutDTO:
        return LayoutDTO(**self.layout.to_dict())

    def set_layout_preset(self, preset: str) -> LayoutDTO:
        self.layout.set_preset(preset)
        return self.layout_dto()

    def tensor_meta(self, name: str) -> TensorMetaDTO:
        return tensor_meta(self.get_node(name))

    def get_processing(self) -> ProcessingParamsDTO:
        return self.processing

    def set_processing(self, params: ProcessingParamsDTO) -> ProcessingParamsDTO:
        self.processing = params
        # Invalidate cache — will be lazily rebuilt on next slice request
        self._processed_cache.clear()
        self._view_result_cache.clear()  # P1: per-view results depend on processing
        self._lod_cache.clear()  # P2: LOD levels are built from the processed tensor
        self._channel_scale_cache.clear()  # #2: display scale is processed-tensor-derived
        self._processed_params_hash = None
        self._processing_errors.clear()
        return self.processing

    def channel_mask_for(self, tensor_name: str) -> list[int]:
        """Return the masked channel ids for ``tensor_name`` (empty list if none)."""
        return list(self.channel_masks.get(tensor_name, []))

    def set_channel_mask(self, tensor_name: str, masked_ids: list[int]) -> list[int]:
        """Set the mask for one tensor.  Returns the deduplicated, sorted list."""
        # Validate the tensor exists so an agent typo doesn't silently store
        # a mask that nothing reads.
        self.app_state.tensors.get(tensor_name)  # raises if missing
        deduped = sorted({int(i) for i in masked_ids if int(i) >= 0})
        if deduped:
            self.channel_masks[tensor_name] = deduped
        else:
            self.channel_masks.pop(tensor_name, None)
        # P1: cached per-view results are mask-dependent (the mask NaN-fills
        # cells before the FFT / reductions). The key includes the mask too, so
        # this is belt-and-suspenders that also bounds the LRU.
        self._view_result_cache.clear()
        return self.channel_mask_for(tensor_name)

    def probe_layout_dto(self) -> ProbeLayoutDTO | None:
        """Serialise the loaded probe layout, or None if no sidecar was found."""
        layout = self.probe_layout
        if layout is None:
            return None
        return ProbeLayoutDTO(
            n_channels=layout.n_channels,
            electrodes=[
                ElectrodeDTO(
                    region=el.region,
                    channel_id=el.channel_id,
                    ap=el.ap,
                    ml=el.ml,
                    label=el.label,
                )
                for el in layout.electrodes
            ],
        )

    def electrode_layout(self, name: str) -> ElectrodeLayoutDTO:
        """Extract electrode layout from a tensor's AP/ML coordinates.

        Raises
        ------
        KeyError
            If the tensor does not exist.
        ValueError
            If the tensor has no AP or ML coordinate.
        """
        node = self.get_node(name)
        data = node.data
        import numpy as np
        # Linear probe (e.g. Neuropixels DV approximation): a per-channel
        # ``depth`` coord stands in for AP/ML. Report a 1×N strip so the
        # frontend renders a depth-ordered column. See
        # docs/design/neuropixels-multiprobe.md.
        if "depth" in data.coords and ("AP" not in data.coords or "ML" not in data.coords):
            depth_vals = np.asarray(data.coords["depth"].values, dtype=float)
            depth_sorted = sorted(depth_vals.tolist())
            return ElectrodeLayoutDTO(
                n_ap=max(1, len(depth_sorted)),
                n_ml=1,
                geometry="linear",
                ap_coords=depth_sorted,
                ml_coords=[0.0],
                n_electrodes=int(depth_vals.size),
            )
        # Planar probe: arbitrary 2-D electrode positions (4-shank Neuropixels,
        # sparse/L-shaped ECoG, SEEG) ride as per-channel x/y coords — no dense
        # AP×ML lattice. Report the true per-channel positions (x_coords/
        # y_coords) for the position-driven renderer; ap/ml_coords carry the
        # sorted uniques as a fallback. See core.schema.channel_positions +
        # bench/RESULTS.md.
        from tensorscope.core.schema import channel_positions

        planar = channel_positions(data)
        if planar is not None and ("AP" not in data.coords or "ML" not in data.coords):
            x_vals, y_vals = planar
            return ElectrodeLayoutDTO(
                n_ap=max(1, int(np.unique(y_vals).size)),
                n_ml=max(1, int(np.unique(x_vals).size)),
                geometry="planar",
                ap_coords=sorted(set(y_vals.tolist())),
                ml_coords=sorted(set(x_vals.tolist())),
                x_coords=x_vals.tolist(),
                y_coords=y_vals.tolist(),
                n_electrodes=int(x_vals.size),
            )
        if "AP" not in data.coords or "ML" not in data.coords:
            raise ValueError(
                f"Tensor '{name}' has no AP/ML coordinates — "
                "electrode layout is only available for spatial tensors."
            )
        ap_vals = np.asarray(data.coords["AP"].values, dtype=float)
        ml_vals = np.asarray(data.coords["ML"].values, dtype=float)
        # These may be per-electrode (1D indexed by AP/ML dim) or grid coords.
        ap_unique = sorted(set(ap_vals.tolist()))
        ml_unique = sorted(set(ml_vals.tolist()))
        return ElectrodeLayoutDTO(
            n_ap=len(ap_unique),
            n_ml=len(ml_unique),
            geometry="grid",
            ap_coords=ap_unique,
            ml_coords=ml_unique,
            n_electrodes=len(ap_vals) if ap_vals.ndim == 1 else len(ap_unique) * len(ml_unique),
        )

    @property
    def dag(self) -> WorkspaceDAG:
        """Access the workspace DAG."""
        return self._dag

    def execute_transform(
        self,
        transform_name: str,
        input_names: list[str],
        params: dict[str, Any] | None = None,
        tensor_id: str | None = None,
    ) -> DerivedTensor:
        """Execute a registered transform and return the derived tensor."""
        return self._transform_executor.execute(
            transform_name=transform_name,
            input_names=input_names,
            params=params or {},
            tensor_id=tensor_id,
        )

    def _get_processed_tensor(self, name: str) -> xr.DataArray:
        """Get processed version of tensor, using cache if available."""
        node = self.get_node(name)
        masked_ids = self.channel_masks.get(name, [])
        # Masks change the PROCESSED tensor only via spatial smoothing (it excludes
        # masked channels so a bad channel can't leak into neighbours). Fold masks
        # into the cache hash ONLY when spatial_median is active; otherwise a mask
        # toggle would needlessly invalidate the full-tensor processed / LOD /
        # channel-scale caches and re-incur the ADR-0011 cold-start, even though the
        # processed output doesn't depend on the mask. (The mask is still applied
        # per-window downstream in apply_slice_request regardless.)
        params_hash = self.processing.model_dump_json()
        if self.processing.spatial_median:
            params_hash += "|masks=" + json.dumps(self.channel_masks, sort_keys=True)

        if self._processed_params_hash != params_hash:
            self._processed_cache.clear()
            self._view_result_cache.clear()  # P1: processing changed → drop stale views
            self._lod_cache.clear()  # P2: LOD ladder is processed-tensor-derived
            self._channel_scale_cache.clear()  # #2: display scale is processed-tensor-derived
            self._processed_params_hash = params_hash

        if name not in self._processed_cache:
            try:
                processed = apply_processing(node.data, self.processing, masked_ids=masked_ids)
                self._processing_errors.pop(name, None)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "Processing failed on full tensor, caching raw data: %s", exc,
                )
                processed = node.data
                self._processing_errors[name] = str(exc)
            self._processed_cache[name] = processed

        return self._processed_cache[name]

    def _get_lod_levels(
        self, name: str, data: xr.DataArray
    ) -> list[tuple[int, xr.DataArray]]:
        """Lazily build & cache the P2 min/max-envelope LOD ladder.

        ``data`` is the *processed* (or raw) full tensor — the same array that
        :meth:`_prepare_slice_uncached` feeds to :func:`apply_slice_request`, so
        the levels honour the active processing. Returns ``(target, level)``
        pairs ascending by resolution (each level coarser than the source);
        levels whose target point-count is >= the tensor length are skipped.
        Keyed by the processing dump so a processing change rebuilds them
        (``set_processing`` / the hash-drift path also clear ``_lod_cache``).
        """
        time_len = int(data.sizes.get("time", 0))
        proc_key = self.processing.model_dump_json()
        levels: list[tuple[int, xr.DataArray]] = []
        for target in _LOD_LEVELS:
            if target >= time_len:
                continue
            ck = (name, proc_key, target)
            level = self._lod_cache.get(ck)
            if level is None:
                level = downsample_time_axis(
                    data, target, DownsampleMethod.MINMAX
                )
                self._lod_cache[ck] = level
            levels.append((target, level))
        return levels

    def _get_channel_scale(
        self, name: str, data: xr.DataArray
    ) -> tuple[xr.DataArray, xr.DataArray] | None:
        """Per-channel display center+scale, computed ONCE over the full tensor.

        ``data`` is the *processed* (or raw) full tensor. The returned
        ``(center, scale)`` are window-independent per-channel normalization
        constants for the timeseries z-score (fix #2 — amplitude stable across
        pan/zoom, the clinical/MNE fixed-scale convention). Keyed by the
        processing dump like the LOD ladder and cleared on processing change.
        Returns ``None`` for tensors without a time axis (nothing to normalize).
        """
        if "time" not in data.dims:
            return None
        ck = (name, self.processing.model_dump_json())
        cached = self._channel_scale_cache.get(ck)
        if cached is None:
            cached = compute_channel_scale(data)
            self._channel_scale_cache[ck] = cached
        return cached

    def _view_cache_key(
        self, name: str, request: TensorSliceRequestDTO
    ) -> tuple[str, str, tuple[int, ...], str, str]:
        """Stable key for the P1 per-view result cache.

        Built from the full request dump (so every field that influences the
        sliced output — view_type, windows, selection, params, max_points,
        downsample — participates; conservative misses, never a false hit), the
        per-tensor channel mask, and the processing params. ``set_processing`` /
        ``set_channel_mask`` also clear the cache, so this key only needs to
        distinguish entries that legitimately coexist within one epoch.
        """
        masked = tuple(self.channel_masks.get(name, []))
        display = self._display_for(name)
        return (
            name,
            request.model_dump_json(),
            masked,
            self.processing.model_dump_json(),
            display.model_dump_json() if display is not None else "",
            float(self.time_offsets.get(name, 0.0)),
            json.dumps(self.event_filter, sort_keys=True) if self.event_filter else "",
        )

    def _prepare_slice(
        self, name: str, request: TensorSliceRequestDTO
    ) -> tuple[xr.DataArray, xr.DataArray, dict[str, Any], dict[str, Any]]:
        """Run the slice handler (P1-cached) and assemble v1/v2 metadata blobs.

        Returns ``(source_tensor, sliced, processing_meta, slice_provenance)``.
        This is the single shared seam for both the v1 long-format encoder
        (:meth:`tensor_slice`) and the v2 raw-bytes encoder
        (:meth:`tensor_slice_v2_bytes`); caching here means one compute serves
        both. A hit returns the previously-computed tuple (read-only downstream
        — both encoders copy attrs and never mutate the sliced array).
        """
        key = self._view_cache_key(name, request)
        cached = self._view_result_cache.get(key)
        if cached is not None:
            self._view_result_cache.move_to_end(key)
            self._record_slice_fidelity(name, request, cached[0], cached[1])
            return cached
        result = self._prepare_slice_uncached(name, request)
        # Strip internal lazy-source markers (the navigator-overview DataArray and
        # the _lazy_source flag) so they never reach the Arrow encoder's metadata.
        result[1].attrs.pop("_nav_overview", None)
        result[1].attrs.pop("_lazy_source", None)
        self._view_result_cache[key] = result
        self._view_result_cache.move_to_end(key)
        while len(self._view_result_cache) > _VIEW_RESULT_CACHE_MAX:
            self._view_result_cache.popitem(last=False)
        self._record_slice_fidelity(name, request, result[0], result[1])
        return result

    def _record_slice_fidelity(
        self,
        name: str,
        request: TensorSliceRequestDTO,
        source: xr.DataArray,
        sliced: xr.DataArray,
    ) -> None:
        """Record what the last time-windowed slice ACTUALLY served (friction 6).

        Advisory only — never fails a slice. Runs on cache hits too so the
        read-back always describes the most recently served window.
        """
        if request.view_type not in ("timeseries", "navigator") or request.time_range is None:
            return
        try:
            n_time = int(sliced.sizes.get("time", 0))
            t0, t1 = float(request.time_range[0]), float(request.time_range[1])
            window_s = t1 - t0
            effective_fs = (
                (n_time - 1) / window_s if window_s > 0 and n_time > 1 else None
            )
            native_fs = None
            attr_fs = source.attrs.get("fs")
            if attr_fs is not None and float(attr_fs) > 0:
                native_fs = float(attr_fs)
            elif "time" in source.coords and int(source.coords["time"].size) > 1:
                # First ~100 samples suffice for a uniform-grid estimate and
                # stay cheap on lazy/memmap recordings (coords are in memory).
                tv = np.asarray(source.coords["time"].values[:101], dtype=float)
                dt = float(np.median(np.diff(tv)))
                if dt > 0:
                    native_fs = 1.0 / dt
            decimation = (
                native_fs / effective_fs
                if native_fs is not None and effective_fs is not None and effective_fs > 0
                else None
            )
            display = self._display_for(name)
            units = source.attrs.get("units")
            self.slice_fidelity[name] = PairFidelityDTO(
                view_type=request.view_type,
                window_s=window_s if window_s > 0 else None,
                n_time=n_time or None,
                effective_fs=effective_fs,
                native_fs=native_fs,
                decimation=decimation,
                units=str(units) if units is not None else None,
                display_mode=display.mode if display is not None else "zscore",
                downsample=request.downsample.value,
            )
        except Exception:  # pragma: no cover — advisory, never fatal
            return

    def _prepare_slice_uncached(
        self, name: str, request: TensorSliceRequestDTO
    ) -> tuple[xr.DataArray, xr.DataArray, dict[str, Any], dict[str, Any]]:
        """Compute one slice from scratch (the P1 cache-miss path)."""
        node = self.get_node(name)
        processing_requested = bool(self.processing and self.processing.has_any_active())
        if not processing_requested:
            data = node.data
            self._processing_errors.pop(name, None)
        elif _is_lazy(node.data):
            # A lazy/memmap recording cannot run the full-tensor processing
            # pipeline: CMR / notch / bandpass / spatial-median / z-score each read
            # the WHOLE array, materialising the entire multi-GB file into RAM and
            # OOM-killing the single worker (the exact failure lazy serving exists
            # to avoid — the other lazy guards cover LOD, the windowed read cap, and
            # the channel-scale, but not this path). Serve the raw windowed read and
            # surface a non-fatal note instead of crashing. (Windowed lazy
            # processing is future work — ADR-0011.)
            data = node.data
            self._processing_errors[name] = (
                "processing is unavailable for memory-mapped recordings "
                "(it would read the whole file into RAM); showing raw data"
            )
        else:
            data = self._get_processed_tensor(name)
        processing_error = self._processing_errors.get(name)
        masked_ids = self.channel_masks.get(name, [])
        if request.view_type == "event_average":
            if _is_lazy(data):
                # event_average stacks epochs from across the WHOLE recording (and a
                # channel mask NaN-fills the full tensor), so it can't be served from
                # bounded windowed reads — on a lazy/memmap source it would
                # materialise the entire file into RAM and OOM the worker (it also
                # returns before the windowed read cap below). Refuse cleanly (→ 400)
                # instead of crashing. (Opt-in view; windowed support is future work.)
                raise ValueError(
                    "event_average is unavailable for memory-mapped recordings "
                    "(it reads the whole file); it needs an in-memory tensor"
                )
            # event_average sources from the FULL tensor (not a time-windowed
            # view) since the lag windows are anchored at event onsets that
            # span the recording. apply_slice_request's time/freq windowing
            # and view-specific reducers don't apply here — we drop straight
            # into the dedicated epoch-stacker.
            sliced, extra_provenance = self._slice_event_average(
                data, request, masked_ids=masked_ids
            )
            processing_meta = {
                "requested": processing_requested,
                "applied": processing_requested and processing_error is None,
                "error": processing_error,
            }
            slice_provenance = {
                "method": request.downsample.value,
                "max_points": request.max_points,
                "original_shape": list(node.data.shape),
                "returned_shape": list(sliced.shape),
                "masked_ids": list(masked_ids) if masked_ids else [],
                "event_average": extra_provenance,
            }
            return node.data, sliced, processing_meta, slice_provenance
        # P2: hand the Tier-0 time views a lazy LOD provider. apply_slice_request
        # only invokes it when the windowed full-rate sample count dwarfs the
        # point budget; bandpass overlays need true sample spacing so they keep
        # the full-rate path (provider withheld).
        lod_provider = None
        if (
            request.view_type in {"timeseries", "navigator"}
            and request.bandpass is None
            and not _is_lazy(data)  # lazy/memmap: no full-tensor pyramid (Neuroscope2)
        ):
            lod_provider = lambda: self._get_lod_levels(name, data)  # noqa: E731
        # #2: only the timeseries view z-scores for stacked display; hand it the
        # window-independent per-channel scale so amplitude is stable across pan.
        channel_scale = (
            self._get_channel_scale(name, data)
            if request.view_type == "timeseries"
            else None
        )
        # Round 4 #1: a per-tensor view-time offset reads the tensor at the
        # shared-axis window shifted into ITS clock, then shifts the returned
        # time coords back — event-aligned day lanes. event_average is exempt
        # (it anchors on the tensor's own event streams, same clock).
        offset = float(self.time_offsets.get(name, 0.0))
        if offset != 0.0:
            shifted_sel = request.selection.model_copy(
                update={"time": float(request.selection.time) + offset}
            )
            shifted_range = (
                (float(request.time_range[0]) + offset, float(request.time_range[1]) + offset)
                if request.time_range is not None
                else None
            )
            request = request.model_copy(
                update={"selection": shifted_sel, "time_range": shifted_range}
            )
        sliced = apply_slice_request(
            data, request, processing=None, masked_ids=masked_ids,
            lod_provider=lod_provider, channel_scale=channel_scale,
            display=self._display_for(name),
        )
        if offset != 0.0 and "time" in sliced.coords:
            sliced = sliced.assign_coords(
                time=np.asarray(sliced.coords["time"].values, dtype=float) - offset
            )
        # Bandpass is applied inside apply_slice_request (before downsample /
        # zscore); it stashes its provenance here. Pop so it never leaks to
        # the client in the Arrow attrs.
        bandpass_meta: dict[str, Any] | None = sliced.attrs.pop("_bandpass_meta", None)
        processing_meta = {
            "requested": processing_requested,
            "applied": processing_requested and processing_error is None,
            "error": processing_error,
        }
        slice_provenance = {
            "method": request.downsample.value,
            "max_points": request.max_points,
            "original_shape": list(node.data.shape),
            "returned_shape": list(sliced.shape),
            "masked_ids": list(masked_ids) if masked_ids else [],
        }
        if bandpass_meta is not None:
            slice_provenance["bandpass"] = bandpass_meta
        return node.data, sliced, processing_meta, slice_provenance

    def _slice_event_average(
        self,
        data: xr.DataArray,
        request: TensorSliceRequestDTO,
        *,
        masked_ids: list[int],
    ) -> tuple[xr.DataArray, dict[str, Any]]:
        """Build an event-locked summary trace.

        Returns ``(reduced_xarray, provenance_dict)`` where ``reduced_xarray``
        has ``lag`` as its first dim (per the v2 frontend extractor contract)
        and ``provenance_dict`` records the stream name, lag window, event
        count, aggregator, and whether the request was capped.
        """
        from cogpy.brainstates.intervals import perievent_epochs
        from cogpy.triggered import (
            triggered_average,
            triggered_median,
            triggered_snr,
            triggered_std,
        )

        params = request.event_average_params
        if params is None:
            raise ValueError("event_average requires event_average_params")
        if "time" not in data.dims or "time" not in data.coords:
            raise ValueError("event_average requires a 'time' dimension with coords")

        stream = self.events.get(params.event_stream_name)
        if stream is None:
            raise KeyError(
                f"event stream '{params.event_stream_name}' is not registered"
            )
        ev_df = stream.df
        # Persistent pair filter (round-5 retest #1): the average must follow
        # the SAME subset the agent steps through, not the whole stream.
        if self.event_filter is not None:
            ev_df = filter_event_df(
                self,
                ev_df,
                stream.time_col,
                self.event_filter.get("where"),
                self.event_filter.get("state"),
            )
        event_times = np.asarray(ev_df[stream.time_col].values, dtype=float)

        # Events outside this tensor's time range cannot anchor an epoch —
        # a day-2 stream on a day-4 tensor silently averaged garbage
        # (round-5 retest #1). Drop them, and say so when none remain.
        if "time" in data.coords and data.coords["time"].size > 0:
            tvals = data.coords["time"].values
            tmin, tmax = float(tvals[0]), float(tvals[-1])
            in_range = (event_times >= tmin) & (event_times <= tmax)
            n_before = int(event_times.size)
            event_times = event_times[in_range]
            if n_before > 0 and event_times.size == 0:
                raise ValueError(
                    f"all {n_before} events of stream "
                    f"'{params.event_stream_name}' fall outside this tensor's "
                    f"time range [{tmin:.1f}, {tmax:.1f}] s — wrong day's "
                    "stream for this tensor?"
                )

        pre = -float(params.lag_window[0])
        post = float(params.lag_window[1])
        if pre < 0 or post < 0:
            raise ValueError(
                "lag_window must straddle zero (pre = -lag_window[0] >= 0, post >= 0)"
            )

        # Cap event count BEFORE stacking — perievent_epochs allocates an
        # (n_events, ..., n_lag) cube and a 35 k-event stream against a
        # 256-channel grid would be tens of GB. First-N is intentional:
        # cheap, deterministic, and good enough for "does the mean look
        # like a spindle". Random subsampling is a future option.
        n_total = int(event_times.size)
        cap = params.max_events
        capped = cap is not None and n_total > int(cap)
        if capped:
            event_times = event_times[: int(cap)]
        n_used = int(event_times.size)
        if n_used == 0:
            raise ValueError(
                f"event stream '{params.event_stream_name}' is empty — nothing to align"
            )

        # cogpy filtering already requires `fs`; infer once from coords here
        # so the perievent helper has a clean float to consume.
        time_vals = np.asarray(data.coords["time"].values, dtype=float)
        if time_vals.size < 2:
            raise ValueError("event_average requires a tensor with >= 2 time samples")
        attr_fs = data.attrs.get("fs")
        if attr_fs is not None and float(attr_fs) > 0:
            fs = float(attr_fs)
        else:
            fs = float(1.0 / np.median(np.diff(time_vals)))

        # Mask channels BEFORE stacking. The reducers below use skipna so
        # NaN'd cells drop out of the per-event sample cleanly.
        if masked_ids:
            data = _apply_channel_mask_nan(data, masked_ids)

        epochs = perievent_epochs(
            data, event_times, fs, pre=pre, post=post, time_dim="time"
        )

        aggregate = params.aggregate
        if aggregate == "mean":
            reduced = triggered_average(epochs, event_dim="event")
        elif aggregate == "median":
            reduced = triggered_median(epochs, event_dim="event")
        elif aggregate == "std":
            reduced = triggered_std(epochs, event_dim="event")
        elif aggregate == "snr":
            reduced = triggered_snr(epochs, event_dim="event")
        else:  # pragma: no cover — validated by pydantic Literal
            raise ValueError(f"unknown aggregate '{aggregate}'")

        if not isinstance(reduced, xr.DataArray):
            # cogpy returns ndarray for ndarray input; perievent_epochs
            # produces DataArray so this path should not fire — defensive.
            reduced = xr.DataArray(
                np.asarray(reduced), dims=tuple(epochs.dims[1:])
            )

        if params.pool_channels:
            pool_dims = [d for d in reduced.dims if d != "lag"]
            if pool_dims:
                reduced = reduced.mean(dim=pool_dims, skipna=True, keep_attrs=True)

        # Frontend extractor expects 'lag' as the leading dim so the typed
        # column read is uniform across (lag,), (lag, channel), and
        # (lag, AP, ML) layouts.
        if "lag" in reduced.dims and reduced.dims[0] != "lag":
            other = [d for d in reduced.dims if d != "lag"]
            reduced = reduced.transpose("lag", *other)

        reduced = reduced.assign_attrs(
            {
                **dict(reduced.attrs),
                "event_average_stream": params.event_stream_name,
                "event_average_n_events_used": n_used,
                "event_average_n_events_total": n_total,
                "event_average_aggregate": aggregate,
                "event_average_pre_s": float(pre),
                "event_average_post_s": float(post),
                "event_average_pool_channels": bool(params.pool_channels),
            }
        )

        provenance = {
            "event_stream_name": params.event_stream_name,
            "lag_window": [float(params.lag_window[0]), float(params.lag_window[1])],
            "n_events_total": n_total,
            "n_events_used": n_used,
            "max_events": int(cap) if cap is not None else None,
            "capped": bool(capped),
            "aggregate": aggregate,
            "pool_channels": bool(params.pool_channels),
            "fs": fs,
        }
        return reduced, provenance

    def tensor_slice(self, name: str, request: TensorSliceRequestDTO) -> TensorSliceDTO:
        _, sliced, processing_meta, slice_provenance = self._prepare_slice(name, request)
        payload = encode_arrow_payload(sliced)
        # Audit F3: surface any display-only transforms applied on the server
        # so the frontend can label the Y axis honestly.
        display_transforms = list(sliced.attrs.get("display_transforms", []) or [])
        meta = {
            "coords": [coord_summary(sliced, dim).model_dump() for dim in sliced.dims if dim in sliced.coords],
            "axis_labels": list(sliced.dims),
            "units": sliced.attrs.get("units"),
            "selected_time": sliced.attrs.get("selected_time"),
            "display_transforms": display_transforms,
            # Audit F21: stop pretending processing succeeded when it didn't.
            "processing": processing_meta,
            "downsampling": {
                "method": slice_provenance["method"],
                "max_points": slice_provenance["max_points"],
                "original_shape": slice_provenance["original_shape"],
                "returned_shape": slice_provenance["returned_shape"],
            },
            # Phase 1 contract-v2: v1 ships "1.0" so a single client can
            # tell which contract a payload came from. v2 ships "2.0" in
            # the schema metadata (not in JSON meta).
            "contract_version": "1.0",
        }
        if "event_average" in slice_provenance:
            meta["event_average"] = slice_provenance["event_average"]
        return TensorSliceDTO(
            name=name,
            view_type=request.view_type,
            dims=[str(dim) for dim in sliced.dims],
            shape=[int(size) for size in sliced.shape],
            encoding="arrow_ipc",
            payload=payload,
            meta=meta,
        )

    def tensor_slice_v2_bytes(
        self, name: str, request: TensorSliceRequestDTO
    ) -> bytes:
        """Return the v2 binary slice payload (raw Arrow IPC bytes).

        Shares the slice handler with :meth:`tensor_slice` — only the encoder
        differs (labeled record batch vs long-format table). See
        :func:`encode_arrow_v2` for the wire layout.
        """
        _, sliced, processing_meta, slice_provenance = self._prepare_slice(name, request)
        return encode_arrow_v2(
            sliced,
            processing=processing_meta,
            slice_provenance=slice_provenance,
        )


def create_server_state(
    data: xr.DataArray | dict[str, xr.DataArray],
    *,
    tensor_name: str = "signal",
    events: EventRegistry | None = None,
    layout: LayoutManager | None = None,
    brainstates: xr.DataArray | None = None,
    tracks: dict[str, xr.DataArray] | None = None,
    probe_layout: ProbeLayout | None = None,
    dataset_dir: Path | None = None,
) -> ServerState:
    """Create a server-ready state from one or more named tensors.

    Parameters
    ----------
    data
        A single DataArray (registered under ``tensor_name``) or a mapping of
        ``{name: DataArray}`` for multi-tensor sessions. The first key in a
        mapping becomes the active tensor.
    tensor_name
        Name used when ``data`` is a single DataArray.
    events
        Optional pre-populated event registry.
    layout
        Optional pre-configured layout manager.
    brainstates
        Optional 1-D ``(time,)`` DataArray of integer state codes.
        Attributes should include ``state_names`` (comma-separated label string).
        Registered as a categorical context track named ``"brainstate"`` too.
    tracks
        Optional ``{name: DataArray}`` of context tracks — categorical bands or
        scalar traces, each a 1-D ``(time,)`` array carrying a ``track_kind``
        attr (see ``io/tracks.py``). ``brainstates`` is folded in under the
        name ``"brainstate"`` when not already present.
    """
    app_state = TensorScopeState()
    if isinstance(data, dict):
        if not data:
            raise ValueError("data dict must contain at least one tensor")
        first_name: str | None = None
        for name, arr in data.items():
            app_state.tensors.add(TensorNode(name=str(name), data=arr))
            if first_name is None:
                first_name = str(name)
        app_state.set_active_tensor(first_name)  # type: ignore[arg-type]
    else:
        app_state.tensors.add(TensorNode(name=tensor_name, data=data))
        app_state.set_active_tensor(tensor_name)
    resolved_tracks: dict[str, xr.DataArray] = dict(tracks or {})
    # Fold the back-compat brainstate slot in as a categorical track so it
    # shows up in the generic /tracks listing alongside motion etc.
    if brainstates is not None and "brainstate" not in resolved_tracks:
        bs_track = brainstates.copy()
        bs_track.attrs.setdefault("track_kind", "categorical")
        resolved_tracks["brainstate"] = bs_track

    return ServerState(
        app_state=app_state,
        layout=layout or LayoutManager(),
        events=events or EventRegistry(),
        brainstates=brainstates,
        tracks=resolved_tracks,
        probe_layout=probe_layout,
        dataset_dir=dataset_dir,
    )


def tensor_summary(node: TensorNode) -> TensorSummaryDTO:
    return TensorSummaryDTO(
        name=node.name,
        dims=list(node.dims),
        shape=list(node.shape),
        dtype=str(node.data.dtype),
        transform=node.transform,
        source=node.source,
    )


def _attrs_json(data: xr.DataArray) -> dict[str, Any]:
    """DataArray attrs coerced to JSON-safe values (private ``_`` keys dropped)."""

    def coerce(v: Any) -> Any:
        if isinstance(v, (str, int, float, bool)) or v is None:
            return v
        if isinstance(v, (list, tuple)):
            return [coerce(x) for x in v]
        if isinstance(v, dict):
            return {str(k): coerce(x) for k, x in v.items()}
        if isinstance(v, np.generic):
            return v.item()
        if isinstance(v, np.ndarray):
            return [coerce(x) for x in v.tolist()]
        return str(v)

    return {
        str(k): coerce(v) for k, v in data.attrs.items() if not str(k).startswith("_")
    }


def tensor_meta(node: TensorNode) -> TensorMetaDTO:
    return TensorMetaDTO(
        **tensor_summary(node).model_dump(),
        available_views=available_views(node.data),
        coords=[coord_summary(node.data, dim) for dim in node.data.dims if dim in node.data.coords],
        attrs=_attrs_json(node.data),
    )


def _resolve_rev_future(fut: "asyncio.Future[None]") -> None:
    """Resolve a long-poll waiter exactly once (publish may race the timeout)."""
    if not fut.done():
        fut.set_result(None)


def filter_event_df(
    server_state: "ServerState",
    df: "pd.DataFrame",
    time_col: str,
    where: str | None,
    state_name: str | None,
) -> "pd.DataFrame":
    """Apply the pair event filter (attribute `where` + brainstate `state`).

    ``where`` is a pandas ``DataFrame.query`` expression over the stream's
    columns; ``state_name`` keeps events whose time falls in that brainstate
    (code = index into the track's ``state_names``). ValueError → 400 with
    the reason, so a typo'd column or state is debuggable from the client.
    Shared by POST /pair/event_step and the event_average slice.
    """
    if where:
        try:
            df = df.query(where)
        except Exception as exc:
            raise ValueError(f"bad where expression {where!r}: {exc}") from None
    if state_name:
        bs = server_state.brainstates
        if bs is None:
            raise ValueError(
                "no brainstate track registered — add_track('brainstate', …) first"
            )
        names = [n.strip() for n in str(bs.attrs.get("state_names", "")).split(",") if n.strip()]
        if state_name not in names:
            raise ValueError(f"unknown state {state_name!r}; states: {names}")
        code = names.index(state_name)
        tvals = np.asarray(bs.coords["time"].values, dtype=float)
        codes = np.asarray(bs.values, dtype=int)
        if tvals.size == 0:
            return df.iloc[0:0]
        ev_t = np.asarray(df[time_col].values, dtype=float)
        idx = np.clip(np.searchsorted(tvals, ev_t, side="right") - 1, 0, tvals.size - 1)
        df = df[codes[idx] == code]
    return df


def event_stream_meta(stream: EventStream) -> EventStreamMetaDTO:
    # An explicit style (detector defaults, add_events(style=…)) is surfaced so
    # the overlay honours it — even one equal to the defaults (plain red); an
    # implicit default style is withheld so the frontend falls back to its
    # distinct per-pin palette.
    style = None
    if stream.explicit_style:
        style = EventStyleDTO(
            color=stream.style.color,
            marker=stream.style.marker,
            line_width=stream.style.line_width,
            alpha=stream.style.alpha,
        )
    return EventStreamMetaDTO(
        name=stream.name,
        time_col=stream.time_col,
        id_col=stream.id_col,
        n_events=len(stream),
        time_range=tuple(stream.to_dict()["time_range"]),
        columns=[str(col) for col in stream.df.columns],
        style=style,
    )


def available_views(data: xr.DataArray) -> list[str]:
    dims = frozenset(str(dim) for dim in data.dims)
    views = list(_VIEW_REGISTRY.get(dims, ["table"]))
    # Linear-probe geometry (e.g. Neuropixels DV approximation): a
    # (time, channel) tensor carrying a per-channel ``depth`` coord earns the
    # 1-D ``depth_map`` spatial view. Grid tensors keep their AP/ML views; the
    # geometry rides on the DataArray coord so multi-probe sessions work
    # per-tensor with no session-wide probe binding. See
    # docs/design/neuropixels-multiprobe.md.
    if dims == frozenset({"time", "channel"}) and "depth" in data.coords:
        # The depth panel renders raw LFP (depth_map) or CSD along depth; CSD is a
        # display-mode toggle on that panel (request view_type "csd"), not a
        # standalone slotted view, so it is not advertised here. Both render
        # through the raster/depth_map path.
        views = [*views, "depth_map"]
    # Planar geometry: a (time, channel) probe with arbitrary 2-D positions
    # (x/y coords — a 4-shank Neuropixels, sparse/L-shaped ECoG, SEEG) earns the
    # position-driven ``spatial_map`` scatter view. The frontend reads the
    # per-channel positions from GET /tensors/{name}/electrodes (geometry
    # "planar") and the per-channel values from the spatial_map slice. See
    # core.schema.channel_positions + bench/RESULTS.md.
    if dims == frozenset({"time", "channel"}):
        from tensorscope.core.schema import channel_positions

        if channel_positions(data) is not None:
            # Position-driven scatter spatial_map + propagation (movie/frame). The
            # movie cube and single frame are the same (channel,) selection the
            # grid uses; the frontend renders them as a scatter (ADR-0010 Phase 3).
            views = [*views, "spatial_map", "propagation_frame", "propagation_movie"]
    return views


def coord_summary(data: xr.DataArray, coord_name: str) -> CoordSummaryDTO:
    values = np.asarray(data.coords[coord_name].values)
    min_value = _scalar_or_none(values[0]) if values.size else None
    max_value = _scalar_or_none(values[-1]) if values.size else None
    inline_values: list[str | float | int] | None = None
    if coord_name != "time" and values.size <= _INLINE_COORD_LIMIT:
        inline_values = [_scalar_or_none(v) for v in values.tolist()]
    return CoordSummaryDTO(
        name=coord_name,
        dtype=str(values.dtype),
        length=int(values.size),
        min=min_value,
        max=max_value,
        values=inline_values,
    )


def _apply_bandpass_to_slice(
    sliced: xr.DataArray, params: Any
) -> tuple[xr.DataArray, dict[str, Any]]:
    """Apply a Butterworth zero-phase bandpass along the time axis.

    Used by `_prepare_slice` when the request carries `bandpass`. The
    filter runs on the SLICED data, not the source tensor — so the
    reviewer can flip between bands without invalidating the processing
    cache or rebuilding the DAG. See
    `docs/design/filtered-band-overlay.md`.

    Raises ValueError if the window is too narrow for the requested
    low cutoff (need ≥ 3 cycles of `lo_hz`).
    """
    if "time" not in sliced.dims:
        raise ValueError("bandpass requires a `time` dimension on the sliced output")
    time_vals = np.asarray(sliced.coords["time"].values, dtype=float)
    if time_vals.size < 4:
        raise ValueError("bandpass needs at least 4 samples in the window")
    fs = float(1.0 / np.median(np.diff(time_vals)))
    nyq = fs * 0.5
    lo = float(params.lo_hz)
    hi = float(params.hi_hz)
    if hi >= nyq:
        raise ValueError(f"hi_hz ({hi}) must be below Nyquist ({nyq:.2f})")

    window_s = float(time_vals[-1] - time_vals[0])
    min_cycles = 3.0
    if window_s * lo < min_cycles:
        raise ValueError(
            f"bandpass window too narrow: {window_s:.3f} s at {lo} Hz < "
            f"{min_cycles} cycles. Widen the window or raise lo_hz."
        )

    from scipy.signal import butter, sosfiltfilt

    sos = butter(int(params.order), [lo, hi], btype="bandpass", fs=fs, output="sos")
    axis = sliced.dims.index("time")
    # sosfiltfilt's default padlen (3 * (2*n_sections + 1)) can exceed a short
    # window and raise "input vector must be greater than padlen". Clamp it to
    # the available samples so a narrow overlay window degrades gracefully
    # instead of 500-ing.
    n_samples = int(time_vals.size)
    default_padlen = 3 * (2 * len(sos) + 1)
    padlen = min(default_padlen, n_samples - 1) if n_samples > 1 else 0
    filtered = sosfiltfilt(
        sos, np.asarray(sliced.values, dtype=np.float64), axis=axis, padlen=padlen
    )
    out = xr.DataArray(
        filtered, dims=sliced.dims, coords=sliced.coords, attrs=dict(sliced.attrs)
    )
    out.attrs["display_transforms"] = list(out.attrs.get("display_transforms", []) or []) + [
        f"bandpass({lo}-{hi} Hz)"
    ]
    meta = {"lo_hz": lo, "hi_hz": hi, "order": int(params.order), "fs": fs}
    return out, meta


def _apply_channel_mask_nan(data: xr.DataArray, masked_ids: list[int]) -> xr.DataArray:
    """Set masked cells to NaN in a tensor with (AP, ML) or (channel,) dims.

    For grid tensors the flat id is ML-major — ``channel = ml_idx * n_ap + ap_idx``
    — the natural C-order index of the canonical ``(…, ML, AP)`` layout that cogpy
    serves (see ADR-0012 / `core.schema`). The mask is broadcast across all
    leading dims (time, freq, …) so a single (ap, ml) pair gets NaN'd everywhere
    it appears. The (ML, AP) mask is placed onto the data's real axes **by label**
    so this is robust to dim order (served grids are ``(time, ML, AP)``; some
    tensors may carry ``(…, AP, ML)``) — a positional reshape would scramble
    AP↔ML when the order differs. Non-spatial tensors pass through.
    """
    if not masked_ids:
        return data
    if "AP" in data.dims and "ML" in data.dims:
        n_ap = int(data.sizes["AP"])
        n_ml = int(data.sizes["ML"])
        # ML-major: decode fid → (ml, ap); build the mask in (ML, AP) order.
        mask_ml_ap = np.zeros((n_ml, n_ap), dtype=bool)
        for fid in masked_ids:
            ml, ap = divmod(int(fid), n_ap)
            if 0 <= ml < n_ml and 0 <= ap < n_ap:
                mask_ml_ap[ml, ap] = True
        if not mask_ml_ap.any():
            return data
        arr = np.asarray(data.values, dtype=np.float64)
        ml_axis = data.dims.index("ML")
        ap_axis = data.dims.index("AP")
        # Orient the 2-D mask so its axis 0 lands on the lower-indexed of the two
        # spatial axes, then reshape into a broadcastable shape on those axes.
        m = mask_ml_ap if ml_axis < ap_axis else mask_ml_ap.T
        broadcast_shape = [1] * arr.ndim
        broadcast_shape[min(ml_axis, ap_axis)] = m.shape[0]
        broadcast_shape[max(ml_axis, ap_axis)] = m.shape[1]
        arr = np.where(m.reshape(broadcast_shape), np.nan, arr)
        return xr.DataArray(arr, dims=data.dims, coords=data.coords, attrs=data.attrs)
    if "channel" in data.dims:
        n_ch = int(data.sizes["channel"])
        ch_mask = np.zeros(n_ch, dtype=bool)
        for cid in masked_ids:
            if 0 <= int(cid) < n_ch:
                ch_mask[int(cid)] = True
        if not ch_mask.any():
            return data
        arr = np.asarray(data.values, dtype=np.float64)
        broadcast_shape = [1] * arr.ndim
        broadcast_shape[data.dims.index("channel")] = n_ch
        arr = np.where(ch_mask.reshape(broadcast_shape), np.nan, arr)
        return xr.DataArray(arr, dims=data.dims, coords=data.coords, attrs=data.attrs)
    return data


def _is_lazy(data: xr.DataArray) -> bool:
    """True when the array is memmap/dask-backed (lazy) rather than in RAM.

    Large .lfp recordings are served as a raw ``np.memmap`` (Neuroscope2 model,
    marked ``attrs['_lazy_source']``) so only the windowed slice is read from
    disk; full-tensor operations (the LOD pyramid build, full-recording
    processing) must be avoided for them. The ``chunks`` check also covers any
    dask-backed source."""
    return bool(data.attrs.get("_lazy_source")) or getattr(data, "chunks", None) is not None


def apply_slice_request(
    data: xr.DataArray,
    request: TensorSliceRequestDTO,
    processing: ProcessingParamsDTO | None = None,
    masked_ids: list[int] | None = None,
    lod_provider: Callable[[], list[tuple[int, xr.DataArray]]] | None = None,
    channel_scale: tuple[xr.DataArray, xr.DataArray] | None = None,
    display: PairDisplayDTO | None = None,
) -> xr.DataArray:
    """Apply selection/windowing/downsampling to a tensor.

    Processing (if provided) is applied after time/freq windowing but before
    channel/AP/ML selection so that CMR and spatial filters see the full array.

    ``masked_ids`` is a flat-channel-id list of cells to exclude. For grid
    tensors the id is ML-major ``ml_idx * n_ap + ap_idx``; for (channel,)
    tensors it's the channel index. The mask is applied AFTER processing
    (so CMR/notch/etc. still see the full grid) but is honoured by the
    downstream FFT and reduction paths via NaN substitution.

    ``lod_provider`` (P2) is an optional zero-arg callable returning the LOD
    ladder ``[(target_points, decimated_array), …]`` ascending by resolution.
    For the Tier-0 time views it is consulted only when the windowed full-rate
    sample count dwarfs ``max_points`` — the window is then sliced from a coarse
    level instead of enveloping the full-rate window. ``None`` ⇒ full-rate path.
    """
    sliced = data

    # 0. Lazy/memmap source: serve the navigator's whole-session view from the
    # cheap precomputed strided overview (cli._build_nav_overview) instead of
    # striding the dask array — which would read the entire file. Other views
    # read only their (bounded) window straight from the memmap.
    if request.view_type == "navigator":
        _overview = data.attrs.get("_nav_overview")
        if _overview is not None:
            sliced = _overview
        elif _is_lazy(data) and "time" in data.dims:
            # No precomputed overview (e.g. the build failed at load): stride the
            # source on the fly so the navigator still shows the WHOLE session,
            # instead of reading its full-session window straight off the memmap and
            # tripping the windowed read cap below (→ 400) on the one view that must
            # orient the long file. A strided slice touches only the sampled rows.
            n_t = int(data.sizes["time"])
            stride = max(1, n_t // 6_000)  # ~6k points, matching cli._nav_overview
            sliced = data.isel(time=slice(0, None, stride))

    # 1. Window by time + freq first (cheap, reduces data before processing).
    if request.time_range is not None and "time" in sliced.dims:
        t0 = float(request.time_range[0])
        t1 = float(request.time_range[1])
        if request.view_type == "spectrogram_live":
            # Spectral-window decoupling: pad the compute window by half the
            # spectral window on each side so the FFT segments that straddle the
            # visible edges have full support. We slice this wider window from the
            # full `data` here (the *early* windowing), then crop the spectrogram
            # back to [t0, t1] after compute (segment centres land on the visible
            # edges because pad == nperseg/2 samples). This keeps the frequency
            # resolution fixed by `nperseg_s`, independent of the view zoom —
            # instead of shrinking nperseg to fit a narrow window. Pad by the
            # larger of nperseg_s and the bandwidth-driven minimum (2/bandwidth
            # seconds ≈ nperseg_min) so the pad always supports the segment length
            # that actually runs. See docs/design/multichannel-display-fixes-plan.md.
            from tensorscope.server.models import SpectrogramLiveParamsDTO

            _sp = request.spectrogram_live_params or SpectrogramLiveParamsDTO()
            pad_s = 0.5 * max(float(_sp.nperseg_s), 2.0 / float(_sp.bandwidth_hz))
            sliced = sliced.sel(time=slice(t0 - pad_s, t1 + pad_s))
        else:
            sliced = sliced.sel(time=slice(t0, t1))
    if request.freq_range is not None and "freq" in sliced.dims:
        sliced = sliced.sel(freq=slice(float(request.freq_range[0]), float(request.freq_range[1])))

    # 1a-lazy. A memory-mapped (lazy) recording must NEVER read more than a
    # bounded window — a view whose effective window is the whole (or a huge
    # slice of the) recording would materialise the entire file into RAM and
    # OOM-kill the single worker. Cap the windowed element count here, BEFORE any
    # read/cast/compute, and fail with a clean 400 ("zoom in") instead. The
    # navigator was already swapped for its small overview above; normal bounded
    # windows are far under the cap. (Complemented client-side by bounded zoom.)
    if _is_lazy(data) and "time" in sliced.dims and int(sliced.size) > MAX_LAZY_WINDOW_CELLS:
        raise ValueError(
            f"window too large for a memory-mapped recording "
            f"({int(sliced.size)} elements > {MAX_LAZY_WINDOW_CELLS}); zoom in"
        )

    # Materialise the (now bounded) windowed read of a raw int memmap as float32 —
    # the eager path casts the whole tensor at load; a lazy/memmap source casts
    # only this window, so every downstream reducer/encoder sees the float dtype
    # it always has.
    if _is_lazy(data) and np.issubdtype(sliced.dtype, np.integer):
        sliced = sliced.astype(np.float32)

    # 1b. Full-resolution safety cap. A downsample=NONE time view returns every
    # raw sample in the window (full-rate path, LOD bypassed below). Bound the
    # windowed sample count so the single-worker server can't be made to
    # materialise/serialise an unbounded un-decimated payload.
    if request.downsample == DownsampleMethod.NONE and "time" in sliced.dims:
        window_n = int(sliced.sizes.get("time", 0))
        if window_n > MAX_FULLRES_SAMPLES:
            raise ValueError(
                f"full-resolution window too large: {window_n} samples "
                f"> {MAX_FULLRES_SAMPLES}; narrow the window"
            )

    # 1a. LOD selection for Tier-0 time views (P2). When the windowed full-rate
    # sample count is much larger than the point budget, re-slice the SAME time
    # window from the coarsest precomputed level that still has >= 2x the budget
    # in-window, so the final min/max decimation envelopes a few-thousand-point
    # array rather than ~150k. Narrow windows fall through to the full-rate path
    # unchanged (the spike-preservation tolerance test pins this). See
    # docs/design/perf-navigation-plan.md P2.
    if (
        lod_provider is not None
        and request.downsample != DownsampleMethod.NONE
        and request.view_type in {"timeseries", "navigator"}
        and request.bandpass is None
        and request.max_points is not None
        and request.time_range is not None
        and "time" in sliced.dims
    ):
        window_n = int(sliced.sizes.get("time", 0))
        budget = int(request.max_points)
        if window_n > 4 * budget:
            t0 = float(request.time_range[0])
            t1 = float(request.time_range[1])
            for _target, level_arr in lod_provider():  # ascending resolution
                win = level_arr.sel(time=slice(t0, t1))
                if int(win.sizes.get("time", 0)) >= 2 * budget:
                    # Coarsest acceptable level — take it and stop. Still
                    # coarser than the full-rate window (guarded), so the final
                    # decimation below shrinks it to exactly the budget.
                    if int(win.sizes.get("time", 0)) < window_n:
                        sliced = win
                    break

    # 2. Apply processing pipeline on the windowed data (not the full recording).
    # A ValueError here (e.g. signal too short for the requested filter) is
    # non-fatal: fall back to unprocessed data so the view stays visible.
    if processing is not None:
        try:
            sliced = apply_processing(sliced, processing)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("Processing pipeline failed, using raw data: %s", exc)

    # 2a. Apply channel mask (NaN out excluded cells). Done AFTER processing so
    # CMR / notch / spatial-median still see the full grid; downstream
    # reductions either use skipna=True (means/medians) or zero-fill before
    # FFT and re-NaN the output rows (psd_live / spectrogram_live).
    if masked_ids:
        sliced = _apply_channel_mask_nan(sliced, masked_ids)

    # 2b. PSD live: compute multitaper PSD, replacing time dim with freq.
    if request.view_type == "psd_live" and "time" in sliced.dims:
        from cogpy.spectral.psd import psd_multitaper

        from tensorscope.server.models import PsdParamsDTO

        time_vals = np.asarray(sliced.coords["time"].values, dtype=float)
        fs = 1.0 / np.median(np.diff(time_vals)) if len(time_vals) > 1 else 1.0

        psd_params = request.psd_params or PsdParamsDTO()
        mt_kwargs: dict[str, Any] = {
            "NW": psd_params.NW,
            "fmin": psd_params.fmin,
            "detrend": psd_params.detrend,
        }
        if psd_params.K is not None:
            mt_kwargs["K"] = psd_params.K
        if psd_params.fmax is not None:
            mt_kwargs["fmax"] = psd_params.fmax

        non_time_dims = [d for d in sliced.dims if d != "time"]

        if non_time_dims:
            reordered = sliced.transpose("time", *non_time_dims)
            arr = np.asarray(reordered.values)
            orig_shape = arr.shape[1:]
            flat = arr.reshape(arr.shape[0], -1).T  # (n_ch, time)
            # NaN-masked rows: zero them so cogpy's FFT is finite, then NaN
            # the corresponding output rows so reductions skip them.
            row_masked = np.isnan(flat).any(axis=1)
            if row_masked.any():
                flat = np.where(row_masked[:, None], 0.0, flat)
            psd_vals, freqs = psd_multitaper(flat, fs, **mt_kwargs)
            if row_masked.any():
                psd_vals[row_masked] = np.nan
            # psd_vals: (n_ch, freq) -> reshape to (*orig_shape, freq) -> (freq, *orig_shape)
            psd_vals = psd_vals.reshape(*orig_shape, -1)
            psd_vals = np.moveaxis(psd_vals, -1, 0)
        else:
            arr = np.asarray(sliced.values)  # (time,)
            psd_vals, freqs = psd_multitaper(arr, fs, **mt_kwargs)

        coords = {"freq": freqs}
        for d in non_time_dims:
            if d in sliced.coords:
                coords[d] = sliced.coords[d].values

        dims = ("freq",) + tuple(non_time_dims)
        sliced = xr.DataArray(
            psd_vals, dims=dims, coords=coords, attrs=dict(sliced.attrs),
        )

    # 2c. Spectrogram live: compute multitaper spectrogram, replacing time
    #     dim with (time-segments, freq). Mirrors psd_live's reshape pattern.
    #     Defaults are tuned for sleep-band LFP (Prerau-style baseline pops
    #     spindles) but every knob is overridable via SpectrogramLiveParamsDTO.
    #
    #     Note on backend choice: we call ghostipy.mtm_spectrogram directly
    #     under np.apply_along_axis, instead of cogpy.spectral.multitaper.
    #     mtm_spectrogram which wraps the same call. cogpy's wrapper checks
    #     `if dask is None` to choose between numpy and dask paths — since
    #     dask is installed in our env, it ALWAYS routes through
    #     `da.apply_along_axis` + dask's threaded scheduler, even for plain
    #     numpy input. cProfile showed ~99% of a 22 s spec_live request
    #     stuck in dask scheduler lock-wait. Direct ghostipy + numpy
    #     apply_along_axis collapses the same workload to ~150 ms.
    if request.view_type == "spectrogram_live" and "time" in sliced.dims:
        import ghostipy as gsp

        from tensorscope.server.models import SpectrogramLiveParamsDTO

        spec_params = request.spectrogram_live_params or SpectrogramLiveParamsDTO()
        time_vals = np.asarray(sliced.coords["time"].values, dtype=float)
        if len(time_vals) < 2:
            raise ValueError("spectrogram_live requires a time window with ≥2 samples")
        fs = 1.0 / float(np.median(np.diff(time_vals)))
        n_samples = len(time_vals)
        window_t0 = float(time_vals[0])

        # Narrow-window guard. ghostipy.mtm requires NW = bandwidth*nperseg/fs
        # to yield enough DPSS tapers above min_lambda=0.95; empirically NW≥2
        # (~3 tapers) is robust. Below that ghostipy raises a cryptic "None of
        # the tapers satisfied the minimum energy concentration criteria".
        #
        # Three cases worth handling differently:
        # 1. Window so small that we can't run any FFT at all → reject hard.
        # 2. Window genuinely supports the requested bandwidth → use it.
        # 3. Window too small for the *requested* bandwidth but fine for a
        #    higher one → auto-bump bandwidth to the minimum that fits,
        #    keeping the view alive during interactive zoom. Trade-off:
        #    coarser frequency resolution. Effective bandwidth is reported
        #    in the slice attrs so the frontend can surface it later.
        if n_samples < 64:
            raise ValueError(
                f"spectrogram_live: window too narrow ({n_samples} samples at "
                f"fs={fs:.1f} Hz). Need at least 64 samples for any FFT — "
                "widen the visible window."
            )
        bandwidth_min = 2.0 * fs / float(n_samples)
        bandwidth_eff = max(float(spec_params.bandwidth_hz), bandwidth_min)
        # Auto-shrink nperseg to fit the visible window when the request is
        # larger than the data — keeps the spectrogram responsive during pan.
        # Round-to-nearest (not ceil) absorbs sub-sample float jitter in `fs`
        # (computed from time-coord diffs, lands at e.g. 1249.999_999_998).
        nperseg_min = max(64, int(round(2.0 * fs / bandwidth_eff)))
        nperseg_request = int(round(spec_params.nperseg_s * fs))
        # Spectral-window decoupling: the segment length is fixed by `nperseg_s`,
        # NOT the view zoom. The compute window was padded by ±nperseg/2 in step 1
        # so a narrow visible window still gets the full requested segment length.
        # We clamp only to the *padded* sample count, which bites solely at the
        # tensor's absolute time edges (where the pad gets truncated), so ghostipy
        # never receives nperseg > available samples.
        nperseg = min(max(nperseg_min, nperseg_request), n_samples)
        noverlap = int(round(nperseg * spec_params.noverlap_pct / 100.0))
        noverlap = max(0, min(noverlap, nperseg - 1))

        # Cap the segment count by widening the hop. mtm_spectrogram emits
        # `(n_samples - nperseg) // (nperseg - noverlap) + 1` segments. With
        # 95% overlap and a 60 s window at 1.25 kHz this is ~1180 segments
        # per channel × 256 channels — which the server returns fine but the
        # frontend tile path can't render in real time, and Arrow encode
        # alone runs ~16 s. Increasing the hop trades temporal resolution
        # for a tractable payload while keeping freq + spatial detail intact.
        cap = spec_params.max_time_segments
        noverlap_requested = noverlap  # before the cap may widen the hop
        segment_cap_active = False
        if cap is not None and n_samples > nperseg:
            hop = nperseg - noverlap
            n_segs = (n_samples - nperseg) // hop + 1
            if n_segs > cap:
                hop_for_cap = -(-(n_samples - nperseg) // (cap - 1))  # ceil-div
                hop_for_cap = max(hop, hop_for_cap)
                noverlap = max(0, nperseg - hop_for_cap)
                segment_cap_active = noverlap < noverlap_requested

        non_time_dims = [d for d in sliced.dims if d != "time"]
        if non_time_dims:
            reordered = sliced.transpose(*non_time_dims, "time")
            arr = np.asarray(reordered.values, dtype=np.float64)
            orig_shape = arr.shape[:-1]
            flat = arr.reshape(-1, arr.shape[-1])  # (n_ch, T)
        else:
            flat = np.asarray(sliced.values, dtype=np.float64)[None, :]
            orig_shape = ()

        # Channel-mask: zero out NaN'd rows so ghostipy's FFT runs on finite
        # data; we'll re-NaN the corresponding output rows after the spec
        # compute so reductions skip them.
        row_masked = np.isnan(flat).any(axis=1)
        if row_masked.any():
            flat = np.where(row_masked[:, None], 0.0, flat)

        # Probe one fiber to fix the freq / time-segment shapes, then
        # parallelise the rest across channels via a thread pool.
        # ghostipy releases the GIL during FFTW + ndarray ops, so a
        # threaded fan-out gives ~3x speedup on this workload (256
        # channels) without process-fork overhead. Sequential
        # np.apply_along_axis is the fallback if the user has only
        # 1 CPU available. Per-call FFTW threads are pinned to 1 to
        # avoid oversubscription with the outer pool.
        import os
        from concurrent.futures import ThreadPoolExecutor

        mtm_kwargs = dict(
            bandwidth=bandwidth_eff,  # may have been auto-bumped above
            fs=fs,
            nperseg=nperseg,
            noverlap=noverlap,
            remove_mean=True,
            n_fft_threads=1,
        )

        def _mtspec(x: np.ndarray) -> np.ndarray:
            S, _f, _t = gsp.mtm_spectrogram(x, **mtm_kwargs)
            return S

        S0, freqs, t_centers = gsp.mtm_spectrogram(flat[0], **mtm_kwargs)
        n_workers = max(1, min(8, (os.cpu_count() or 1) - 1))
        if n_workers <= 1 or flat.shape[0] <= 4:
            mtspec = np.apply_along_axis(_mtspec, -1, flat)
        else:
            # Pre-allocate the output and write per-channel results into it
            # to avoid the np.stack copy at the end.
            mtspec = np.empty((flat.shape[0], *S0.shape), dtype=S0.dtype)
            with ThreadPoolExecutor(max_workers=n_workers) as ex:
                for i, S in enumerate(ex.map(_mtspec, flat)):
                    mtspec[i] = S
        # mtspec shape: (n_ch, n_freq, n_t_segments)
        mtspec = np.asarray(mtspec, dtype=np.float64)
        freqs = np.asarray(freqs)
        t_centers = np.asarray(t_centers)

        # Re-apply mask to the spec output (rows we zeroed for FFT input).
        if row_masked.any():
            mtspec[row_masked] = np.nan

        # Spectral-window decoupling: crop the padded compute window back to the
        # visible [t0, t1]. The pad (±nperseg/2 samples added in step 1) gave the
        # segments straddling the visible edges full FFT support; their centres
        # land on the visible edges, so keeping centres within [t0, t1] yields a
        # time-aligned spectrogram at the requested resolution. For a window
        # narrower than one hop the crop would be empty, so fall back to the
        # single segment nearest the window centre (≥1 segment always returned).
        if request.time_range is not None:
            vis_t0 = float(request.time_range[0])
            vis_t1 = float(request.time_range[1])
            seg_global = t_centers + window_t0
            keep = (seg_global >= vis_t0) & (seg_global <= vis_t1)
            if not keep.any():
                keep = np.zeros(seg_global.shape, dtype=bool)
                keep[int(np.argmin(np.abs(seg_global - 0.5 * (vis_t0 + vis_t1))))] = True
            if not keep.all():
                mtspec = mtspec[:, :, keep]
                t_centers = t_centers[keep]

        # Clip freq window. searchsorted(side="right") for the upper bound
        # so an exact-match fmax_hz is included.
        lo = int(np.searchsorted(freqs, spec_params.fmin_hz, side="left"))
        hi = int(np.searchsorted(freqs, spec_params.fmax_hz, side="right"))
        hi = max(hi, lo + 1)  # guarantee at least one freq row
        mtspec = mtspec[:, lo:hi, :]
        freqs = freqs[lo:hi]

        # Per-freq median baseline subtraction in log10 space (Prerau).
        # Floor at 1e-20 to keep log finite when ghostipy returns zeros at
        # the spectrum edges. nanmedian so masked channels don't drag the
        # baseline of unmasked ones.
        #
        # Skip baseline subtraction when there's only one time segment —
        # `nanmedian(axis=-1)` over a length-1 axis returns that single
        # value, so the subtraction wipes the spectrogram to all-zeros
        # and the frontend renders a uniform color (viridis at 0 = purple).
        # This fires on narrow windows (≤ nperseg_s seconds, common
        # during event drill-down in focus mode). Fall through to raw
        # log10 power instead.
        if spec_params.normalize_per_freq_median and mtspec.shape[-1] > 1:
            log_s = np.log10(np.maximum(mtspec, 1e-20))
            mtspec = log_s - np.nanmedian(log_s, axis=-1, keepdims=True)
        elif spec_params.normalize_per_freq_median:
            # Single-segment fallback: emit log10 power so the reviewer
            # at least sees the spectrum shape, even without baseline
            # normalisation.
            mtspec = np.log10(np.maximum(mtspec, 1e-20))

        # Reshape (n_ch, n_freq, n_t) → (*orig_shape, n_freq, n_t) →
        # (n_t, n_freq, *orig_shape). The frontend's extractSpectrogram
        # groups by (time, freq) and averages over remaining spatial dims.
        if orig_shape:
            mtspec = mtspec.reshape(*orig_shape, len(freqs), len(t_centers))
            # Move freq axis to position -2 → already there; move time axis to position 0.
            mtspec = np.moveaxis(mtspec, -1, 0)  # (n_t, *orig_shape, n_freq)
            mtspec = np.moveaxis(mtspec, -1, 1)  # (n_t, n_freq, *orig_shape)
        else:
            mtspec = mtspec[0].T  # (n_t, n_freq)

        # cogpy's t_centers are seconds-from-window-start; align to global time.
        global_times = t_centers + window_t0
        coords = {"time": global_times, "freq": freqs}
        for d in non_time_dims:
            if d in sliced.coords:
                coords[d] = sliced.coords[d].values

        dims = ("time", "freq") + tuple(non_time_dims)
        sliced = xr.DataArray(
            mtspec, dims=dims, coords=coords,
            attrs={
                **dict(sliced.attrs),
                "spectrogram_live_nperseg": int(nperseg),
                "spectrogram_live_nperseg_s_effective": float(nperseg / fs) if fs else 0.0,
                "spectrogram_live_noverlap": int(noverlap),
                "spectrogram_live_noverlap_requested": int(noverlap_requested),
                "spectrogram_live_noverlap_pct_requested": float(spec_params.noverlap_pct),
                "spectrogram_live_noverlap_pct_effective": (
                    float(100.0 * noverlap / nperseg) if nperseg else 0.0
                ),
                "spectrogram_live_segment_cap_active": bool(segment_cap_active),
                "spectrogram_live_n_time_segments": int(len(t_centers)),
                "spectrogram_live_fs": float(fs),
                "spectrogram_live_bandwidth_hz": float(bandwidth_eff),
                "spectrogram_live_bandwidth_requested_hz": float(spec_params.bandwidth_hz),
                "spectrogram_live_bandwidth_auto_bumped": bool(bandwidth_eff > spec_params.bandwidth_hz),
                "spectrogram_live_normalized": bool(spec_params.normalize_per_freq_median),
            },
        )

    # 3. Channel / AP / ML selection (after processing so CMR sees all channels).
    if request.channels is not None and "channel" in sliced.dims:
        sliced = sliced.isel(channel=request.channels)
    if request.ap_range is not None and "AP" in sliced.dims:
        lo, hi = request.ap_range
        sliced = sliced.isel(AP=slice(int(lo), int(hi) + 1))
    if request.ml_range is not None and "ML" in sliced.dims:
        lo, hi = request.ml_range
        sliced = sliced.isel(ML=slice(int(lo), int(hi) + 1))

    # raster: channel × time amplitude heatmap (channels as rows, time as cols).
    # Works for both linear (time, channel) and grid (time, AP, ML) tensors —
    # grid is flattened row-major to a (channel,) axis so the view is geometry-
    # agnostic. Output is (channel, time); the trailing downsample step thins the
    # time axis to max_points. A `depth` coord (linear probes) rides along so the
    # frontend can order rows by depth. See docs/design/neuropixels-multiprobe.md.
    # raster + depth_map share one shape: a (channel, time) amplitude image. The
    # trailing downsample (below) thins the time axis to max_points; the frontend
    # orders rows by the per-channel `depth` coord (dorsal→ventral) when present.
    # depth_map is the linear-probe (Neuropixels) framing of the same image,
    # windowed so a SWR / spindle event can be read across depth over time — NOT
    # an instantaneous profile. See docs/design/neuropixels-multiprobe.md.
    if request.view_type in ("raster", "depth_map", "csd") and "time" in sliced.dims:
        if request.view_type == "csd":
            # Current-source density along a linear probe's depth axis, rendered
            # as the same depth×time image as depth_map (ADR-0010 Phase 3).
            sliced = _compute_csd_depth(sliced)
        if "AP" in sliced.dims and "ML" in sliced.dims:
            # Flatten the dense grid to a plain (channel,) axis with numpy — a
            # `.stack` builds a MultiIndex channel coord that doesn't serialize
            # cleanly and is slower. Canonical ML-major order: channel =
            # ml*n_ap + ap, the natural C-order of (time, ML, AP). See ADR-0012.
            g = sliced.transpose("time", "ML", "AP")
            n_ml = int(g.sizes["ML"])
            n_ap = int(g.sizes["AP"])
            vals = np.asarray(g.values).reshape(int(g.sizes["time"]), n_ml * n_ap)
            sliced = xr.DataArray(
                vals,
                dims=("time", "channel"),
                coords={"time": g.coords["time"].values, "channel": np.arange(n_ml * n_ap)},
                attrs=dict(g.attrs),
            )
        if "channel" not in sliced.dims:
            raise ValueError(
                "raster requires a (time, channel) or (time, AP, ML) tensor; "
                f"got dims {tuple(sliced.dims)}"
            )
        sliced = sliced.transpose("channel", "time")
        sliced = sliced.assign_attrs({**dict(sliced.attrs), "view_type": request.view_type})

    if request.view_type == "spatial_map" and "time" in sliced.dims:
        target_time = float(request.selection.time)
        sliced = sliced.sel(time=target_time, method="nearest")
        if "time" in sliced.coords:
            sliced = sliced.assign_attrs(
                {
                    **dict(sliced.attrs),
                    "selected_time": _scalar_or_none(sliced.coords["time"].values),
                }
            )

    if request.view_type == "propagation_frame" and "time" in sliced.dims:
        target_time = float(request.frame_time)  # type: ignore[arg-type]
        sliced = sliced.sel(time=target_time, method="nearest")
        if "time" in sliced.coords:
            sliced = sliced.assign_attrs(
                {
                    **dict(sliced.attrs),
                    "selected_time": _scalar_or_none(sliced.coords["time"].values),
                    "view_type": "propagation_frame",
                }
            )

    # propagation_movie: keep the time axis, return N evenly-spaced frames as a
    # (time, AP, ML) cube so the frontend can preload the whole window once and
    # play back via RAF without per-frame round-trips. n_frames defaults to ~30
    # frames/s of the visible window, capped at 240 to keep payloads small.
    if request.view_type == "propagation_movie" and "time" in sliced.dims:
        time_len = int(sliced.sizes.get("time", 0))
        if time_len == 0:
            raise ValueError("propagation_movie: time window is empty")
        if request.n_frames is not None:
            n_frames = int(request.n_frames)
        elif request.time_range is not None:
            window_s = float(request.time_range[1]) - float(request.time_range[0])
            n_frames = max(1, min(240, int(round(window_s * 30.0))))
        else:
            n_frames = min(60, time_len)
        n_frames = max(1, min(n_frames, time_len))
        idx = np.linspace(0, time_len - 1, n_frames, dtype=int)
        idx = np.unique(idx)
        sliced = sliced.isel(time=idx)
        sliced = sliced.assign_attrs(
            {
                **dict(sliced.attrs),
                "view_type": "propagation_movie",
                "n_frames": int(sliced.sizes["time"]),
            }
        )

    # psd_average: collapse time → mean over visible window → (freq, ...)
    # skipna so masked-channel NaN cells don't poison the time mean for
    # unmasked spatial neighbours.
    if request.view_type == "psd_average" and "time" in sliced.dims:
        sliced = sliced.mean(dim="time", keep_attrs=True, skipna=True)

    # psd_spatial: collapse time → select freq point → (AP, ML) or (channel,)
    if request.view_type == "psd_spatial":
        if "time" in sliced.dims:
            sliced = sliced.mean(dim="time", keep_attrs=True, skipna=True)
        if "freq" in sliced.dims:
            target_freq = float(request.selection.freq)
            sliced = sliced.sel(freq=target_freq, method="nearest")
            if "freq" in sliced.coords:
                sliced = sliced.assign_attrs(
                    {**dict(sliced.attrs), "selected_freq": _scalar_or_none(sliced.coords["freq"].values)}
                )

    # z-score + stacking offset is a DISPLAY transform (per-channel z + stack
    # offset), applied before downsampling. For a NARROW (zoomed-in) window
    # `sliced` is still the full-rate window, so per-channel std is estimated
    # from every sample. For a WIDE window P2's LOD selection has already
    # replaced `sliced` with a coarse min/max level, so the z-score runs on that
    # few-thousand-point array — off the full-rate hot path (P3) — and its
    # result is served from the P1 per-view cache on revisit. The optional
    # bandpass overlay below filters on this same per-channel scale (bandpass
    # withholds LOD, so it always sees the full-rate slice). Audit F3.
    # Navigator is excluded: the frontend collapses channels to a single mean
    # trace, so per-channel z-score+offset is computed then averaged away.
    # Running it on the navigator's full-session, full-rate slice was the
    # first-load lag (refactor-plan N1).
    if request.view_type == "timeseries" and "time" in sliced.dims:
        # #2: use the window-independent per-channel center/scale when supplied
        # (computed once over the full tensor) so amplitude is stable across
        # pan/zoom; fall back to window-local mean/std otherwise.
        _center, _scale = channel_scale if channel_scale is not None else (None, None)
        prior = list(sliced.attrs.get("display_transforms", []) or [])
        if display is not None and display.mode == "native":
            # Agent-selected native-units display (pair friction 2): keep data
            # units (µV), optional per-channel centering, fixed stacking offset.
            sliced, used_offset = native_offset(
                sliced,
                offset=display.offset,
                gain=display.gain,
                center=_center if display.center else None,
                scale_hint=_scale,
            )
            note = f"native_offset(offset={used_offset:g}, gain={display.gain:g})"
        else:
            _off = (
                float(display.offset)
                if display is not None and display.offset is not None
                else 3.0
            )
            sliced = zscore_offset(sliced, offset_scale=_off, center=_center, scale=_scale)
            note = f"zscore_offset(scale={_off})"  # float repr: "scale=3.0" (legacy exact)
        sliced = sliced.assign_attrs(
            {**dict(sliced.attrs), "display_transforms": prior + [note]}
        )

    # Bandpass overlay: filter the z-scored, full-rate slice BEFORE
    # downsampling. sosfiltfilt must see the true sample rate — downsampling
    # distorts the time spacing that fs is derived from. The filter also
    # removes each channel's DC (the stacking offset), leaving a zero-centred
    # band trace that the frontend re-stacks by re-adding the raw mean
    # (see TimeseriesSliceView band substitution). Meta is stashed in attrs
    # for the caller's provenance and popped before return.
    if request.bandpass is not None and "time" in sliced.dims:
        sliced, _bandpass_meta = _apply_bandpass_to_slice(sliced, request.bandpass)
        sliced.attrs["_bandpass_meta"] = _bandpass_meta

    if "time" in sliced.dims and request.max_points is not None:
        sliced = downsample_time_axis(sliced, request.max_points, request.downsample)

    if "time" in sliced.dims and sliced.sizes.get("time", 0) == 0:
        raise ValueError("slice request returned no data")
    return sliced


def apply_processing(
    data: xr.DataArray,
    params: ProcessingParamsDTO,
    masked_ids: list[int] | None = None,
) -> xr.DataArray:
    """Apply the cogpy processing pipeline to the raw tensor.

    Steps (fixed order matching cogpy v2.8):
    CMR → bandpass → notch → spatial median → z-score

    ``masked_ids`` (flat channel ids) are NaN'd immediately before the spatial
    median so masked/bad channels don't leak into their neighbours' smoothed
    value. CMR/notch/bandpass deliberately still see the full grid (referencing
    wants every channel); the masked cells are re-NaN'd downstream so their
    filled value is discarded.
    """
    from cogpy.preprocess.filtering import (
        bandpassx,
        cmrx,
        notchesx,
        zscorex,
    )

    out = data

    # cogpy filter functions (bandpassx, notchesx) require an `fs` attribute.
    # Infer it from the time coordinate if not already present.
    if "fs" not in out.attrs and "time" in out.dims and "time" in out.coords:
        time_vals = np.asarray(out.coords["time"].values, dtype=float)
        if len(time_vals) > 1:
            diffs = np.diff(time_vals[:101])
            pos = diffs[diffs > 0]
            if pos.size:
                out = out.assign_attrs({**dict(out.attrs), "fs": float(1.0 / pos.mean())})

    if params.cmr and "time" in out.dims:
        out = cmrx(out)  # auto-detects channel_dims

    if params.bandpass_lo is not None and params.bandpass_hi is not None:
        if "time" in out.dims:
            out = bandpassx(out, params.bandpass_lo, params.bandpass_hi, params.bandpass_order, "time")

    if "time" in out.dims:
        notch_freqs: list[float] = []
        if params.notch_freqs_list:
            notch_freqs = [float(f) for f in params.notch_freqs_list]
        elif params.notch_freq is not None:
            notch_freqs = [params.notch_freq * (i + 1) for i in range(params.notch_harmonics)]
        if notch_freqs:
            out = notchesx(out, freqs=notch_freqs, Q=params.notch_q)

    if params.spatial_median:
        size = int(params.spatial_median_size)
        # Exclude masked (bad) channels from the spatial smoothing: NaN them
        # first so the median skips them — both the dense-grid footprint median
        # and the k-NN graph (spatial_median_graph) are NaN-aware. The masked
        # cells are re-NaN'd downstream, so their filled value is dropped.
        if masked_ids:
            out = _apply_channel_mask_nan(out, masked_ids)
        if "AP" in out.dims and "ML" in out.dims:
            out = _spatial_median_grid(out, size=size)
        elif "channel" in out.dims:
            # Dense AP×ML lattice → reconstruct-and-smooth fast path; any other
            # geometry (planar x/y, sparse/non-rectangular AP/ML) → positions
            # k-NN graph median, which works for non-grid probes. See
            # core/geometry.py + bench/RESULTS.md.
            from tensorscope.core.geometry import spatial_median_graph
            from tensorscope.core.schema import _extract_ap_ml_optional, _is_dense_grid

            ap_ml = _extract_ap_ml_optional(out)
            if ap_ml is not None and _is_dense_grid(ap_ml[0], ap_ml[1], int(out.sizes["channel"])):
                out = _median_spatial_flat(out, size=size)
            else:
                out = spatial_median_graph(out, size=size)

    if params.zscore and "time" in out.dims:
        out = zscorex(out, dim="time", robust=params.zscore_robust)

    return out


def _has_ap_ml_coords(data: xr.DataArray) -> bool:
    """True if the (time, channel) array carries AP/ML per-channel coords."""
    try:
        return (
            "AP" in data.coords
            and "ML" in data.coords
            and data.coords["AP"].dims == ("channel",)
            and data.coords["ML"].dims == ("channel",)
        )
    except Exception:  # noqa: BLE001
        return False


def _compute_csd_depth(data: xr.DataArray) -> xr.DataArray:
    """Current-source density along a linear probe's depth axis.

    CSD ≈ -d²V/dz², approximated by the negative discrete second difference of
    the depth-sorted channels (uniform-spacing approximation — appropriate for
    the regular inter-site pitch of a linear/Neuropixels probe; the two boundary
    channels are dropped). Requires ``(time, channel)`` with a per-channel
    ``depth`` coord; output is ``(time, channel)`` with ``channel`` re-indexed and
    a midpoint ``depth`` coord, so it flows through the depth_map/raster imaging
    path unchanged. Sinks (current entering the tissue) are positive. Mirrors
    ``cogpy.depth_probe.csd.compute_csd`` (2nd difference along depth) with the
    standard neuroscience sign. See ADR-0010 Phase 3.
    """
    if "channel" not in data.dims or "depth" not in data.coords:
        raise ValueError(
            "csd requires a (time, channel) tensor with a per-channel 'depth' coord"
        )
    s = data.transpose("time", "channel")
    depth = np.asarray(s.coords["depth"].values, dtype=float)
    if depth.shape[0] < 3:
        raise ValueError("csd needs at least 3 channels along depth")
    order = np.argsort(depth)
    arr = np.asarray(s.values, dtype=np.float64)[:, order]  # (time, ch) depth-sorted
    csd = -(arr[:, :-2] - 2.0 * arr[:, 1:-1] + arr[:, 2:])  # (time, ch-2)
    mid_depth = depth[order][1:-1]
    return xr.DataArray(
        csd,
        dims=("time", "channel"),
        coords={
            "time": s.coords["time"].values,
            "channel": np.arange(csd.shape[1]),
            "depth": ("channel", mid_depth),
        },
        attrs=dict(s.attrs),
    )


# Cap on the transient element count held by the NaN-aware footprint median's
# stack-of-shifts (size² copies of the block). Bounds peak RAM regardless of
# recording length: at size=3 a ~4 M-element block → a 9×4 M×8 B ≈ 288 MB stack.
_NANMEDIAN_STACK_ELEMS = 36_000_000


def _grid_footprint_nanmedian(
    arr: np.ndarray, *, size: int, ap_axis: int, ml_axis: int
) -> np.ndarray:
    """NaN-skipping ``size×size`` median over two axes, edge-replicated.

    Vectorised stack-of-shifts: matches ``scipy.ndimage.median_filter``
    (``mode='nearest'``, odd ``size``) when there are no NaNs, but ignores NaN
    cells in each footprint. scipy's ``median_filter`` is NOT NaN-aware — a
    single NaN (a masked/bad channel, or a sparse-lattice gap) propagates to
    every neighbour in its footprint — so masked cells would otherwise leak.

    The ``size²`` shifted copies are stacked per time-chunk (not for the whole
    recording at once) so peak RAM stays bounded on long tensors: a full-session
    ``(time, ML, AP)`` grid would otherwise hold a 9× float64 transient.
    """
    r = int(size) // 2
    pad = [(0, 0)] * arr.ndim
    pad[ap_axis] = (r, r)
    pad[ml_axis] = (r, r)
    padded = np.pad(arr, pad, mode="edge")
    n_ap = arr.shape[ap_axis]
    n_ml = arr.shape[ml_axis]

    def _median_block(block: np.ndarray) -> np.ndarray:
        windows = []
        for d_ap in range(int(size)):
            for d_ml in range(int(size)):
                sl = [slice(None)] * block.ndim
                sl[ap_axis] = slice(d_ap, d_ap + n_ap)
                sl[ml_axis] = slice(d_ml, d_ml + n_ml)
                windows.append(block[tuple(sl)])
        stack = np.stack(windows, axis=0)
        with warnings.catch_warnings():
            # All-NaN footprint (every neighbour masked) → NaN, which is correct.
            warnings.simplefilter("ignore", category=RuntimeWarning)
            return np.nanmedian(stack, axis=0)

    # Chunk along the largest leading (non-spatial) axis — usually time — so the
    # size²× transient stack is bounded regardless of how long the recording is.
    lead_axes = [a for a in range(arr.ndim) if a not in (ap_axis, ml_axis)]
    footprint = int(size) * int(size)
    if not lead_axes or arr.size * footprint <= _NANMEDIAN_STACK_ELEMS:
        return _median_block(padded)
    caxis = max(lead_axes, key=lambda a: arr.shape[a])
    n = arr.shape[caxis]
    per_index = max(1, int(arr.size // max(1, n))) * footprint  # stack elems / caxis idx
    chunk = max(1, int(_NANMEDIAN_STACK_ELEMS // per_index))
    out = np.empty_like(arr)
    for lo in range(0, n, chunk):
        sl = [slice(None)] * arr.ndim
        sl[caxis] = slice(lo, min(n, lo + chunk))  # padded is unpadded on caxis → 1:1
        out[tuple(sl)] = _median_block(padded[tuple(sl)])
    return out


def _spatial_median_grid(grid: xr.DataArray, *, size: int) -> xr.DataArray:
    """Spatial median over (AP, ML), NaN-aware so masked cells don't leak.

    Fast path: cogpy's scipy-backed ``median_spatialx`` when the grid has no
    NaN. When any cell is NaN (masked channel or sparse gap) it switches to the
    vectorised NaN-skipping footprint median above, so a bad channel never
    contaminates its neighbours' smoothed value.
    """
    from cogpy.preprocess.filtering import median_spatialx

    arr = np.asarray(grid.values, dtype=np.float64)
    if not np.isnan(arr).any():
        return median_spatialx(grid, size=size)
    out = _grid_footprint_nanmedian(
        arr, size=int(size), ap_axis=grid.dims.index("AP"), ml_axis=grid.dims.index("ML")
    )
    return xr.DataArray(out, dims=grid.dims, coords=grid.coords, attrs=dict(grid.attrs))


def _median_spatial_flat(data: xr.DataArray, *, size: int = 3) -> xr.DataArray:
    """Spatial median for (time, channel) arrays with AP/ML per-channel coords.

    Reconstructs a dense (time, AP, ML) grid, applies a NaN-aware spatial
    median, then samples back at original (AP, ML) positions.
    """
    sig = data.transpose("time", "channel")
    ap_vals = np.asarray(sig.coords["AP"].values)
    ml_vals = np.asarray(sig.coords["ML"].values)
    ap_u = np.unique(ap_vals)
    ml_u = np.unique(ml_vals)
    ap_to_i = {v: i for i, v in enumerate(ap_u)}
    ml_to_i = {v: i for i, v in enumerate(ml_u)}

    t_len = int(sig.sizes["time"])
    vals = np.asarray(sig.values, dtype=np.float64)
    grid = np.full((t_len, len(ap_u), len(ml_u)), np.nan, dtype=np.float64)
    for ch in range(int(sig.sizes["channel"])):
        grid[:, ap_to_i[ap_vals[ch]], ml_to_i[ml_vals[ch]]] = vals[:, ch]

    grid_x = xr.DataArray(
        grid,
        dims=("time", "AP", "ML"),
        coords={"time": sig.coords["time"].values, "AP": ap_u, "ML": ml_u},
        attrs=dict(sig.attrs),
    )
    grid_f = _spatial_median_grid(grid_x, size=size)
    grid_arr = np.asarray(grid_f.values)

    out_vals = np.empty_like(vals)
    for ch in range(int(sig.sizes["channel"])):
        out_vals[:, ch] = grid_arr[:, ap_to_i[ap_vals[ch]], ml_to_i[ml_vals[ch]]]

    return xr.DataArray(
        out_vals, dims=("time", "channel"), coords=sig.coords, attrs=dict(sig.attrs)
    ).transpose(*data.dims)


def compute_channel_scale(
    data: xr.DataArray, *, max_samples: int = 30_000
) -> tuple[xr.DataArray, xr.DataArray]:
    """Per-channel display center & scale, estimated ONCE over the full time axis.

    Returns ``(center, scale)`` DataArrays over ``data``'s non-time dims. The
    estimators are robust — center = median, scale = IQR / 1.349 (the
    normal-consistent robust std) — so a handful of artefact samples don't
    dominate the scale.  Crucially they are computed over the WHOLE recording,
    not the visible window, so a channel's displayed amplitude is stable across
    pan/zoom (the clinical fixed-sensitivity / MNE global-scaling convention)
    rather than "breathing" as the window's local variance changes (fix #2).

    Time is strided to at most ``max_samples`` samples: the percentiles of a
    (locally stationary) LFP channel are well estimated from a subsample, and
    this caps the one-time cost regardless of tensor length. ``max_samples`` is
    deliberately modest (30 k ≈ tens of seconds of LFP) — robust percentiles are
    stable well below that, and this is one of the two full-tensor passes on the
    session-open critical path (ADR-0011 §0); a larger cap bought nothing but
    seconds of cold-start latency.
    """
    if "time" not in data.dims:
        raise ValueError("compute_channel_scale requires a 'time' dimension")
    n_time = int(data.sizes["time"])
    if n_time > max_samples:
        if _is_lazy(data):
            # Lazy/memmap: spread the subsample across the WHOLE recording as a few
            # contiguous blocks. A single contiguous HEAD biases the whole-session
            # display scale toward the first ~seconds (amplifier settling, or a
            # channel that only becomes active later) — the "breathing amplitude"
            # artefact fix #2 exists to prevent, and it disagrees with the eager
            # path. A handful of evenly-spaced blocks is representative yet still
            # reads only a few contiguous memmap runs (cheap), not max_samples
            # fully-scattered rows.
            n_blocks = 8
            block = max(1, max_samples // n_blocks)
            starts = np.unique(
                np.linspace(0, max(0, n_time - block), n_blocks).astype(int)
            )
            idx = np.unique(
                np.concatenate([np.arange(s, min(s + block, n_time)) for s in starts])
            )
            sub = data.isel(time=idx)
        else:
            idx = np.unique(np.linspace(0, n_time - 1, max_samples).astype(int))
            sub = data.isel(time=idx)
    else:
        sub = data
    time_axis = list(sub.dims).index("time")
    vals = np.asarray(sub.values, dtype=np.float64)
    with warnings.catch_warnings():
        # An all-NaN channel yields NaN percentiles (warned); we guard below.
        warnings.simplefilter("ignore", category=RuntimeWarning)
        p25, p50, p75 = np.nanpercentile(vals, [25.0, 50.0, 75.0], axis=time_axis)
        std = np.nanstd(vals, axis=time_axis)
    scale = (p75 - p25) / 1.349
    # Degenerate channels (flat / near-constant IQR): fall back to std, then 1.0,
    # so we never divide by zero or NaN.
    scale = np.where(np.isfinite(scale) & (scale > 0), scale, std)
    # Dead (all-NaN) channels keep a NaN scale: the old 1.0 placeholder
    # leaked into the native display's robust-median default offset and
    # biased it toward zero when many channels are dead (D4R round 5 #5 —
    # "base it on good channels only"). Alive-but-flat channels still get
    # the 1.0 floor so the z-score never divides by zero; a dead channel's
    # values are NaN anyway, so a NaN scale changes nothing it renders.
    alive = np.isfinite(p50)
    scale = np.where(
        np.isfinite(scale) & (scale > 0), scale, np.where(alive, 1.0, np.nan)
    )
    center = np.where(np.isfinite(p50), p50, 0.0)
    non_time_dims = [d for d in sub.dims if d != "time"]
    coords = {d: sub.coords[d] for d in non_time_dims if d in sub.coords}
    center_da = xr.DataArray(center, dims=non_time_dims, coords=coords)
    scale_da = xr.DataArray(scale, dims=non_time_dims, coords=coords)
    return center_da, scale_da


def native_offset(
    data: xr.DataArray,
    *,
    offset: float | None = None,
    gain: float = 1.0,
    center: xr.DataArray | None = None,
    scale_hint: xr.DataArray | None = None,
) -> tuple[xr.DataArray, float]:
    """Stack channels in NATIVE data units (µV) with a fixed per-row offset.

    The pair-mode alternative to :func:`zscore_offset` (friction 2): traces
    keep their true amplitudes so they are comparable across depth. Each
    channel is optionally centered (``center``: per-channel constants, e.g.
    the robust median from :func:`compute_channel_scale`), multiplied by
    ``gain``, then offset by ``offset`` data units per display row (row 0 on
    top, matching the zscore path).

    ``offset=None`` derives a stable default from ``scale_hint`` (the robust
    per-channel scale): 6× its median × gain — wide enough that typical traces
    separate without knowing amplitudes in advance. Returns the transformed
    array and the offset actually used (for provenance/read-back).
    """
    spatial = "AP" in data.dims and "ML" in data.dims
    channel_like = "channel" in data.dims

    out = data
    if center is not None:
        out = out - center
    if gain != 1.0:
        out = out * gain

    if not (spatial or channel_like):
        return out, 0.0

    if offset is None:
        # Dataset-declared taste wins (round 5 #5): an adapter that knows its
        # signal can pin the stacking with attrs["display_offset"] (data
        # units) instead of relying on the whole-recording robust scale —
        # review windows of slow-wave-dominated ECoG read far quieter than
        # the recording-wide IQR suggests.
        attr_off = data.attrs.get("display_offset")
        try:
            attr_off = float(attr_off) if attr_off is not None else None
        except (TypeError, ValueError):
            attr_off = None
        if attr_off is not None and attr_off > 0:
            offset = attr_off * float(gain)
    if offset is None:
        base = None
        if scale_hint is not None:
            base = float(np.nanmedian(np.asarray(scale_hint.values, dtype=float)))
        if (base is None or not np.isfinite(base) or base <= 0) and "time" in data.dims:
            base = float(np.nanmedian(np.asarray(data.std(dim="time").values, dtype=float)))
        if base is None or not np.isfinite(base) or base <= 0:
            base = 1.0
        # ~2× the robust per-channel scale: tight enough that LFP sharp waves
        # keep visible amplitude (6× flattened real LFP to hairlines — D4R
        # retest 2026-12-01), loose enough that typical traces don't collide.
        offset = 2.0 * base * float(gain)

    stacked = out.stack(channel=("AP", "ML")) if spatial else out
    n_ch = int(stacked.sizes["channel"])
    ranks = np.arange(n_ch, dtype=float)
    offsets = (n_ch - 1 - ranks) * float(offset)
    offset_da = xr.DataArray(
        offsets, coords={"channel": stacked.coords["channel"]}, dims=["channel"]
    )
    stacked = stacked + offset_da

    out = stacked
    if spatial:
        out = out.unstack("channel").transpose(*data.dims)
    return out, float(offset)


def zscore_offset(
    data: xr.DataArray,
    *,
    offset_scale: float = 3.0,
    center: xr.DataArray | None = None,
    scale: xr.DataArray | None = None,
) -> xr.DataArray:
    """Normalize each channel, then add a vertical offset for stacked display.

    When ``center`` / ``scale`` are supplied — per-channel constants computed
    once over the full recording by :func:`compute_channel_scale` — they are
    used as the normalization, so a channel's amplitude is STABLE across windows
    and LOD levels (fix #2).  When omitted, falls back to window-local mean/std
    (the legacy behaviour) so callers without a precomputed scale still work.
    Both ``center`` and ``scale`` are DataArrays over the non-time dims; xarray
    aligns them to ``data`` by label, so a channel subset still normalizes
    correctly.

    Works for both ``(time, channel)`` and ``(time, AP, ML)`` layouts.
    The topmost channel (rank 0) gets the largest offset so channels read
    top-to-bottom as they appear in the sidebar (mimics cogpy v2.8 behaviour).
    """
    spatial = "AP" in data.dims and "ML" in data.dims
    channel_like = "channel" in data.dims

    # Per-channel normalization — global (stable) when provided, else
    # window-local (legacy). Computed in the original dim space; equivalent to
    # the prior stack-then-reduce because time-reduction commutes with stacking.
    if center is None:
        center = data.mean(dim="time")
    if scale is None:
        scale = data.std(dim="time")
    normed = (data - center) / scale.where(scale > 0, other=1.0)

    if not (spatial or channel_like):
        # No channel axis — nothing to stack.
        return normed

    # Flatten AP × ML → "channel" for a uniform vertical offset.
    stacked = normed.stack(channel=("AP", "ML")) if spatial else normed

    # Add vertical offset: channel 0 sits highest.
    n_ch = int(stacked.sizes["channel"])
    ranks = np.arange(n_ch, dtype=float)
    offsets = (n_ch - 1 - ranks) * offset_scale  # shape (n_ch,)
    offset_da = xr.DataArray(
        offsets, coords={"channel": stacked.coords["channel"]}, dims=["channel"]
    )
    stacked = stacked + offset_da

    normed = stacked
    if spatial:
        normed = normed.unstack("channel")
        # Restore original dim order (time, AP, ML).
        normed = normed.transpose(*data.dims)

    return normed


def downsample_time_axis(data: xr.DataArray, max_points: int, method: DownsampleMethod) -> xr.DataArray:
    """Reduce the time axis to a bounded number of points.

    The MINMAX path emits a per-feature min/max envelope — two points per
    bucket, each anchored at the real source-time of the dominant feature's
    extremum (Audit F5).  The per-bucket reductions (``chunk.argmin/argmax``)
    are C-level numpy; the surrounding Python loop runs once per bucket
    (``max_points // 2`` iterations, typically a few thousand) and is a
    negligible fraction of the cost on multichannel data.

    NOTE (measured 2026-06-05): a fully ``reduceat``-vectorized rewrite of this
    loop is ~3× SLOWER on the multichannel LOD-pyramid build (the case that
    matters), because ``argmin`` yields the extremum's value AND its position in
    one pass, whereas ``reduceat`` returns only values and needs extra
    full-array passes to recover the anchor positions.  It only wins for
    single-channel input (the navigator, already <10 ms).  Do not "optimize"
    this loop away without re-benchmarking — see
    ``tests/test_downsample_vectorized.py`` and the #3 note in
    ``docs/design/multichannel-display-fixes-plan.md``.
    """
    time_len = int(data.sizes.get("time", 0))
    if time_len <= max_points or method == DownsampleMethod.NONE:
        return data

    if method == DownsampleMethod.LTTB:
        indices = np.linspace(0, time_len - 1, max_points, dtype=int)
        return data.isel(time=np.unique(indices))

    # ── Min/max envelope ─────────────────────────────────────────────────
    bucket_count = max(1, max_points // 2)
    edges = np.linspace(0, time_len, bucket_count + 1, dtype=int)
    starts = edges[:-1]
    stops = edges[1:]
    # Remove empty buckets
    valid = stops > starts
    starts = starts[valid]
    stops = stops[valid]

    time_vals = np.asarray(data.coords["time"].values)

    # Transpose so time is axis 0, flatten the rest
    time_axis = list(data.dims).index("time")
    arr = np.moveaxis(np.asarray(data.values, dtype=np.float64), time_axis, 0)
    orig_shape = arr.shape[1:]
    flat = arr.reshape(time_len, -1)  # (time, n_features)

    n_buckets = len(starts)
    n_feat = flat.shape[1]

    # Pre-allocate output: 2 points per bucket (min time, max time)
    out_times = np.empty(n_buckets * 2, dtype=time_vals.dtype)
    out_vals = np.empty((n_buckets * 2, n_feat), dtype=np.float64)

    # Audit F5: emit each bucket's min and max envelope at real source-time
    # positions, not bucket edges.  Each FEATURE keeps its own bucket-min and
    # bucket-max (so a spike in any channel survives, not just the bucket's
    # single most-extreme one).  The output shares one time axis, which can't
    # honour every feature's extremum position simultaneously, so the two
    # emitted timestamps are anchored at the most-extreme feature's real
    # sample times — the dominant channel's peak lands exactly, and a 1 ms
    # spike near the centre of a 100 ms bucket no longer renders 50 ms off.
    #
    # This per-bucket loop is intentional — see the function docstring: argmin
    # gives value+position in one pass, which a reduceat rewrite can't, making
    # the loop ~3× faster on multichannel data.  Do not vectorize it away.
    feat_idx = np.arange(n_feat)
    for i in range(n_buckets):
        s, e = int(starts[i]), int(stops[i])
        chunk = flat[s:e]  # (bucket_len, n_feat)
        if chunk.shape[0] == 1:
            out_times[2 * i] = time_vals[s]
            out_times[2 * i + 1] = time_vals[s]
            out_vals[2 * i] = chunk[0]
            out_vals[2 * i + 1] = chunk[0]
        else:
            per_feat_argmin = chunk.argmin(axis=0)  # (n_feat,) local indices
            per_feat_argmax = chunk.argmax(axis=0)
            # Per-feature envelope: every channel's true min and max.
            out_vals[2 * i] = chunk[per_feat_argmin, feat_idx]
            out_vals[2 * i + 1] = chunk[per_feat_argmax, feat_idx]
            # Anchor the shared timestamps at the dominant feature's extrema.
            lead_min_feat = int(np.argmin(out_vals[2 * i]))
            lead_max_feat = int(np.argmax(out_vals[2 * i + 1]))
            out_times[2 * i] = time_vals[s + int(per_feat_argmin[lead_min_feat])]
            out_times[2 * i + 1] = time_vals[s + int(per_feat_argmax[lead_max_feat])]

    # De-duplicate consecutive identical times (from single-sample buckets)
    # and sort by time
    sort_idx = np.argsort(out_times, kind="stable")
    out_times = out_times[sort_idx]
    out_vals = out_vals[sort_idx]

    # Reshape back to original non-time dims
    out_arr = out_vals.reshape(len(out_times), *orig_shape)
    # Move time axis back to original position
    out_arr = np.moveaxis(out_arr, 0, time_axis)

    coords = dict(data.coords)
    coords["time"] = out_times
    return xr.DataArray(
        out_arr, dims=data.dims, coords=coords, attrs=dict(data.attrs),
    )


def encode_arrow_payload(data: xr.DataArray) -> str:
    """Serialize a slice into base64-encoded Arrow IPC bytes.

    Long-format columnar encoding: one row per cell, columns =
    (*data.dims, "value"). Frontend decoders (api/arrow.ts) read
    columns by name, so column order doesn't matter.

    Construction goes directly through numpy → pyarrow rather than
    `data.to_series().reset_index()` → `pa.Table.from_pandas()`. The
    pandas detour was ~4x slower on dense N-D outputs (e.g. a 4-D
    spectrogram_live slice) because `to_series()` on a MultiIndex
    materialises the whole index then `from_pandas` re-flattens it.
    """
    shape = data.shape
    arrays: list[pa.Array] = []
    fields: list[pa.Field] = []

    if data.ndim == 0:
        # Degenerate scalar — encode as a single-row table.
        arrays.append(pa.array(np.atleast_1d(data.values).ravel()))
        fields.append(pa.field("value", arrays[-1].type))
    else:
        # Per-axis index grids (ij ordering matches numpy ravel order).
        idx = np.meshgrid(
            *[np.arange(s, dtype=np.int64) for s in shape],
            indexing="ij",
        )
        for dim, ax_idx in zip(data.dims, idx):
            coord_vals = (
                np.asarray(data.coords[dim].values)
                if dim in data.coords
                else np.arange(data.sizes[dim])
            )
            col = coord_vals[ax_idx.ravel()]
            arrays.append(pa.array(col))
            fields.append(pa.field(str(dim), arrays[-1].type))

        # Non-dimension 1-D coords (e.g. a per-channel ``depth`` on the
        # ``channel`` dim, or per-channel ``region``). These index BY a dim but
        # aren't dims themselves, so the per-axis grid above misses them and
        # they'd silently drop off the wire — breaking depth-ordered views like
        # depth_map / raster. Broadcast each along its single dim's axis and
        # emit as an extra column named after the coord.
        dim_set = set(data.dims)
        for coord_name, coord in data.coords.items():
            cname = str(coord_name)
            if cname in dim_set or coord.ndim != 1:
                continue
            cdim = str(coord.dims[0])
            if cdim not in dim_set:
                continue
            ax_idx = idx[list(data.dims).index(cdim)]
            col = np.asarray(coord.values)[ax_idx.ravel()]
            arrays.append(pa.array(col))
            fields.append(pa.field(cname, arrays[-1].type))

        arrays.append(pa.array(np.asarray(data.values).ravel()))
        fields.append(pa.field("value", arrays[-1].type))

    table = pa.Table.from_arrays(arrays, schema=pa.schema(fields))
    sink = BytesIO()
    with pa_ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return base64.b64encode(sink.getvalue()).decode("ascii")


# ── contract v2 wire format ─────────────────────────────────────────────────
#
# v1 encodes one row per cell (long-format). For a (time, freq, AP, ML)
# spectrogram_live cube that is ~3 M rows × 5 cols, ~56 MB on the wire after
# base64. v2 encodes the same cube as a single record batch with one row:
#
#   data:           FixedSizeList<float32, prod(shape)>  — row-major values
#   coords/<dim>:   FixedSizeList<float64|str, dim_size> — per-dim coord array
#
# Schema metadata under the `tensorscope` key holds dims/shape/dtype/units/
# attrs/display_transforms/processing/slice_provenance (per §3.1 of
# docs/design/contract-v2.md). The decoder reads metadata first to know the
# dim ordering, then reshapes data by `shape`. No per-row coord duplication,
# no base64 — the response body is raw Arrow IPC bytes.

# Canonical key under which the v2 metadata blob lives on the schema. Kept
# as a constant so the parity test and the JS decoder agree on it.
CONTRACT_V2_METADATA_KEY = "tensorscope"
CONTRACT_V2_VERSION = "2.0"

# Internal attrs we never serialise into the v2 `attrs` blob — they are
# either already represented as top-level metadata fields (display_transforms,
# selected_time) or are bookkeeping for downstream views (spectrogram_live_meta).
_V2_ATTRS_BLACKLIST: frozenset[str] = frozenset({
    "display_transforms",
    "selected_time",
    "spectrogram_live_meta",
})


def _jsonable_attr(value: Any) -> Any:
    """Coerce an xarray attr value into something json.dumps can swallow."""
    if isinstance(value, (str, bool)):
        return value
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        v = float(value)
        return v if np.isfinite(v) else None
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (list, tuple)):
        return [_jsonable_attr(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable_attr(v) for k, v in value.items()}
    return str(value)


def _coord_field(dim: str, values: np.ndarray) -> tuple[pa.Field, pa.Array]:
    """Build a single-row FixedSizeList column for one dim's coord array.

    Numeric coords go out as float64 (the broadest lossless container — the
    JS decoder turns them into a Float64Array). String/object coords go out
    as a FixedSizeList<utf8> for parity with `dim_size`. Length is always
    `dim_size`, so the FixedSizeList list_size matches the slice extent.
    """
    name = f"coords/{dim}"
    n = int(values.size)
    if values.dtype.kind in ("i", "u", "f"):
        # Plain numeric — float64 keeps every probe-coord representable.
        flat = pa.array(np.asarray(values, dtype=np.float64), type=pa.float64())
        field = pa.field(name, pa.list_(pa.float64(), list_size=n))
    else:
        # Datetime, string, object — stringify defensively. Rare for our
        # current tensors; covered so a string-keyed dim doesn't crash.
        flat = pa.array([str(v) for v in values.tolist()], type=pa.utf8())
        field = pa.field(name, pa.list_(pa.utf8(), list_size=n))
    return field, pa.FixedSizeListArray.from_arrays(flat, list_size=n)


def encode_arrow_v2(
    data: xr.DataArray,
    *,
    processing: dict[str, Any] | None = None,
    slice_provenance: dict[str, Any] | None = None,
) -> bytes:
    """Encode a slice as raw Arrow IPC bytes per the v2 wire contract.

    The output is a single-batch IPC stream (callers send it directly as the
    HTTP body — no base64, no JSON wrapper). Decoders read schema metadata
    under the ``tensorscope`` key, then unpack the FixedSizeList values
    columns. See §3.1 of docs/design/contract-v2.md.

    ``processing`` and ``slice_provenance`` are passed through the slice
    handler so the metadata blob mirrors v1's ``meta.processing`` and
    ``meta.downsampling``. They are optional — omitted means the encoder
    is being used outside the slice path (tests, future tooling).
    """
    shape = tuple(int(s) for s in data.shape)
    n_total = int(np.prod(shape)) if shape else 1

    # ── Metadata blob ───────────────────────────────────────────────────
    units = data.attrs.get("units")
    attrs_clean: dict[str, Any] = {}
    for key, value in dict(data.attrs).items():
        if key in _V2_ATTRS_BLACKLIST:
            continue
        attrs_clean[str(key)] = _jsonable_attr(value)

    display_transforms = list(data.attrs.get("display_transforms", []) or [])

    metadata: dict[str, Any] = {
        "version": CONTRACT_V2_VERSION,
        "dims": [str(d) for d in data.dims],
        "shape": list(shape),
        "dtype": "float32",
        "units": str(units) if units is not None else None,
        "attrs": attrs_clean,
        "display_transforms": display_transforms,
    }
    if processing is not None:
        metadata["processing"] = processing
    if slice_provenance is not None:
        metadata["slice_provenance"] = slice_provenance
    # selected_time is conceptually slice provenance (which sample we
    # snapped to); keep it readable at the top level for parity with v1's
    # meta.selected_time field.
    if "selected_time" in data.attrs:
        metadata["selected_time"] = _jsonable_attr(data.attrs["selected_time"])

    schema_metadata = {
        CONTRACT_V2_METADATA_KEY.encode("ascii"): json.dumps(
            metadata, separators=(",", ":"), default=str,
        ).encode("utf-8"),
    }

    # ── Field layout ────────────────────────────────────────────────────
    # data: FixedSizeList<float32, prod(shape)> with one row containing the
    # full row-major value cube. NaN survives the float32 cast.
    flat_vals = np.ascontiguousarray(data.values, dtype=np.float32).reshape(-1)
    if flat_vals.size != n_total:
        # Defensive: shape() and ravel() should agree, but if the underlying
        # array is somehow non-contiguous + odd-shaped, reshape catches it.
        raise ValueError(
            f"encode_arrow_v2: ravel mismatch (got {flat_vals.size}, expected {n_total})"
        )
    data_inner = pa.array(flat_vals, type=pa.float32())
    data_field = pa.field("data", pa.list_(pa.float32(), list_size=n_total))
    data_arr = pa.FixedSizeListArray.from_arrays(data_inner, list_size=n_total)

    fields: list[pa.Field] = [data_field]
    arrays: list[pa.Array] = [data_arr]
    for dim in data.dims:
        if dim not in data.coords:
            continue
        coord_vals = np.asarray(data.coords[dim].values)
        field, arr = _coord_field(str(dim), coord_vals)
        fields.append(field)
        arrays.append(arr)

    schema = pa.schema(fields, metadata=schema_metadata)
    batch = pa.RecordBatch.from_arrays(arrays, schema=schema)

    sink = BytesIO()
    with pa_ipc.new_stream(sink, schema) as writer:
        writer.write_batch(batch)
    return sink.getvalue()


def brainstate_intervals(
    bs: xr.DataArray,
    t0: float | None = None,
    t1: float | None = None,
) -> list[dict[str, Any]]:
    """Convert a 1-D brainstate DataArray into a list of interval dicts.

    Each interval has keys ``start``, ``end``, ``state`` (label string).
    Adjacent time steps with the same code are merged.  If ``t0`` / ``t1`` are
    given, only intervals overlapping that window are returned.

    The DataArray must have ``dims == ("time",)`` and an ``attrs["state_names"]``
    string of comma-separated labels.
    """
    time_vals = np.asarray(bs.coords["time"].values, dtype=float)
    codes = np.asarray(bs.values, dtype=int)
    names = [s.strip() for s in str(bs.attrs.get("state_names", "")).split(",")]

    if len(time_vals) == 0:
        return []

    # Estimate the half-step for interval boundaries
    if len(time_vals) > 1:
        dt = float(np.median(np.diff(time_vals))) / 2.0
    else:
        dt = 0.5

    intervals: list[dict[str, Any]] = []
    cur_code = int(codes[0])
    cur_start = float(time_vals[0]) - dt

    for i in range(1, len(codes)):
        if int(codes[i]) != cur_code:
            cur_end = (float(time_vals[i - 1]) + float(time_vals[i])) / 2.0
            label = names[cur_code] if cur_code < len(names) else f"state_{cur_code}"
            intervals.append({"start": cur_start, "end": cur_end, "state": label})
            cur_code = int(codes[i])
            cur_start = cur_end

    # Close the last interval
    cur_end = float(time_vals[-1]) + dt
    label = names[cur_code] if cur_code < len(names) else f"state_{cur_code}"
    intervals.append({"start": cur_start, "end": cur_end, "state": label})

    # Filter to window
    if t0 is not None and t1 is not None:
        intervals = [iv for iv in intervals if iv["end"] > t0 and iv["start"] < t1]

    return intervals


def brainstate_meta(bs: xr.DataArray) -> dict[str, Any]:
    """Return metadata about a brainstate DataArray."""
    time_vals = np.asarray(bs.coords["time"].values, dtype=float)
    names = [s.strip() for s in str(bs.attrs.get("state_names", "")).split(",")]
    return {
        "available": True,
        "state_names": names,
        "time_range": [float(time_vals[0]), float(time_vals[-1])] if len(time_vals) else [None, None],
        "n_steps": len(time_vals),
    }


# --- Generic context tracks --------------------------------------------------
# A track is a 1-D (time,) DataArray with attrs["track_kind"] in
# {"categorical","scalar"}. Categorical tracks reuse the brainstate interval
# machinery; scalar tracks get min/max-envelope decimation. See io/tracks.py.


def track_kind(da: xr.DataArray) -> str:
    """Resolve a track's kind from attrs, inferring when unset.

    Inference: integer codes carrying ``state_names`` → categorical, else scalar.
    """
    kind = da.attrs.get("track_kind")
    if kind in ("categorical", "scalar"):
        return kind
    if "state_names" in da.attrs and np.issubdtype(np.asarray(da.values).dtype, np.integer):
        return "categorical"
    return "scalar"


def track_meta(name: str, da: xr.DataArray) -> dict[str, Any]:
    """Metadata for one context track (name, kind, range, units/state_names)."""
    time_vals = np.asarray(da.coords["time"].values, dtype=float)
    kind = track_kind(da)
    meta: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "time_range": [float(time_vals[0]), float(time_vals[-1])] if len(time_vals) else [None, None],
        "n_steps": int(len(time_vals)),
        "units": None,
        "state_names": [],
    }
    if kind == "categorical":
        meta["state_names"] = [s.strip() for s in str(da.attrs.get("state_names", "")).split(",") if s.strip()]
    else:
        units = da.attrs.get("units")
        meta["units"] = str(units) if units is not None else None
    return meta


def list_track_meta(state: "ServerState") -> list[dict[str, Any]]:
    """Metadata for every context track on the session, name-sorted."""
    return [track_meta(name, state.tracks[name]) for name in sorted(state.tracks)]


def track_intervals(
    da: xr.DataArray,
    t0: float | None = None,
    t1: float | None = None,
) -> list[dict[str, Any]]:
    """Categorical track → merged ``{start,end,state}`` intervals.

    Thin wrapper over :func:`brainstate_intervals` (which a categorical track's
    coded representation matches by construction).
    """
    if track_kind(da) != "categorical":
        raise ValueError("track_intervals requires a categorical track")
    return brainstate_intervals(da, t0, t1)


def track_series(
    da: xr.DataArray,
    t0: float | None = None,
    t1: float | None = None,
    max_points: int = 2000,
) -> dict[str, Any]:
    """Scalar track → window-filtered, min/max-decimated ``{t, v}`` series.

    Min/max-envelope decimation keeps the visual extremes (peaks/troughs) a
    naive stride would drop. When the windowed sample count already fits within
    ``max_points`` the raw samples are returned untouched.
    """
    if track_kind(da) != "scalar":
        raise ValueError("track_series requires a scalar track")
    if max_points < 2:
        raise ValueError("max_points must be >= 2")

    times = np.asarray(da.coords["time"].values, dtype=float)
    vals = np.asarray(da.values, dtype=float).ravel()

    if t0 is not None and t1 is not None:
        sel = (times >= t0) & (times <= t1)
        times, vals = times[sel], vals[sel]

    n = times.size
    full_range = (
        [float(times[0]), float(times[-1])] if n else [None, None]
    )
    if n == 0:
        return {"name": da.name, "units": da.attrs.get("units"), "t": [], "v": [], "n_total": 0, "t_range": full_range}
    if n <= max_points:
        return {
            "name": da.name,
            "units": da.attrs.get("units"),
            "t": [float(x) for x in times],
            "v": [float(x) for x in vals],
            "n_total": int(n),
            "t_range": full_range,
        }

    # Bucket into ~max_points/2 buckets, emit (argmin, argmax) per bucket in
    # time order so the trace's envelope is preserved.
    n_buckets = max(max_points // 2, 1)
    edges = np.linspace(0, n, n_buckets + 1).astype(int)
    out_t: list[float] = []
    out_v: list[float] = []
    for b in range(n_buckets):
        lo, hi = edges[b], edges[b + 1]
        if hi <= lo:
            continue
        seg = vals[lo:hi]
        i_min = lo + int(np.argmin(seg))
        i_max = lo + int(np.argmax(seg))
        first, second = (i_min, i_max) if i_min <= i_max else (i_max, i_min)
        out_t.append(float(times[first]))
        out_v.append(float(vals[first]))
        if second != first:
            out_t.append(float(times[second]))
            out_v.append(float(vals[second]))
    return {
        "name": da.name,
        "units": da.attrs.get("units"),
        "t": out_t,
        "v": out_v,
        "n_total": int(n),
        "t_range": full_range,
    }


def _scalar_or_none(value: Any) -> str | float | int | None:
    if value is None:
        return None
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return float(value)
    return str(value)
