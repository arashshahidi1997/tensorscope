import { describe, it, expect } from "vitest";
import { seriesKeyFlatId } from "./timeseriesMask";

describe("seriesKeyFlatId (ML-major, ADR-0012)", () => {
  it("maps a flat channel key to its index", () => {
    expect(seriesKeyFlatId("ch-5", 0)).toBe(5);
    expect(seriesKeyFlatId("ch-0", 99)).toBe(0);
  });

  it("maps a grid key ap-A-ml-M to ml*nAP + ap", () => {
    // nAP=3 → (ap=1, ml=2) = 2*3 + 1 = 7
    expect(seriesKeyFlatId("ap-1-ml-2", 3)).toBe(7);
    // (ap=0, ml=0) = 0
    expect(seriesKeyFlatId("ap-0-ml-0", 3)).toBe(0);
    // (ap=2, ml=0) = 2 ; (ap=0, ml=1) = 3  — distinct, AP-minor
    expect(seriesKeyFlatId("ap-2-ml-0", 3)).toBe(2);
    expect(seriesKeyFlatId("ap-0-ml-1", 3)).toBe(3);
  });

  it("returns null for a non-channel key", () => {
    expect(seriesKeyFlatId("signal", 3)).toBeNull();
    expect(seriesKeyFlatId("", 3)).toBeNull();
  });
});
