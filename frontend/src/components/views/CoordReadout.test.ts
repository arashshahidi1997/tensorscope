import { describe, it, expect } from "vitest";
import { codimReadout } from "./CoordReadout";
import type { SelectionDTO } from "../../api/types";

const sel: SelectionDTO = { time: 2.006, freq: 12.5, ap: 3, ml: 7, channel: 4 };

describe("codimReadout", () => {
  it("reports sliced time + freq for an AP×ML spatial map", () => {
    // (time, freq, AP, ML): spatial_map shows AP/ML, so time & freq are sliced.
    expect(codimReadout("spatial_map", ["time", "freq", "AP", "ML"], sel)).toBe(
      "time=2.006 s · freq=12.5 Hz",
    );
  });

  it("reports only time when the tensor has no freq dim", () => {
    expect(codimReadout("spatial_map", ["time", "AP", "ML"], sel)).toBe("time=2.006 s");
  });

  it("returns null when nothing is sliced (all dims are axes)", () => {
    // timeseries shows time + spatial(channel) → (time, channel) has no codims.
    expect(codimReadout("timeseries", ["time", "channel"], sel)).toBeNull();
  });

  it("reports freq for a timeseries of a (time, freq, channel) tensor", () => {
    expect(codimReadout("timeseries", ["time", "freq", "channel"], sel)).toBe("freq=12.5 Hz");
  });

  it("stays silent for aggregating views (spectrogram/navigator collapse channels)", () => {
    // The spectrogram collapses the channel dim (selected/averaged), so there
    // is no honest single coordinate to report.
    expect(codimReadout("spectrogram", ["time", "channel"], sel)).toBeNull();
    expect(codimReadout("navigator", ["time", "channel"], sel)).toBeNull();
    expect(codimReadout("psd_curve", ["time", "freq", "channel"], sel)).toBeNull();
  });

  it("reports time+freq (not the displayed AP/ML) for psd_spatial", () => {
    expect(codimReadout("psd_spatial", ["time", "freq", "AP", "ML"], sel)).toBe(
      "time=2.006 s · freq=12.5 Hz",
    );
  });

  it("reports an implied freq for psd_spatial computed from a (time, AP, ML) tensor", () => {
    // No literal freq dim — psd_spatial still slices to a selected frequency.
    expect(codimReadout("psd_spatial", ["time", "AP", "ML"], sel)).toBe(
      "time=2.006 s · freq=12.5 Hz",
    );
  });

  it("skips codimensions with no tracked cursor value", () => {
    // 'depth' is spatial but has no selection cursor → omitted.
    expect(codimReadout("spectrogram", ["time", "freq", "depth"], sel)).toBeNull();
  });

  it("returns null for unknown view types / empty dims / no selection", () => {
    expect(codimReadout("mystery_view", ["time", "AP"], sel)).toBeNull();
    expect(codimReadout("spatial_map", [], sel)).toBeNull();
    expect(codimReadout("spatial_map", ["time", "AP", "ML"], undefined)).toBeNull();
  });
});
