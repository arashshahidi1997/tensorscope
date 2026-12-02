"""Agent-pairing control surface (``/pair``).

The marimo-pair-style endpoints an agent uses to drive what the browser
shows under ``tensorscope serve --pair`` (shared ServerState): which rows the
timeseries displays, which panels are active, the per-tensor display mode,
the active tensor, and event stepping. ``GET /pair/ui`` snapshots all of it
plus a monotonic ``rev`` counter — the browser polls it as an SSE fallback
for proxy chains that buffer event streams, and an agent reads it back to
learn what the user currently sees.

See ``docs/log/issue/issue-arash-20261201-212903-584060.md`` (frictions
1, 2, 3, 5, 6).
"""

from __future__ import annotations

from fastapi import APIRouter

from tensorscope.server.models import (
    ApiErrorDTO,
    PairActiveTensorDTO,
    PairBandDTO,
    PairChannelsDTO,
    PairDisplayDTO,
    PairEventStepDTO,
    PairEventStepResultDTO,
    PairEventStreamsDTO,
    PairLayoutDTO,
    PairSidebarDTO,
    PairTimeOffsetDTO,
    PairUiDTO,
    PairViewsDTO,
    SelectionDTO,
    ViewportDTO,
)
import numpy as np
import pandas as pd

from tensorscope.server.routers.deps import SessionState, SessionStateDep

router = APIRouter(prefix="/pair", tags=["pair"])

# Viewport width used by event_step when no width was requested and no
# viewport was ever set — tight enough that a ripple/spindle is readable.
_DEFAULT_EVENT_WINDOW_S = 3.0


@router.get("/ui", response_model=PairUiDTO)
def get_pair_ui(session: SessionState = SessionStateDep) -> PairUiDTO:
    _, state = session
    return state.pair_ui_dto()


@router.put("/channels", response_model=PairUiDTO, responses={400: {"model": ApiErrorDTO}})
def put_channels(body: PairChannelsDTO, session: SessionState = SessionStateDep) -> PairUiDTO:
    _, state = session
    state.set_visible_channels(body.channels)
    return state.pair_ui_dto()


@router.put("/views", response_model=PairUiDTO, responses={400: {"model": ApiErrorDTO}})
def put_views(body: PairViewsDTO, session: SessionState = SessionStateDep) -> PairUiDTO:
    _, state = session
    state.set_active_views(body.views)
    return state.pair_ui_dto()


@router.put("/layout", response_model=PairUiDTO, responses={400: {"model": ApiErrorDTO}})
def put_layout(body: PairLayoutDTO, session: SessionState = SessionStateDep) -> PairUiDTO:
    """Set the grid preset and/or per-slot tensor routing (multi-probe lanes)."""
    _, state = session
    state.set_pair_layout(body.grid_layout, body.panel_tensors, body.row_weights)
    return state.pair_ui_dto()


@router.put("/band", response_model=PairUiDTO, responses={400: {"model": ApiErrorDTO}})
def put_band(body: PairBandDTO, session: SessionState = SessionStateDep) -> PairUiDTO:
    """Set (both None clears) the timeseries band-filter overlay."""
    _, state = session
    state.set_band(body.lo_hz, body.hi_hz)
    return state.pair_ui_dto()


@router.put(
    "/time_offset/{tensor}",
    response_model=PairUiDTO,
    responses={404: {"model": ApiErrorDTO}},
)
def put_time_offset(
    tensor: str, body: PairTimeOffsetDTO, session: SessionState = SessionStateDep
) -> PairUiDTO:
    """Set (0 clears) a tensor's view-time offset — event-aligned day lanes."""
    _, state = session
    state.set_time_offset(tensor, body.offset_s)
    return state.pair_ui_dto()


@router.put("/sidebar", response_model=PairUiDTO, responses={400: {"model": ApiErrorDTO}})
def put_sidebar(body: PairSidebarDTO, session: SessionState = SessionStateDep) -> PairUiDTO:
    """Point the user's sidebar at a tab (e.g. ``events`` for the event table)."""
    _, state = session
    state.set_sidebar_tab(body.tab)
    return state.pair_ui_dto()


@router.put(
    "/event_streams",
    response_model=PairUiDTO,
    responses={400: {"model": ApiErrorDTO}},
)
def put_event_streams(
    body: PairEventStreamsDTO, session: SessionState = SessionStateDep
) -> PairUiDTO:
    _, state = session
    state.set_event_streams(body.streams)  # ValueError → 400 on unknown names
    return state.pair_ui_dto()


@router.put(
    "/active_tensor",
    response_model=PairUiDTO,
    responses={404: {"model": ApiErrorDTO}},
)
def put_active_tensor(
    body: PairActiveTensorDTO, session: SessionState = SessionStateDep
) -> PairUiDTO:
    _, state = session
    state.set_active_tensor(body.name)  # KeyError → 404 via the app handler
    return state.pair_ui_dto()


@router.put(
    "/display/{tensor}",
    response_model=PairDisplayDTO,
    responses={404: {"model": ApiErrorDTO}},
)
def put_display(
    tensor: str, body: PairDisplayDTO, session: SessionState = SessionStateDep
) -> PairDisplayDTO:
    _, state = session
    return state.set_display_params(tensor, body)  # KeyError → 404


def _filter_event_df(
    server_state, df: "pd.DataFrame", time_col: str, where: str | None, state_name: str | None
) -> "pd.DataFrame":
    """Apply the event_step attribute filter (round-2 friction 3).

    ``where`` is a pandas ``DataFrame.query`` expression over the stream's
    columns; ``state_name`` keeps events whose time falls in that brainstate
    (code = index into the track's ``state_names``). ValueError → 400 with
    the reason, so a typo'd column or state is debuggable from the client.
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



@router.post(
    "/event_step",
    response_model=PairEventStepResultDTO,
    responses={404: {"model": ApiErrorDTO}},
)
def post_event_step(
    body: PairEventStepDTO, session: SessionState = SessionStateDep
) -> PairEventStepResultDTO:
    """Move the cursor to the next/prev event of a stream and follow with the viewport.

    Publishes ``selection_changed`` then ``viewport_changed`` (same settle
    order as ``PUT /selection?follow_with_window_s=…``).
    """
    _, state = session
    stream = state.get_event_stream(body.stream)
    if stream is None:
        raise KeyError(f"unknown event stream: {body.stream!r}")  # → 404

    current_t = float(state.app_state.selection.time)
    df = _filter_event_df(state, stream.df, stream.time_col, body.where, body.state)
    n_matching = int(len(df))
    row = None
    if body.direction == "next":
        nxt = df[df[stream.time_col] > current_t]
        row = nxt.iloc[0] if len(nxt) else None
    else:
        prv = df[df[stream.time_col] < current_t]
        row = prv.iloc[-1] if len(prv) else None
    if row is None and body.wrap and n_matching > 0:
        # Wrap to the other end instead of a no-op (D4R friction C).
        row = df.iloc[0] if body.direction == "next" else df.iloc[-1]
    if row is None:
        # No (matching) event in that direction: stepped=False, state
        # untouched — the caller should branch on `stepped`, not exceptions.
        return PairEventStepResultDTO(
            stream=stream.name,
            stepped=False,
            n_events=len(stream),
            n_matching=n_matching,
            where=body.where,
            state=body.state,
            selection=SelectionDTO.from_selection(state.app_state.selection),
            viewport=ViewportDTO.from_viewport(state.app_state.viewport),
        )

    t = float(row[stream.time_col])
    event_id = str(row[stream.id_col])
    # Full attribute row for the agent's narration (JSON-coerced like the
    # events-window endpoint; pandas/numpy scalars become plain values).
    record = {
        str(k): (v.item() if hasattr(v, "item") else v)
        for k, v in row.to_dict().items()
    }

    selection = SelectionDTO.from_selection(state.app_state.selection)
    selection = selection.model_copy(update={"time": max(0.0, t)})
    updated = state.update_selection(selection)
    state.publish("selection_changed", updated.model_dump())

    # Follow with the viewport: requested width > current width > default.
    width = body.window_s
    if width is None:
        tr = state.app_state.viewport.time_range
        width = (float(tr[1]) - float(tr[0])) if tr is not None else _DEFAULT_EVENT_WINDOW_S
    half = float(width) / 2.0
    t_lo = max(0.0, t - half)
    viewport = state.update_viewport(t_lo, t_lo + float(width))
    state.publish("viewport_changed", viewport.model_dump(mode="json"))

    return PairEventStepResultDTO(
        stream=stream.name,
        event_id=event_id,
        time=t,
        stepped=True,
        n_events=len(stream),
        n_matching=n_matching,
        where=body.where,
        state=body.state,
        record=record,
        selection=updated,
        viewport=viewport,
    )
