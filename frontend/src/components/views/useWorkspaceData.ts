import { useMemo, useRef } from "react";
import {
  coordNativeFs,
  makeDefaultSliceRequest,
  makeNavigatorRequest,
  makePSDLiveRequest,
  makeSpectrogramLiveRequest,
  makeTrajectoryRequest,
  useBrainstateIntervalsQuery,
  useBrainstateMetaQuery,
  useElectrodesQuery,
  useSliceQuery,
  useV2ChannelFrameQuery,
  useV2PSDAverageQuery,
  useV2PSDLiveQuery,
  useV2SpatialMovieQuery,
  useV2SpatialQuery,
  useV2SpectrogramQuery,
  useV2TimeseriesQuery,
} from "../../api/queries";
import { usePlaybackStore } from "../../store/playbackStore";
import type { SpatialCell } from "../../api/arrow";
import type { CoordSummary, ElectrodeLayoutDTO, SelectionDTO, TensorSliceRequestDTO } from "../../api/types";
import { buildViewQueryStatusMaps } from "./viewQueryStatus";
import { makeInspectTimeseriesRequest, MAX_INSPECT_WIDTH_S } from "./inspectWindow";

/**
 * Resolve the tensor a given panel/slot should fetch against (Track C1).
 * A per-slot `panelTensorOverrides` entry wins over the global navigation
 * tensor — so a panel routed to "neuropixels" fetches npx data while the rest
 * stay on the ecog grid. React Query keys already include the tensor name, so
 * two tensors fetch + cache independently with zero collision; only the call
 * site binds. Shared by `useWorkspaceData` (the data) and `ViewGrid` (the
 * chrome) so they never disagree.
 */
export function resolveTensorForSlot(
  panelTensorOverrides: Record<string, string>,
  selectedTensor: string | null,
  slotId: string,
): string | null {
  return panelTensorOverrides[slotId] ?? selectedTensor;
}

/** Which view slots are live this render — gates each query's request to null. */
export type WorkspaceViewFlags = {
  hasTimeseries: boolean;
  hasSpatial: boolean;
  hasDepthMap: boolean;
  hasRaster: boolean;
  hasTrajectory: boolean;
  hasPSD: boolean;
  hasSpectrogram: boolean;
  hasNavigator: boolean;
  hasPSDLive: boolean;
  hasSpectrogramLive: boolean;
  /** Multi-probe duplicate lanes (Track C2) — a second timeseries + spectrogram
   *  routed to their own tensor via the `*_npx` slot overrides. */
  hasTimeseriesNpx: boolean;
  hasSpectrogramNpx: boolean;
};

export type WorkspaceDataParams = {
  selectedTensor: string | null;
  /** Per-slot tensor overrides (Track C). Empty = every view uses selectedTensor. */
  panelTensorOverrides: Record<string, string>;
  selectionDraft: SelectionDTO;
  safeWindow: [number, number];
  /** Tile-snapped overscan buffer feeding the timeseries fetch (P7). Held
   *  stable while the visible window pans inside it so a local pan reuses the
   *  same key — wider than `safeWindow` by the overscan margin. */
  timeseriesFetchWindow: [number, number];
  /** Longer-debounced window for the Tier-2 expensive views (P5). */
  expensiveSafeWindow: [number, number];
  timeCoord: CoordSummary | undefined;
  flags: WorkspaceViewFlags;
  /** Adds `ap_range`/`ml_range` when the reviewer has drilled into one cell. */
  withFocus: <T extends TensorSliceRequestDTO | null>(req: T) => T;
  psd: { nw: number; fmax: number; windowS: number };
  /** Spectrogram-live freq range + window + overlap → spectrogram_live_params. */
  spec: { fmin: number; fmax: number; npersegS: number; noverlapPct: number };
  /** Depth panel CSD toggle: request `csd` instead of `depth_map` (ADR-0010). */
  depthCsd?: boolean;
  /** Event-locked PSD window ([t0,t1] extended by margin) or null. */
  lockedEventTimeRange: [number, number] | null;
  /** Active filtered-band preset ([lo,hi]) or null when the overlay is off. */
  activeBand: [number, number] | null;
  /** Measured timeseries panel width (CSS px) → viewport-derived point budget (P6). */
  timeseriesPixelWidth?: number;
  /** Visible channel band for the timeseries fetch (ADR-0011 Phase 1), or null to
   *  fetch all channels. When set, the main timeseries + its bandpass overlay ask
   *  the server for only these channels (the npx lane still fetches all, C5). */
  channelWindow?: { start: number; total: number; channels: number[] } | null;
  /**
   * Inspect-event mode (additive). When true the main timeseries fetch uses an
   * un-decimated full-resolution request (`downsample:"none"`) over the visible
   * window so a detected event shows individual oscillation cycles. The window
   * is already clamped tight (≤ 8 s) by the inspect action before this fires.
   * Leaves every other view — and normal (non-inspect) navigation — untouched.
   */
  inspectMode?: boolean;
};

/**
 * Sticky-data: keep the last successfully-received result so a transient
 * query error (e.g. zooming between two samples → 400 "no data") doesn't blank
 * the panel. Combined with `placeholderData: keepPreviousData`, the canvas
 * keeps painting the previous slice through an in-flight or errored fetch
 * (contract-v2 §0.2: Neuroglancer "render whatever's in GPU memory" + HiGlass
 * "old tiles remain visible"). `keep=false` clears the pin and returns null
 * (used to drop the bandpass overlay the moment the band toggles off).
 */
function useStickyData<T>(value: T | null | undefined, keep = true): T | null {
  const ref = useRef<T | null>(null);
  if (value) ref.current = value;
  if (!keep) ref.current = null;
  return keep ? (value ?? ref.current) : null;
}

/**
 * Per-view data layer for the workspace.
 *
 * Owns every slice query (v2 + the not-yet-migrated v1 views), the brainstate
 * metadata/intervals fetch, the sticky "last good slice" pins, and the derived
 * per-view status maps. Returns the pre-extracted shapes each view consumes
 * plus the raw query handles needed by the render's loading/error branches.
 * Behaviour is identical to the previous inline block in WorkspaceMain —
 * each query is called unconditionally; the `has*` flag only gates the request
 * argument to null so the query stays disabled.
 */
export function useWorkspaceData(params: WorkspaceDataParams) {
  const {
    selectedTensor,
    panelTensorOverrides,
    selectionDraft,
    safeWindow,
    timeseriesFetchWindow,
    expensiveSafeWindow,
    timeCoord,
    flags,
    withFocus,
    psd,
    spec,
    lockedEventTimeRange,
    activeBand,
    timeseriesPixelWidth,
    depthCsd,
    channelWindow,
    inspectMode,
  } = params;

  // ADR-0011 Phase 1: when the tensor has more channels than the viewport draws,
  // fetch only the visible band. `channels` is a no-op server-side for grid
  // (time, AP, ML) tensors (they have no `channel` dim), so this is safe to send
  // unconditionally; it only takes effect for channel-native tensors.
  const tsChannels = channelWindow?.channels ?? null;

  // Per-slot tensor routing (Track C1): each query fetches against its panel's
  // resolved tensor (`panelTensorOverrides[slot] ?? selectedTensor`). With no
  // overrides this is `selectedTensor` for every view (single-probe, unchanged).
  // For TTL-aligned co-recordings the shared time window/timeCoord is correct
  // for both tensors; non-zero slice offsets are out of scope (C6 deferred).
  const tensorFor = (slotId: string) =>
    resolveTensorForSlot(panelTensorOverrides, selectedTensor, slotId);

  // Base timeseries request. Inspect-event mode (additive) swaps the decimated
  // LOD request for a full-resolution `downsample:"none"` request over the
  // (already tight, ≤ 8 s) visible window — every sample, so fast oscillations
  // show individual cycles. Normal navigation (`inspectMode` false) takes the
  // unchanged decimated path. `safeWindow` is the visible, data-clamped window;
  // the inspect action has already narrowed it, so no LOD-tile overscan snap is
  // wanted (we want exactly the visible samples, raw).
  //
  // Guard: only take the full-res path while the window is within the ≤ 8 s cap.
  // If the user zooms back out while inspect mode is still on, the un-decimated
  // fetch would risk the server's 60 k-sample cap (a 400); falling back to the
  // decimated path keeps the panel correct (the action clamps to ≤ 8 s, so this
  // only triggers on a deliberate widen — a small epsilon absorbs FP drift).
  const inspectWindowOk =
    inspectMode && safeWindow[1] - safeWindow[0] <= MAX_INSPECT_WIDTH_S + 1e-6;
  const timeseriesBaseReq =
    inspectWindowOk
      ? makeInspectTimeseriesRequest(selectionDraft, safeWindow)
      : makeDefaultSliceRequest("timeseries", selectionDraft, timeseriesFetchWindow, timeseriesPixelWidth, coordNativeFs(timeCoord));

  // Contract-v2 is the only data path. Each view's query returns the
  // pre-extracted shape the view consumes directly (no v1 long-format decode).
  const timeseriesV2Query = useV2TimeseriesQuery(
    tensorFor("timeseries"),
    flags.hasTimeseries && timeCoord
      ? withFocus({
          ...timeseriesBaseReq,
          ...(tsChannels ? { channels: tsChannels } : {}),
        })
      : null,
    "Timeseries",
  );
  // Electrode geometry for the spatial slot: grid → AP×ML imshow (worker
  // SpatialCell[]); planar → position-driven scatter (channel-frame values +
  // x/y positions). Fetched once (geometry is static) and used to route which
  // spatial query/view fires, so a planar probe doesn't pay for the grid decode
  // and vice-versa. See ScatterMapView / GET /tensors/{name}/electrodes.
  const electrodesQuery = useElectrodesQuery(tensorFor("spatial_map"));
  const spatialGeometry = electrodesQuery.data?.geometry ?? null;
  // During playback the spatial map is driven frame-by-frame from a preloaded
  // movie cube (below), so suppress the per-cursor on-demand fetch — otherwise
  // a 30 Hz cursor would churn one request per tick and never settle.
  const playing = usePlaybackStore((s) => s.playing);
  const spatialReq =
    flags.hasSpatial && !playing
      ? makeDefaultSliceRequest("spatial_map", selectionDraft, safeWindow)
      : null;
  const spatialV2Query = useV2SpatialQuery(
    tensorFor("spatial_map"),
    spatialGeometry === "planar" ? null : spatialReq,
  );
  const spatialScatterQuery = useV2ChannelFrameQuery(
    tensorFor("spatial_map"),
    spatialGeometry === "planar" ? spatialReq : null,
  );
  // Playback cube: one fetch of N spatial frames over the visible window;
  // indexed by the live cursor below so the map evolves with the playhead at
  // zero per-frame network cost. Only fetched while playing.
  const spatialMovieQuery = useV2SpatialMovieQuery(
    tensorFor("spatial_map"),
    safeWindow,
    selectionDraft,
    spatialGeometry === "planar",
    playing && flags.hasSpatial,
  );
  // depth_map: linear-probe analogue of spatial_map (Neuropixels DV). Same
  // ±0.25 s instantaneous slice shape; server collapses time → (channel,)
  // profile with the depth coord. No v2 extractor yet → stays v1.
  const depthMapSliceQuery = useSliceQuery(
    tensorFor("depth_map"),
    flags.hasDepthMap && timeCoord
      ? makeDefaultSliceRequest(depthCsd ? "csd" : "depth_map", selectionDraft, safeWindow)
      : null,
  );
  // raster: channel × time amplitude heatmap over the visible window. No v2
  // extractor yet → stays v1.
  const rasterSliceQuery = useSliceQuery(
    tensorFor("raster"),
    flags.hasRaster && timeCoord ? makeDefaultSliceRequest("raster", selectionDraft, safeWindow) : null,
  );
  // trajectory: full-session position path (time, axis). Pinned full-range
  // request (like the navigator) so the whole arena is visible and the query
  // key doesn't churn on cursor moves — the marker tracks selection.time.
  // No v2 extractor yet → stays v1.
  const trajectorySliceQuery = useSliceQuery(
    tensorFor("trajectory"),
    flags.hasTrajectory && timeCoord ? makeTrajectoryRequest(selectionDraft, timeCoord) : null,
  );
  // Standalone psd_average — a pre-computed freq-only (or freq × spatial)
  // tensor. The view derives its `{freqs, values}` curve via extractPSDAverageV2.
  const psdAverageV2Query = useV2PSDAverageQuery(
    tensorFor("psd_average"),
    flags.hasPSD ? makeDefaultSliceRequest("psd_average", selectionDraft, safeWindow) : null,
  );
  // Precomputed spectrogram (4D ortho path). No v2 extractor for the ortho
  // slicer yet → stays v1.
  const spectrogramSliceQuery = useSliceQuery(
    tensorFor("spectrogram"),
    flags.hasSpectrogram && timeCoord ? makeDefaultSliceRequest("spectrogram", selectionDraft, safeWindow) : null,
  );
  // Tier-2 deprioritization gate (P5): hold the expensive spectral queries
  // until the cheap Tier-0 timeseries query has settled, so a scrub/pan
  // doesn't enqueue a multitaper compute per intermediate window. When the
  // timeseries panel isn't live the gate is open (its query is disabled, so
  // `isFetching` stays false). psd_live is keyed on the cursor (not the
  // window), so the longer-debounced expensiveSafeWindow can't deprioritize
  // it — the settle gate does.
  const tier0Pending = flags.hasTimeseries && timeseriesV2Query.isFetching;

  // PSD-live cube — one (freq, AP, ML | channel) tensor feeds all three
  // subviews (psd_heatmap via extractHeatmapNDV2, psd_curve via
  // extractPSDAverageV2, psd_spatial via extractPSDSpatialV2).
  const psdLiveV2Query = useV2PSDLiveQuery(
    // psd_live is one cube feeding three sub-views (heatmap/curve/spatial); they
    // must share a tensor, so it routes off the heatmap slot's override.
    tensorFor("psd_heatmap"),
    flags.hasPSDLive && !tier0Pending && timeCoord
      ? makePSDLiveRequest(
          selectionDraft,
          psd.windowS,
          timeCoord,
          { NW: psd.nw, fmax: psd.fmax },
          lockedEventTimeRange,
        )
      : null,
  );
  // Spectrogram live — multitaper spectrogram on the visible window. Server
  // defaults are sleep-band tuned (Prerau-style baseline subtraction); the
  // request shape forwards any params on the wire. We pass `expensiveSafeWindow`
  // (the longer-debounced, clamped window — P5) so a scrub coalesces to one
  // compute on the final position; the heatmap's x-axis still tracks the
  // timeseries / navigator visible range once it settles.
  const spectrogramLiveV2Query = useV2SpectrogramQuery(
    tensorFor("spectrogram_live"),
    flags.hasSpectrogramLive && timeCoord
      ? withFocus(
          makeSpectrogramLiveRequest(selectionDraft, expensiveSafeWindow, {
            fmin_hz: spec.fmin,
            fmax_hz: spec.fmax,
            nperseg_s: spec.npersegS,
            noverlap_pct: spec.noverlapPct,
          }),
        )
      : null,
    "SpectrogramLive",
  );
  const navigatorV2Query = useV2TimeseriesQuery(
    tensorFor("navigator"),
    flags.hasNavigator && timeCoord
      ? makeNavigatorRequest(selectionDraft, timeCoord)
      : null,
    "Navigator",
  );

  // Filtered-band overlay (G1, `docs/design/filtered-band-overlay.md`).
  // Fires only when a band preset is active. Reuses the timeseries shape —
  // server applies `bandpass` after slicing.
  const bandpassRequest =
    flags.hasTimeseries && activeBand && timeCoord
      ? withFocus({
          ...timeseriesBaseReq,
          bandpass: { lo_hz: activeBand[0], hi_hz: activeBand[1] },
          ...(tsChannels ? { channels: tsChannels } : {}),
        })
      : null;
  const timeseriesBandpassQuery = useV2TimeseriesQuery(
    tensorFor("timeseries"),
    bandpassRequest,
    "TimeseriesBandpass",
  );

  // Multi-probe duplicate lanes (Track C2): a second timeseries + spectrogram
  // routed to the `*_npx` slots' tensor (npx by default). Disabled (request
  // null) outside the probe-lanes layout, so single-probe pays nothing. Focus
  // is intentionally NOT applied — the npx lane shows all channels (C5).
  const timeseriesNpxV2Query = useV2TimeseriesQuery(
    tensorFor("timeseries_npx"),
    flags.hasTimeseriesNpx && timeCoord
      ? makeDefaultSliceRequest("timeseries", selectionDraft, timeseriesFetchWindow, timeseriesPixelWidth, coordNativeFs(timeCoord))
      : null,
    "TimeseriesNpx",
  );
  // Filtered-band overlay for the npx lane (D4R round-5 retest #2): the main
  // bandpass query is pinned to the `timeseries` slot's tensor, so the second
  // lane showed raw traces whatever the band. Same band, the lane's request.
  const bandpassNpxRequest =
    flags.hasTimeseriesNpx && activeBand && timeCoord
      ? {
          ...makeDefaultSliceRequest("timeseries", selectionDraft, timeseriesFetchWindow, timeseriesPixelWidth, coordNativeFs(timeCoord)),
          bandpass: { lo_hz: activeBand[0], hi_hz: activeBand[1] },
        }
      : null;
  const timeseriesBandpassNpxQuery = useV2TimeseriesQuery(
    tensorFor("timeseries_npx"),
    bandpassNpxRequest,
    "TimeseriesBandpassNpx",
  );
  const spectrogramNpxV2Query = useV2SpectrogramQuery(
    tensorFor("spectrogram_npx"),
    flags.hasSpectrogramNpx && timeCoord
      ? makeSpectrogramLiveRequest(selectionDraft, expensiveSafeWindow, {
          fmin_hz: spec.fmin,
          fmax_hz: spec.fmax,
          nperseg_s: spec.npersegS,
          noverlap_pct: spec.noverlapPct,
        })
      : null,
    "SpectrogramNpx",
  );

  // Brainstate queries — fetch metadata once, intervals per visible window
  const brainstateMetaQuery = useBrainstateMetaQuery();
  const brainstateAvailable = brainstateMetaQuery.data?.available ?? false;
  const brainstateTimeRange = brainstateMetaQuery.data?.time_range ?? [null, null];
  // Fetch all intervals (no window filter) since the dataset is small
  const brainstateIntervalsQuery = useBrainstateIntervalsQuery(
    brainstateAvailable && typeof brainstateTimeRange[0] === "number" ? brainstateTimeRange[0] : undefined,
    brainstateAvailable && typeof brainstateTimeRange[1] === "number" ? brainstateTimeRange[1] : undefined,
  );
  const brainstateIntervals = brainstateIntervalsQuery.data ?? [];

  // Sticky "last good slice" pins (see useStickyData). The bandpass pin is
  // cleared when no band is active so the filtered overlay disappears at once
  // instead of lingering as a stale series.
  const v2TimeseriesData = useStickyData(timeseriesV2Query.data);
  const v2SpectrogramData = useStickyData(spectrogramLiveV2Query.data);
  const v2NavigatorData = useStickyData(navigatorV2Query.data);
  const v2BandpassData = useStickyData(timeseriesBandpassQuery.data, Boolean(activeBand));
  const v2BandpassNpxData = useStickyData(timeseriesBandpassNpxQuery.data, Boolean(activeBand));
  const v2SpatialDataSticky = useStickyData(spatialV2Query.data);
  const v2ScatterValuesSticky = useStickyData(spatialScatterQuery.data);

  // Pick the movie frame nearest the live cursor (≤240 frames → linear scan is
  // negligible). Feeds the spatial map during playback; falls back to the last
  // on-demand frame while the cube loads or when paused.
  const movie = spatialMovieQuery.data;
  const playbackFrame = useMemo(() => {
    if (!playing || !movie || movie.frames.length === 0) return null;
    const t = selectionDraft.time;
    let best = 0;
    let bestDist = Infinity;
    for (let i = 0; i < movie.frames.length; i++) {
      const d = Math.abs(movie.frames[i].time - t);
      if (d < bestDist) {
        bestDist = d;
        best = i;
      }
    }
    return movie.frames[best];
  }, [playing, movie, selectionDraft.time]);

  const playbackCells: SpatialCell[] | null =
    playbackFrame && movie?.kind === "grid"
      ? (playbackFrame as { cells: SpatialCell[] }).cells
      : null;
  const playbackValues: number[] | null =
    playbackFrame && movie?.kind === "planar"
      ? (playbackFrame as { values: number[] }).values
      : null;

  const v2SpatialData = playbackCells ?? v2SpatialDataSticky;
  const v2ScatterValues = playbackValues ?? v2ScatterValuesSticky;
  // Lock the color scale to the cube's global range during playback so frames
  // don't flicker from per-frame autoscaling.
  const spatialValueRange: [number, number] | null =
    playing && movie ? [movie.min, movie.max] : null;
  const v2PsdLiveData = useStickyData(psdLiveV2Query.data);
  const v2PsdAverageData = useStickyData(psdAverageV2Query.data);
  const v2TimeseriesNpxData = useStickyData(timeseriesNpxV2Query.data);
  const v2SpectrogramNpxData = useStickyData(spectrogramNpxV2Query.data);

  // Per-view query status. `useSliceQuery` uses `placeholderData:
  // keepPreviousData` + `retry: false`, so each panel keeps painting the
  // PREVIOUS slice through a refetch or error — without a signal the user
  // can't tell the panel is showing the wrong window. We surface three
  // flags per view (refactor-plan N2): isFetching (in flight), isError
  // (last fetch failed → showing stale-and-known-bad data), isPlaceholderData
  // (showing previous-window data while the new fetch is in flight).
  const { fetchingByView, erroredByView, staleByView } = buildViewQueryStatusMaps({
    timeseries: timeseriesV2Query,
    spatial_map: spatialV2Query,
    depth_map: depthMapSliceQuery,
    raster: rasterSliceQuery,
    trajectory: trajectorySliceQuery,
    psd_average: psdAverageV2Query,
    spectrogram: spectrogramSliceQuery,
    spectrogram_live: spectrogramLiveV2Query,
    navigator: navigatorV2Query,
    psd_heatmap: psdLiveV2Query,
    psd_curve: psdLiveV2Query,
    psd_spatial: psdLiveV2Query,
    timeseries_npx: timeseriesNpxV2Query,
    spectrogram_npx: spectrogramNpxV2Query,
  });

  return {
    // Pre-extracted shapes each view renders directly.
    v2TimeseriesData,
    v2SpectrogramData,
    v2NavigatorData,
    v2BandpassData,
    v2SpatialData,
    /** Planar-probe scatter: per-channel values (channel order) + geometry. */
    v2ScatterValues,
    /** Locked [min,max] for the spatial map during playback (color-lock), else null. */
    spatialValueRange,
    electrodes: (electrodesQuery.data ?? null) as ElectrodeLayoutDTO | null,
    spatialGeometry,
    v2PsdLiveData,
    v2PsdAverageData,
    v2TimeseriesNpxData,
    v2BandpassNpxData,
    v2SpectrogramNpxData,
    // Raw query handles for the render's loading/error branches.
    depthMapSliceQuery,
    rasterSliceQuery,
    trajectorySliceQuery,
    spectrogramSliceQuery,
    spectrogramLiveV2Query,
    psdLiveV2Query,
    // Brainstate overlay inputs.
    brainstateIntervals,
    brainstateAvailable,
    // Per-view status flags for the grid chrome.
    fetchingByView,
    erroredByView,
    staleByView,
  };
}
