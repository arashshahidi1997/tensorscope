import { describe, expect, it } from "vitest";
import { describeSliceFidelity, parseRowOffsetUnits } from "./sliceFidelity";

/** Uniform time axis helper: n samples at fs Hz. */
function timesAt(fs: number, n: number): number[] {
  return Array.from({ length: n }, (_, i) => i / fs);
}

describe("describeSliceFidelity — the plausible-but-wrong-display guard", () => {
  it("reports full rate when served ≈ native", () => {
    const label = describeSliceFidelity(timesAt(1250, 1251), 1250, "uV");
    expect(label).toBe("full rate 1.3 kHz · µV");
  });

  it("flags decimation with the ≈factor and both rates", () => {
    // Served at ~78 Hz from a 1250 Hz recording → ≈16× decimated.
    const label = describeSliceFidelity(timesAt(78.125, 79), 1250, "uV");
    expect(label).toContain("⚠");
    expect(label).toContain("≈16× decimated");
    expect(label).toContain("78 Hz shown");
    expect(label).toContain("µV");
  });

  it("accepts a numeric-string fs attr and sub-kHz formatting", () => {
    const label = describeSliceFidelity(timesAt(100, 101), "100", "mV");
    expect(label).toBe("full rate 100 Hz · mV");
  });

  it("says the native rate is unknown instead of guessing", () => {
    const label = describeSliceFidelity(timesAt(100, 101), undefined, "uV");
    expect(label).toContain("native rate unknown");
  });

  it("is loud about missing units", () => {
    const label = describeSliceFidelity(timesAt(1250, 1251), 1250, null);
    expect(label).toContain("units unknown");
  });

  it("returns null when there is nothing to describe", () => {
    expect(describeSliceFidelity([], 1250, "uV")).toBeNull();
    expect(describeSliceFidelity([0.5], 1250, "uV")).toBeNull();
    expect(describeSliceFidelity([1.0, 1.0], 1250, "uV")).toBeNull(); // zero span
  });
});

describe("parseRowOffsetUnits", () => {
  it("reads the native offset", () => {
    expect(parseRowOffsetUnits(["native_offset(offset=812.5, gain=1.0)"])).toBe(812.5);
  });
  it("reads the zscore scale", () => {
    expect(parseRowOffsetUnits(["zscore_offset(scale=3.0)"])).toBe(3);
  });
  it("returns null when no stacked transform ran", () => {
    expect(parseRowOffsetUnits(["bandpass(1,4)"])).toBeNull();
    expect(parseRowOffsetUnits([])).toBeNull();
  });
});
