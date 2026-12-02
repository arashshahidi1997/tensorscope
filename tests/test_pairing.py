"""Tests for the agent-pairing API (v1)."""

from __future__ import annotations

import asyncio

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from fastapi.testclient import TestClient

from tensorscope.core.events import EventStream, EventStyle
from tensorscope.core.state import TensorNode, TensorRegistry
from tensorscope.pairing import PairContext
from tensorscope.pairing.wire import (
    b64_to_dataframe,
    dataarray_to_payload,
    dataframe_to_b64,
    payload_to_dataarray,
)
from tensorscope.server.app import create_app


def _grid() -> xr.DataArray:
    return xr.DataArray(
        np.arange(24, dtype=np.float32).reshape(4, 2, 3),
        dims=("time", "AP", "ML"),
        coords={"time": [0.0, 0.5, 1.0, 1.5], "AP": [0, 1], "ML": [0, 1, 2]},
        name="lfp",
    )


def _app(*, pair_mode: bool = False):
    return create_app(_grid(), pair_mode=pair_mode)


# ── unit: TensorRegistry mutation surface ─────────────────────────────────


def test_tensor_registry_replace_and_remove() -> None:
    reg = TensorRegistry()
    da = _grid()
    reg.add(TensorNode(name="x", data=da))
    assert "x" in reg

    new_da = da * 2
    reg.replace(TensorNode(name="x", data=new_da))  # overwrite
    assert reg.get("x").data.equals(new_da)

    reg.remove("x")
    assert "x" not in reg
    reg.remove("missing")  # idempotent


# ── unit: wire format roundtrip ───────────────────────────────────────────


def test_dataarray_payload_roundtrip() -> None:
    da = _grid().assign_attrs(units="uV", fs=1000.0)
    out = payload_to_dataarray(dataarray_to_payload(da))
    assert out.dims == da.dims
    assert out.shape == da.shape
    assert out.attrs["units"] == "uV"
    assert (out.values == da.values).all()
    assert (out.coords["time"].values == da.coords["time"].values).all()


def test_dataframe_payload_roundtrip() -> None:
    df = pd.DataFrame({"event_id": [1, 2], "t": [0.5, 1.25], "label": ["a", "b"]})
    out = b64_to_dataframe(dataframe_to_b64(df))
    pd.testing.assert_frame_equal(out, df)


# ── HTTP: tensor injection ────────────────────────────────────────────────


def test_post_tensor_registers_and_overwrites() -> None:
    client = TestClient(_app(pair_mode=True))
    da = xr.DataArray(np.zeros((3, 2)), dims=("time", "channel"),
                      coords={"time": [0.0, 1.0, 2.0], "channel": [0, 1]})
    body = {"name": "synthetic", "payload": dataarray_to_payload(da)}

    resp = client.post("/api/v1/tensors", json=body)
    assert resp.status_code == 200
    summary = resp.json()
    assert summary["name"] == "synthetic"
    assert summary["dims"] == ["time", "channel"]
    assert summary["shape"] == [3, 2]

    # GET shows it
    listed = client.get("/api/v1/tensors").json()
    assert any(t["name"] == "synthetic" for t in listed)

    # Re-POST overwrites without error
    da2 = xr.DataArray(np.ones((5, 4)), dims=("time", "channel"),
                       coords={"time": np.arange(5.0), "channel": np.arange(4)})
    body2 = {"name": "synthetic", "payload": dataarray_to_payload(da2)}
    resp2 = client.post("/api/v1/tensors", json=body2)
    assert resp2.status_code == 200
    assert resp2.json()["shape"] == [5, 4]


# ── HTTP: event injection ─────────────────────────────────────────────────


def test_post_event_stream_registers() -> None:
    client = TestClient(_app(pair_mode=True))
    df = pd.DataFrame({"event_id": [1, 2, 3], "t": [0.1, 0.5, 1.2], "ch": [0, 1, 0]})
    body = {"name": "candidates", "df_b64": dataframe_to_b64(df), "time_col": "t", "id_col": "event_id"}

    resp = client.post("/api/v1/events", json=body)
    assert resp.status_code == 200
    meta = resp.json()
    assert meta["name"] == "candidates"
    assert meta["n_events"] == 3
    assert "ch" in meta["columns"]

    streams = client.get("/api/v1/events").json()
    assert any(s["name"] == "candidates" for s in streams)


# ── pair-mode session sharing ─────────────────────────────────────────────


def test_pair_mode_shares_state_across_clients() -> None:
    app = _app(pair_mode=True)
    a = TestClient(app)
    b = TestClient(app)

    # Inject tensor through client A
    da = xr.DataArray(np.zeros((2, 2)), dims=("time", "channel"),
                      coords={"time": [0.0, 1.0], "channel": [0, 1]})
    a.post("/api/v1/tensors", json={"name": "shared", "payload": dataarray_to_payload(da)})

    # Client B sees it
    listed = b.get("/api/v1/tensors").json()
    assert any(t["name"] == "shared" for t in listed)

    # Selection mutation through A is visible to B
    a.put("/api/v1/selection", json={"time": 1.0, "freq": 0.0, "ap": 1, "ml": 2, "channel": None})
    assert b.get("/api/v1/selection").json()["time"] == 1.0


def test_default_mode_isolates_state_across_clients() -> None:
    """Regression guard — non-pair mode keeps per-cookie isolation."""
    app = _app(pair_mode=False)
    a = TestClient(app)
    b = TestClient(app)

    a.put("/api/v1/selection", json={"time": 1.0, "freq": 0.0, "ap": 0, "ml": 0, "channel": None})
    assert a.get("/api/v1/selection").json()["time"] == 1.0
    assert b.get("/api/v1/selection").json()["time"] == 0.0


# ── pub/sub bus ───────────────────────────────────────────────────────────


def test_publish_delivers_to_subscriber() -> None:
    """Verify the in-process bus delivers events to async subscribers from sync code."""
    from tensorscope.server.state import create_server_state

    state = create_server_state(_grid())

    async def _run():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        sub = state.subscribe(queue, loop)
        try:
            # publish from the same thread (simulates a sync route handler in
            # threadpool — call_soon_threadsafe handles that case too).
            state.publish("selection_changed", {"time": 7.5})
            msg = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert msg == {"type": "selection_changed", "payload": {"time": 7.5}}
        finally:
            state.unsubscribe(sub)

    asyncio.run(_run())


# ── PairContext end-to-end ────────────────────────────────────────────────


def test_pair_context_end_to_end() -> None:
    app = _app(pair_mode=True)
    client = TestClient(app)
    ctx = PairContext(client=client)

    # list/read
    assert any(t["name"] == "signal" for t in ctx.list_tensors())
    sel = ctx.read_selection()
    assert sel["time"] == 0.0

    # add tensor
    da = xr.DataArray(np.ones((3, 2)), dims=("time", "channel"),
                      coords={"time": [0.0, 1.0, 2.0], "channel": [0, 1]})
    ctx.add_tensor("synth", da)
    assert any(t["name"] == "synth" for t in ctx.list_tensors())

    # add events
    df = pd.DataFrame({"event_id": [1], "t": [0.5]})
    ctx.add_events("evs", df)
    assert any(s["name"] == "evs" for s in ctx.list_events())

    # set selection
    out = ctx.set_selection(time=1.5, ap=1)
    assert out["time"] == 1.5
    assert out["ap"] == 1


# ── EventStream input shape on add_events ─────────────────────────────────


def test_pair_context_accepts_event_stream() -> None:
    app = _app(pair_mode=True)
    ctx = PairContext(client=TestClient(app))

    stream = EventStream(
        name="ignored_use_post_name",
        df=pd.DataFrame({"event_id": [1, 2], "t": [0.1, 0.4]}),
    )
    out = ctx.add_events("from_stream", stream)
    assert out["name"] == "from_stream"
    assert out["n_events"] == 2


# ── SSE end-to-end via PUT /selection (publishes selection_changed) ──────


def test_selection_change_publishes_event() -> None:
    """An end-to-end check that the publish hook fires on PUT /selection.

    We can't easily consume the SSE stream synchronously from TestClient, so
    instead we attach a subscriber directly to the shared ServerState and then
    issue a PUT through the same app.
    """
    app = _app(pair_mode=True)
    client = TestClient(app)
    # Touch state once so the shared ServerState is materialised.
    client.get("/api/v1/state")
    state = app.state.session_manager._records["pair"].state  # type: ignore[attr-defined]

    async def _run():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        sub = state.subscribe(queue, loop)
        try:
            client.put(
                "/api/v1/selection",
                json={"time": 2.5, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
            )
            msg = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert msg["type"] == "selection_changed"
            assert msg["payload"]["time"] == 2.5
        finally:
            state.unsubscribe(sub)

    asyncio.run(_run())


# ── viewport endpoint (v1.x: set_viewport + follow_with_window_s) ─────────


def test_put_viewport_persists_and_publishes() -> None:
    """PUT /viewport stores the range, exposes it via state, and publishes."""
    app = _app(pair_mode=True)
    client = TestClient(app)
    client.get("/api/v1/state")
    state = app.state.session_manager._records["pair"].state  # type: ignore[attr-defined]

    async def _run():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        sub = state.subscribe(queue, loop)
        try:
            resp = client.put(
                "/api/v1/viewport",
                json={"t_lo": 200.0, "t_hi": 240.0},
            )
            assert resp.status_code == 200
            assert resp.json()["time_range"] == [200.0, 240.0]

            msg = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert msg["type"] == "viewport_changed"
            assert msg["payload"]["time_range"] == [200.0, 240.0]

            # Read-back via GET, and also via state DTO.
            assert client.get("/api/v1/viewport").json()["time_range"] == [200.0, 240.0]
            assert client.get("/api/v1/state").json()["viewport"]["time_range"] == [200.0, 240.0]

            # Centered convenience form.
            resp2 = client.put(
                "/api/v1/viewport",
                json={"t_center": 215.4, "t_window": 4.0},
            )
            assert resp2.status_code == 200
            assert resp2.json()["time_range"] == [pytest.approx(213.4), pytest.approx(217.4)]

            msg2 = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert msg2["type"] == "viewport_changed"
        finally:
            state.unsubscribe(sub)

    asyncio.run(_run())


def test_selection_with_follow_publishes_both_events_in_order() -> None:
    """PUT /selection?follow_with_window_s=N publishes selection_changed first,
    then viewport_changed — that ordering is part of the v1.x SSE contract.
    """
    app = _app(pair_mode=True)
    client = TestClient(app)
    client.get("/api/v1/state")
    state = app.state.session_manager._records["pair"].state  # type: ignore[attr-defined]

    async def _run():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        sub = state.subscribe(queue, loop)
        try:
            resp = client.put(
                "/api/v1/selection",
                params={"follow_with_window_s": 4.0},
                json={"time": 215.4, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
            )
            assert resp.status_code == 200
            assert resp.json()["time"] == pytest.approx(215.4)

            first = await asyncio.wait_for(queue.get(), timeout=2.0)
            second = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert first["type"] == "selection_changed"
            assert first["payload"]["time"] == pytest.approx(215.4)
            assert second["type"] == "viewport_changed"
            assert second["payload"]["time_range"] == [pytest.approx(213.4), pytest.approx(217.4)]

            # Viewport state is now persisted on the server.
            assert client.get("/api/v1/viewport").json()["time_range"] == [pytest.approx(213.4), pytest.approx(217.4)]
        finally:
            state.unsubscribe(sub)

    asyncio.run(_run())


def test_pair_context_set_viewport_and_follow() -> None:
    """End-to-end PairContext methods: set_viewport (both forms) +
    set_selection(..., follow_with_window_s=...).
    """
    app = _app(pair_mode=True)
    client = TestClient(app)
    ctx = PairContext(client=client)

    # Explicit form
    out = ctx.set_viewport(t_lo=100.0, t_hi=110.0)
    assert out["time_range"] == [100.0, 110.0]
    assert ctx.read_viewport()["time_range"] == [100.0, 110.0]

    # Centered form
    out = ctx.set_viewport(t_center=215.4, t_window=4.0)
    assert out["time_range"] == [pytest.approx(213.4), pytest.approx(217.4)]

    # follow_with_window_s on set_selection
    out = ctx.set_selection(time=120.0, follow_with_window_s=10.0)
    assert out["time"] == pytest.approx(120.0)
    assert ctx.read_viewport()["time_range"] == [pytest.approx(115.0), pytest.approx(125.0)]

    # Bad input — neither form supplied
    with pytest.raises(Exception):
        ctx.set_viewport()  # raises 400 → httpx HTTPStatusError


# ── pair control surface (frictions 1–6, 2026-12-01) ─────────────────────


def _channel_tensor() -> xr.DataArray:
    rng = np.random.default_rng(0)
    return xr.DataArray(
        rng.normal(0.0, 50.0, size=(100, 4)).astype(np.float32),
        dims=("time", "channel"),
        coords={"time": np.arange(100) / 100.0, "channel": np.arange(4)},
        attrs={"channel_labels": ["ecog_mean", "d1", "d2", "d3"], "units": "uV"},
        name="lfp",
    )


def test_wire_string_coords_roundtrip() -> None:
    """Friction 4: string channel coords must survive the wire (no OBJECT-buffer 400)."""
    da = xr.DataArray(
        np.zeros((3, 2), dtype=np.float32),
        dims=("time", "channel"),
        coords={"time": [0.0, 0.1, 0.2], "channel": np.array(["ecog_mean", "d1"])},
    )
    out = payload_to_dataarray(dataarray_to_payload(da))
    assert list(out.coords["channel"].values) == ["ecog_mean", "d1"]
    assert out.coords["channel"].dtype.kind == "U"  # fixed-width unicode, never object


def test_post_tensor_with_string_channel_coords() -> None:
    """Friction 4 end-to-end: add_tensor with string coords returns 200."""
    client = TestClient(_app(pair_mode=True))
    da = xr.DataArray(
        np.zeros((3, 2), dtype=np.float32),
        dims=("time", "channel"),
        coords={"time": [0.0, 0.1, 0.2], "channel": np.array(["ecog_mean", "d1"], dtype=object)},
    )
    resp = client.post(
        "/api/v1/tensors",
        json={"name": "strcoords", "payload": dataarray_to_payload(da), "transform": "signal", "params": {}},
    )
    assert resp.status_code == 200, resp.text


def test_tensor_meta_exposes_attrs() -> None:
    """Friction 4 fallback: attrs (channel_labels) reach the client via meta."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    name = client.get("/api/v1/state").json()["active_tensor"]
    meta = client.get(f"/api/v1/tensors/{name}").json()
    assert meta["attrs"]["channel_labels"] == ["ecog_mean", "d1", "d2", "d3"]


def test_pair_ui_snapshot_and_controls() -> None:
    """Frictions 3/5/6: /pair/ui snapshots the controls; rev bumps per change."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    name = client.get("/api/v1/state").json()["active_tensor"]

    ui0 = client.get("/api/v1/pair/ui").json()
    assert ui0["visible_channels"] is None
    assert ui0["active_views"] is None
    rev0 = ui0["rev"]

    assert client.put("/api/v1/pair/channels", json={"channels": [2, 0, 3]}).status_code == 200
    assert client.put("/api/v1/pair/views", json={"views": ["timeseries", "navigator"]}).status_code == 200
    assert client.put("/api/v1/pair/active_tensor", json={"name": name}).status_code == 200
    assert (
        client.put(f"/api/v1/pair/display/{name}", json={"mode": "native", "offset": 120.0}).status_code
        == 200
    )

    ui1 = client.get("/api/v1/pair/ui").json()
    assert ui1["visible_channels"] == [2, 0, 3]
    assert ui1["active_views"] == ["timeseries", "navigator"]
    assert ui1["active_tensor"] == name
    assert ui1["display"][name]["mode"] == "native"
    assert ui1["display"][name]["offset"] == 120.0
    assert ui1["rev"] >= rev0 + 4  # every publish bumps, even with no SSE subscriber

    # Reset forms
    assert client.put("/api/v1/pair/channels", json={"channels": None}).status_code == 200
    assert client.get("/api/v1/pair/ui").json()["visible_channels"] is None

    # Unknown tensor → 404 (KeyError mapping)
    assert client.put("/api/v1/pair/active_tensor", json={"name": "nope"}).status_code == 404
    assert client.put("/api/v1/pair/display/nope", json={"mode": "native"}).status_code == 404


def test_pair_event_step() -> None:
    """Friction 6: next/prev event of a stream drives selection + viewport."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    df = pd.DataFrame({"event_id": ["r1", "r2", "r3"], "t": [0.2, 0.5, 0.8]})
    resp = client.post(
        "/api/v1/events",
        json={"name": "ripples", "df_b64": dataframe_to_b64(df), "time_col": "t", "id_col": "event_id"},
    )
    assert resp.status_code == 200, resp.text

    r1 = client.post(
        "/api/v1/pair/event_step",
        json={"stream": "ripples", "direction": "next", "window_s": 0.1},
    ).json()
    assert r1["stepped"] is True
    assert r1["event_id"] == "r1"
    assert r1["selection"]["time"] == pytest.approx(0.2)
    lo, hi = r1["viewport"]["time_range"]
    assert hi - lo == pytest.approx(0.1)
    assert (lo + hi) / 2 == pytest.approx(0.2)

    # Width defaults to the current viewport width when omitted.
    r2 = client.post(
        "/api/v1/pair/event_step", json={"stream": "ripples", "direction": "next"}
    ).json()
    assert r2["event_id"] == "r2"
    lo2, hi2 = r2["viewport"]["time_range"]
    assert hi2 - lo2 == pytest.approx(0.1)

    r3 = client.post(
        "/api/v1/pair/event_step", json={"stream": "ripples", "direction": "prev"}
    ).json()
    assert r3["event_id"] == "r1"

    # Walk past the end: no next event → stepped False, state untouched.
    client.post("/api/v1/pair/event_step", json={"stream": "ripples", "direction": "next"})
    client.post("/api/v1/pair/event_step", json={"stream": "ripples", "direction": "next"})
    r_end = client.post(
        "/api/v1/pair/event_step", json={"stream": "ripples", "direction": "next"}
    ).json()
    assert r_end["stepped"] is False
    assert r_end["selection"]["time"] == pytest.approx(0.8)

    assert (
        client.post(
            "/api/v1/pair/event_step", json={"stream": "missing", "direction": "next"}
        ).status_code
        == 404
    )


def test_native_display_mode_applies_to_timeseries_slice() -> None:
    """Friction 2: native display keeps data units + fixed stacking offset."""
    from tensorscope.server.models import PairDisplayDTO, SelectionDTO, TensorSliceRequestDTO
    from tensorscope.server.state import apply_slice_request

    da = _channel_tensor()
    req = TensorSliceRequestDTO(
        view_type="timeseries",
        selection=SelectionDTO(time=0.0, freq=0.0, ap=0, ml=0),
        time_range=(0.0, 0.99),
        max_points=10_000,
        downsample="none",
    )
    display = PairDisplayDTO(mode="native", offset=1000.0, gain=1.0, center=False)
    out = apply_slice_request(da, req, display=display)
    n_ch = da.sizes["channel"]
    for ch in range(n_ch):
        expected = da.values[:, ch] + (n_ch - 1 - ch) * 1000.0
        np.testing.assert_allclose(out.values[:, ch], expected, rtol=1e-5)
    assert any(str(t).startswith("native_offset") for t in out.attrs["display_transforms"])

    # Default (no display) stays the legacy zscore path.
    out_z = apply_slice_request(da, req)
    assert any(str(t).startswith("zscore_offset") for t in out_z.attrs["display_transforms"])


def test_pair_client_control_methods() -> None:
    """PairContext wrappers for the new control surface round-trip."""
    app = create_app(_channel_tensor(), pair_mode=True)
    # starlette's TestClient IS an httpx.Client — drive PairContext through it.
    ctx = PairContext(client=TestClient(app))

    name = ctx.list_tensors()[0]["name"]
    ctx.set_viewport(t_center=0.5, t_window=0.4)
    ui = ctx.read_ui()
    assert ui["viewport"]["time_range"] == [pytest.approx(0.3), pytest.approx(0.7)]

    ctx.set_window(0.2)
    assert ctx.read_viewport()["time_range"] == [pytest.approx(0.4), pytest.approx(0.6)]

    ctx.set_channels([1, 3])
    ctx.set_views(["timeseries"])
    ctx.set_display(name, mode="native", offset=90.0, center=True)
    ctx.set_active_tensor(name)
    ui = ctx.read_ui()
    assert ui["visible_channels"] == [1, 3]
    assert ui["active_views"] == ["timeseries"]
    assert ui["display"][name]["offset"] == 90.0
    ctx.close()


# ── pair round 2 (D4R retest frictions, 2026-12-01) ──────────────────────


def test_event_step_wrap() -> None:
    """Friction C: wrap=True jumps to the other end instead of a no-op."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    df = pd.DataFrame({"event_id": ["e1", "e2"], "t": [0.2, 0.5]})
    client.post(
        "/api/v1/events",
        json={"name": "ev", "df_b64": dataframe_to_b64(df), "time_col": "t", "id_col": "event_id"},
    )
    # Walk to the end…
    client.post("/api/v1/pair/event_step", json={"stream": "ev", "direction": "next"})
    client.post("/api/v1/pair/event_step", json={"stream": "ev", "direction": "next"})
    # …no wrap: stepped False.
    r = client.post("/api/v1/pair/event_step", json={"stream": "ev", "direction": "next"}).json()
    assert r["stepped"] is False
    # …wrap: back to the first event.
    r = client.post(
        "/api/v1/pair/event_step", json={"stream": "ev", "direction": "next", "wrap": True}
    ).json()
    assert r["stepped"] is True and r["event_id"] == "e1"


def test_event_streams_control() -> None:
    """Friction A: agent chooses the overlaid event streams; unknown → 400."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    for name in ("s1", "s2"):
        df = pd.DataFrame({"event_id": ["x"], "t": [0.1]})
        client.post(
            "/api/v1/events",
            json={"name": name, "df_b64": dataframe_to_b64(df), "time_col": "t", "id_col": "event_id"},
        )
    assert client.put("/api/v1/pair/event_streams", json={"streams": ["s2", "s1"]}).status_code == 200
    assert client.get("/api/v1/pair/ui").json()["event_streams"] == ["s2", "s1"]
    assert client.put("/api/v1/pair/event_streams", json={"streams": ["nope"]}).status_code == 400
    assert client.put("/api/v1/pair/event_streams", json={"streams": None}).status_code == 200
    assert client.get("/api/v1/pair/ui").json()["event_streams"] is None


def test_active_tensor_reframes_out_of_range_viewport() -> None:
    """Friction B: switching to a tensor whose time range excludes the current
    view reframes to the start of the new range, preserving width."""
    t1 = _channel_tensor()  # time 0..0.99
    t2 = xr.DataArray(
        np.zeros((100, 4), dtype=np.float32),
        dims=("time", "channel"),
        coords={"time": 50.0 + np.arange(100) / 100.0, "channel": np.arange(4)},
        name="late",
    )
    client = TestClient(create_app({"early": t1, "late": t2}, pair_mode=True))
    client.put("/api/v1/viewport", json={"t_lo": 0.2, "t_hi": 0.7})
    client.put("/api/v1/pair/active_tensor", json={"name": "late"})
    ui = client.get("/api/v1/pair/ui").json()
    lo, hi = ui["viewport"]["time_range"]
    assert lo == pytest.approx(50.0)
    assert hi - lo == pytest.approx(0.5)  # width preserved
    assert ui["selection"]["time"] == pytest.approx((lo + hi) / 2)
    # Switching back within range leaves the view alone this time? No — early
    # covers 0..0.99, view now 50..50.5 → out of range again → reframes to 0.
    client.put("/api/v1/pair/active_tensor", json={"name": "early"})
    lo2, hi2 = client.get("/api/v1/pair/ui").json()["viewport"]["time_range"]
    assert lo2 == pytest.approx(0.0)
    assert hi2 - lo2 == pytest.approx(0.5)


def test_native_default_offset_is_2x_robust_scale() -> None:
    """Friction 2: auto offset ≈2× the median robust channel scale (was 6×)."""
    from tensorscope.server.state import compute_channel_scale, native_offset

    da = _channel_tensor()
    center, scale = compute_channel_scale(da)
    _, used = native_offset(da, offset=None, gain=1.0, center=center, scale_hint=scale)
    expected = 2.0 * float(np.nanmedian(np.asarray(scale.values, dtype=float)))
    assert used == pytest.approx(expected)


def test_add_events_start_end_col_rename() -> None:
    """Nit 3 (D4R round 2): explicit interval columns map to t_start/t_end."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    df = pd.DataFrame({
        "event_id": ["a"], "t": [0.3],
        "t_start_ecog": [0.25], "t_end_ecog": [0.35],
    })
    ctx.add_events("spans", df, start_col="t_start_ecog", end_col="t_end_ecog")
    win = client.get(
        "/api/v1/events/spans/window", params={"t0": 0.0, "t1": 1.0}
    ).json()
    rec = win[0]["record"]
    assert float(rec["t_start"]) == pytest.approx(0.25)
    assert float(rec["t_end"]) == pytest.approx(0.35)
    with pytest.raises(ValueError, match="start_col/end_col"):
        ctx.add_events("bad", df, start_col="nope")


def test_event_stream_style_surfaced_only_when_explicit() -> None:
    """D4R follow-up: add_events(style=…) colours must reach the frontend.

    An explicit style — even one equal to the EventStyle defaults, e.g. plain
    red — is surfaced on the stream meta; a stream registered without a style
    reports ``style: null`` so the frontend keeps its per-pin palette.
    """
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    df = pd.DataFrame({"event_id": [1], "t": [0.3]})

    ctx.add_events("ripples", df, style={"color": "#ff0000"})  # == default color
    ctx.add_events("spindles", df, style={"color": "#00aa44", "alpha": 0.5})
    ctx.add_events("unstyled", df)

    metas = {s["name"]: s for s in client.get("/api/v1/events").json()}
    assert metas["ripples"]["style"]["color"] == "#ff0000"
    assert metas["spindles"]["style"]["color"] == "#00aa44"
    assert metas["spindles"]["style"]["alpha"] == pytest.approx(0.5)
    assert metas["unstyled"]["style"] is None


def test_event_stream_style_explicitness_survives_roundtrip() -> None:
    """to_dict/from_dict preserve whether a style was explicitly given."""
    df = pd.DataFrame({"event_id": [1], "t": [0.3]})
    styled = EventStream("styled", df, style=EventStyle(color="#123456"))
    bare = EventStream("bare", df)

    styled2 = EventStream.from_dict(styled.to_dict())
    bare2 = EventStream.from_dict(bare.to_dict())
    assert styled2.explicit_style and styled2.style.color == "#123456"
    assert not bare2.explicit_style
