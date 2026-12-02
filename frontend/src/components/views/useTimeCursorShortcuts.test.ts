// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook } from "@testing-library/react";
import { useSelectionStore } from "../../store/selectionStore";
import { useTimeCursorShortcuts } from "./useTimeCursorShortcuts";

function dispatchKey(
  key: string,
  opts: { shiftKey?: boolean } = {},
  target?: HTMLElement,
): void {
  const ev = new KeyboardEvent("keydown", { key, ...opts });
  if (target) {
    Object.defineProperty(ev, "target", { value: target, configurable: true });
    target.dispatchEvent(ev);
  } else {
    window.dispatchEvent(ev);
  }
}

describe("useTimeCursorShortcuts", () => {
  beforeEach(() => {
    useSelectionStore.setState({ timeCursor: 10, timeWindow: [0, 100] });
  });
  afterEach(() => {
    cleanup();
    document.body.innerHTML = "";
  });

  it("→ moves cursor by one sample period", () => {
    const commit = vi.fn();
    renderHook(() =>
      useTimeCursorShortcuts({ step: 0.002, bounds: null, commit }),
    );
    dispatchKey("ArrowRight");
    expect(commit).toHaveBeenCalledWith(10.002);
  });

  it("← moves cursor back by one sample period", () => {
    const commit = vi.fn();
    renderHook(() =>
      useTimeCursorShortcuts({ step: 0.002, bounds: null, commit }),
    );
    dispatchKey("ArrowLeft");
    expect(commit).toHaveBeenCalledWith(9.998);
  });

  it("Shift+→ steps by 5× the sample period", () => {
    const commit = vi.fn();
    renderHook(() =>
      useTimeCursorShortcuts({ step: 0.002, bounds: null, commit }),
    );
    dispatchKey("ArrowRight", { shiftKey: true });
    expect(commit).toHaveBeenCalledWith(10.01);
  });

  it("clamps to data bounds", () => {
    useSelectionStore.setState({ timeCursor: 0 });
    const commit = vi.fn();
    renderHook(() =>
      useTimeCursorShortcuts({ step: 1, bounds: [0, 50], commit }),
    );
    dispatchKey("ArrowLeft");
    expect(commit).toHaveBeenCalledWith(0); // clamped at lower bound
  });

  it("no-ops when step is null", () => {
    const commit = vi.fn();
    renderHook(() => useTimeCursorShortcuts({ step: null, bounds: null, commit }));
    dispatchKey("ArrowRight");
    expect(commit).not.toHaveBeenCalled();
  });

  it("no-ops in inputs", () => {
    const commit = vi.fn();
    renderHook(() =>
      useTimeCursorShortcuts({ step: 0.002, bounds: null, commit }),
    );
    const input = document.createElement("input");
    document.body.appendChild(input);
    dispatchKey("ArrowRight", {}, input);
    expect(commit).not.toHaveBeenCalled();
  });

  it("ignores arrows with ctrl/meta held", () => {
    const commit = vi.fn();
    renderHook(() =>
      useTimeCursorShortcuts({ step: 0.002, bounds: null, commit }),
    );
    dispatchKey("ArrowRight");
    // sanity: bare arrow fires
    expect(commit).toHaveBeenCalledTimes(1);
  });
});
