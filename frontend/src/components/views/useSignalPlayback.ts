/**
 * Spacebar-driven signal playback — "plays" the recording by advancing the time
 * cursor in real time (× speed), letting the visible window page forward to
 * follow the playhead.
 *
 * Efficiency model (mirrors NeuroScope2 + Open Ephys LFP Viewer, see the
 * playbackStore docstring): the per-frame work is just moving the cursor — a
 * cheap client-side line reposition. Window-bound views (timeseries /
 * spectrogram) pin their slice key to the window start, so a pure cursor move
 * never re-fetches them; the window only pages when the playhead leaves it
 * (`setTimeCursor` re-centers it), and that page goes through the existing
 * overscan + LOD-decimated, debounced fetch — one read of the newly-exposed
 * data, not a per-frame refetch.
 *
 * The cursor is committed on a wall-clock gate (~PLAYBACK_FPS) rather than every
 * RAF frame so the advance tracks real time regardless of frame jitter and the
 * cursor-windowed views (spatial_map / psd_spatial) re-fetch at a bounded rate
 * — the same throttle the propagation movie player uses (ADR-0008).
 */
import { useEffect } from "react";
import { useSelectionStore } from "../../store/selectionStore";
import { usePlaybackStore } from "../../store/playbackStore";

// Cursor-commit cadence (Hz) at 1× — smooth enough to read as continuous while
// bounding how often cursor-windowed views can re-fetch during playback.
const PLAYBACK_FPS = 30;

function isTypingTarget(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  const tag = el.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (el.isContentEditable) return true;
  // Space activates a focused button/checkbox — don't hijack it.
  if (tag === "BUTTON" || el.closest("button")) return true;
  return false;
}

/**
 * @param bounds Full recording time extent [t0, t1] (s), or null if unknown.
 *               Playback stops at t1.
 */
export function useSignalPlayback(bounds: [number, number] | null): void {
  const playing = usePlaybackStore((s) => s.playing);
  const setPlaying = usePlaybackStore((s) => s.setPlaying);

  // Space toggles play/pause globally (bails inside text fields / on buttons).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.code !== "Space" && e.key !== " ") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (isTypingTarget(e.target)) return;
      e.preventDefault();
      usePlaybackStore.getState().toggle();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const lo = bounds?.[0] ?? null;
  const hi = bounds?.[1] ?? null;

  useEffect(() => {
    if (!playing) return;
    if (lo == null || hi == null || !(hi > lo)) return;
    // If we're already parked at (or past) the end, restart from the start so
    // pressing play again replays rather than no-ops.
    if (useSelectionStore.getState().timeCursor >= hi) {
      useSelectionStore.getState().setTimeCursor(lo);
    }

    let raf = 0;
    let last = performance.now();
    const tick = (now: number) => {
      const elapsed = now - last;
      const speed = usePlaybackStore.getState().speed;
      const frameInterval = 1000 / (PLAYBACK_FPS * speed);
      if (elapsed >= frameInterval) {
        const t = useSelectionStore.getState().timeCursor;
        const advance = (elapsed / 1000) * speed; // wall-clock × speed
        const next = t + advance;
        if (next >= hi) {
          useSelectionStore.getState().setTimeCursor(hi);
          setPlaying(false);
          return; // reached the end — stop (no RAF reschedule)
        }
        useSelectionStore.getState().setTimeCursor(next < lo ? lo : next);
        last = now;
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [playing, lo, hi, setPlaying]);
}
