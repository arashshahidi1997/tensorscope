// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { render, cleanup } from "@testing-library/react";
import { useSignalPlayback } from "./useSignalPlayback";
import { usePlaybackStore } from "../../store/playbackStore";

function Harness() {
  useSignalPlayback([0, 100]);
  return <input data-testid="field" />;
}

function pressSpace(target: EventTarget) {
  const ev = new KeyboardEvent("keydown", { code: "Space", key: " ", bubbles: true, cancelable: true });
  target.dispatchEvent(ev);
  return ev;
}

describe("useSignalPlayback — spacebar toggle", () => {
  beforeEach(() => usePlaybackStore.setState({ playing: false, speed: 1 }));
  afterEach(() => {
    cleanup();
    usePlaybackStore.setState({ playing: false, speed: 1 });
  });

  it("toggles play/pause on Space", () => {
    render(<Harness />);
    expect(usePlaybackStore.getState().playing).toBe(false);
    pressSpace(window);
    expect(usePlaybackStore.getState().playing).toBe(true);
    pressSpace(window);
    expect(usePlaybackStore.getState().playing).toBe(false);
  });

  it("preventsDefault so the page doesn't scroll", () => {
    render(<Harness />);
    const ev = pressSpace(window);
    expect(ev.defaultPrevented).toBe(true);
  });

  it("ignores Space while typing in a field", () => {
    const { getByTestId } = render(<Harness />);
    const field = getByTestId("field");
    field.focus();
    pressSpace(field);
    expect(usePlaybackStore.getState().playing).toBe(false);
  });
});
