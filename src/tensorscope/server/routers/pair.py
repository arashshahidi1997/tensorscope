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
    PairChannelsDTO,
    PairDisplayDTO,
    PairEventStepDTO,
    PairEventStepResultDTO,
    PairEventStreamsDTO,
    PairUiDTO,
    PairViewsDTO,
    SelectionDTO,
    ViewportDTO,
)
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
    row = (
        stream.get_next_event(current_t)
        if body.direction == "next"
        else stream.get_prev_event(current_t)
    )
    if row is None and body.wrap and len(stream) > 0:
        # Wrap to the other end instead of a no-op (D4R friction C).
        row = stream.df.iloc[0] if body.direction == "next" else stream.df.iloc[-1]
    if row is None:
        # No event in that direction: stepped=False, state untouched — the
        # caller should branch on `stepped`, not on an exception.
        return PairEventStepResultDTO(
            stream=stream.name,
            stepped=False,
            n_events=len(stream),
            selection=SelectionDTO.from_selection(state.app_state.selection),
            viewport=ViewportDTO.from_viewport(state.app_state.viewport),
        )

    t = float(row[stream.time_col])
    event_id = str(row[stream.id_col])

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
        selection=updated,
        viewport=viewport,
    )
