"""FastAPI app factory for TensorScope."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pandas as pd
import xarray as xr
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from tensorscope.core.events import EventRegistry, EventStream
from tensorscope.core.probe_layout import ProbeLayout
from tensorscope.server.models import ApiErrorDTO
from tensorscope.server.routers import brainstates as brainstates_router_mod
from tensorscope.server.routers import dag, event_review, events, layout, masks, pair, pipeline, probe_layout as probe_layout_router_mod, processing, selection, state, stream, tensors, tensors_v2, tracks as tracks_router_mod, transforms, viewport
from tensorscope.server.session import SESSION_COOKIE_NAME, SessionManager
from tensorscope.server.state import ServerState, create_server_state


def _find_frontend_dist() -> Path | None:
    """Locate the frontend dist directory.

    Checks two locations:
    1. Bundled: src/tensorscope/static/ (ships with PyPI package)
    2. Dev tree: project_root/frontend/dist/ (editable installs)
    """
    pkg_dir = Path(__file__).resolve().parent.parent  # src/tensorscope/

    # 1. Bundled inside the package (PyPI installs)
    bundled = pkg_dir / "static"
    if bundled.is_dir() and (bundled / "index.html").exists():
        return bundled

    # 2. Dev tree (editable installs)
    project_root = pkg_dir.parent.parent
    dev_dist = project_root / "frontend" / "dist"
    if dev_dist.is_dir() and (dev_dist / "index.html").exists():
        return dev_dist

    return None


def create_app(
    data: xr.DataArray | dict[str, xr.DataArray],
    *,
    tensor_name: str = "signal",
    events_registry: EventRegistry | None = None,
    brainstates: xr.DataArray | None = None,
    tracks: dict[str, xr.DataArray] | None = None,
    probe_layout: ProbeLayout | None = None,
    dataset_dir: Path | None = None,
    static_dir: Path | None = None,
    title: str = "TensorScope API",
    pair_mode: bool = False,
) -> FastAPI:
    """Create a FastAPI app bound to one or more tensors.

    Parameters
    ----------
    pair_mode
        When True, all clients share one authoritative ServerState (no
        per-cookie isolation). Used by the agent-pairing workflow so that a
        Python agent and a browser session see the same tensors, events, and
        selection.
    """
    base_state = create_server_state(
        data,
        tensor_name=tensor_name,
        events=events_registry,
        brainstates=brainstates,
        tracks=tracks,
        probe_layout=probe_layout,
        dataset_dir=dataset_dir,
    )
    app = FastAPI(title=title, version="0.2.0")
    base_state.pair_mode = bool(pair_mode)
    app.state.session_manager = SessionManager(base_state, pair_mode=pair_mode)
    app.state.pair_mode = pair_mode

    register_error_handlers(app)

    app.include_router(state.router, prefix="/api/v1")
    app.include_router(tensors.router, prefix="/api/v1")
    app.include_router(selection.router, prefix="/api/v1")
    app.include_router(viewport.router, prefix="/api/v1")
    app.include_router(pair.router, prefix="/api/v1")
    app.include_router(layout.router, prefix="/api/v1")
    app.include_router(events.router, prefix="/api/v1")
    app.include_router(event_review.router, prefix="/api/v1")
    app.include_router(processing.router, prefix="/api/v1")
    app.include_router(transforms.router, prefix="/api/v1")
    app.include_router(dag.router, prefix="/api/v1")
    app.include_router(pipeline.router, prefix="/api/v1")
    app.include_router(brainstates_router_mod.router, prefix="/api/v1")
    app.include_router(tracks_router_mod.router, prefix="/api/v1")
    app.include_router(masks.router, prefix="/api/v1")
    app.include_router(stream.router, prefix="/api/v1")
    app.include_router(probe_layout_router_mod.router, prefix="/api/v1")
    # Contract v2 — wire-format-only revision; reuses every other v1 router
    # (selection, processing, masks, transforms, ...) unchanged. Only the
    # /tensors/{name}/slice encoder differs. See docs/design/contract-v2.md.
    app.include_router(tensors_v2.router, prefix="/api/v2")

    # Serve frontend static files if available
    dist_dir = static_dir if static_dir is not None else _find_frontend_dist()
    if dist_dir is not None:
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="static-assets")

        index_html = dist_dir / "index.html"

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str) -> FileResponse:
            """Serve index.html for all non-API routes (SPA catch-all)."""
            # Serve actual files from dist if they exist
            file_path = dist_dir / full_path
            if full_path and file_path.is_file():
                return FileResponse(str(file_path))
            return FileResponse(str(index_html))

    return app


_ERROR_LOG = logging.getLogger("tensorscope.api.errors")


def register_error_handlers(app: FastAPI) -> None:
    """Install structured error handlers."""

    @app.exception_handler(KeyError)
    async def handle_key_error(request: Request, exc: KeyError) -> JSONResponse:
        payload = ApiErrorDTO(code="not_found", message=str(exc), details=None)
        _ERROR_LOG.info("404 %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(status_code=404, content=payload.model_dump())

    @app.exception_handler(ValueError)
    async def handle_value_error(request: Request, exc: ValueError) -> JSONResponse:
        payload = ApiErrorDTO(code="invalid_request", message=str(exc), details=None)
        # The access log only shows "400 Bad Request" — without this line the
        # reason never reaches the server log (D4R pair review, 2026-12-01).
        _ERROR_LOG.warning("400 %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(status_code=400, content=payload.model_dump())


def demo_app() -> FastAPI:
    """Convenience app for local manual testing."""
    coords = {"time": [0.0, 0.5, 1.0, 1.5], "AP": [0, 1], "ML": [0, 1, 2]}
    data = xr.DataArray(
        [[[0.0, 1.0, 2.0], [3.0, 4.0, 5.0]], [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], [[2.0, 3.0, 4.0], [5.0, 6.0, 7.0]], [[3.0, 4.0, 5.0], [6.0, 7.0, 8.0]]],
        dims=("time", "AP", "ML"),
        coords=coords,
        name="lfp",
    )
    registry = EventRegistry()
    registry.register(
        EventStream(
            "demo_events",
            pd.DataFrame({"event_id": [1, 2], "t": [0.5, 1.25], "label": ["a", "b"]}),
        )
    )
    return create_app(data, events_registry=registry)
