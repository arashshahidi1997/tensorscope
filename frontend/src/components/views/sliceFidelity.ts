/**
 * On-screen slice-fidelity description — the "plausible but wrong display"
 * guard (pair round-2 friction 6). A decimated or unit-less trace looks just
 * like a full-rate µV one; this derives, from the DECODED slice itself, what
 * rate is actually on screen and how it compares to the tensor's native rate.
 */

/** Parse a numeric attr that may arrive as number or string (never cast). */
function toFiniteNumber(raw: unknown): number | null {
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  if (typeof raw === "string") {
    const v = parseFloat(raw);
    return Number.isFinite(v) ? v : null;
  }
  return null;
}

function formatRate(hz: number): string {
  if (hz >= 1000) {
    const k = hz / 1000;
    return `${k >= 10 ? Math.round(k) : Math.round(k * 10) / 10} kHz`;
  }
  return `${hz >= 10 ? Math.round(hz) : Math.round(hz * 10) / 10} Hz`;
}

function formatUnits(raw: unknown): string {
  if (typeof raw === "string" && raw.length > 0) {
    return /^u[vV]$/.test(raw) ? "µV" : raw;
  }
  // Loudly absent — an unlabeled axis is exactly what this chip guards against.
  return "units unknown";
}

/**
 * One-line fidelity label for the served timeseries window, or null while
 * there is nothing to describe (fewer than 2 samples).
 *
 * - effective rate comes from the decoded time coord (what IS on screen);
 * - native rate from the tensor's `fs` attr (via slice metadata attrs);
 * - a >5% gap is flagged as `≈N× decimated`, matching min/max-envelope LOD
 *   serving where the drawn envelope is honest but sub-rate.
 */
export function describeSliceFidelity(
  times: ArrayLike<number>,
  nativeFsRaw: unknown,
  unitsRaw: unknown,
): string | null {
  const n = times.length;
  if (n < 2) return null;
  const span = Number(times[n - 1]) - Number(times[0]);
  if (!(span > 0)) return null;
  const effectiveFs = (n - 1) / span;
  const units = formatUnits(unitsRaw);
  const nativeFs = toFiniteNumber(nativeFsRaw);
  if (nativeFs !== null && nativeFs > 0) {
    const decim = nativeFs / effectiveFs;
    if (decim > 1.05) {
      const decimStr = decim >= 10 ? `${Math.round(decim)}` : `${Math.round(decim * 10) / 10}`;
      return `⚠ ${formatRate(effectiveFs)} shown — ≈${decimStr}× decimated from ${formatRate(nativeFs)} · ${units}`;
    }
    return `full rate ${formatRate(nativeFs)} · ${units}`;
  }
  return `${formatRate(effectiveFs)} shown (native rate unknown) · ${units}`;
}

/**
 * Per-row stacking offset (display units) from the server's
 * display_transforms provenance — `native_offset(offset=U, …)` or
 * `zscore_offset(scale=U)`. Null when no stacked transform ran. Used to
 * re-stack agent-picked rows onto consecutive slots (sparse picks otherwise
 * keep index-sized gaps).
 */
export function parseRowOffsetUnits(transforms: readonly unknown[]): number | null {
  for (const t of transforms) {
    const str = String(t);
    const m =
      /^native_offset\(offset=([-+0-9.eE]+)/.exec(str) ??
      /^zscore_offset\(scale=([-+0-9.eE]+)\)/.exec(str);
    if (m) {
      const v = parseFloat(m[1]);
      if (Number.isFinite(v)) return v;
    }
  }
  return null;
}
