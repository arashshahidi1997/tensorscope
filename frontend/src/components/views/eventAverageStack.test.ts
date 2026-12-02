import { describe, expect, it } from "vitest";
import { stackEventAverageSeries } from "./eventAverageStack";

const row = (amp: number, n = 100) => ({
  values: Array.from({ length: n }, (_, i) => amp * Math.sin((i / n) * 6.28)),
});

describe("stackEventAverageSeries — laminar stacking (D4R round 5 (a))", () => {
  it("spaces rows by k× the median robust amplitude, row 0 on top", () => {
    const layout = stackEventAverageSeries([row(10), row(10), row(10)]);
    expect(layout.rowOffset).toBeGreaterThan(0);
    // Row 0 gets the LARGEST offset (top), last row sits at 0.
    expect(layout.offsets[0]).toBeCloseTo(2 * layout.rowOffset);
    expect(layout.offsets[1]).toBeCloseTo(layout.rowOffset);
    expect(layout.offsets[2]).toBe(0);
  });

  it("one big outlier row does not blow up the spacing (median amp)", () => {
    const a = stackEventAverageSeries([row(10), row(10), row(1000)]);
    const b = stackEventAverageSeries([row(10), row(10), row(10)]);
    expect(a.rowOffset).toBeLessThan(5 * b.rowOffset);
  });

  it("single series and flat input stack to zero offsets", () => {
    expect(stackEventAverageSeries([row(10)]).offsets).toEqual([0]);
    const flat = stackEventAverageSeries([
      { values: [1, 1, 1] },
      { values: [2, 2, 2] },
    ]);
    expect(flat.offsets).toEqual([0, 0]);
    expect(flat.rowOffset).toBe(0);
  });

  it("ignores NaN gaps when estimating amplitude", () => {
    const vals = Array.from({ length: 100 }, (_, i) =>
      i % 7 === 0 ? NaN : 20 * Math.sin(i / 8),
    );
    const layout = stackEventAverageSeries([{ values: vals }, { values: vals }]);
    expect(layout.rowOffset).toBeGreaterThan(0);
    expect(Number.isFinite(layout.offsets[0])).toBe(true);
  });
});
