export type DownsampleMethod = "none" | "minmax" | "lttb";

export type CoordSummary = {
  name: string;
  dtype: string;
  length: number;
  min: string | number | null;
  max: string | number | null;
  values?: Array<string | number> | null;
};

export type SelectionDTO = {
  time: number;
  freq: number;
  ap: number;
  ml: number;
  channel: number | null;
};

export type LayoutDTO = {
  title: string;
  theme: string;
  current_preset: string;
  grid_assignments: Record<string, [number, number, number, number]>;
  sidebar_panels: string[];
  available_presets: string[];
};

export type LayoutUpdateDTO = {
  preset: string;
};

export type TensorSummaryDTO = {
  name: string;
  dims: string[];
  shape: number[];
  dtype: string;
  transform: string;
  source: string | null;
};

export type TensorMetaDTO = TensorSummaryDTO & {
  available_views: string[];
  coords: CoordSummary[];
  /** JSON-coerced DataArray attrs (e.g. `channel_labels`: per-channel row names). */
  attrs?: Record<string, unknown>;
};

/** Snapshot returned by GET /api/v1/pair/ui (agent-pairing control surface). */
export type PairUiDTO = {
  /** Monotonic change counter — bumps on every published state change. */
  rev: number;
  selection: SelectionDTO;
  viewport: { time_range: [number, number] | null };
  active_tensor: string | null;
  /** Agent-chosen visible timeseries rows (flat ids, display order), or null. */
  visible_channels: number[] | null;
  /** Agent-chosen active view panels (explicit allow-list), or null = all on. */
  active_views: string[] | null;
  /** Agent-chosen event-stream overlay set, or null = user's own pins. */
  event_streams?: string[] | null;
  /** Per-tensor display params (mode/offset/gain/center). */
  display: Record<string, { mode: string; offset: number | null; gain: number; center: boolean }>;
  /** Per-tensor fidelity of the last served time-windowed slice. */
  fidelity?: Record<string, Record<string, unknown>>;
  /** Agent-chosen sidebar tab, or null/absent = untouched. */
  sidebar_tab?: string | null;
  /** Agent-chosen grid preset (friction 4), or null = untouched. */
  grid_layout?: string | null;
  /** Agent-chosen per-slot tensor routing (slot id → tensor name). */
  panel_tensors?: Record<string, string>;
  /** Per-tensor view-time offsets (event-aligned day lanes). */
  time_offsets?: Record<string, number>;
  /** Band-filter overlay [lo_hz, hi_hz], or null = off. */
  band?: [number, number] | null;
  /** Agent-set per-row height weights (row id → flex-grow). */
  row_weights?: Record<string, number>;
  /** Persistent event filter for stepping + averaging, or null. */
  event_filter?: Record<string, string | null> | null;
  /** Timeseries x-tick mode: "absolute" | "event". */
  time_axis?: string;
};

export type EventStyleDTO = {
  color: string;
  marker: string;
  line_width: number;
  alpha: number;
};

export type EventStreamMetaDTO = {
  name: string;
  time_col: string;
  id_col: string;
  n_events: number;
  time_range: [number | null, number | null];
  columns: string[];
  /** Explicit stream style (detectors, add_events(style=…)); absent/null when
   *  the stream was registered without one — the overlay then palette-colors
   *  it by pin order. */
  style?: EventStyleDTO | null;
};

export type EventRecordDTO = {
  record: Record<string, unknown>;
};

export type StateDTO = {
  session_id: string;
  active_tensor: string;
  selection: SelectionDTO;
  /** Server-side visible window (pair mode frames it before a page opens). */
  viewport?: { time_range: [number, number] | null };
  layout: LayoutDTO;
  tensors: TensorSummaryDTO[];
  events: EventStreamMetaDTO[];
};

export type PSDParamsDTO = {
  NW?: number;
  fmin?: number;
  fmax?: number;
};

/** Multitaper-spectrogram parameters for the `spectrogram_live` view. */
export type SpectrogramLiveParamsDTO = {
  bandwidth_hz?: number;
  nperseg_s?: number;
  noverlap_pct?: number;
  fmin_hz?: number;
  fmax_hz?: number;
  /** Per-freq median baseline subtraction (Prerau-style). Default true. */
  normalize_per_freq_median?: boolean;
  /**
   * Cap on the number of time segments returned. Server widens the hop
   * (reduces effective noverlap) to honor the cap. Pass `null` to disable.
   * Default 200.
   */
  max_time_segments?: number | null;
};

/**
 * Per-request bandpass filter — applied to the SLICED data via a 4th-order
 * Butterworth zero-phase filter inside the server's `_prepare_slice`. Used
 * by the timeseries view's band-overlay UI; see
 * `docs/design/filtered-band-overlay.md`.
 */
export type BandpassParamsDTO = {
  lo_hz: number;
  hi_hz: number;
  order?: number;
};

export type EventAverageAggregate = "mean" | "median" | "snr" | "std";

/** Parameters for the `event_average` view (G4). */
export type EventAverageParamsDTO = {
  event_stream_name: string;
  lag_window?: [number, number];
  max_events?: number | null;
  aggregate?: EventAverageAggregate;
  pool_channels?: boolean;
};

/**
 * Electrode geometry for a tensor — GET /tensors/{name}/electrodes.
 * `geometry` is "grid" (dense AP×ML), "linear" (depth strip), or "planar"
 * (arbitrary 2-D positions). For planar, `x_coords`/`y_coords` carry the
 * per-channel positions (channel order) the scatter spatial view plots.
 */
export type ElectrodeLayoutDTO = {
  n_ap: number;
  n_ml: number;
  geometry: "grid" | "linear" | "planar" | "custom";
  ap_coords: number[];
  ml_coords: number[];
  n_electrodes: number;
  x_coords: number[] | null;
  y_coords: number[] | null;
};

export type TensorSliceRequestDTO = {
  view_type: string;
  selection: SelectionDTO;
  time_range?: [number, number];
  freq_range?: [number, number];
  channels?: number[];
  ap_range?: [number, number];
  ml_range?: [number, number];
  /** Required for view_type "propagation_frame". Selects the nearest time frame. */
  frame_time?: number;
  /** Number of frames to return for view_type "propagation_movie". Defaults to ~window_s × 30, capped at 240. */
  n_frames?: number;
  max_points?: number;
  downsample?: DownsampleMethod;
  /** PSD computation parameters (for psd_live view_type). */
  psd_params?: PSDParamsDTO;
  /** Multitaper-spectrogram parameters (for spectrogram_live view_type). */
  spectrogram_live_params?: SpectrogramLiveParamsDTO;
  /** Optional per-request bandpass — fills the band-overlay feature. */
  bandpass?: BandpassParamsDTO;
  /** Event-locked average parameters (for event_average view_type). */
  event_average_params?: EventAverageParamsDTO;
};

export type MaskStateDTO = {
  tensor: string;
  masked_ids: number[];
};

export type TensorSliceDTO = {
  name: string;
  view_type: string;
  dims: string[];
  shape: number[];
  encoding: "arrow_ipc";
  payload: string;
  meta: {
    coords?: CoordSummary[];
    axis_labels?: string[];
    units?: string | null;
    selected_time?: string | number | null;
    /** Audit F3: server-applied display-only transforms (e.g. zscore_offset). */
    display_transforms?: string[];
    /** Audit F21: per-slice processing status. */
    processing?: {
      requested: boolean;
      applied: boolean;
      error: string | null;
    };
    downsampling?: {
      method: DownsampleMethod;
      max_points: number | null;
      original_shape: number[];
      returned_shape: number[];
    };
  };
};

export type ProcessingParamsDTO = {
  cmr: boolean;
  bandpass_lo: number | null;
  bandpass_hi: number | null;
  bandpass_order: number;
  notch_freq: number | null;
  notch_harmonics: number;
  notch_freqs_list: number[] | null;
  notch_q: number;
  spatial_median: boolean;
  spatial_median_size: number;
  zscore: boolean;
  zscore_robust: boolean;
};

/** Per-electrode region annotation surfaced by GET /probe_layout (G7). */
export type ElectrodeDTO = {
  region: string;
  channel_id: number | null;
  ap: number | null;
  ml: number | null;
  label: string | null;
};

/** Probe-layout sidecar payload — minimal v0 (G7). */
export type ProbeLayoutDTO = {
  n_channels: number;
  electrodes: ElectrodeDTO[];
};

export type BrainstateMetaDTO = {
  available: boolean;
  state_names: string[];
  time_range: [number | null, number | null];
  n_steps: number;
};

export type BrainstateIntervalDTO = {
  start: number;
  end: number;
  state: string;
};

// Generic context tracks (categorical bands + scalar traces). Brainstate is one
// categorical track among them; motion (speed) is a scalar track.
export type TrackMetaDTO = {
  name: string;
  kind: "categorical" | "scalar";
  time_range: [number | null, number | null];
  n_steps: number;
  units: string | null;
  state_names: string[];
};

export type ScalarSeriesDTO = {
  name: string;
  units: string | null;
  t: number[];
  v: number[];
  n_total: number;
  t_range: [number | null, number | null];
};

export type DetectorParamSpecDTO = {
  dtype: string;
  default: unknown;
  description: string;
  required: boolean;
  min_value: number | null;
  max_value: number | null;
  choices: string[] | null;
};

export type DetectorDefinitionDTO = {
  name: string;
  description: string;
  param_schema: Record<string, DetectorParamSpecDTO>;
};

export type DetectRequestDTO = {
  detector_name: string;
  tensor_name: string;
  params: Record<string, unknown>;
  stream_name?: string;
};

export type DetectResultDTO = {
  stream_name: string;
  n_events: number;
  detector_name: string;
};

export type ApiErrorDTO = {
  code: string;
  message: string;
  details?: Record<string, unknown> | null;
};

// G9 — event-review decision export.
export type EventReviewStatus = "accepted" | "rejected" | "maybe";

export type EventDecisionDTO = {
  event_id: string | number;
  status: EventReviewStatus;
  decided_at: number; // unix ms
  notes?: string | null;
  tags?: string[];
};

export type EventDecisionBatchDTO = {
  decisions: EventDecisionDTO[];
};

export type EventDecisionExportResponseDTO = {
  stream: string;
  path: string;
  format: "parquet" | "csv";
  n_decisions: number;
  saved_at: number;
};

export type EventDecisionListDTO = {
  stream: string;
  decisions: EventDecisionDTO[];
  path: string | null;
  format: "parquet" | "csv" | null;
  saved_at: number | null;
};
