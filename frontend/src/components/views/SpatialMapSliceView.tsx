import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { decodeArrowSlice, extractSpatialCells, type SpatialCell } from "../../api/arrow";
import { buildRegionResolver } from "../../api/probeLayout";
import { useProbeLayoutQuery } from "../../api/queries";
import { useAppStore } from "../../store/appStore";
import { useSelectionStore } from "../../store/selectionStore";
import { useMaskStore, fullyMaskedRowsCols } from "../../store/maskStore";
import { ChannelGridRenderer } from "./ChannelGridRenderer";
import { ColorBar } from "./ColorBar";
import { unmaskedCellRange } from "./colorRange";
import type { SpatialCellWithId } from "./SpatialRenderer";
import type { SliceViewProps } from "./viewTypes";

type SpatialMapProps = Omit<SliceViewProps, "slice"> & {
  slice?: SliceViewProps["slice"];
  /** Contract-v2 source. When set, `slice` is ignored and these cells (already
   * rank-indexed + sorted by (ap, ml), same shape as `extractSpatialCells`)
   * drive the grid. */
  v2Cells?: SpatialCell[] | null;
  onHoverElectrode?: (id: number | null) => void;
  colorScale?: "sequential" | "cyclical";
  hoveredId?: number | null;
  selectedIds?: number[];
  /** Locked color range [min,max] — overrides per-frame autoscaling. Used during
   *  playback so the colormap doesn't flicker as frames change. */
  valueRange?: [number, number] | null;
};

export function SpatialMapSliceView({
  slice,
  v2Cells = null,
  selection,
  onSelectCell,
  onHoverElectrode,
  colorScale = "sequential",
  hoveredId = null,
  selectedIds = [],
  valueRange = null,
  tensorName,
}: SpatialMapProps & { tensorName?: string }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const rendererRef = useRef<ChannelGridRenderer>(new ChannelGridRenderer());

  // Pull mask for the panel's resolved tensor (Track C4 — own probe's mask in
  // multi-probe). Subscribe via the masks slice so a sidebar toggle repaints
  // in place without a fresh slice fetch.
  const globalTensor = useAppStore((s) => s.selectedTensor);
  const maskTensor = tensorName ?? globalTensor;
  const maskedArray = useMaskStore((s) => (maskTensor ? s.masks[maskTensor] : undefined));
  const maskedSet = maskedArray ? new Set(maskedArray) : undefined;

  // Mask mode (ADR-0012 / NS2-style): cell click toggles the mask, row/col blobs
  // appear, masked cells render hatched (vs hidden outside mask mode).
  const maskingMode = useAppStore((s) => s.maskingMode);
  const toggleId = useMaskStore((s) => s.toggleId);
  const toggleRow = useMaskStore((s) => s.toggleRow);
  const toggleCol = useMaskStore((s) => s.toggleCol);
  // Cell geometry (px) for positioning the row/col blob overlay; refreshed after
  // each render so blobs stay aligned through resizes.
  const [cellMetrics, setCellMetrics] = useState<
    ReturnType<ChannelGridRenderer["getCellMetrics"]> | null
  >(null);

  // Shared hovered electrode (set on hover via onHoverElectrode → store). Read
  // it back so the cell under the cursor is highlighted — and so hovering one
  // spatial panel highlights the same cell on the other (spatial_map ↔ psd_spatial).
  const storeHovered = useSelectionStore((s) => s.spatial.hoveredId);

  // G7: per-electrode region annotations. Returns null when no sidecar is
  // loaded — the renderer treats `undefined` as "no overlay" so the
  // unannotated view is unchanged.
  const { data: probeLayout } = useProbeLayoutQuery();

  // Hover state owned by the view itself so we can show a region tooltip
  // without forcing parents to track hover coordinates. The cell-hover
  // callback to the parent is preserved for the existing electrode-hover
  // wiring (e.g. cross-view highlighting).
  const [tooltip, setTooltip] = useState<
    { x: number; y: number; region: string; label: string | null } | null
  >(null);

  // Decode slice data once per slice prop change.
  const cellsRef = useRef<SpatialCellWithId[]>([]);
  const nAPRef = useRef(0);
  const nMLRef = useRef(0);
  const minValueRef = useRef(0);
  const maxValueRef = useRef(1);

  // Decode and transform SpatialCell[] → SpatialCellWithId[] outside of JSX.
  // v2 supplies the cells pre-extracted; v1 decodes the long-format slice.
  const decoded = !v2Cells && slice ? decodeArrowSlice(slice) : null;
  const rawCells = v2Cells ?? (decoded ? extractSpatialCells(decoded) : []);

  if (rawCells.length > 0) {
    const nML = Math.max(...rawCells.map((c) => c.ml)) + 1;
    const nAP = Math.max(...rawCells.map((c) => c.ap)) + 1;
    nMLRef.current = nML;
    nAPRef.current = nAP;
    // Color range excludes masked channels so a bad channel doesn't wash out
    // the colormap for the rest. A caller-supplied `valueRange` (playback
    // color-lock) overrides the per-frame autoscale.
    if (valueRange && Number.isFinite(valueRange[0]) && Number.isFinite(valueRange[1]) && valueRange[1] > valueRange[0]) {
      [minValueRef.current, maxValueRef.current] = valueRange;
    } else {
      [minValueRef.current, maxValueRef.current] = unmaskedCellRange(rawCells, nAP, maskedSet);
    }
    cellsRef.current = rawCells.map((c) => ({
      id: c.ml * nAP + c.ap,  // ML-major (ADR-0012)
      apIdx: c.ap,
      mlIdx: c.ml,
      value: c.value,
    }));
  } else {
    cellsRef.current = [];
    nAPRef.current = 0;
    nMLRef.current = 0;
  }

  // Resolve the probe layout against the current grid height (nAP — the ML-major
  // flat-id multiplier). Memoising here avoids rebuilding the Map on hover-only renders.
  const regionResolver = useMemo(
    () => buildRegionResolver(probeLayout, nAPRef.current),
    [probeLayout, nAPRef.current],
  );

  // Initialize renderer when canvas mounts, and handle resize via ResizeObserver.
  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    const container = containerRef.current;
    if (!canvas || !container) return;

    const renderer = rendererRef.current;

    function syncSize() {
      if (!canvas || !container) return;
      const { width, height } = container.getBoundingClientRect();
      const w = Math.max(1, Math.floor(width));
      const h = Math.max(1, Math.floor(height));
      canvas.width = w;
      canvas.height = h;
      renderer.init(canvas, w, h);
    }

    syncSize();

    const ro = new ResizeObserver(() => {
      syncSize();
      // Re-render after resize with current data.
      renderer.render(cellsRef.current, {
        nAP: nAPRef.current,
        nML: nMLRef.current,
        colorScale,
        hoveredId,
        selectedIds,
        minValue: minValueRef.current,
        maxValue: maxValueRef.current,
        maskedIds: maskedSet,
        colormap: "jet",
        smoothing: true,
        squareCells: true,
        regionByFlatId: regionResolver.regionByFlatId,
        regionPalette: regionResolver.palette,
      });
      setCellMetrics(renderer.getCellMetrics());
    });

    ro.observe(container);

    return () => {
      ro.disconnect();
      renderer.dispose();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Re-render whenever data or interaction state changes.
  useEffect(() => {
    const renderer = rendererRef.current;
    renderer.render(cellsRef.current, {
      nAP: nAPRef.current,
      nML: nMLRef.current,
      colorScale,
      hoveredId: hoveredId ?? storeHovered ?? null,
      selectedIds,
      minValue: minValueRef.current,
      maxValue: maxValueRef.current,
      maskedIds: maskedSet,
      maskMode: maskingMode,
      colormap: "jet",
      smoothing: false,
      squareCells: true,
      regionByFlatId: regionResolver.regionByFlatId,
      regionPalette: regionResolver.palette,
    });
    setCellMetrics(renderer.getCellMetrics());
  }, [slice, v2Cells, valueRange, colorScale, hoveredId, storeHovered, selectedIds, maskedArray, maskingMode, regionResolver]);

  const handleClick = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      const canvas = canvasRef.current;
      if (!canvas) return;
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const id = rendererRef.current.hitTest(x, y);
      if (id === null) return;
      // In mask mode a cell click toggles its mask (id is the ML-major flat id
      // ml*nAP+ap, ADR-0012); otherwise it focuses/drills down.
      if (maskingMode) {
        if (maskTensor) toggleId(maskTensor, id);
        return;
      }
      const nAP = nAPRef.current;
      const mlIdx = Math.floor(id / nAP);
      const apIdx = id % nAP;
      onSelectCell?.(apIdx, mlIdx);
    },
    [onSelectCell, maskingMode, maskTensor, toggleId],
  );

  const handleMouseMove = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      const canvas = canvasRef.current;
      if (!canvas) return;
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const id = rendererRef.current.hitTest(x, y);
      onHoverElectrode?.(id);
      if (id !== null && regionResolver.regionByFlatId.size > 0) {
        const region = regionResolver.regionByFlatId.get(id);
        if (region) {
          setTooltip({ x, y, region, label: null });
          return;
        }
      }
      setTooltip(null);
    },
    [onHoverElectrode, regionResolver],
  );

  const handleMouseLeave = useCallback(() => {
    onHoverElectrode?.(null);
    setTooltip(null);
  }, [onHoverElectrode]);

  // Guard: must come AFTER all hooks.
  if (!selection) return null;

  // Maintain aspect ratio: nML columns / nAP rows
  const nAP = nAPRef.current || 1;
  const nML = nMLRef.current || 1;
  const aspectRatio = nML / nAP;

  return (
    <div style={{ display: "flex", width: "100%", height: "100%", gap: 4 }}>
    <div className="axis-canvas-wrap" style={{ flex: 1, minHeight: 0 }} title="Click a cell to select AP/ML">
      <div className="axis-y-label">AP</div>
      <div className="axis-y-ticks" />
      <div className="axis-canvas-area" style={{ display: "flex", alignItems: "center", justifyContent: "center" }}>
        <div
          ref={containerRef}
          style={{
            position: "relative",
            aspectRatio: `${aspectRatio}`,
            maxWidth: "100%",
            maxHeight: "100%",
            width: aspectRatio >= 1 ? "100%" : "auto",
            height: aspectRatio < 1 ? "100%" : "auto",
          }}
        >
          <canvas
            ref={canvasRef}
            style={{ display: "block", width: "100%", height: "100%" }}
            onClick={handleClick}
            onMouseMove={handleMouseMove}
            onMouseLeave={handleMouseLeave}
          />
          {maskingMode && cellMetrics && cellMetrics.cellW > 0 && (() => {
            const m = cellMetrics;
            const { rows: fullRows, cols: fullCols } = fullyMaskedRowsCols(
              maskedSet ?? new Set<number>(), m.nAP, m.nML,
            );
            const B = Math.max(5, Math.min(12, Math.min(m.cellH, m.cellW) * 0.7));
            return (
              <div style={{ position: "absolute", inset: 0, pointerEvents: "none", zIndex: 5 }}>
                {/* Row blobs (left edge) — mask a whole AP row. */}
                {Array.from({ length: m.nAP }, (_, ap) => (
                  <button
                    key={`row-${ap}`}
                    type="button"
                    className={`mask-blob${fullRows.has(ap) ? " masked" : ""}`}
                    title={`Mask AP row ${ap}`}
                    onClick={() => maskTensor && toggleRow(maskTensor, ap, m.nAP, m.nML)}
                    style={{
                      position: "absolute",
                      top: m.offsetY + ap * m.cellH + m.cellH / 2 - B / 2,
                      left: Math.max(0, m.offsetX - B - 1),
                      width: B, height: B, pointerEvents: "auto",
                    }}
                  />
                ))}
                {/* Column blobs (top edge) — mask a whole ML column. */}
                {Array.from({ length: m.nML }, (_, ml) => (
                  <button
                    key={`col-${ml}`}
                    type="button"
                    className={`mask-blob${fullCols.has(ml) ? " masked" : ""}`}
                    title={`Mask ML column ${ml}`}
                    onClick={() => maskTensor && toggleCol(maskTensor, ml, m.nAP)}
                    style={{
                      position: "absolute",
                      left: m.offsetX + ml * m.cellW + m.cellW / 2 - B / 2,
                      top: Math.max(0, m.offsetY - B - 1),
                      width: B, height: B, pointerEvents: "auto",
                    }}
                  />
                ))}
              </div>
            );
          })()}
          {tooltip && (
            <div
              className="spatial-region-tooltip"
              data-testid="spatial-region-tooltip"
              style={{
                position: "absolute",
                left: tooltip.x + 12,
                top: tooltip.y + 12,
                pointerEvents: "none",
                background: "rgba(13,17,23,0.92)",
                color: "#e6edf3",
                padding: "3px 8px",
                borderRadius: 4,
                fontSize: 12,
                border: "1px solid rgba(148,163,184,0.35)",
                whiteSpace: "nowrap",
                zIndex: 10,
              }}
            >
              {tooltip.region}
            </div>
          )}
        </div>
      </div>
      <div className="axis-x-ticks" />
      <div className="axis-x-label">ML</div>
    </div>
      <ColorBar
        colormap="jet"
        min={minValueRef.current}
        max={maxValueRef.current}
        label="value"
      />
    </div>
  );
}
