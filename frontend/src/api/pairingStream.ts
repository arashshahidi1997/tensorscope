/**
 * SSE consumer + poll fallback for the agent-pairing API.
 *
 * Subscribes to `/api/v1/stream` and reflects external state mutations
 * (agent injections + selection/viewport/UI-control updates) into the local
 * Zustand stores and React Query cache so the browser updates without a
 * reload. Because proxy chains (vite proxy → port-forward gateways) can
 * buffer SSE into uselessness, a cheap poll of `GET /api/v1/pair/ui` (a
 * monotonic `rev` counter + small JSON snapshot) backs it up — the first
 * poll also applies the server viewport/controls to a freshly opened page.
 *
 * The browser pushes local pans/zooms and tensor switches BACK to the
 * server (debounced), so an agent's `read_ui()` sees what the user actually
 * sees. Echo loops are avoided by remembering the last server-side values.
 *
 * See `docs/log/idea/idea-arash-20260507-160104-478773.md` and
 * `docs/log/issue/issue-arash-20261201-212903-584060.md` (frictions 1/6).
 */
import { useEffect } from "react";
import type { QueryClient } from "@tanstack/react-query";
import { useSelectionStore } from "../store/selectionStore";
import { useAppStore } from "../store/appStore";
import { useEventStreamsStore } from "../store/eventStreamsStore";
import { useLayoutStore } from "../store/layoutStore";
import type { PairUiDTO, SelectionDTO } from "./types";

type ViewportPayload = {
  time_range: [number, number] | null;
};

type StreamMessage =
  | { type: "tensor_added"; payload: Record<string, unknown> }
  | { type: "events_added"; payload: Record<string, unknown> }
  | { type: "selection_changed"; payload: SelectionDTO }
  | { type: "viewport_changed"; payload: ViewportPayload }
  | { type: "channels_changed"; payload: { channels: number[] | null } }
  | { type: "views_changed"; payload: { views: string[] | null } }
  | { type: "event_streams_changed"; payload: { streams: string[] | null } }
  | { type: "display_changed"; payload: { tensor: string; params: Record<string, unknown> } }
  | { type: "active_tensor_changed"; payload: { name: string } }
  | { type: "tracks_changed"; payload: { name: string; kind: string } }
  | { type: "sidebar_changed"; payload: { tab: string } }
  | {
      type: "layout_changed";
      payload: {
        grid_layout: string | null;
        panel_tensors: Record<string, string>;
        row_weights?: Record<string, number>;
      };
    }
  | { type: "band_changed"; payload: { band: [number, number] | null } }
  | { type: "event_filter_changed"; payload: { filter: Record<string, string | null> | null } }
  | { type: "time_axis_changed"; payload: { mode: string } }
  | { type: "time_offset_changed"; payload: { tensor: string; offset_s: number } };

export interface PairingStreamOptions {
  /** Override constructor — useful for tests. Defaults to global EventSource. */
  eventSourceCtor?: typeof EventSource;
  /** Override URL — defaults to `/api/v1/stream`. */
  url?: string;
  /** Poll interval for the /pair/ui rev fallback (ms); 0 disables. */
  pollIntervalMs?: number;
  /** Override fetch — useful for tests. Defaults to global fetch. */
  fetchFn?: typeof fetch;
}

/* Last values RECEIVED from the server — used to suppress write-back echoes
 * (applying a server viewport must not immediately PUT it back). Module
 * scope: shared by the SSE handler and the poll/write-back effect. */
let lastServerRange: [number, number] | null = null;
let lastServerTensor: string | null = null;

const rangesEqual = (
  a: [number, number] | null,
  b: [number, number] | null,
  eps = 1e-6,
): boolean =>
  a !== null && b !== null && Math.abs(a[0] - b[0]) < eps && Math.abs(a[1] - b[1]) < eps;

function applyServerViewport(range: [number, number]): void {
  lastServerRange = [range[0], range[1]];
  const current = useSelectionStore.getState().timeWindow;
  if (!rangesEqual(current, lastServerRange)) {
    useSelectionStore.getState().setTimeWindow([range[0], range[1]]);
  }
}

function applyServerActiveTensor(name: string): void {
  lastServerTensor = name;
  const app = useAppStore.getState();
  if (app.selectedTensor !== name) {
    app.setSelectedTensor(name);
  }
}

function invalidateSlices(queryClient: QueryClient): void {
  queryClient.invalidateQueries({ queryKey: ["slice"] });
  queryClient.invalidateQueries({ queryKey: ["slice-v2"] });
}

export function usePairingStream(
  queryClient: QueryClient,
  options: PairingStreamOptions = {},
): void {
  useEffect(() => {
    const Ctor = options.eventSourceCtor ?? (typeof EventSource !== "undefined" ? EventSource : null);
    if (!Ctor) return;
    const url = options.url ?? "/api/v1/stream";
    const es = new Ctor(url);
    es.onmessage = (ev) => handlePairingMessage(ev.data, queryClient);
    es.onerror = () => {
      // Browser EventSource auto-reconnects; the /pair/ui poll below covers
      // chains where SSE never gets through at all.
    };
    return () => {
      es.close();
    };
  }, [queryClient, options.eventSourceCtor, options.url]);

  // LONG-POLL sync + boot: GET /pair/ui carries a monotonic rev counter, and
  // with ?wait_rev=<last seen> the server HOLDS the request until something
  // changes (or ~25 s pass), so an agent action lands within one round-trip
  // even where proxies buffer SSE — the fixed 2 s poll was the dominant
  // tensor-switch latency (D4R: 2.2–2.6 s, target < 300 ms). The FIRST
  // response applies the server's viewport / UI controls (a fresh page
  // honours what the agent framed); later responses apply only fields whose
  // VALUES changed, so a user's local pan is never stomped.
  useEffect(() => {
    const errorBackoffMs = options.pollIntervalMs ?? 2000;
    if (errorBackoffMs <= 0) return;
    const doFetch = options.fetchFn ?? (typeof fetch !== "undefined" ? fetch : null);
    if (!doFetch) return;
    let prev: PairUiDTO | null = null;
    let stopped = false;

    const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));
    let consecutiveErrors = 0;
    const loop = async () => {
      while (!stopped) {
        try {
          const url =
            prev === null
              ? "/api/v1/pair/ui"
              : `/api/v1/pair/ui?wait_rev=${prev.rev}&timeout_s=25`;
          // priority "high": during a switch burst the browser queues many
          // slice fetches on the same 6-connection HTTP/1.1 budget — the
          // re-armed long-poll must jump that queue or the burst's later
          // legs wait behind megabyte slices (D4R: one direction 1.7 s).
          const resp = await doFetch(url, {
            headers: { Accept: "application/json" },
            ...( { priority: "high" } as RequestInit ),
          });
          if (!resp.ok) throw new Error(`pair/ui ${resp.status}`);
          const ui = (await resp.json()) as PairUiDTO;
          if (stopped) return;
          consecutiveErrors = 0;
          const changed = prev === null || ui.rev !== prev.rev;
          if (changed) {
            // Apply failures must NOT trigger the fetch backoff: one throwing
            // store update would otherwise stall the whole sync loop for 2 s
            // per cycle. Advance `prev` regardless so the next poll holds.
            try {
              applyPairUiDiff(ui, prev, queryClient);
            } catch (err) {
              console.warn("pair/ui apply failed", err);
            }
            prev = ui;
            // Re-arm IMMEDIATELY after a change: a stale wait_rev returns at
            // once, so a multi-call agent burst drains in back-to-back
            // round-trips instead of one per breather.
            continue;
          }
          // Timeout return (rev unchanged) or an old build ignoring
          // wait_rev: small breather so the tab can't hot-loop.
          await sleep(100);
        } catch {
          // Server away / proxy hiccup — quick first retry (transient drops
          // are common mid-burst), then the configured backoff.
          consecutiveErrors += 1;
          await sleep(consecutiveErrors === 1 ? 250 : errorBackoffMs);
        }
      }
    };

    void loop();
    return () => {
      stopped = true;
    };
  }, [queryClient, options.pollIntervalMs, options.fetchFn]);

  // Write-back: push the user's local window pans/zooms and tensor switches
  // to the server (debounced) so `read_ui()` reflects what the user sees.
  useEffect(() => {
    const doFetch = options.fetchFn ?? (typeof fetch !== "undefined" ? fetch : null);
    if (!doFetch) return;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const unsubWindow = useSelectionStore.subscribe((s, prevState) => {
      if (!s.hasInitialized || s.timeWindow === prevState.timeWindow) return;
      if (rangesEqual(s.timeWindow, lastServerRange)) return; // server echo
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        // Re-read at fire time: a server push (e.g. the viewport leg of a
        // follow_with_window_s) may have superseded the window captured when
        // this debounce was scheduled — pushing the stale capture would
        // overwrite the agent's framing on the server.
        const w = useSelectionStore.getState().timeWindow;
        if (rangesEqual(w, lastServerRange)) return;
        lastServerRange = [w[0], w[1]];
        void doFetch("/api/v1/viewport", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ t_lo: w[0], t_hi: w[1] }),
        }).catch(() => undefined);
      }, 400);
    });

    const unsubTensor = useAppStore.subscribe((s, prevState) => {
      if (s.selectedTensor === prevState.selectedTensor) return;
      const name = s.selectedTensor;
      if (!name || name === lastServerTensor) return; // boot/server-applied
      lastServerTensor = name;
      void doFetch("/api/v1/pair/active_tensor", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      }).catch(() => undefined);
    });

    return () => {
      if (timer !== null) clearTimeout(timer);
      unsubWindow();
      unsubTensor();
    };
  }, [options.fetchFn]);
}

const SIDEBAR_TABS = ["explore", "graph", "tensors", "events", "pipeline"] as const;

/** Apply an agent-chosen sidebar tab: select it and un-collapse the sidebar
 *  so the panel (e.g. the event table) is actually on screen. */
function applyServerSidebarTab(tab: string): void {
  if (!(SIDEBAR_TABS as readonly string[]).includes(tab)) return;
  // Direct setState, not setActiveSidebarTab: the store action TOGGLES the
  // collapse when the tab is already active, which would flap on a repeated
  // (idempotent) server application. The agent's intent is always "this tab,
  // visible".
  useLayoutStore.setState({
    activeSidebarTab: tab as (typeof SIDEBAR_TABS)[number],
    sidebarCollapsed: false,
    activePreset: null,
  });
}

const GRID_LAYOUT_IDS = ["default", "signal_space", "spectral", "events", "probe_lanes"] as const;

/** Apply an agent-chosen grid preset + per-slot tensor routing (friction 4).
 *  setGridLayout resets the overrides, so the routing is applied after it. */
function applyServerLayout(
  gridLayout: string | null | undefined,
  panelTensors: Record<string, string> | null | undefined,
  rowWeights?: Record<string, number> | null,
): void {
  const app = useAppStore.getState();
  if (
    gridLayout &&
    (GRID_LAYOUT_IDS as readonly string[]).includes(gridLayout) &&
    app.gridLayout !== gridLayout
  ) {
    app.setGridLayout(gridLayout as (typeof GRID_LAYOUT_IDS)[number]);
  }
  if (panelTensors) {
    // REPLACE the override map wholesale: setGridLayout seeds probe-lane
    // defaults (e.g. "neuropixels") that don't exist in agent-fed sessions
    // and left unrouted slots erroring (D4R round 4 #2). The agent's map is
    // the whole routing; unrouted slots fall back to the active tensor.
    useAppStore.setState({ panelTensorOverrides: { ...panelTensors } });
  }
  if (rowWeights) {
    useAppStore.setState({ laneWeights: { ...rowWeights } });
  }
}

/** Apply the agent's x-tick mode (validated; unknown values ignored). */
function applyServerTimeAxis(mode: string | undefined): void {
  if (mode === "absolute" || mode === "event") {
    useAppStore.setState({ timeAxisMode: mode });
  }
}

/** Apply the agent's band overlay: [lo, hi] → custom band on; null → off. */
function applyServerBand(band: [number, number] | null | undefined): void {
  const app = useAppStore.getState();
  if (
    Array.isArray(band) && band.length === 2 &&
    Number.isFinite(band[0]) && Number.isFinite(band[1])
  ) {
    app.setBandCustom(band[0], band[1]);
    app.setBandPreset("custom");
  } else if (band === null) {
    app.setBandPreset("off");
  }
}

/**
 * Apply a /pair/ui snapshot, diffed against the previously applied one.
 * `prev === null` is the boot application: viewport + UI controls are taken
 * from the server wholesale (selection is left to the ["state"] bootstrap).
 * Exported for unit testing.
 */
export function applyPairUiDiff(
  ui: PairUiDTO,
  prev: PairUiDTO | null,
  queryClient: QueryClient,
): void {
  const changed = (field: keyof PairUiDTO): boolean =>
    prev === null || JSON.stringify(ui[field]) !== JSON.stringify(prev[field]);

  if (changed("viewport")) {
    const range = ui.viewport?.time_range;
    if (Array.isArray(range) && range.length === 2 &&
        Number.isFinite(range[0]) && Number.isFinite(range[1])) {
      applyServerViewport([range[0], range[1]]);
    }
  }
  if (prev !== null && changed("selection") && ui.selection) {
    // Keep the live window: viewport diffs are handled above; a selection
    // echo must not re-center and stomp a pan (same rule as App.tsx
    // selectionMutation.onSuccess).
    useSelectionStore.getState().initFromDTO(
      ui.selection,
      useSelectionStore.getState().timeWindow,
    );
  }
  // Tensor first: setSelectedTensor intentionally resets activeViews, so the
  // view/channel controls must be applied after it.
  if (changed("active_tensor") && ui.active_tensor) {
    applyServerActiveTensor(ui.active_tensor);
  }
  // Layout before channels/views: setGridLayout resets activeViews and the
  // per-slot routing, so the later fields must land on top of it.
  if (changed("grid_layout") || changed("panel_tensors") || changed("row_weights")) {
    applyServerLayout(ui.grid_layout, ui.panel_tensors, ui.row_weights);
  }
  if (changed("time_axis") && ui.time_axis) {
    applyServerTimeAxis(ui.time_axis);
  }
  if (changed("band") && (prev !== null || ui.band)) {
    // Boot too (prev === null): a page reload after set_band must restore the
    // overlay. A null band on boot is left alone so a user's own preset
    // isn't stomped when the agent never touched the band.
    applyServerBand(ui.band ?? null);
  }
  if (changed("visible_channels")) {
    useAppStore.getState().setPairChannels(ui.visible_channels ?? null);
  }
  if (changed("active_views")) {
    useAppStore.getState().setActiveViews(ui.active_views ?? []);
  }
  if (changed("event_streams") && ui.event_streams) {
    // null = agent released control → keep the user's own pin set.
    useEventStreamsStore.getState().setPinnedStreams(ui.event_streams);
  }
  if (prev !== null && changed("display")) {
    invalidateSlices(queryClient);
  }
  if (changed("sidebar_tab") && ui.sidebar_tab) {
    applyServerSidebarTab(ui.sidebar_tab);
  }
  if (prev !== null && (changed("time_offsets") || changed("event_filter"))) {
    invalidateSlices(queryClient);
  }
  if (prev !== null && ui.rev !== prev.rev) {
    // Something else may have changed too (tensor/event injections bump the
    // same counter); refreshing ["state"] is cheap and keeps lists current.
    queryClient.invalidateQueries({ queryKey: ["state"] });
  }
}

/** Exported for unit testing. */
export function handlePairingMessage(raw: string, queryClient: QueryClient): void {
  let msg: StreamMessage;
  try {
    msg = JSON.parse(raw) as StreamMessage;
  } catch {
    return;
  }
  switch (msg.type) {
    case "tensor_added":
    case "events_added":
      queryClient.invalidateQueries({ queryKey: ["state"] });
      break;
    case "selection_changed":
      // No explicit ["slice"] invalidate: every slice request carries
      // `selection` in its body, so the store update below changes each
      // query's key and TanStack auto-fetches the new key. An explicit
      // invalidate causes a duplicate fetch and re-runs the full-session
      // navigator slice (5+ s on long iEEG) — see the matching note in
      // App.tsx selectionMutation.onSuccess.
      useSelectionStore.getState().initFromDTO(msg.payload);
      break;
    case "viewport_changed": {
      // Reuse selectionStore.timeWindow (the v2 viewportStore split is
      // deferred — see issue-arash-20260508-142724-956601.md). setTimeWindow
      // changes safeWindow → slice keys auto-update; no explicit invalidate.
      const range = msg.payload?.time_range;
      if (Array.isArray(range) && range.length === 2 &&
          Number.isFinite(range[0]) && Number.isFinite(range[1])) {
        applyServerViewport([range[0], range[1]]);
      }
      break;
    }
    case "channels_changed":
      useAppStore.getState().setPairChannels(msg.payload?.channels ?? null);
      break;
    case "views_changed":
      useAppStore.getState().setActiveViews(msg.payload?.views ?? []);
      break;
    case "event_streams_changed":
      if (msg.payload?.streams) {
        useEventStreamsStore.getState().setPinnedStreams(msg.payload.streams);
      }
      break;
    case "display_changed":
      // Display transforms are applied server-side inside the slice, keyed
      // by server state the request body doesn't carry — refetch.
      invalidateSlices(queryClient);
      break;
    case "active_tensor_changed":
      if (msg.payload?.name) applyServerActiveTensor(msg.payload.name);
      break;
    case "tracks_changed":
      // A runtime track landed (e.g. an agent-fed brainstate). The hypnogram
      // strip + overlays read these query keys.
      queryClient.invalidateQueries({ queryKey: ["tracks"] });
      queryClient.invalidateQueries({ queryKey: ["brainstate-meta"] });
      queryClient.invalidateQueries({ queryKey: ["brainstate-intervals"] });
      break;
    case "sidebar_changed":
      if (msg.payload?.tab) applyServerSidebarTab(msg.payload.tab);
      break;
    case "layout_changed":
      applyServerLayout(
        msg.payload?.grid_layout,
        msg.payload?.panel_tensors,
        msg.payload?.row_weights,
      );
      break;
    case "band_changed":
      applyServerBand(msg.payload?.band ?? null);
      break;
    case "event_filter_changed":
      // Applied server-side inside the event_average slice; refetch.
      invalidateSlices(queryClient);
      break;
    case "time_axis_changed":
      applyServerTimeAxis(msg.payload?.mode);
      break;
    case "time_offset_changed":
      // The offset is applied server-side inside the slice; refetch.
      invalidateSlices(queryClient);
      break;
  }
}
