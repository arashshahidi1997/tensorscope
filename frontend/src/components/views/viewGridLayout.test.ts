import { describe, expect, it } from "vitest";
import {
  DEFAULT_SLOT_LAYOUT,
  EVENTS_LAYOUT,
  slotBasisPct,
  type ViewRow,
} from "./viewGridLayout";

const signalRow = DEFAULT_SLOT_LAYOUT.rows[0]; // timeseries 0.6 | spatial_map/depth_map 0.4
const tsSlot = signalRow.slots[0];
const spatialSlot = signalRow.slots[1];

describe("slotBasisPct — visible slots reclaim hidden siblings' width", () => {
  it("keeps designed fractions while every region is visible", () => {
    const active = new Set(["timeseries", "spatial_map"]);
    expect(slotBasisPct(signalRow, tsSlot, active)).toBeCloseTo(60);
    expect(slotBasisPct(signalRow, spatialSlot, active)).toBeCloseTo(40);
  });

  it("expands the lone visible view to the full row", () => {
    // Agent pins only the timeseries (set_views) — the empty 40% spatial
    // column must be reclaimed instead of stranded (D4R nit, 2026-12-02).
    const active = new Set(["timeseries"]);
    expect(slotBasisPct(signalRow, tsSlot, active)).toBeCloseTo(100);
  });

  it("does not double-count mutually-exclusive slots sharing a region", () => {
    // spatial_map and depth_map share the right region (a tensor is grid OR
    // linear); the row total is 1.0, not 1.4, so full visibility of either
    // pairing keeps 60/40.
    const active = new Set(["timeseries", "depth_map"]);
    expect(slotBasisPct(signalRow, tsSlot, active)).toBeCloseTo(60);
    expect(slotBasisPct(signalRow, signalRow.slots[2], active)).toBeCloseTo(40);
  });

  it("keeps a deliberately under-full row at its designed width", () => {
    // The event row is a single 0.6 slot by design ("full width was
    // unnecessarily wide") — nothing is hidden, so nothing is reclaimed.
    const triggeredRow = EVENTS_LAYOUT.rows[1];
    const active = new Set(["event_average"]);
    expect(slotBasisPct(triggeredRow, triggeredRow.slots[0], active)).toBeCloseTo(60);
  });

  it("caps at 100% and survives an empty active set", () => {
    const wide: ViewRow = {
      id: "w",
      label: "w",
      slots: [
        { viewId: "a", region: "left", widthFraction: 0.9 },
        { viewId: "b", region: "right", widthFraction: 0.9 },
      ],
      minHeight: 100,
    };
    expect(slotBasisPct(wide, wide.slots[0], new Set(["a"]))).toBeCloseTo(100);
    // Inactive-everything fallback: the designed fraction, no NaN/Infinity.
    expect(slotBasisPct(signalRow, tsSlot, new Set())).toBeCloseTo(60);
  });
});
