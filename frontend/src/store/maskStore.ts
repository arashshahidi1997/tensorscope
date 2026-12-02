/**
 * Channel mask store — per-tensor list of flat ids excluded from views.
 *
 * Flat id convention mirrors the server (ADR-0012): for grid tensors it is
 * ML-major — `id = ml_idx * n_ap + ap_idx` (ML = display columns, AP = rows;
 * the natural C-order of the canonical (time, ML, AP) layout). Frontend stores
 * Set<number> for fast membership tests during render; persists as Array<number>
 * per tensor via `localStorage` so masks survive a refresh but not a server restart.
 */
import { create } from "zustand";
import { persist } from "zustand/middleware";

export type TensorMaskState = {
  /** Per-tensor sets of masked flat channel ids. */
  masks: Record<string, number[]>;
};

type MaskActions = {
  setMask: (tensor: string, ids: number[]) => void;
  toggleId: (tensor: string, id: number) => void;
  toggleRow: (tensor: string, apIdx: number, nAP: number, nML: number) => void;
  toggleCol: (tensor: string, mlIdx: number, nAP: number) => void;
  clearMask: (tensor: string) => void;
  invertMask: (tensor: string, total: number) => void;
  setInteriorOnly: (tensor: string, nAP: number, nML: number, ringDepth: number) => void;
  selectAll: (tensor: string, total: number) => void;
};

export type MaskStore = TensorMaskState & MaskActions & {
  /** Convenience: returns the mask for `tensor` as a Set for O(1) lookup. */
  getMaskedSet: (tensor: string) => Set<number>;
};

/**
 * Which AP rows / ML columns are *fully* masked (every cell in them), for the
 * spatial-map row/col blob fill-state. ML-major flat id = ml*nAP + ap (ADR-0012).
 * Pure — unit-tested without a canvas.
 */
export function fullyMaskedRowsCols(
  masked: Set<number>,
  nAP: number,
  nML: number,
): { rows: Set<number>; cols: Set<number> } {
  const rows = new Set<number>();
  const cols = new Set<number>();
  for (let ap = 0; ap < nAP; ap++) {
    let all = nML > 0;
    for (let ml = 0; ml < nML; ml++) if (!masked.has(ml * nAP + ap)) { all = false; break; }
    if (all) rows.add(ap);
  }
  for (let ml = 0; ml < nML; ml++) {
    let all = nAP > 0;
    for (let ap = 0; ap < nAP; ap++) if (!masked.has(ml * nAP + ap)) { all = false; break; }
    if (all) cols.add(ml);
  }
  return { rows, cols };
}

export const useMaskStore = create<MaskStore>()(
  persist(
    (set, get) => ({
      masks: {},

      setMask: (tensor, ids) =>
        set((s) => ({
          masks: ids.length === 0
            ? Object.fromEntries(Object.entries(s.masks).filter(([k]) => k !== tensor))
            : { ...s.masks, [tensor]: Array.from(new Set(ids)).sort((a, b) => a - b) },
        })),

      toggleId: (tensor, id) =>
        set((s) => {
          const current = new Set(s.masks[tensor] ?? []);
          if (current.has(id)) current.delete(id);
          else current.add(id);
          const next = Array.from(current).sort((a, b) => a - b);
          if (next.length === 0) {
            const { [tensor]: _drop, ...rest } = s.masks;
            return { masks: rest };
          }
          return { masks: { ...s.masks, [tensor]: next } };
        }),

      toggleRow: (tensor, apIdx, nAP, nML) =>
        set((s) => {
          const current = new Set(s.masks[tensor] ?? []);
          // A display row = fixed AP, spanning all ML. If any cell is unmasked,
          // mask the whole row; otherwise unmask it. ML-major: id = ml*nAP + ap.
          const rowIds = Array.from({ length: nML }, (_, ml) => ml * nAP + apIdx);
          const allMasked = rowIds.every((id) => current.has(id));
          if (allMasked) rowIds.forEach((id) => current.delete(id));
          else rowIds.forEach((id) => current.add(id));
          const next = Array.from(current).sort((a, b) => a - b);
          if (next.length === 0) {
            const { [tensor]: _drop, ...rest } = s.masks;
            return { masks: rest };
          }
          return { masks: { ...s.masks, [tensor]: next } };
        }),

      toggleCol: (tensor, mlIdx, nAP) =>
        set((s) => {
          const current = new Set(s.masks[tensor] ?? []);
          // A display column = fixed ML, spanning all AP. ML-major: id = ml*nAP + ap.
          const colIds = Array.from({ length: nAP }, (_, ap) => mlIdx * nAP + ap);
          const allMasked = colIds.every((id) => current.has(id));
          if (allMasked) colIds.forEach((id) => current.delete(id));
          else colIds.forEach((id) => current.add(id));
          const next = Array.from(current).sort((a, b) => a - b);
          if (next.length === 0) {
            const { [tensor]: _drop, ...rest } = s.masks;
            return { masks: rest };
          }
          return { masks: { ...s.masks, [tensor]: next } };
        }),

      clearMask: (tensor) =>
        set((s) => {
          if (!(tensor in s.masks)) return s;
          const { [tensor]: _drop, ...rest } = s.masks;
          return { masks: rest };
        }),

      invertMask: (tensor, total) =>
        set((s) => {
          const current = new Set(s.masks[tensor] ?? []);
          const next: number[] = [];
          for (let i = 0; i < total; i++) {
            if (!current.has(i)) next.push(i);
          }
          if (next.length === 0) {
            const { [tensor]: _drop, ...rest } = s.masks;
            return { masks: rest };
          }
          return { masks: { ...s.masks, [tensor]: next } };
        }),

      setInteriorOnly: (tensor, nAP, nML, ringDepth) => {
        // "Interior" = drop the outer `ringDepth` rows on each side. Mask
        // the *exterior* ring so views see only the interior.
        const ids: number[] = [];
        const r = Math.max(0, Math.floor(ringDepth));
        for (let ap = 0; ap < nAP; ap++) {
          for (let ml = 0; ml < nML; ml++) {
            const isEdge = ap < r || ap >= nAP - r || ml < r || ml >= nML - r;
            if (isEdge) ids.push(ml * nAP + ap);  // ML-major
          }
        }
        get().setMask(tensor, ids);
      },

      selectAll: (tensor, total) => {
        const ids = Array.from({ length: total }, (_, i) => i);
        get().setMask(tensor, ids);
      },

      getMaskedSet: (tensor) => new Set(get().masks[tensor] ?? []),
    }),
    {
      name: "tensorscope:masks:v1",
      // v2: the flat-id convention flipped AP-major → ML-major (ADR-0012). Saved
      // v1 masks carry AP-major ids that NaN the WRONG channels, and they can't be
      // remapped without each tensor's grid dims — so drop them on upgrade. A bare
      // version bump keeps the old state (zustand only resets when a migrate is
      // provided), hence the explicit clear.
      version: 2,
      migrate: () => ({ masks: {} }),
    },
  ),
);
