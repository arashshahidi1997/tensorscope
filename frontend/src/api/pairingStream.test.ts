import { describe, it, expect, beforeEach, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { applyPairUiDiff, handlePairingMessage } from "./pairingStream";
import { useSelectionStore } from "../store/selectionStore";
import { useAppStore } from "../store/appStore";
import { useLayoutStore } from "../store/layoutStore";
import type { PairUiDTO } from "./types";

beforeEach(() => {
  useSelectionStore.setState({
    timeCursor: 0,
    timeWindow: [0, 2],
    hasInitialized: false,
    spatial: { ap: 0, ml: 0, channel: null, hoveredId: null, selectedIds: [] },
    freq: { freq: 0 },
    event: { eventId: null, streamName: null },
  });
  useAppStore.setState({ pairChannels: null, activeViews: [], selectedTensor: null });
});

function freshClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

describe("handlePairingMessage", () => {
  it("invalidates state on tensor_added", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage(
      JSON.stringify({ type: "tensor_added", payload: { name: "synth" } }),
      qc,
    );
    expect(spy).toHaveBeenCalledWith({ queryKey: ["state"] });
  });

  it("invalidates state on events_added", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage(
      JSON.stringify({ type: "events_added", payload: { name: "ripples" } }),
      qc,
    );
    expect(spy).toHaveBeenCalledWith({ queryKey: ["state"] });
  });

  it("syncs selection store on selection_changed without invalidating slice", () => {
    // The store update changes safeWindow / selection in every slice
    // request body, which already changes the React Query key — no
    // explicit invalidate needed. An invalidate would force a duplicate
    // fetch including the full-session navigator slice (5+ s on long
    // iEEG). See App.tsx selectionMutation.onSuccess for the matching
    // reasoning.
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage(
      JSON.stringify({
        type: "selection_changed",
        payload: { time: 5.0, freq: 12.0, ap: 1, ml: 2, channel: null },
      }),
      qc,
    );
    expect(useSelectionStore.getState().timeCursor).toBe(5.0);
    expect(useSelectionStore.getState().freq.freq).toBe(12.0);
    expect(useSelectionStore.getState().spatial.ap).toBe(1);
    expect(useSelectionStore.getState().spatial.ml).toBe(2);
    expect(spy).not.toHaveBeenCalled();
  });

  it("re-centers timeWindow when selection_changed pushes a far-away cursor", () => {
    // Regression for issue-arash-20260508-142724-956601: agent set_selection
    // (time=120.0) must re-center the visible window so viewport-bound views
    // (timeseries, spectrogram) follow. The store-side re-centering is
    // tested here; the chart-side wiring (timeWindow prop → chart x-scale)
    // is covered by useHeatmapGestures.test.ts and the component prop type.
    //
    // GAP: The full TimeseriesSliceView / SpectrogramView render path uses
    // uPlot + canvas which don't run in jsdom; the
    // store→prop→chart.setScale wiring in TimeseriesSliceView is verified
    // by manual smoke against the live --pair server. Pixecog orchestrator
    // exercises this on every release of the pairing API.
    useSelectionStore.setState({ timeCursor: 0, timeWindow: [0, 10], hasInitialized: true });
    const qc = freshClient();
    handlePairingMessage(
      JSON.stringify({
        type: "selection_changed",
        payload: { time: 120.0, freq: 0, ap: 0, ml: 0, channel: null },
      }),
      qc,
    );
    const s = useSelectionStore.getState();
    expect(s.timeCursor).toBe(120);
    // timeWindow re-centered around 120, preserving the current width (10) → [115, 125]
    expect(s.timeWindow[0]).toBeCloseTo(115);
    expect(s.timeWindow[1]).toBeCloseTo(125);
  });

  it("ignores malformed JSON", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage("not-json", qc);
    expect(spy).not.toHaveBeenCalled();
  });

  it("ignores unknown event types", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage(
      JSON.stringify({ type: "noop", payload: {} }),
      qc,
    );
    expect(spy).not.toHaveBeenCalled();
  });

  it("applies the pair viewport on viewport_changed (friction 1)", () => {
    useSelectionStore.setState({ timeWindow: [5593, 5653], hasInitialized: true });
    handlePairingMessage(
      JSON.stringify({ type: "viewport_changed", payload: { time_range: [5481.1, 5484.1] } }),
      freshClient(),
    );
    expect(useSelectionStore.getState().timeWindow[0]).toBeCloseTo(5481.1);
    expect(useSelectionStore.getState().timeWindow[1]).toBeCloseTo(5484.1);
  });

  it("sets agent-chosen rows on channels_changed and clears on null (friction 3)", () => {
    const qc = freshClient();
    handlePairingMessage(
      JSON.stringify({ type: "channels_changed", payload: { channels: [3, 1, 7] } }),
      qc,
    );
    expect(useAppStore.getState().pairChannels).toEqual([3, 1, 7]);
    handlePairingMessage(
      JSON.stringify({ type: "channels_changed", payload: { channels: null } }),
      qc,
    );
    expect(useAppStore.getState().pairChannels).toBeNull();
  });

  it("sets active views on views_changed; null restores all-on (friction 5)", () => {
    const qc = freshClient();
    handlePairingMessage(
      JSON.stringify({ type: "views_changed", payload: { views: ["timeseries", "navigator"] } }),
      qc,
    );
    expect(useAppStore.getState().activeViews).toEqual(["timeseries", "navigator"]);
    handlePairingMessage(
      JSON.stringify({ type: "views_changed", payload: { views: null } }),
      qc,
    );
    expect(useAppStore.getState().activeViews).toEqual([]);
  });

  it("invalidates slice queries on display_changed (friction 2)", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage(
      JSON.stringify({
        type: "display_changed",
        payload: { tensor: "lfp", params: { mode: "native", offset: 120 } },
      }),
      qc,
    );
    expect(spy).toHaveBeenCalledWith({ queryKey: ["slice"] });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["slice-v2"] });
  });

  it("switches the selected tensor on active_tensor_changed (friction 6)", () => {
    useAppStore.setState({ selectedTensor: "a" });
    handlePairingMessage(
      JSON.stringify({ type: "active_tensor_changed", payload: { name: "b" } }),
      freshClient(),
    );
    expect(useAppStore.getState().selectedTensor).toBe("b");
  });
});

describe("applyPairUiDiff (poll fallback)", () => {
  const baseUi = (over: Partial<PairUiDTO> = {}): PairUiDTO => ({
    rev: 1,
    selection: { time: 0, freq: 0, ap: 0, ml: 0, channel: null },
    viewport: { time_range: null },
    active_tensor: null,
    visible_channels: null,
    active_views: null,
    display: {},
    ...over,
  });

  it("boot (prev=null): applies server viewport + controls to a fresh page", () => {
    const ui = baseUi({
      viewport: { time_range: [10, 13] },
      visible_channels: [0, 5],
      active_views: ["timeseries"],
      active_tensor: "ses10",
    });
    applyPairUiDiff(ui, null, freshClient());
    expect(useSelectionStore.getState().timeWindow).toEqual([10, 13]);
    expect(useAppStore.getState().pairChannels).toEqual([0, 5]);
    expect(useAppStore.getState().activeViews).toEqual(["timeseries"]);
    expect(useAppStore.getState().selectedTensor).toBe("ses10");
  });

  it("applies only fields whose values changed between polls", () => {
    const prev = baseUi({ viewport: { time_range: [10, 13] }, rev: 1 });
    // User panned locally to [20, 23]; the server still holds [10, 13] but
    // rev bumped for an unrelated reason — viewport must NOT be stomped.
    useSelectionStore.setState({ timeWindow: [20, 23], hasInitialized: true });
    const ui = baseUi({ viewport: { time_range: [10, 13] }, rev: 2, visible_channels: [1] });
    applyPairUiDiff(ui, prev, freshClient());
    expect(useSelectionStore.getState().timeWindow).toEqual([20, 23]);
    expect(useAppStore.getState().pairChannels).toEqual([1]);
  });

  it("invalidates slices when display params changed between polls", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    const prev = baseUi({ rev: 1 });
    const ui = baseUi({
      rev: 2,
      display: { lfp: { mode: "native", offset: 100, gain: 1, center: true } },
    });
    applyPairUiDiff(ui, prev, qc);
    expect(spy).toHaveBeenCalledWith({ queryKey: ["slice-v2"] });
  });

  it("applies agent sidebar tab + grid layout + panel routing (round 2)", () => {
    useLayoutStore.setState({ activeSidebarTab: "explore", sidebarCollapsed: true });
    useAppStore.setState({ gridLayout: "default", panelTensorOverrides: {} });
    const ui = baseUi({
      sidebar_tab: "events",
      grid_layout: "probe_lanes",
      panel_tensors: { depth_map: "npix", timeseries_npx: "npix" },
    });
    applyPairUiDiff(ui, null, freshClient());
    expect(useLayoutStore.getState().activeSidebarTab).toBe("events");
    expect(useLayoutStore.getState().sidebarCollapsed).toBe(false);
    expect(useAppStore.getState().gridLayout).toBe("probe_lanes");
    // setGridLayout seeds probe-lane defaults; the agent routing lands on top.
    expect(useAppStore.getState().panelTensorOverrides["depth_map"]).toBe("npix");
    expect(useAppStore.getState().panelTensorOverrides["timeseries_npx"]).toBe("npix");
  });

  it("ignores an unknown sidebar tab / grid layout instead of crashing", () => {
    useLayoutStore.setState({ activeSidebarTab: "explore", sidebarCollapsed: false });
    useAppStore.setState({ gridLayout: "default" });
    const ui = baseUi({ sidebar_tab: "bogus", grid_layout: "nope" });
    applyPairUiDiff(ui, null, freshClient());
    expect(useLayoutStore.getState().activeSidebarTab).toBe("explore");
    expect(useAppStore.getState().gridLayout).toBe("default");
  });
});

describe("handlePairingMessage — round-2 events", () => {
  it("tracks_changed invalidates the track + brainstate queries", () => {
    const qc = freshClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    handlePairingMessage(
      JSON.stringify({ type: "tracks_changed", payload: { name: "brainstate", kind: "categorical" } }),
      qc,
    );
    expect(spy).toHaveBeenCalledWith({ queryKey: ["tracks"] });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["brainstate-meta"] });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["brainstate-intervals"] });
  });

  it("sidebar_changed selects the tab and un-collapses the sidebar", () => {
    useLayoutStore.setState({ activeSidebarTab: "explore", sidebarCollapsed: true });
    handlePairingMessage(
      JSON.stringify({ type: "sidebar_changed", payload: { tab: "events" } }),
      freshClient(),
    );
    expect(useLayoutStore.getState().activeSidebarTab).toBe("events");
    expect(useLayoutStore.getState().sidebarCollapsed).toBe(false);
  });

  it("time_axis_changed flips the tick mode (and boot applies it)", () => {
    useAppStore.setState({ timeAxisMode: "absolute" });
    handlePairingMessage(
      JSON.stringify({ type: "time_axis_changed", payload: { mode: "event" } }),
      freshClient(),
    );
    expect(useAppStore.getState().timeAxisMode).toBe("event");
    // Unknown modes are ignored.
    handlePairingMessage(
      JSON.stringify({ type: "time_axis_changed", payload: { mode: "bogus" } }),
      freshClient(),
    );
    expect(useAppStore.getState().timeAxisMode).toBe("event");
    // Boot snapshot restores it after a reload.
    useAppStore.setState({ timeAxisMode: "absolute" });
    const bootUi: PairUiDTO = {
      rev: 1,
      selection: { time: 0, freq: 0, ap: 0, ml: 0, channel: null },
      viewport: { time_range: null },
      active_tensor: null,
      visible_channels: null,
      active_views: null,
      display: {},
      time_axis: "event",
    };
    applyPairUiDiff(bootUi, null, freshClient());
    expect(useAppStore.getState().timeAxisMode).toBe("event");
  });

  it("layout_changed applies the preset then the routing", () => {
    useAppStore.setState({ gridLayout: "default", panelTensorOverrides: {} });
    handlePairingMessage(
      JSON.stringify({
        type: "layout_changed",
        payload: { grid_layout: "probe_lanes", panel_tensors: { depth_map: "npix" } },
      }),
      freshClient(),
    );
    expect(useAppStore.getState().gridLayout).toBe("probe_lanes");
    expect(useAppStore.getState().panelTensorOverrides["depth_map"]).toBe("npix");
  });
});
