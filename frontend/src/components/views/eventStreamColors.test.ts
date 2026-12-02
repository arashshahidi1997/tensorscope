import { describe, expect, it } from "vitest";
import {
  EVENT_STREAM_PALETTE,
  buildStreamColorMap,
  getStreamColor,
} from "./eventStreamColors";

const metas = [
  { name: "ripples", style: { color: "#ff0000" } },
  { name: "spindles", style: null },
  { name: "slowwaves" },
];

describe("event stream colors — explicit style vs pin-order palette", () => {
  it("palette-colors by pin position when no metas are given", () => {
    const m = buildStreamColorMap(["a", "b"]);
    expect(m.get("a")).toBe(EVENT_STREAM_PALETTE[0]);
    expect(m.get("b")).toBe(EVENT_STREAM_PALETTE[1]);
  });

  it("an explicit style colour wins over the palette", () => {
    const m = buildStreamColorMap(["ripples", "spindles"], metas);
    expect(m.get("ripples")).toBe("#ff0000");
    expect(m.get("spindles")).toBe(EVENT_STREAM_PALETTE[1]);
  });

  it("a styled stream does not shift its neighbours' palette hues", () => {
    // spindles is pinned second → second hue, whether or not ripples
    // carries its own colour.
    const withStyles = buildStreamColorMap(["ripples", "spindles", "slowwaves"], metas);
    const without = buildStreamColorMap(["ripples", "spindles", "slowwaves"]);
    expect(withStyles.get("spindles")).toBe(without.get("spindles"));
    expect(withStyles.get("slowwaves")).toBe(without.get("slowwaves"));
  });

  it("getStreamColor matches the map and falls back for unpinned streams", () => {
    expect(getStreamColor("ripples", ["ripples"], metas)).toBe("#ff0000");
    expect(getStreamColor("spindles", ["ripples", "spindles"], metas)).toBe(
      EVENT_STREAM_PALETTE[1],
    );
    // Unpinned + unstyled → last palette hue (never undefined).
    expect(getStreamColor("ghost", [], metas)).toBe(
      EVENT_STREAM_PALETTE[EVENT_STREAM_PALETTE.length - 1],
    );
    // Unpinned but styled → still its own colour.
    expect(getStreamColor("ripples", [], metas)).toBe("#ff0000");
  });

  it("ignores an empty style colour string", () => {
    const m = buildStreamColorMap(["x"], [{ name: "x", style: { color: "" } }]);
    expect(m.get("x")).toBe(EVENT_STREAM_PALETTE[0]);
  });
});
