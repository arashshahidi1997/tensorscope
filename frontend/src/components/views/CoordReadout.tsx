/**
 * CoordReadout — a small "@ …" chip overlaid on a plot's corner showing the
 * current selected (or hovered) coordinate for that view: time / freq for the
 * time-axis plots, AP·ML (or channel) for the spatial plots. Absolute overlay
 * with `pointer-events: none`, so it never consumes layout width or blocks the
 * canvas beneath. Host must be `position: relative`.
 */
import type { CSSProperties } from "react";
import type { SelectionDTO } from "../../api/types";

export function CoordReadout({
  text,
  muted = false,
  style,
}: {
  /** Already-formatted coordinate string, e.g. "2.006 s · 12.5 Hz". */
  text: string | null;
  /** Dim it slightly when showing the selected (not actively-hovered) value. */
  muted?: boolean;
  style?: CSSProperties;
}) {
  if (!text) return null;
  return (
    <div
      aria-hidden
      style={{
        position: "absolute",
        bottom: 4,
        left: 4,
        zIndex: 6,
        pointerEvents: "none",
        fontSize: 11,
        lineHeight: 1.3,
        color: muted ? "#8b949e" : "#c9d1d9",
        background: "rgba(13,17,23,0.66)",
        padding: "1px 6px",
        borderRadius: 4,
        whiteSpace: "nowrap",
        fontVariantNumeric: "tabular-nums",
        userSelect: "none",
        ...style,
      }}
    >
      <span style={{ opacity: 0.55, marginRight: 3 }}>@</span>
      {text}
    </div>
  );
}

/** Format a time value in seconds for the readout. */
export function fmtTime(s: number | null | undefined): string | null {
  return s != null && Number.isFinite(s) ? `${s.toFixed(3)} s` : null;
}

/** Format a frequency in Hz for the readout. */
export function fmtFreq(f: number | null | undefined): string | null {
  return f != null && Number.isFinite(f) && f > 0 ? `${f.toFixed(1)} Hz` : null;
}

/** Join the present parts with " · ". */
export function joinCoords(parts: Array<string | null | undefined>): string | null {
  const present = parts.filter((p): p is string => !!p);
  return present.length ? present.join(" · ") : null;
}

// ---------------------------------------------------------------------------
// Codimension readout
//
// A view renders only some of its tensor's dimensions as on-screen axes; the
// rest are reduced to a single coordinate ("sliced"). The "@ …" chip reports
// those *sliced* codimensions — e.g. an AP×ML spatial map of a
// (time, freq, AP, ML) tensor shows "time=2.006 s · freq=12.5 Hz", telling the
// user which time/freq slice they're looking at.
// ---------------------------------------------------------------------------

type DimCategory = "time" | "freq" | "spatial";

/** Classify a dim name into a broad category (case-insensitive). */
function categorizeDim(dim: string): DimCategory {
  const d = dim.toLowerCase();
  if (d === "time") return "time";
  if (d === "freq" || d === "frequency") return "freq";
  return "spatial"; // AP, ML, channel, depth, shank, x/y/z, region, …
}

/**
 * Per-view: which dim-categories are NOT a point-slice the readout should
 * report — either rendered as an on-screen axis, or reduced/aggregated (mean)
 * rather than sliced at the cursor. Every tensor dim whose category is absent
 * here is a genuine sliced codimension and gets reported.
 *
 * We deliberately list aggregated categories too (e.g. the channel a
 * spectrogram collapses, the space a PSD curve means over), so the "@ …" chip
 * never claims a single coordinate for a dimension that was averaged away.
 * Keyed by view *type* (slot.viewId), not the slot key.
 */
const VIEW_NON_CODIM_CATEGORIES: Record<string, DimCategory[]> = {
  // Time × space, slicing freq at the cursor.
  timeseries: ["time", "spatial"],
  timeseries_npx: ["time", "spatial"],
  depth_map: ["time", "spatial"],
  raster: ["time", "spatial"],
  // Spatial frame at the cursor, slicing time + freq.
  spatial_map: ["spatial"],
  psd_spatial: ["spatial"],
  propagation_frame: ["spatial"],
  // Aggregating views: time/freq are axes and space is reduced (mean) or the
  // channel is collapsed — nothing is point-sliced, so no readout.
  spectrogram: ["time", "freq", "spatial"],
  spectrogram_live: ["time", "freq", "spatial"],
  psd_heatmap: ["time", "freq", "spatial"],
  psd_curve: ["time", "freq", "spatial"],
  psd_average: ["time", "freq", "spatial"],
  navigator: ["time", "spatial"],
  hypnogram: ["time", "spatial"],
};

/**
 * Codimensions a view slices that are NOT literal tensor dims. psd_spatial
 * renders AP×ML at one *selected* frequency, so freq is a sliced codimension
 * even when the PSD is computed on the fly from a (time, AP, ML) tensor with no
 * stored freq dim. Keyed by view type.
 */
const IMPLIED_CODIM_CATEGORIES: Record<string, DimCategory[]> = {
  psd_spatial: ["freq"],
};

/** Current sliced coordinate value for a codimension, formatted, or null. */
function fmtDimValue(dim: string, selection: SelectionDTO): string | null {
  switch (categorizeDim(dim)) {
    case "time":
      return Number.isFinite(selection.time) ? `${selection.time.toFixed(3)} s` : null;
    case "freq":
      return Number.isFinite(selection.freq) ? `${selection.freq.toFixed(1)} Hz` : null;
    case "spatial": {
      const d = dim.toLowerCase();
      if (d === "ap") return Number.isFinite(selection.ap) ? `${selection.ap}` : null;
      if (d === "ml") return Number.isFinite(selection.ml) ? `${selection.ml}` : null;
      if (d === "channel")
        return selection.channel != null && Number.isFinite(selection.channel)
          ? `${selection.channel}`
          : null;
      return null; // dim we don't track a cursor for (depth, shank, …)
    }
  }
}

/**
 * Build the "@ …" text for a view: the tensor's sliced codimensions with their
 * current coordinate values, e.g. "time=2.006 s · freq=12.5 Hz". Returns null
 * when the view has no sliced codimensions (or none with a known value).
 */
export function codimReadout(
  viewType: string,
  tensorDims: string[] | undefined,
  selection: SelectionDTO | undefined,
): string | null {
  if (!selection) return null;
  const nonCodim = VIEW_NON_CODIM_CATEGORIES[viewType];
  if (!nonCodim) return null;
  const parts: string[] = [];
  const emitted = new Set<DimCategory>();
  for (const dim of tensorDims ?? []) {
    const cat = categorizeDim(dim);
    if (nonCodim.includes(cat)) continue; // axis or aggregated
    const value = fmtDimValue(dim, selection);
    if (value != null) {
      parts.push(`${dim}=${value}`);
      emitted.add(cat);
    }
  }
  // Implied (computed) codimensions not present as literal dims.
  for (const cat of IMPLIED_CODIM_CATEGORIES[viewType] ?? []) {
    if (emitted.has(cat) || nonCodim.includes(cat)) continue;
    const value = fmtDimValue(cat, selection); // cat name ("freq") categorizes correctly
    if (value != null) {
      parts.push(`${cat}=${value}`);
      emitted.add(cat);
    }
  }
  return parts.length ? parts.join(" · ") : null;
}
