/**
 * Stacked layout for multi-row event averages (D4R round 5 (a)): a probe's
 * per-depth event-locked means read as a laminar profile only when the rows
 * are stacked like the timeseries, not overlaid on one axis. Pure logic so
 * the canvas-drawn view keeps real unit coverage (jsdom can't render it).
 */

/** Robust per-series amplitude: IQR/1.349 of the finite values (≈ robust std). */
function robustAmp(values: ArrayLike<number>): number {
  const finite: number[] = [];
  for (let i = 0; i < values.length; i++) {
    const v = Number(values[i]);
    if (Number.isFinite(v)) finite.push(v);
  }
  if (finite.length < 2) return 0;
  finite.sort((a, b) => a - b);
  const q = (f: number) => finite[Math.min(finite.length - 1, Math.floor(f * finite.length))];
  return (q(0.75) - q(0.25)) / 1.349;
}

export type StackLayout = {
  /** Additive offset per series (same order as the input). Row 0 on top. */
  offsets: number[];
  /** The per-row spacing used (display units). */
  rowOffset: number;
};

/**
 * Per-series additive offsets that stack rows top-to-bottom (row 0 on top,
 * matching the timeseries), spaced by `k`× the median robust row amplitude.
 * Returns zero offsets for a single series or degenerate (all-flat) input.
 */
export function stackEventAverageSeries(
  series: ReadonlyArray<{ values: ArrayLike<number> }>,
  k = 4,
): StackLayout {
  const m = series.length;
  if (m < 2) return { offsets: series.map(() => 0), rowOffset: 0 };
  const amps = series.map((s) => robustAmp(s.values)).filter((a) => a > 0);
  if (amps.length === 0) return { offsets: series.map(() => 0), rowOffset: 0 };
  amps.sort((a, b) => a - b);
  const rowOffset = k * amps[Math.floor(amps.length / 2)];
  return {
    offsets: series.map((_, j) => (m - 1 - j) * rowOffset),
    rowOffset,
  };
}
