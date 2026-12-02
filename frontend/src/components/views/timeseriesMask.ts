/**
 * Pure helpers for channel masking in the timeseries view (ADR-0012).
 * Kept separate from TimeseriesSliceView so they're testable without pulling in
 * uPlot / React (node-env vitest).
 */

/**
 * Map a timeseries series key to its ML-major channel flat id, or null if the
 * key isn't a channel/grid trace. `ch-N` → N; `ap-A-ml-M` → M*nAP + A.
 */
export function seriesKeyFlatId(key: string, nAP: number): number | null {
  const ch = /^ch-(\d+)$/.exec(key);
  if (ch) return Number(ch[1]);
  const g = /^ap-(\d+)-ml-(\d+)$/.exec(key);
  if (g) return Number(g[2]) * nAP + Number(g[1]);
  return null;
}
