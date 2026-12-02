"""Pydantic DTOs for the TensorScope server API."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tensorscope.core.state import SelectionState, Viewport


class DownsampleMethod(str, Enum):
    NONE = "none"
    MINMAX = "minmax"
    LTTB = "lttb"


class SelectionDTO(BaseModel):
    """Serialized selection state."""

    model_config = ConfigDict(extra="forbid")

    time: float = Field(ge=0.0)
    freq: float = Field(ge=0.0)
    ap: int = Field(ge=0)
    ml: int = Field(ge=0)
    channel: int | None = None

    @classmethod
    def from_selection(cls, selection: SelectionState) -> "SelectionDTO":
        return cls(**selection.model_dump())


class ViewportDTO(BaseModel):
    """Serialized viewport (visible-window) state.

    Decoupled from ``SelectionDTO`` so agents can pan the visible range
    without moving the cursor, and vice versa. See the design discussion
    in ``docs/log/issue/issue-arash-20260508-142724-956601.md``.
    """

    model_config = ConfigDict(extra="forbid")

    time_range: tuple[float, float] | None = None

    @classmethod
    def from_viewport(cls, viewport: Viewport) -> "ViewportDTO":
        return cls(**viewport.model_dump())


class MaskStateDTO(BaseModel):
    """Per-tensor channel mask: flat ids of channels excluded from views.

    For grid tensors, ``masked_ids[i] = ml_idx * n_ap + ap_idx`` (ML-major).
    For (channel,) tensors, ``masked_ids[i]`` is the channel index.
    Empty list means "no channels masked, everything visible".
    """

    model_config = ConfigDict(extra="forbid")

    tensor: str = Field(min_length=1)
    masked_ids: list[int] = Field(default_factory=list)


class MaskUpdateDTO(BaseModel):
    """Request body for PUT /masks/{tensor}."""

    model_config = ConfigDict(extra="forbid")

    masked_ids: list[int] = Field(default_factory=list)


class ViewportUpdateDTO(BaseModel):
    """Request body for PUT /viewport.

    Either supply ``t_lo`` + ``t_hi`` directly, or ``t_center`` + ``t_window``
    for the centered-window convenience form. The two forms are mutually
    exclusive — one or the other.
    """

    model_config = ConfigDict(extra="forbid")

    t_lo: float | None = None
    t_hi: float | None = None
    t_center: float | None = Field(default=None, ge=0.0)
    t_window: float | None = Field(default=None, gt=0.0)

    def resolve(self) -> tuple[float, float]:
        """Return ``(t_lo, t_hi)``, computed from whichever form was supplied."""
        explicit = self.t_lo is not None and self.t_hi is not None
        centered = self.t_center is not None and self.t_window is not None
        if explicit and centered:
            raise ValueError(
                "specify either (t_lo, t_hi) or (t_center, t_window), not both"
            )
        if explicit:
            assert self.t_lo is not None and self.t_hi is not None
            t_lo, t_hi = float(self.t_lo), float(self.t_hi)
        elif centered:
            assert self.t_center is not None and self.t_window is not None
            half = float(self.t_window) / 2.0
            t_lo = max(0.0, float(self.t_center) - half)
            t_hi = float(self.t_center) + half
        else:
            raise ValueError(
                "set_viewport requires either (t_lo, t_hi) or (t_center, t_window)"
            )
        if t_hi <= t_lo:
            raise ValueError("t_hi must be greater than t_lo")
        return t_lo, t_hi


class CoordSummaryDTO(BaseModel):
    """Lightweight coordinate metadata."""

    name: str
    dtype: str
    length: int = Field(ge=0)
    min: str | float | int | None = None
    max: str | float | int | None = None
    values: list[str | float | int] | None = None


class ElectrodeLayoutDTO(BaseModel):
    """Electrode spatial positions for a tensor with AP/ML dimensions.

    Returned by GET /tensors/{name}/layout.
    """

    n_ap: int = Field(ge=1)
    n_ml: int = Field(ge=1)
    geometry: str = "grid"  # "grid" | "linear" | "planar" | "custom"
    ap_coords: list[float]  # sorted unique AP coordinate values
    ml_coords: list[float]  # sorted unique ML coordinate values
    n_electrodes: int = Field(ge=0)
    # Per-channel positions for non-grid geometries (geometry == "planar"):
    # arbitrary 2-D electrode layouts where the channels do NOT lie on a dense
    # AP×ML lattice (4-shank Neuropixels, sparse/L-shaped ECoG, SEEG). Aligned
    # to the tensor's channel order; None for grid/linear. The position-driven
    # spatial renderer consumes these (scatter); ap/ml_coords stay populated
    # with the sorted uniques as a fallback. See the channel-native geometry
    # prototype (bench/RESULTS.md) + docs/design/neuropixels-multiprobe.md.
    x_coords: list[float] | None = None
    y_coords: list[float] | None = None


class ElectrodeDTO(BaseModel):
    """Per-electrode region annotation surfaced by GET /probe_layout (G7)."""

    region: str
    channel_id: int | None = None
    ap: int | None = None
    ml: int | None = None
    label: str | None = None


class ProbeLayoutDTO(BaseModel):
    """Probe layout sidecar payload — minimal v0 (G7).

    Carries per-electrode region annotations; the richer model in
    ``docs/design/probe-layout.md`` (groups, geometry, reference) is
    deferred. Returned by ``GET /probe_layout``.
    """

    n_channels: int = Field(ge=0)
    electrodes: list[ElectrodeDTO]


class TensorSummaryDTO(BaseModel):
    """Summary view used by GET /state and GET /tensors."""

    name: str
    dims: list[str]
    shape: list[int]
    dtype: str
    transform: str
    source: str | None = None


class TensorMetaDTO(TensorSummaryDTO):
    """Detailed tensor metadata."""

    available_views: list[str]
    coords: list[CoordSummaryDTO]
    # JSON-coerced DataArray attrs (private "_"-prefixed keys dropped). Lets
    # the frontend read dataset-provided annotations such as
    # ``channel_labels`` (list of per-channel row names) without a schema
    # change per attr. Pair friction 4.
    attrs: dict[str, Any] = Field(default_factory=dict)


class EventStyleDTO(BaseModel):
    """Visual styling for an event stream (mirrors core EventStyle)."""

    color: str
    marker: str
    line_width: float
    alpha: float


class EventStreamMetaDTO(BaseModel):
    """Event stream metadata."""

    name: str
    time_col: str
    id_col: str
    n_events: int = Field(ge=0)
    time_range: tuple[float | None, float | None]
    columns: list[str]
    # Only set when the stream carries an EXPLICIT style (detector defaults,
    # add_events(style=…)); a stream left on the default EventStyle() omits it
    # so the frontend keeps assigning distinct palette hues by pin order
    # instead of painting every unstyled stream the same default red.
    style: EventStyleDTO | None = None


class EventRecordDTO(BaseModel):
    """Single event record."""

    record: dict[str, Any]


class TrackMetaDTO(BaseModel):
    """Metadata for one context track (categorical band or scalar trace)."""

    name: str
    kind: Literal["categorical", "scalar"]
    time_range: tuple[float | None, float | None]
    n_steps: int = Field(ge=0)
    units: str | None = None
    state_names: list[str] = Field(default_factory=list)


class ScalarSeriesDTO(BaseModel):
    """A decimated scalar-track series for lane rendering."""

    name: str
    units: str | None = None
    t: list[float]
    v: list[float]
    n_total: int = Field(ge=0)
    t_range: tuple[float | None, float | None]


class LayoutDTO(BaseModel):
    """Current layout descriptor."""

    title: str
    theme: str
    current_preset: str
    grid_assignments: dict[str, tuple[int, int, int, int]]
    sidebar_panels: list[str]
    available_presets: list[str]


class LayoutUpdateDTO(BaseModel):
    """Request to switch layout presets."""

    preset: str = Field(min_length=1)


class SpectrogramLiveParamsDTO(BaseModel):
    """Multitaper spectrogram parameters for the ``spectrogram_live`` view.

    Mirrors the kwargs of ``cogpy.spectral.multitaper.mtm_spectrogram``
    (which wraps ghostipy.mtm_spectrogram) plus a Prerau-style per-freq
    median-baseline normalization that makes spindles and bursts pop on
    spectrogram heatmaps.

    All times are in seconds, all frequencies in Hz. The server resolves
    ``nperseg_s`` and ``noverlap_pct`` to sample counts using the tensor's
    inferred ``fs`` at request time.

    Narrow-window guard: if the visible window is shorter than
    ``nperseg_s``, the server auto-shrinks ``nperseg`` to fit (with a
    floor of 64 samples) and reports the effective settings in the
    slice meta. This trades a momentary resolution drop for graceful
    behaviour during fine-grained pan / zoom; see
    ``docs/log/issue/issue-arash-20260508-142724-956601.md`` for the
    interactive-pan use case driving this choice.
    """

    model_config = ConfigDict(extra="forbid")

    bandwidth_hz: float = Field(default=2.0, gt=0.0, description="Multitaper bandwidth (Hz).")
    nperseg_s: float = Field(default=1.0, gt=0.0, description="Window length (s); converted to samples via fs.")
    noverlap_pct: float = Field(default=95.0, ge=0.0, lt=100.0, description="Inter-window overlap as a percentage of nperseg.")
    fmin_hz: float = Field(default=0.5, ge=0.0, description="Lower freq bound (Hz); rows below are clipped.")
    fmax_hz: float = Field(default=30.0, gt=0.0, description="Upper freq bound (Hz); rows above are clipped.")
    normalize_per_freq_median: bool = Field(
        default=True,
        description=(
            "If True, subtract the median over time-segments per freq row "
            "(in log10 power) — Prerau-style baseline subtraction."
        ),
    )
    max_time_segments: int | None = Field(
        default=200,
        ge=8,
        description=(
            "Cap on the number of time segments returned. When the window × "
            "hop combination would exceed this, the server widens the hop "
            "(reduces effective noverlap) so the segment count stays at most "
            "this value. None disables the cap. Default 200 keeps payloads "
            "tractable for long-window panning of multi-channel spec_live."
        ),
    )

    @model_validator(mode="after")
    def _check_freq_range(self) -> "SpectrogramLiveParamsDTO":
        if self.fmax_hz <= self.fmin_hz:
            raise ValueError("fmax_hz must be greater than fmin_hz")
        return self


class PsdParamsDTO(BaseModel):
    """Multitaper PSD parameters.

    Mirrors the kwargs of ``cogpy.spectral.psd.psd_multitaper``. Field names
    match cogpy exactly so the server can forward them verbatim.
    """

    model_config = ConfigDict(extra="forbid")

    NW: float = Field(default=4.0, ge=0.5, description="Time-bandwidth product")
    K: int | None = Field(
        default=None, ge=1, description="Number of tapers (defaults to int(2*NW-1))"
    )
    fmin: float = Field(
        default=1.0,
        ge=0.0,
        description="Minimum frequency (Hz). Default 1.0 hides DC/sub-Hz drift; pass 0.0 to include them.",
    )
    fmax: float | None = Field(
        default=None, ge=0.1, description="Maximum frequency (Hz); None = Nyquist"
    )
    detrend: bool = Field(
        default=True, description="Remove linear trend before tapering"
    )


class BandpassParamsDTO(BaseModel):
    """Per-request bandpass filter for the timeseries-style views.

    Applied to the SLICED data via `scipy.signal.sosfiltfilt` (4th-order
    Butterworth zero-phase) inside `_prepare_slice`. Mirrors the existing
    `bandpass` DAG transform but is request-scoped — the reviewer can
    flip between Spindle / Ripple / Slow-Osc bands without rebuilding
    the DAG. See `docs/design/filtered-band-overlay.md`.
    """

    model_config = ConfigDict(extra="forbid")

    lo_hz: float = Field(gt=0.0, description="Low cutoff (Hz)")
    hi_hz: float = Field(gt=0.0, description="High cutoff (Hz); must exceed lo_hz")
    order: int = Field(default=4, ge=1, le=10, description="Butterworth order")

    @model_validator(mode="after")
    def _check_order(self) -> "BandpassParamsDTO":
        if self.hi_hz <= self.lo_hz:
            raise ValueError("hi_hz must be greater than lo_hz")
        return self


class EventAverageParamsDTO(BaseModel):
    """Parameters for the ``event_average`` view.

    Stacks per-event windows of length ``lag_window[1] - lag_window[0]`` from
    the source tensor, then reduces across events with the chosen aggregator.
    Mirrors the cogpy ``triggered_*`` API: mean / std / median operate
    element-wise across the event axis; ``snr`` = mean / (std / sqrt(n)).

    A ``max_events`` guard caps the stack size — detector-driven streams
    (35 k spindles on the audit bundle) would otherwise build a (n_events,
    channels, n_lag) cube too big for an interactive round-trip.
    """

    model_config = ConfigDict(extra="forbid")

    event_stream_name: str = Field(
        min_length=1,
        description="Name of the event stream registered in the session.",
    )
    lag_window: tuple[float, float] = Field(
        default=(-1.0, 1.0),
        description="Window (seconds) around event onset; [pre, post] with pre<=0<post typical.",
    )
    max_events: int | None = Field(
        default=200,
        ge=1,
        description=(
            "Cap on events stacked into the epoch cube. None disables. Excess "
            "events are taken from the start of the stream (first N) — keep "
            "small for interactive use."
        ),
    )
    aggregate: Literal["mean", "median", "snr", "std"] = Field(
        default="mean",
        description="Reduction across the event axis.",
    )
    pool_channels: bool = Field(
        default=False,
        description=(
            "If True, also average across channel / AP / ML dims so the "
            "response is a single (lag,) trace."
        ),
    )

    @model_validator(mode="after")
    def _check_lag(self) -> "EventAverageParamsDTO":
        lo, hi = float(self.lag_window[0]), float(self.lag_window[1])
        if hi <= lo:
            raise ValueError("lag_window upper bound must exceed lower bound")
        return self


class TensorSliceRequestDTO(BaseModel):
    """Slice request body."""

    model_config = ConfigDict(extra="forbid")

    view_type: str = Field(min_length=1)
    selection: SelectionDTO
    time_range: tuple[float, float] | None = None
    freq_range: tuple[float, float] | None = None
    channels: list[int] | None = None
    ap_range: tuple[int, int] | None = None
    ml_range: tuple[int, int] | None = None
    frame_time: float | None = Field(default=None, ge=0.0)
    n_frames: int | None = Field(default=None, ge=1, le=240)
    max_points: int | None = Field(default=None, ge=1)
    downsample: DownsampleMethod = DownsampleMethod.MINMAX
    psd_params: PsdParamsDTO | None = None
    spectrogram_live_params: SpectrogramLiveParamsDTO | None = None
    bandpass: BandpassParamsDTO | None = None
    event_average_params: EventAverageParamsDTO | None = None

    @model_validator(mode="after")
    def validate_request(self) -> "TensorSliceRequestDTO":
        # psd_average / psd_spatial may be requested against pre-computed freq-only tensors
        # that have no time dimension, so time_range is optional for those view types.
        time_required = self.view_type in {"timeseries", "navigator", "spectrogram"}
        if time_required and self.time_range is None:
            raise ValueError("time_range is required for time-based slice requests")
        if time_required and self.max_points is None:
            raise ValueError("max_points is required for time-based slice requests")

        # spectrogram_live needs a window but doesn't downsample over time
        # (mtm_spectrogram already produces a bounded segment count).
        if self.view_type == "spectrogram_live" and self.time_range is None:
            raise ValueError("time_range is required for spectrogram_live requests")

        if self.view_type == "propagation_frame" and self.frame_time is None:
            raise ValueError("frame_time is required for propagation_frame requests")

        if self.view_type == "propagation_movie" and self.time_range is None:
            raise ValueError("time_range is required for propagation_movie requests")

        if self.view_type == "event_average" and self.event_average_params is None:
            raise ValueError(
                "event_average_params is required for event_average requests"
            )

        for value in (self.time_range, self.freq_range, self.ap_range, self.ml_range):
            if value is not None and value[1] < value[0]:
                raise ValueError("range bounds must be increasing")

        return self


class TensorSliceDTO(BaseModel):
    """Arrow-backed slice response."""

    name: str
    view_type: str
    dims: list[str]
    shape: list[int]
    encoding: str
    payload: str
    meta: dict[str, Any]


class ProcessingParamsDTO(BaseModel):
    """Processing pipeline parameters (applied to raw tensor before slicing)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    cmr: bool = False
    bandpass_lo: float | None = Field(default=None, ge=0.1)
    bandpass_hi: float | None = Field(default=None, ge=0.1)
    bandpass_order: int = Field(default=4, ge=1, le=8)
    notch_freq: float | None = Field(default=None, ge=0.1)
    notch_harmonics: int = Field(default=3, ge=1, le=10)
    notch_freqs_list: list[float] | None = None  # explicit list mode; overrides notch_freq/harmonics
    notch_q: float = Field(default=30.0, ge=1.0)
    spatial_median: bool = False
    spatial_median_size: int = Field(default=3, ge=1, le=15)
    zscore: bool = False
    zscore_robust: bool = False

    def has_any_active(self) -> bool:
        """True if processing is enabled and at least one step is active."""
        if not self.enabled:
            return False
        return (
            self.cmr
            or self.bandpass_lo is not None
            or self.notch_freq is not None
            or bool(self.notch_freqs_list)
            or self.spatial_median
            or self.zscore
        )

    @model_validator(mode="after")
    def validate_bandpass(self) -> "ProcessingParamsDTO":
        if self.bandpass_lo is not None and self.bandpass_hi is not None:
            if self.bandpass_hi <= self.bandpass_lo:
                raise ValueError("bandpass_hi must be greater than bandpass_lo")
        return self


class TransformParamSpecDTO(BaseModel):
    """Single transform parameter specification.

    ``required`` distinguishes "must be supplied" (``required=True``, ``default``
    is ``None`` because no fallback exists) from "optional, library default"
    (``required=False``, ``default=None``) and "optional with fallback"
    (``required=False``, ``default=value``).
    """

    dtype: str
    default: Any = None
    required: bool = False
    description: str = ""
    min_value: float | None = None
    max_value: float | None = None
    choices: list[str] | None = None


class TransformDefinitionDTO(BaseModel):
    """Public view of a registered transform."""

    name: str
    description: str = ""
    required_dims: list[str]
    param_schema: dict[str, TransformParamSpecDTO]
    output_dims: list[str]
    output_dtype: str | None = None


class TransformRequestDTO(BaseModel):
    """Request to execute a transform."""

    model_config = ConfigDict(extra="forbid")

    transform_name: str = Field(min_length=1)
    input_names: list[str] = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    tensor_id: str | None = None


class TransformProvenanceDTO(BaseModel):
    """Provenance metadata for a derived tensor."""

    transform_name: str
    params: dict[str, Any]
    parent_ids: list[str]


class DerivedTensorDTO(BaseModel):
    """Metadata view of a derived tensor."""

    id: str
    provenance: TransformProvenanceDTO
    dims: list[str]
    shape: list[int]
    dtype: str
    status: str
    cache_key: str | None = None
    error: str | None = None


class DAGTensorNodeDTO(BaseModel):
    """Tensor node in the workspace DAG."""

    id: str
    tensor_id: str
    node_type: str  # "source" | "derived"
    visible: bool = True
    exploratory: bool = False
    pipeline_selected: bool = False
    display_name: str = ""


class DAGTransformNodeDTO(BaseModel):
    """Transform node in the workspace DAG."""

    id: str
    transform_name: str
    params: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"  # "pending" | "computed" | "error"
    error: str | None = None


class TransformEdgeDTO(BaseModel):
    """Directed edge in the workspace DAG."""

    source_id: str
    target_id: str
    edge_type: str  # "input" | "output"


class ProvenanceStepDTO(BaseModel):
    """One step in a provenance chain."""

    input_tensor_id: str
    transform_name: str
    params: dict[str, Any]
    output_tensor_id: str


class WorkspaceDAGDTO(BaseModel):
    """Full workspace DAG serialization."""

    tensor_nodes: list[DAGTensorNodeDTO]
    transform_nodes: list[DAGTransformNodeDTO]
    edges: list[TransformEdgeDTO]


class DAGNodeVisibilityDTO(BaseModel):
    """Request to update tensor node visibility/exploratory state."""

    model_config = ConfigDict(extra="forbid")

    visible: bool | None = None
    exploratory: bool | None = None


class DetectorParamSpecDTO(BaseModel):
    """Single detector parameter specification."""
    dtype: str
    default: Any = None
    description: str = ""
    min_value: float | None = None
    max_value: float | None = None
    choices: list[str] | None = None


class DetectorDefinitionDTO(BaseModel):
    """Public view of a registered detector."""
    name: str
    description: str = ""
    param_schema: dict[str, DetectorParamSpecDTO]


class DetectRequestDTO(BaseModel):
    """Request to run an event detector."""
    model_config = ConfigDict(extra="forbid")

    detector_name: str = Field(min_length=1)
    tensor_name: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    stream_name: str | None = None  # optional override for the output stream name


class DetectResultDTO(BaseModel):
    """Result of running a detector."""
    stream_name: str
    n_events: int
    detector_name: str


class ApiErrorDTO(BaseModel):
    """Structured API error payload."""

    code: str
    message: str
    details: dict[str, Any] | None = None


class TensorPostDTO(BaseModel):
    """Body for POST /tensors — runtime tensor injection.

    ``payload`` follows the envelope defined in
    ``tensorscope.pairing.wire.dataarray_to_payload``.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    payload: dict[str, Any]
    source: str | None = None
    transform: str = "signal"
    params: dict[str, Any] = Field(default_factory=dict)


class TrackPostDTO(BaseModel):
    """Body for POST /tracks — runtime context-track injection (pair round 2).

    ``payload`` is a 1-D ``(time,)`` DataArray in the pairing wire envelope.
    A categorical track (integer codes + ``state_names`` attr, or
    ``track_kind="categorical"``) named ``"brainstate"`` also becomes the
    session's brainstate source, so the hypnogram strip and NREM overlays
    light up for agent-fed sessions.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    payload: dict[str, Any]


class EventStreamPostDTO(BaseModel):
    """Body for POST /events — runtime event-stream injection.

    ``df_b64`` is base64-encoded parquet bytes (see
    ``tensorscope.pairing.wire.dataframe_to_b64``).
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    df_b64: str
    time_col: str = "t"
    id_col: str = "event_id"
    style: dict[str, Any] | None = None


class StateDTO(BaseModel):
    """Top-level state payload."""

    session_id: str
    active_tensor: str
    selection: SelectionDTO
    viewport: ViewportDTO = ViewportDTO()
    layout: LayoutDTO
    tensors: list[TensorSummaryDTO]
    events: list[EventStreamMetaDTO]


# --- Pipeline DTOs (M6) ---

class PipelineSourceTensorDTO(BaseModel):
    tensor_id: str
    data_ref: str = ""

class PipelineTransformNodeDTO(BaseModel):
    node_id: str
    transform_name: str
    params: dict[str, Any] = {}
    inputs: list[str] = []
    output: str = ""

class PipelineDerivedTensorDTO(BaseModel):
    tensor_id: str
    dims: list[str] = []
    dtype: str = ""

class ExecutionMetadataDTO(BaseModel):
    created_at: str = ""
    session_id: str = ""
    description: str = ""

class PipelineSpecDTO(BaseModel):
    version: str = "1.0"
    name: str = ""
    id: str = ""
    source_tensors: list[PipelineSourceTensorDTO] = []
    transforms: list[PipelineTransformNodeDTO] = []
    derived_tensors: list[PipelineDerivedTensorDTO] = []
    outputs: list[str] = []
    execution_metadata: ExecutionMetadataDTO = ExecutionMetadataDTO()
    cooker_profile: str | None = None

class PipelineExportRequestDTO(BaseModel):
    output_tensor_ids: list[str]
    name: str = ""
    cooker_profile: str | None = None
    description: str = ""

class WorkflowArtifactDTO(BaseModel):
    filename: str
    content: str

class PipelineExportResponseDTO(BaseModel):
    spec: PipelineSpecDTO
    workflow_artifacts: list[WorkflowArtifactDTO] = []


class PipelineImportRequestDTO(BaseModel):
    """Import a serialised pipeline and replay its transforms.

    ``content`` carries the raw text of a previously exported pipeline
    (JSON or YAML). ``format`` selects the parser; "auto" infers from the
    leading non-whitespace character.
    """
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1)
    format: str = Field(default="auto")  # "json" | "yaml" | "auto"
    skip_existing: bool = True


class PipelineImportResponseDTO(BaseModel):
    spec: PipelineSpecDTO
    executed: list[str] = []
    skipped: list[str] = []
    errors: dict[str, str] = {}


# ── G9 — event-review decision export ─────────────────────────────────


class EventDecisionDTO(BaseModel):
    """One reviewer decision attached to a single event.

    Mirrors ``EventDecision`` in ``frontend/src/store/eventReviewStore.ts``.
    ``event_id`` is whatever the event stream's ``id_col`` carries (string
    or int — strings are accepted to keep the wire format honest).
    """

    model_config = ConfigDict(extra="forbid")

    event_id: str | int
    status: Literal["accepted", "rejected", "maybe"]
    decided_at: int = Field(ge=0)  # unix ms, matches the frontend store
    notes: str | None = None
    tags: list[str] = Field(default_factory=list)


class EventDecisionBatchDTO(BaseModel):
    """POST body for ``/events/{stream}/decisions`` — all decisions for one stream."""

    model_config = ConfigDict(extra="forbid")

    decisions: list[EventDecisionDTO] = Field(default_factory=list)


class EventDecisionExportResponseDTO(BaseModel):
    """Reply returned after a successful POST."""

    stream: str
    path: str  # absolute filesystem path of the parquet/csv file
    format: Literal["parquet", "csv"]
    n_decisions: int = Field(ge=0)
    saved_at: int = Field(ge=0)  # unix ms


class EventDecisionListDTO(BaseModel):
    """Reply returned by GET ``/events/{stream}/decisions``.

    ``saved_at`` and ``path`` are present only when a file already exists
    on disk; a fresh dataset that has never been exported returns
    ``decisions=[]`` and the timestamp/path fields are ``None``.
    """

    stream: str
    decisions: list[EventDecisionDTO] = Field(default_factory=list)
    path: str | None = None
    format: Literal["parquet", "csv"] | None = None
    saved_at: int | None = None


# ── Agent-pairing control surface (pair-mode UI driving) ────────────────────
#
# DTOs for /api/v1/pair/* — the marimo-pair-style control surface an agent
# uses to drive what the browser shows (docs/log/issue/
# issue-arash-20261201-212903-584060.md). All endpoints work in any mode but
# only change what a HUMAN sees under `serve --pair` (shared ServerState).


class PairDisplayDTO(BaseModel):
    """Per-tensor timeseries display mode (friction 2).

    ``zscore`` (default): per-channel robust z-score + stacking offset of
    ``offset`` z-units (legacy behaviour; ``offset`` defaults to 3.0).

    ``native``: traces stay in data units (µV). Each channel is optionally
    centered (per-channel median subtracted when ``center`` is true), scaled
    by ``gain``, then stacked with a vertical offset of ``offset`` data units
    per row. When ``offset`` is omitted a stable default is derived from the
    per-channel robust scale (≈6× its median), so traces separate without
    knowing amplitudes in advance.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["zscore", "native"] = "zscore"
    offset: float | None = Field(default=None, gt=0.0)
    gain: float = Field(default=1.0, gt=0.0)
    center: bool = True


class PairChannelsDTO(BaseModel):
    """Agent-chosen visible timeseries rows (friction 3).

    ``channels`` holds flat channel ids in DISPLAY ORDER (top → bottom).
    ``None`` restores the default paging window (first N channels, [ / ] to
    scroll). For grid tensors the flat id is ML-major (ADR-0012).
    """

    model_config = ConfigDict(extra="forbid")

    channels: list[int] | None = None


class PairViewsDTO(BaseModel):
    """Agent-chosen active view panels (friction 5).

    ``views`` is an explicit allow-list of view ids (e.g. ``["timeseries",
    "navigator"]``); panels not listed are hidden and their queries never
    fire. ``None`` restores "all available views on".
    """

    model_config = ConfigDict(extra="forbid")

    views: list[str] | None = None


class PairEventStreamsDTO(BaseModel):
    """Agent-chosen event-stream overlay set (D4R friction A).

    ``streams`` are stream names in draw order; all of them get pinned onto
    the timeseries overlay (and the first becomes the active table stream).
    ``None`` releases agent control — the user's own pin set stays.
    """

    model_config = ConfigDict(extra="forbid")

    streams: list[str] | None = None


class PairActiveTensorDTO(BaseModel):
    """Switch the tensor the workspace views render."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)


class PairEventStepDTO(BaseModel):
    """Step the cursor to the next/previous event of a stream (friction 6).

    ``window_s``: when set, the viewport re-centers on the event with this
    width; when omitted, the current viewport width is preserved (falling
    back to 3 s when no viewport was ever set).
    """

    model_config = ConfigDict(extra="forbid")

    stream: str = Field(min_length=1)
    direction: Literal["next", "prev"] = "next"
    window_s: float | None = Field(default=None, gt=0.0)
    # Attribute filter (round-2 friction 3): a pandas ``DataFrame.query``
    # expression over the stream's columns, e.g.
    # ``"dg_over_ca1 < 2 & above_h & -90 <= phase <= 0"``. Note pandas ``in``
    # is MEMBERSHIP (``x in [1, 2]``), not a range — use chained comparison
    # for ranges. A bad expression is a 400 naming the error.
    where: str | None = None
    # Brainstate filter: keep only events whose time falls in this state's
    # intervals (per the session's brainstate track), e.g. ``"NREM"``.
    state: str | None = None
    # Past the last (or before the first) event: wrap to the other end
    # instead of returning stepped=False with the state untouched.
    wrap: bool = False


class PairEventStepResultDTO(BaseModel):
    """Reply for POST /pair/event_step."""

    stream: str
    event_id: str | None = None
    time: float | None = None
    stepped: bool = False
    n_events: int = Field(ge=0)
    # Events matching the where/state filter (== n_events when unfiltered).
    n_matching: int | None = None
    # Echo of the applied filter, for read-back/provenance.
    where: str | None = None
    state: str | None = None
    # The stepped-to event's full row (all attribute columns, JSON-coerced) —
    # lets the agent narrate "this ripple: DG/CA1 0.8, phase −60°" without a
    # second query. None when stepped is False.
    record: dict[str, Any] | None = None
    selection: SelectionDTO | None = None
    viewport: ViewportDTO | None = None


class PairFidelityDTO(BaseModel):
    """What the last time-windowed slice ACTUALLY served for one tensor.

    The pair-mode "plausible but wrong display" guard (round-2 friction 6):
    a driving agent can read back the effective sample rate, the decimation
    factor versus the native rate, the units, and the display mode, instead
    of trusting that a rendered trace is full fidelity.
    """

    view_type: str
    window_s: float | None = None
    n_time: int | None = None
    effective_fs: float | None = None
    native_fs: float | None = None
    # native_fs / effective_fs (>= 1.0 means decimated); None when unknown.
    decimation: float | None = None
    units: str | None = None
    display_mode: str = "zscore"
    downsample: str = "minmax"


class PairLayoutDTO(BaseModel):
    """PUT /pair/layout — grid preset + per-panel tensor routing (friction 4).

    ``grid_layout`` picks a view-grid preset (``probe_lanes`` = ECoG + NPX
    lanes on the shared time axis). ``panel_tensors`` maps slot ids (e.g.
    ``timeseries``, ``timeseries_npx``, ``depth_map``, ``spectrogram_npx``)
    to registered tensor names — unknown tensors are a 400. Omitted fields
    leave that half untouched; ``panel_tensors={}`` clears the overrides.
    """

    grid_layout: (
        Literal["default", "signal_space", "spectral", "events", "probe_lanes"] | None
    ) = None
    panel_tensors: dict[str, str] | None = None
    # Per-row height weights (row id → flex-grow weight, round 5 (c)); e.g.
    # {"cortex": 2, "hippocampus": 3} in probe_lanes. None leaves them; {}
    # resets to equal heights.
    row_weights: dict[str, float] | None = None


class PairTimeOffsetDTO(BaseModel):
    """PUT /pair/time_offset/{tensor} — view this tensor shifted by offset_s.

    Day-comparison lanes (round 4 #1): sessions never share absolute time, so
    a lane routed at another day's tensor showed nothing. With an offset, a
    request for window [t0, t1] reads the tensor at [t0+offset, t1+offset]
    and the returned time coords are shifted back — the tensor behaves as if
    it lived on the shared axis. Event-align two days by setting
    ``offset_s = other_day_event_t - this_day_event_t``. ``0`` clears.
    """

    offset_s: float = 0.0


class PairBandDTO(BaseModel):
    """PUT /pair/band — the timeseries band-filter overlay (round 5 (b)).

    ``lo_hz``/``hi_hz`` set a custom band (e.g. 0.5–4 for slow waves,
    120–250 for ripples); both ``None`` turns the overlay off. Applies to
    the timeseries panels globally (per-row subsets are future work).
    """

    lo_hz: float | None = Field(default=None, gt=0.0)
    hi_hz: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _both_or_neither(self) -> "PairBandDTO":
        if (self.lo_hz is None) != (self.hi_hz is None):
            raise ValueError("set both lo_hz and hi_hz, or neither (off)")
        if self.lo_hz is not None and self.hi_hz is not None and self.hi_hz <= self.lo_hz:
            raise ValueError("hi_hz must exceed lo_hz")
        return self


class PairEventFilterDTO(BaseModel):
    """PUT /pair/event_filter — persist a filter for stepping + averaging.

    Applied to event_average and as the DEFAULT for event_step (explicit
    per-call where/state win). Both None clears.
    """

    where: str | None = None
    state: str | None = None


class PairTimeAxisDTO(BaseModel):
    """PUT /pair/time_axis — how timeseries x ticks read.

    ``"event"``: ticks show t − cursor ("0 = event" after an event_step, on
    EVERY lane — including offset day lanes, whose aligned event sits at the
    same shared-axis cursor). ``"absolute"``: raw recording seconds.
    """

    mode: Literal["absolute", "event"] = "absolute"


class PairSidebarDTO(BaseModel):
    """PUT /pair/sidebar — point the user's sidebar at a tab (e.g. the event
    table) so the agent can bring a non-grid panel on screen."""

    tab: Literal["explore", "graph", "tensors", "events", "pipeline"]


class PairUiDTO(BaseModel):
    """Snapshot of the shared pair-session UI state + a change counter.

    ``rev`` increments on every published state change; a cheap poll of this
    endpoint is the SSE fallback for proxy chains that buffer event streams.
    """

    rev: int = Field(ge=0)
    selection: SelectionDTO
    viewport: ViewportDTO
    active_tensor: str | None = None
    visible_channels: list[int] | None = None
    active_views: list[str] | None = None
    event_streams: list[str] | None = None
    display: dict[str, PairDisplayDTO] = Field(default_factory=dict)
    # Per-tensor fidelity of the last served time-windowed slice (friction 6).
    fidelity: dict[str, PairFidelityDTO] = Field(default_factory=dict)
    # Agent-chosen sidebar tab, or None = untouched (friction 2: event table).
    sidebar_tab: str | None = None
    # Agent-chosen grid preset + per-slot tensor routing (friction 4).
    grid_layout: str | None = None
    panel_tensors: dict[str, str] = Field(default_factory=dict)
    # View ids the ACTIVE tensor supports (server-side ids; the frontend
    # expands "psd_live" into its three sub-views). Lets an agent see that
    # e.g. spatial_map is inapplicable to a (time, channel) tensor instead
    # of silently listing it as active (D4R round-2 (c)).
    available_views: list[str] | None = None
    # Per-tensor view-time offsets (round 4 #1 — event-aligned day lanes).
    time_offsets: dict[str, float] = Field(default_factory=dict)
    # Band-filter overlay [lo_hz, hi_hz], or None = off (round 5 (b)).
    band: tuple[float, float] | None = None
    # Per-row height weights (round 5 (c)).
    row_weights: dict[str, float] = Field(default_factory=dict)
    # Persistent event filter for stepping + averaging, or None.
    event_filter: dict[str, str | None] | None = None
    # Timeseries x-tick mode: "absolute" | "event" (t − cursor, 0 = event).
    time_axis: str = "absolute"
