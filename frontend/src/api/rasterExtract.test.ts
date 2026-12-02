// @vitest-environment node
import { describe, expect, it } from "vitest";
import { extractEventAverage, extractRaster, type DecodedSlice } from "./arrow";

function decoded(rows: Array<Record<string, unknown>>, columns: string[]): DecodedSlice {
  return { columns, rows };
}

describe("extractRaster — string channel coords (D4R round 3 #3)", () => {
  it("builds the image from string channel labels, ordered by depth", () => {
    // A probe whose channel coord is string labels; depth orders the rows.
    // This used to decode to zero channels ("No raster data") because the
    // extractor numeric-coerced the channel key.
    const d = decoded(
      [
        { channel: "pyr +60 um", depth: -60, time: 0.0, value: 1 },
        { channel: "pyr +60 um", depth: -60, time: 0.1, value: 2 },
        { channel: "dg -400 um", depth: 400, time: 0.0, value: 3 },
        { channel: "dg -400 um", depth: 400, time: 0.1, value: 4 },
        { channel: "pyr 0 um", depth: 0, time: 0.0, value: 5 },
        { channel: "pyr 0 um", depth: 0, time: 0.1, value: 6 },
      ],
      ["channel", "depth", "time", "value"],
    );
    const r = extractRaster(d);
    expect(r.nChannels).toBe(3);
    expect(r.nTime).toBe(2);
    expect(r.depths).toEqual([-60, 0, 400]); // dorsal → ventral
    // Row-major values follow the depth order.
    expect(Array.from(r.values)).toEqual([1, 2, 5, 6, 3, 4]);
  });

  it("keeps numeric channel behaviour unchanged (ids, depth sort)", () => {
    const d = decoded(
      [
        { channel: 2, time: 0.0, value: 30 },
        { channel: 0, time: 0.0, value: 10 },
        { channel: 1, time: 0.0, value: 20 },
      ],
      ["channel", "time", "value"],
    );
    const r = extractRaster(d);
    expect(r.channels).toEqual([0, 1, 2]); // sorted by id when no depth
    expect(Array.from(r.values)).toEqual([10, 20, 30]);
    expect(r.depths).toBeNull();
  });

  it("string labels without depth keep insertion order", () => {
    const d = decoded(
      [
        { channel: "ECoG grid mean", time: 0.0, value: 1 },
        { channel: "npix +60 um", time: 0.0, value: 2 },
      ],
      ["channel", "time", "value"],
    );
    const r = extractRaster(d);
    expect(r.nChannels).toBe(2);
    expect(Array.from(r.values)).toEqual([1, 2]);
  });
});

describe("extractEventAverage — string channel coords (D4R round 3 #4)", () => {
  it("keeps one series per string channel label instead of merging all", () => {
    const d = decoded(
      [
        { channel: "pyr 0 um", lag: -0.1, value: 1 },
        { channel: "pyr 0 um", lag: 0.0, value: 2 },
        { channel: "dg -400 um", lag: -0.1, value: 3 },
        { channel: "dg -400 um", lag: 0.0, value: 4 },
      ],
      ["channel", "lag", "value"],
    );
    const avg = extractEventAverage(d);
    expect(avg.series).toHaveLength(2);
    expect(avg.series.map((s) => s.label).sort()).toEqual(["dg -400 um", "pyr 0 um"]);
    expect(avg.lags).toEqual([-0.1, 0]);
  });
});
