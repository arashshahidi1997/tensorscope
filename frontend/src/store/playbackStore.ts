/**
 * Signal-playback transport — global play/pause + speed for "playing" the
 * recording (spacebar). Kept separate from the selection store so the spacebar
 * toggle and any play UI share one source of truth while the RAF loop in
 * `useSignalPlayback` drives the time cursor.
 *
 * Design follows the efficient model used by NeuroScope2 (CellExplorer) and the
 * Open Ephys LFP Viewer: don't re-fetch the whole window per frame. We advance
 * only the cursor (cheap), and the window pages forward when the playhead
 * crosses its edge — at which point TensorScope's existing overscan buffer +
 * LOD-decimated, debounced slice fetch reads just the newly-exposed data once
 * (the analogue of NeuroScope2's "intelligent windowing" buffer-reuse and the
 * LFP Viewer's incremental screen-buffer sweep). NOT persisted.
 */
import { create } from "zustand";

export type PlaybackState = {
  /** Whether the recording is currently playing (cursor advancing). */
  playing: boolean;
  /** Playback rate multiplier (1 = real time). */
  speed: number;
  setPlaying: (p: boolean) => void;
  toggle: () => void;
  setSpeed: (s: number) => void;
};

export const usePlaybackStore = create<PlaybackState>((set) => ({
  playing: false,
  speed: 1,
  setPlaying: (playing) => set({ playing }),
  toggle: () => set((s) => ({ playing: !s.playing })),
  // Guard against 0 / NaN — a non-positive rate would freeze the RAF gate.
  setSpeed: (speed) => set({ speed: Number.isFinite(speed) && speed > 0 ? speed : 1 }),
}));
