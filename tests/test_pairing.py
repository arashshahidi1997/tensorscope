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


def _adapter_grid_tensor() -> xr.DataArray:
    """The pixecog adapter contract: (time, ML, AP) float32 µV grid, bad
    channels NaN, `good` (ML, AP) bool coord, loader attrs."""
    rng = np.random.default_rng(1)
    data = rng.normal(0.0, 80.0, size=(200, 4, 4)).astype(np.float32)
    good = np.ones((4, 4), dtype=bool)
    good[2, 1] = False
    data[:, 2, 1] = np.nan  # bad channel: NaN is the display mechanism
    return xr.DataArray(
        data,
        dims=("time", "ML", "AP"),
        coords={
            "time": np.arange(200) / 1250.0,
            "ML": np.arange(4),
            "AP": np.arange(4),
            "good": (("ML", "AP"), good),
        },
        attrs={
            "fs": 1250.0, "units": "uV", "clock": "ecog",
            "subject": "sub-05", "session": "ses-14", "task": "sleep",
            "stage": "day4", "uv_per_count": 0.195, "source": "pixecog adapter",
        },
        name="ecog_grid",
    )


def _adapter_npix_tensor() -> xr.DataArray:
    """(time, channel) float32 with string channel labels + `depth` coord
    (plus the adapter's unread numeric siblings)."""
    rng = np.random.default_rng(2)
    labels = ["pyr +60 um", "pyr 0 um", "rad -120 um", "dg -400 um"]
    return xr.DataArray(
        rng.normal(0.0, 40.0, size=(200, 4)).astype(np.float32),
        dims=("time", "channel"),
        coords={
            "time": np.arange(200) / 1250.0,
            "channel": np.array(labels),
            "depth": ("channel", np.array([-60.0, 0.0, 120.0, 400.0])),
            "depth_rel_um": ("channel", np.array([60.0, 0.0, -120.0, -400.0])),
            "contact_id": ("channel", np.arange(4)),
        },
        attrs={"fs": 1250.0, "units": "uV", "clock": "ecog"},
        name="npix",
    )


def test_adapter_contract_tensors_roundtrip() -> None:
    """Friction 1 (round 2): the pixecog loader-adapter contract shapes must
    land through PairContext.add_tensor with geometry, labels, attrs and NaN
    bad channels intact — no hand-built NetCDF."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)

    ctx.add_tensor("ecog_grid", _adapter_grid_tensor())
    ctx.add_tensor("npix", _adapter_npix_tensor())

    grid_meta = client.get("/api/v1/tensors/ecog_grid").json()
    assert set(grid_meta["attrs"]) >= {"fs", "units", "clock", "subject", "uv_per_count"}
    assert grid_meta["attrs"]["units"] == "uV"
    # Grid dims → the full grid view family, not a bare table.
    assert "timeseries" in grid_meta["available_views"]
    assert "spatial_map" in grid_meta["available_views"]

    npix_meta = client.get("/api/v1/tensors/npix").json()
    # `depth` coord on (time, channel) earns the depth view.
    assert "depth_map" in npix_meta["available_views"]

    # Slicing the NaN-bad-channel grid must work end-to-end (bad channel
    # renders as a gap/masked cell, not an error).
    body = {
        "view_type": "timeseries",
        "selection": {"time": 0.05, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
        "time_range": [0.0, 0.1],
        "max_points": 10_000,
        "downsample": "none",
    }
    resp = client.post("/api/v1/tensors/ecog_grid/slice", json=body)
    assert resp.status_code == 200, resp.text

    # Native µV display on the NaN-carrying grid: the derived default offset
    # must be nan-aware (finite, positive) despite the all-NaN channel.
    from tensorscope.server.models import PairDisplayDTO, SelectionDTO, TensorSliceRequestDTO
    from tensorscope.server.state import apply_slice_request

    req = TensorSliceRequestDTO(
        view_type="timeseries",
        selection=SelectionDTO(time=0.05, freq=0.0, ap=0, ml=0),
        time_range=(0.0, 0.1),
        max_points=10_000,
        downsample="none",
    )
    out = apply_slice_request(
        _adapter_grid_tensor(),
        req,
        display=PairDisplayDTO(mode="native", offset=None, gain=1.0, center=False),
    )
    note = next(
        (str(t) for t in out.attrs["display_transforms"] if str(t).startswith("native_offset")),
        None,
    )
    assert note is not None
    offset = float(note.split("offset=")[1].split(",")[0].rstrip(")"))
    assert np.isfinite(offset) and offset > 0
    # The bad channel stays NaN through the display transform.
    assert np.isnan(np.asarray(out.sel(ML=2, AP=1).values, dtype=float)).all()


def test_pair_ui_reports_slice_fidelity() -> None:
    """Friction 6 (round 2): read_ui must report what the last time-windowed
    slice actually served — effective fs, decimation vs native, units."""
    da = _adapter_grid_tensor()  # fs=1250 attr, units=uV, 200 samples
    client = TestClient(create_app(da, tensor_name="ecog_grid", pair_mode=True))

    def slice_with(max_points: int, downsample: str) -> None:
        body = {
            "view_type": "timeseries",
            "selection": {"time": 0.05, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
            "time_range": [0.0, 0.16],  # 200 samples @ 1250 Hz
            "max_points": max_points,
            "downsample": downsample,
        }
        resp = client.post("/api/v1/tensors/ecog_grid/slice", json=body)
        assert resp.status_code == 200, resp.text

    # Full-rate serve → decimation ≈ 1.
    slice_with(10_000, "none")
    fid = client.get("/api/v1/pair/ui").json()["fidelity"]["ecog_grid"]
    assert fid["view_type"] == "timeseries"
    assert fid["units"] == "uV"
    assert fid["native_fs"] == pytest.approx(1250.0)
    assert fid["effective_fs"] == pytest.approx(1250.0, rel=0.02)
    assert fid["decimation"] == pytest.approx(1.0, rel=0.02)
    # Pair mode + units="uV" ⇒ the native display is the DEFAULT (round 3 #7).
    assert fid["display_mode"] == "native"

    # Budget-capped serve → decimation reported > 1 (coarse display is
    # VISIBLE in the read-back, not merely plausible on screen).
    slice_with(40, "minmax")
    fid = client.get("/api/v1/pair/ui").json()["fidelity"]["ecog_grid"]
    assert fid["n_time"] <= 40
    assert fid["decimation"] is not None and fid["decimation"] > 2.0
    assert fid["downsample"] == "minmax"


def test_add_track_and_sidebar_controls() -> None:
    """Friction 2 (round 2): runtime track injection (hypnogram from the
    agent) + agent-driven sidebar tab (event table on screen)."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)

    codes = xr.DataArray(
        np.array([0, 0, 1, 1, 2, 2, 1, 0], dtype=np.int64),
        dims=("time",),
        coords={"time": np.arange(8, dtype=float)},
        attrs={"state_names": "WAKE,NREM,REM", "track_kind": "categorical"},
        name="brainstate",
    )
    meta = ctx.add_track("brainstate", codes)
    assert meta["kind"] == "categorical"
    assert meta["state_names"] == ["WAKE", "NREM", "REM"]

    # Listed as a track AND powering the back-compat brainstate API.
    tracks = client.get("/api/v1/tracks").json()
    assert any(t["name"] == "brainstate" for t in tracks)
    bs_meta = client.get("/api/v1/brainstates").json()
    assert bs_meta["available"] is True

    # Scalar track rides the same door.
    speed = xr.DataArray(
        np.linspace(0, 1, 8, dtype=np.float64),
        dims=("time",),
        coords={"time": np.arange(8, dtype=float)},
        attrs={"track_kind": "scalar", "units": "cm/s"},
        name="speed",
    )
    assert ctx.add_track("speed", speed)["kind"] == "scalar"

    # Validation: a categorical track without state_names is a 400.
    bad = codes.copy()
    bad.attrs = {"track_kind": "categorical"}
    resp = client.post(
        "/api/v1/tracks",
        json={"name": "bad", "payload": dataarray_to_payload(bad)},
    )
    assert resp.status_code == 400

    # Sidebar: agent points the user at the event table.
    ui = ctx.set_sidebar("events")
    assert ui["sidebar_tab"] == "events"
    assert client.get("/api/v1/pair/ui").json()["sidebar_tab"] == "events"
    # Unknown tab → 422 (Literal-validated).
    assert client.put("/api/v1/pair/sidebar", json={"tab": "nope"}).status_code == 422


def test_event_step_attribute_and_state_filter() -> None:
    """Friction 3 (round 2): next/prev_event honour a pandas-query `where`
    and a brainstate `state` filter, with n_matching reported."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)

    df = pd.DataFrame({
        "event_id": ["a", "b", "c", "d"],
        "t": [0.10, 0.30, 0.50, 0.70],
        "dg_over_ca1": [1.0, 3.0, 1.5, 0.5],
        "above_h": [True, True, False, True],
    })
    ctx.add_events("ripples", df)

    # where: attribute expression — only a (0.10) and d (0.70) match.
    r = ctx.next_event("ripples", where="dg_over_ca1 < 2 & above_h")
    assert r["stepped"] is True and r["event_id"] == "a"
    assert r["n_events"] == 4 and r["n_matching"] == 2
    r = ctx.next_event("ripples", where="dg_over_ca1 < 2 & above_h")
    assert r["event_id"] == "d"
    # Past the last match: stepped=False unless wrap.
    r = ctx.next_event("ripples", where="dg_over_ca1 < 2 & above_h")
    assert r["stepped"] is False and r["n_matching"] == 2
    r = ctx.next_event("ripples", where="dg_over_ca1 < 2 & above_h", wrap=True)
    assert r["stepped"] is True and r["event_id"] == "a"

    # Bad expression → 400 naming the problem, state untouched.
    resp = client.post(
        "/api/v1/pair/event_step",
        json={"stream": "ripples", "where": "no_such_col > 1"},
    )
    assert resp.status_code == 400

    # state filter needs a brainstate track...
    resp = client.post(
        "/api/v1/pair/event_step",
        json={"stream": "ripples", "state": "NREM"},
    )
    assert resp.status_code == 400

    # ...and with one registered keeps only events inside that state.
    codes = xr.DataArray(
        np.array([0, 0, 1, 1, 0, 0, 0, 0], dtype=np.int64),  # NREM = [0.2, 0.4)
        dims=("time",),
        coords={"time": np.arange(8) / 10.0},
        attrs={"state_names": "WAKE,NREM", "track_kind": "categorical"},
        name="brainstate",
    )
    ctx.add_track("brainstate", codes)
    ctx.set_window(0.2)  # recenter far left so next starts from early cursor
    client.put("/api/v1/selection", json={"time": 0.0, "freq": 0.0, "ap": 0, "ml": 0})
    r = ctx.next_event("ripples", state="NREM")
    assert r["stepped"] is True and r["event_id"] == "b"  # t=0.30 in NREM
    assert r["n_matching"] == 1 and r["state"] == "NREM"
    # Combined where+state that excludes everything.
    r = ctx.next_event("ripples", where="dg_over_ca1 < 2", state="NREM", wrap=True)
    assert r["stepped"] is False and r["n_matching"] == 0


def test_pair_screenshot(tmp_path) -> None:
    """Friction 5 (round 2): ctx.screenshot writes a PNG via headless chromium."""
    from tensorscope.pairing.client import _find_chromium

    ctx = PairContext(client=TestClient(create_app(_channel_tensor(), pair_mode=True)))
    # Needs a target: no url anywhere → a clear ValueError, not a crash.
    with pytest.raises(ValueError, match="ui_url"):
        ctx.screenshot(str(tmp_path / "x.png"))

    if _find_chromium() is None:
        pytest.skip("no chromium available on this host")
    out = ctx.screenshot(
        str(tmp_path / "shot.png"),
        url="data:text/html,<h1>tensorscope pair</h1>",
        wait_ms=1200,
        width=480,
        height=320,
    )
    p = tmp_path / "shot.png"
    assert p.is_file() and p.stat().st_size > 500
    assert out["bytes"] == p.stat().st_size


def test_pair_layout_control() -> None:
    """Friction 4 (round 2): agent sets the grid preset + per-slot tensor
    routing (probe_lanes multi-probe layout)."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    ctx.add_tensor("npix", _adapter_npix_tensor())

    ui = ctx.set_layout(
        grid_layout="probe_lanes",
        panel_tensors={"timeseries": "signal", "depth_map": "npix", "timeseries_npx": "npix"},
    )
    assert ui["grid_layout"] == "probe_lanes"
    assert ui["panel_tensors"]["depth_map"] == "npix"

    # Routing survives in the snapshot; {} clears it, None leaves it alone.
    ui = ctx.set_layout(grid_layout=None, panel_tensors=None)
    assert ui["panel_tensors"]["timeseries"] == "signal"
    ui = ctx.set_layout(panel_tensors={})
    assert ui["panel_tensors"] == {}
    assert ui["grid_layout"] == "probe_lanes"

    # Unknown tensor → 400 naming the slot; unknown preset → 422.
    resp = client.put(
        "/api/v1/pair/layout",
        json={"panel_tensors": {"depth_map": "nope"}},
    )
    assert resp.status_code == 400
    assert "depth_map" in resp.json()["message"]
    resp = client.put("/api/v1/pair/layout", json={"grid_layout": "bogus"})
    assert resp.status_code == 422


def test_pair_mode_defaults_uv_tensors_to_native_display() -> None:
    """Round 3 #7: in pair mode a units='uV' tensor renders native by default;
    an explicit set_display still wins; non-voltage tensors stay z-scored."""
    da = _channel_tensor()  # units="uV"
    client = TestClient(create_app(da, tensor_name="lfp", pair_mode=True))
    ctx = PairContext(client=client)

    body = {
        "view_type": "timeseries",
        "selection": {"time": 0.05, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
        "time_range": [0.0, 0.5],
        "max_points": 10_000,
        "downsample": "none",
    }
    resp = client.post("/api/v1/tensors/lfp/slice", json=body)
    assert resp.status_code == 200
    notes = resp.json()["meta"]["display_transforms"]
    assert any(str(t).startswith("native_offset") for t in notes)

    # Explicit zscore wins over the implicit default.
    ctx.set_display("lfp", mode="zscore")
    notes = client.post("/api/v1/tensors/lfp/slice", json=body).json()["meta"]["display_transforms"]
    assert any(str(t).startswith("zscore_offset") for t in notes)

    # Unlabelled tensor (no units attr) keeps the legacy z-score default.
    bare = da.copy()
    bare.attrs = {}
    ctx.add_tensor("bare", bare)
    notes = client.post("/api/v1/tensors/bare/slice", json=body).json()["meta"]["display_transforms"]
    assert any(str(t).startswith("zscore_offset") for t in notes)

    # Outside pair mode the default is untouched even for uV tensors.
    solo = TestClient(create_app(_channel_tensor(), tensor_name="lfp", pair_mode=False))
    notes = solo.post("/api/v1/tensors/lfp/slice", json=body).json()["meta"]["display_transforms"]
    assert any(str(t).startswith("zscore_offset") for t in notes)


def test_event_step_returns_record_and_ui_available_views() -> None:
    """Round 3 #5 read-backs: the stepped event's full row + the active
    tensor's available view ids in /pair/ui."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    df = pd.DataFrame({
        "event_id": ["a"], "t": [0.3], "dg_over_ca1": [0.8], "phase": [-60.0],
    })
    ctx.add_events("ripples", df)

    r = ctx.next_event("ripples")
    assert r["stepped"] is True
    assert r["record"]["dg_over_ca1"] == pytest.approx(0.8)
    assert r["record"]["phase"] == pytest.approx(-60.0)

    ui = ctx.read_ui()
    # (time, channel) tensor: timeseries yes, spatial_map no — the agent can
    # see inapplicability instead of silently listing the view as active.
    assert "timeseries" in ui["available_views"]
    assert "spatial_map" not in ui["available_views"]


def test_add_track_accepts_list_state_names() -> None:
    """D4R round-3 retest #2: a LIST state_names attr must not stringify
    into "['other'" garbage labels."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    codes = xr.DataArray(
        np.array([0, 1, 1, 2, 0], dtype=np.int64),
        dims=("time",),
        coords={"time": np.arange(5, dtype=float)},
        attrs={"state_names": ["other", "NREM", "REM"], "track_kind": "categorical"},
        name="brainstate",
    )
    meta = ctx.add_track("brainstate", codes)
    assert meta["state_names"] == ["other", "NREM", "REM"]
    # And state-filtered stepping resolves the label.
    df = pd.DataFrame({"event_id": ["a"], "t": [1.5]})
    ctx.add_events("ripples", df)
    client.put("/api/v1/selection", json={"time": 0.0, "freq": 0.0, "ap": 0, "ml": 0})
    r = ctx.next_event("ripples", state="NREM")
    assert r["stepped"] is True


def test_time_offset_shifts_slice_window() -> None:
    """Round 4 #1: a per-tensor view-time offset reads the tensor at the
    shared-axis window shifted into its own clock, returning shifted-back
    time coords — event-aligned day lanes."""
    rng = np.random.default_rng(3)
    # "ses-14"-style tensor living at absolute 100–101 s.
    late = xr.DataArray(
        rng.normal(0.0, 10.0, size=(1000, 2)).astype(np.float32),
        dims=("time", "channel"),
        coords={"time": 100.0 + np.arange(1000) / 1000.0, "channel": np.arange(2)},
        name="late",
    )
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    ctx.add_tensor("late", late)

    body = {
        "view_type": "timeseries",
        "selection": {"time": 0.25, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
        "time_range": [0.2, 0.4],
        "max_points": 10_000,
        "downsample": "none",
    }
    # Without an offset the shared-axis window misses the tensor entirely.
    assert client.post("/api/v1/tensors/late/slice", json=body).status_code == 400

    ui = ctx.set_time_offset("late", 100.0)
    assert ui["time_offsets"]["late"] == pytest.approx(100.0)
    resp = client.post("/api/v1/tensors/late/slice", json=body)
    assert resp.status_code == 200, resp.text
    times = [
        c for c in resp.json()["meta"]["coords"] if c["name"] == "time"
    ][0]
    # Returned time coords live on the SHARED axis (0.2–0.4), not 100.2–100.4.
    assert times["min"] == pytest.approx(0.2, abs=1e-3)
    assert times["max"] == pytest.approx(0.4, abs=1e-3)

    # Clearing restores the original behaviour (and the cache key separates).
    ctx.set_time_offset("late", 0.0)
    assert client.post("/api/v1/tensors/late/slice", json=body).status_code == 400
    assert "late" not in ctx.read_ui()["time_offsets"]

    # Unknown tensor → 404.
    assert client.put(
        "/api/v1/pair/time_offset/nope", json={"offset_s": 1.0}
    ).status_code == 404


def test_channel_scale_excludes_dead_channels_from_offset_default() -> None:
    """Round 5 #5: dead (all-NaN) channels must not drag the native display's
    default offset down via a 1.0 placeholder scale."""
    from tensorscope.server.state import compute_channel_scale, native_offset

    rng = np.random.default_rng(4)
    data = rng.normal(0.0, 100.0, size=(2000, 8)).astype(np.float32)
    data[:, :4] = np.nan  # half the channels dead
    da = xr.DataArray(
        data,
        dims=("time", "channel"),
        coords={"time": np.arange(2000) / 250.0, "channel": np.arange(8)},
    )
    center, scale = compute_channel_scale(da)
    assert np.isnan(np.asarray(scale.values)[:4]).all()
    good_scales = np.asarray(scale.values)[4:]
    assert np.isfinite(good_scales).all() and (good_scales > 50).all()

    # The derived default offset reflects the GOOD channels' scale (≈2×),
    # not a median halved by the dead channels' placeholder 1.0s.
    _, used = native_offset(da, offset=None, gain=1.0, scale_hint=scale)
    assert used == pytest.approx(2.0 * float(np.nanmedian(good_scales)), rel=1e-6)
    assert used > 100  # the old placeholder bias gave ~2×median(…,1,1,1,1,…)


def test_pair_band_and_row_weights() -> None:
    """Round 5 (b)+(c): band overlay + per-row height weights via the pair API."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)

    ui = ctx.set_band(120.0, 250.0)
    assert ui["band"] == [120.0, 250.0]
    ui = ctx.set_band()  # no args = off
    assert ui["band"] is None
    # Half-specified or inverted bands are 422s.
    assert client.put("/api/v1/pair/band", json={"lo_hz": 5.0}).status_code == 422
    assert client.put(
        "/api/v1/pair/band", json={"lo_hz": 10.0, "hi_hz": 4.0}
    ).status_code == 422

    ui = ctx.set_layout(row_weights={"cortex": 1.0, "hippocampus": 3.0})
    assert ui["row_weights"] == {"cortex": 1.0, "hippocampus": 3.0}
    ui = ctx.set_layout(row_weights={})  # reset to equal heights
    assert ui["row_weights"] == {}


def test_display_offset_attr_overrides_native_default() -> None:
    """Round 5 #5: attrs['display_offset'] pins the native stacking offset —
    the adapter knows review-window amplitudes better than the recording-wide
    robust scale on slow-wave-dominated ECoG."""
    from tensorscope.server.models import PairDisplayDTO, SelectionDTO, TensorSliceRequestDTO
    from tensorscope.server.state import apply_slice_request

    da = _channel_tensor()
    da.attrs["display_offset"] = 250.0
    req = TensorSliceRequestDTO(
        view_type="timeseries",
        selection=SelectionDTO(time=0.0, freq=0.0, ap=0, ml=0),
        time_range=(0.0, 0.5),
        max_points=10_000,
        downsample="none",
    )
    out = apply_slice_request(
        da, req, display=PairDisplayDTO(mode="native", offset=None, gain=1.0, center=False)
    )
    note = next(str(t) for t in out.attrs["display_transforms"] if str(t).startswith("native_offset"))
    assert float(note.split("offset=")[1].split(",")[0].rstrip(")")) == pytest.approx(250.0)
    # An explicit request offset still wins over the attr.
    out = apply_slice_request(
        da, req, display=PairDisplayDTO(mode="native", offset=90.0, gain=1.0, center=False)
    )
    note = next(str(t) for t in out.attrs["display_transforms"] if str(t).startswith("native_offset"))
    assert float(note.split("offset=")[1].split(",")[0].rstrip(")")) == pytest.approx(90.0)


def test_persistent_event_filter_and_average_range_check() -> None:
    """Round-5 retest #1: event_average honours the persistent filter and
    refuses a wrong-day stream loudly; event_step defaults to the filter."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    df = pd.DataFrame({
        "event_id": ["a", "b", "c", "d"],
        "t": [0.2, 0.4, 0.6, 0.8],
        "big": [True, False, True, False],
    })
    ctx.add_events("ripples", df)

    ui = ctx.set_event_filter(where="big")
    assert ui["event_filter"] == {"where": "big", "state": None}

    # event_step defaults to the persistent filter (2 of 4 match).
    r = ctx.next_event("ripples")
    assert r["n_matching"] == 2 and r["where"] == "big"

    # event_average walks the SAME subset: provenance reports 2 events used.
    body = {
        "view_type": "event_average",
        "selection": {"time": 0.0, "freq": 0.0, "ap": 0, "ml": 0, "channel": None},
        "event_average_params": {
            "event_stream_name": "ripples",
            "lag_window": [-0.05, 0.05],
        },
    }
    resp = client.post("/api/v1/tensors/signal/slice", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["meta"]["event_average"]["n_events_used"] == 2

    # Clearing restores the full stream.
    ctx.set_event_filter()
    resp = client.post("/api/v1/tensors/signal/slice", json=body)
    assert resp.json()["meta"]["event_average"]["n_events_used"] == 4

    # Wrong-day stream: every event outside the tensor's range → loud 400.
    far = pd.DataFrame({"event_id": ["x"], "t": [5000.0]})
    ctx.add_events("other day", far)
    body["event_average_params"]["event_stream_name"] = "other day"
    resp = client.post("/api/v1/tensors/signal/slice", json=body)
    assert resp.status_code == 400
    assert "outside this tensor's time range" in resp.json()["message"]


def test_time_axis_control() -> None:
    """Round-5 follow-up: event-relative x ticks via the pair API."""
    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    ctx = PairContext(client=client)
    ui = ctx.set_time_axis("event")
    assert ui["time_axis"] == "event"
    assert ctx.read_ui()["time_axis"] == "event"
    ui = ctx.set_time_axis("absolute")
    assert ui["time_axis"] == "absolute"
    assert client.put("/api/v1/pair/time_axis", json={"mode": "bogus"}).status_code == 422


def test_pair_ui_long_poll() -> None:
    """Latency round: GET /pair/ui?wait_rev=N holds until a change (or the
    timeout), so agent actions reach the browser in one round-trip instead of
    a fixed 2 s poll (the dominant tensor-switch latency)."""
    import threading
    import time as _time

    client = TestClient(create_app(_channel_tensor(), pair_mode=True))
    # Bump the counter past zero so "stale wait_rev" is testable (a fresh
    # app has rev 0, and wait_rev=0 would legitimately hold).
    client.put("/api/v1/pair/channels", json={"channels": [0, 1]})
    rev0 = client.get("/api/v1/pair/ui").json()["rev"]
    assert rev0 >= 1

    # Already-stale wait_rev returns immediately with the newer snapshot.
    t0 = _time.monotonic()
    ui = client.get(f"/api/v1/pair/ui?wait_rev={rev0 - 1}").json()
    assert ui["rev"] == rev0
    assert _time.monotonic() - t0 < 1.0

    # No change: the hold lasts ~timeout_s, then returns the same rev.
    t0 = _time.monotonic()
    ui = client.get(f"/api/v1/pair/ui?wait_rev={rev0}&timeout_s=0.3").json()
    elapsed = _time.monotonic() - t0
    assert ui["rev"] == rev0
    assert 0.2 < elapsed < 2.0

    # A publish while held wakes the waiter well before the timeout.
    result: dict = {}

    def held() -> None:
        t = _time.monotonic()
        r = client.get(f"/api/v1/pair/ui?wait_rev={rev0}&timeout_s=10")
        result["elapsed"] = _time.monotonic() - t
        result["rev"] = r.json()["rev"]

    th = threading.Thread(target=held)
    th.start()
    _time.sleep(0.25)  # let the hold register
    client.put("/api/v1/pair/views", json={"views": ["timeseries"]})
    th.join(timeout=10)
    assert not th.is_alive()
    assert result["rev"] > rev0
    assert result["elapsed"] < 5.0  # woke on the publish, not the 10 s timeout
