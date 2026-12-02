/**
 * ViewGrid — renders active views in a stable slot-based layout.
 *
 * Each view has a permanent "home slot" in a row. Toggling views shows/hides
 * them in-place without reflowing siblings. Rows collapse when all their
 * slots are hidden.
 */
import { useCallback, useMemo, type ReactNode } from "react";
import { useLayoutStore } from "../../store/layoutStore";
import { useAppStore } from "../../store/appStore";
import { VIEW_DESCRIPTORS } from "../../registry/viewRegistry";
import { GRID_LAYOUTS, DEFAULT_SLOT_LAYOUT, isRowActive, getOverflowViews, slotBasisPct, slotKey } from "./viewGridLayout";
import { resolveTensorForSlot } from "./useWorkspaceData";
import { ViewPanel } from "./ViewPanel";
import { codimReadout } from "./CoordReadout";
import type { SelectionDTO } from "../../api/types";

type ViewGridProps = {
  viewElements: Record<string, ReactNode>;
  /** Per-view in-flight flag; drives the panel loading overlay. */
  fetchingByView?: Record<string, boolean>;
  /** Per-view last-fetch-failed flag; drives the error badge. */
  erroredByView?: Record<string, boolean>;
  /** Per-view "showing previous-window placeholder data" flag; drives the
   *  stale badge. */
  staleByView?: Record<string, boolean>;
  activeViewIds: string[];
  availableViews: string[];
  /** Global tensor name (used when no per-panel override is set). */
  globalTensor: string;
  /** All available tensor names for the per-panel dropdown. */
  tensorNames: string[];
  /** Current selection — drives the "@ …" sliced-codimension readout. */
  selection?: SelectionDTO;
  /** Tensor name → its dimension names, for computing sliced codimensions. */
  tensorDimsByName?: Record<string, string[]>;
};

function getViewLabel(viewId: string): string {
  const desc = VIEW_DESCRIPTORS.find((d) => d.id === viewId);
  return desc?.label ?? viewId;
}

export function ViewGrid({
  viewElements,
  fetchingByView,
  erroredByView,
  staleByView,
  activeViewIds,
  availableViews,
  globalTensor,
  tensorNames,
  selection,
  tensorDimsByName,
}: ViewGridProps) {
  const { maximizedView, toggleMaximizeView } = useLayoutStore();
  const { toggleView, panelTensorOverrides, setPanelTensor, clearPanelTensor, gridLayout, laneWeights } = useAppStore();

  const layout = GRID_LAYOUTS[gridLayout] ?? DEFAULT_SLOT_LAYOUT;

  const overflow = useMemo(
    () => getOverflowViews(activeViewIds, layout),
    [activeViewIds, layout],
  );

  const handleClose = useCallback(
    (viewId: string) => toggleView(viewId, availableViews),
    [toggleView, availableViews],
  );

  const activeSet = useMemo(() => new Set(activeViewIds), [activeViewIds]);

  /** Resolve the tensor name for a given view slot (shared with useWorkspaceData). */
  const resolveTensor = useCallback(
    (viewId: string): string => resolveTensorForSlot(panelTensorOverrides, globalTensor, viewId) ?? globalTensor,
    [panelTensorOverrides, globalTensor],
  );

  /** Sliced-codimension "@ …" text for a panel, from its view type + tensor. */
  const readoutFor = useCallback(
    (viewType: string, tensorName: string): string | null =>
      codimReadout(viewType, tensorDimsByName?.[tensorName], selection),
    [tensorDimsByName, selection],
  );

  return (
    <>
      <div className="view-rows">
        {layout.rows.map((row) => {
          const rowActive = isRowActive(row, activeViewIds);

          // When maximized, hide rows that don't contain the maximized view
          const rowHasMaximized = maximizedView
            ? row.slots.some((s) => s.viewId === maximizedView)
            : false;
          if (maximizedView && !rowHasMaximized) {
            return <div key={row.id} style={{ display: "none" }} />;
          }

          const rowClassName = `view-row${!rowActive ? " view-row--collapsed" : ""}`;

          return (
            <div
              key={row.id}
              className={rowClassName}
              style={rowActive ? {
                minHeight: `${row.minHeight}px`,
                // With an agent weight, flex-basis must be 0: a ~300px basis
                // eats most of the height before grow runs, so 1-vs-2 weights
                // split ~45/55 instead of 1/3–2/3 (D4R round-5 retest #3).
                flex: row.id in laneWeights
                  ? `${laneWeights[row.id]} 1 0px`
                  : `1 1 ${row.minHeight}px`,
              } : undefined}
            >
              {row.slots.map((slot) => {
                // Slot identity (slotId ?? viewId) keys viewElements / overrides
                // / maximize / status, so the same view type can appear twice
                // (e.g. ecog `timeseries` + npx `timeseries_npx`). The view TYPE
                // (slot.viewId) still drives availability + the human label.
                const key = slotKey(slot);
                const isActive = activeSet.has(slot.viewId);
                const isMaximized = maximizedView === key;

                // When maximized, hide other slots in the same row
                if (maximizedView && !isMaximized) {
                  return <div key={key} style={{ display: "none" }} />;
                }

                // Active slots reclaim hidden siblings' width (slotBasisPct)
                // so a row reduced to one visible view fills the row instead
                // of stranding an empty column.
                const slotStyle: React.CSSProperties = isMaximized
                  ? { flex: "1 1 100%" }
                  : isActive
                    ? { flex: `0 0 ${slotBasisPct(row, slot, activeSet)}%` }
                    : {};

                const slotClassName = `view-slot${!isActive && !maximizedView ? " view-slot--hidden" : ""}`;

                const el = viewElements[key];
                const resolvedTensor = resolveTensor(key);
                const isPinned = key in panelTensorOverrides;

                return (
                  <div key={key} className={slotClassName} style={slotStyle}>
                    {el ? (
                      <ViewPanel
                        viewId={key}
                        label={getViewLabel(slot.viewId)}
                        isMaximized={isMaximized}
                        onToggleMaximize={() => toggleMaximizeView(key)}
                        onClose={() => handleClose(slot.viewId)}
                        tensorName={resolvedTensor}
                        isPinned={isPinned}
                        tensorNames={tensorNames}
                        onSetTensor={(name) => setPanelTensor(key, name)}
                        onClearTensor={() => clearPanelTensor(key)}
                        isFetching={fetchingByView?.[key] ?? false}
                        isError={erroredByView?.[key] ?? false}
                        isStale={staleByView?.[key] ?? false}
                        codimReadout={readoutFor(slot.viewId, resolvedTensor)}
                      >
                        {el}
                      </ViewPanel>
                    ) : null}
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>

      {/* Overflow: views not assigned to any slot */}
      {overflow.length > 0 && (
        <div className="view-overflow">
          {overflow.map((viewId) => {
            const el = viewElements[viewId];
            if (!el) return null;
            const isHidden = maximizedView != null;
            const resolvedTensor = resolveTensor(viewId);
            const isPinned = viewId in panelTensorOverrides;
            return (
              <div
                key={viewId}
                style={isHidden ? { display: "none" } : undefined}
              >
                <ViewPanel
                  viewId={viewId}
                  label={getViewLabel(viewId)}
                  isMaximized={false}
                  onToggleMaximize={() => toggleMaximizeView(viewId)}
                  onClose={() => handleClose(viewId)}
                  tensorName={resolvedTensor}
                  isPinned={isPinned}
                  tensorNames={tensorNames}
                  onSetTensor={(name) => setPanelTensor(viewId, name)}
                  onClearTensor={() => clearPanelTensor(viewId)}
                  isFetching={fetchingByView?.[viewId] ?? false}
                  isError={erroredByView?.[viewId] ?? false}
                  isStale={staleByView?.[viewId] ?? false}
                  codimReadout={readoutFor(viewId, resolvedTensor)}
                >
                  {el}
                </ViewPanel>
              </div>
            );
          })}
        </div>
      )}
    </>
  );
}
