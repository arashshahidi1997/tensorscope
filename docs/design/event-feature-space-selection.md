# Event feature-space selection — shared contract + interactive viewer (spec)

**Status:** ⏸️ **DEFERRED (2026-06-07)** — shelved after an adversarial review judged it
over-scoped for the actual priority ("inspect one detected event at high res"). The
contract (`FeatureSchema`/`Selector`/`embed()`) and the 3-project coupling are **not**
built; they wait until a real user, after using the region/event loader, asks for
feature-space selection in concrete terms. The formalism still has a live home in the
**pixecog validator** (the source note) — this defers bringing it into TensorScope, not
the idea itself. Minimal v1 instead = the event-window full-res loader (see below).
Review transcript: `~/.claude/projects/-storage2-arash-projects-tensorscope/5b2fe76b-7a45-47de-90d2-666a2fccf34f.jsonl`.

**Original status:** spec for review — no code yet (API draft).
**Created:** 2026-06-07
**Owns the contract:** cogpy (`src/cogpy/datasets/schemas.py` `EventCatalog`)
**Sources:** pixecog idea note `idea-arash-20260605-202414-361213` ("Feature-space
event selector/filter — formalization for the validator"); the TensorScope
region-loader discussion (load `(t, window)` full-res).
**Consumers:** the pixecog marimo validator + the TensorScope viewer (one `φ`, one
selector algebra, one embedding).

## 0. Why / the pipeline

Time is one feature; you choose events by features. A feature-space selector is the
front-end to the region loader:

```
[feature-space selector] → E_π (events)  → [each event = (t, window)]
   → [region loader: load full-res]      → [inspect: step (default) / montage]
```

This formalizes the pixecog note's model — **a selector IS a region `R ⊆ F`;
`E_π = φ⁻¹(R) ∩ E`** — into a cogpy contract shared by the validator and the viewer.

## 1. Model (from the note — unchanged, restated for the contract)

- `φ: E → F = ℝ^{d_c} × ∏_k C_k` — continuous + categorical features per event.
- **Selector = region** `R = π⁻¹(1)`; filtering = choosing `R`; `E_π = φ⁻¹(R) ∩ E`.
- **Atoms:** box/interval, top-N (order stat), categorical membership, quantile
  (empirical CDF), prototype ball (Mahalanobis "like this"), density level-set
  (modes/outliers).
- **Algebra:** `(∧,∨,¬) ↔ (∩,∪,∖)`. Practical default: **box × categorical ×
  (one rank/quantile cap)**.
- **Normalization (for distance/density atoms):** `z` (robust median/MAD) or
  **copula/rank** `u = F_j(x_j) ∈ [0,1]` (unit-free).
- **Populations:** `all | filtered | null` reference for quantile/density/whitening.
- **Soft → learned gate:** `s: F → [0,1]`, hard-select `s ≥ θ` (logistic /
  density-ratio / classifier from labels). Curation labels *define* the selector.

## 2. The cogpy contract (the formalization) — **API draft for review**

cogpy already has the canonical [`EventCatalog`](../../resources/cogpy/src/cogpy/datasets/schemas.py)
(required `event_id, t, t0, t1, duration, label, score`; optional `channel, AP, ML,
f0, f1, f_peak, …`). We extend it with three things.

### 2.1 Canonical feature columns (promote the note's list to named optional cols)

| kind | columns |
|---|---|
| continuous | `peak_z, log_amp, f_peak, f0, f1, duration, depth, AP, ML, IRI, burst_size, speed` |
| categorical | `brainstate, burst_class, region, device` |
| embedding | `emb_x, emb_y, emb_order` |

Derived features (`depth` via atlas, `IRI`, `burst_size`) are computed in the
pixecog pipeline but **written into these canonical columns**, so the contract is
dataset-agnostic.

### 2.2 `FeatureSchema` — the per-feature metadata registry (NEW)

The columns exist; the missing piece is *how to render/normalize each*. Stored on
`EventCatalog.meta["feature_schema"]`:

```python
from dataclasses import dataclass
from typing import Literal

@dataclass(frozen=True)
class FeatureSpec:
    name: str
    kind: Literal["continuous", "categorical"]
    units: str = ""                                  # "Hz", "µV", "mm", …
    transform: Literal["standardize", "copula", "none"] = "standardize"
    role: Literal["ordinal", "nominal", "spatial", "time", "embedding"] = "ordinal"
    label: str = ""                                  # display name

FeatureSchema = dict[str, FeatureSpec]               # column → spec

def default_feature_schema(catalog: "EventCatalog") -> FeatureSchema:
    """Infer specs for the canonical columns present; categoricals by dtype/name.
    Detectors may override individual entries in meta['feature_schema']."""
```

This single registry drives: scatter axes, histogram binning, categorical
multi-selects, and the `z` vs copula-`u` normalization for balls/KDEs/embedding.

### 2.3 `EventCatalog` extension

```python
@property
def feature_schema(self) -> FeatureSchema: ...        # meta override ∪ inferred

def feature_matrix(
    self, features: list[str] | None = None, *,
    normalize: Literal["copula", "z", "none"] = "copula",
    population: "EventCatalog | None" = None,          # reference P for u/z
    categorical: Literal["codes", "onehot"] = "onehot",
) -> tuple[np.ndarray, list[str]]:                    # (X[N×d], names)
    """The numeric feature matrix selectors + embedding operate on."""

def select(self, selector: "Selector") -> "EventCatalog":
    """E_π — apply a region/selector, return the sub-catalog."""
```

### 2.4 Selector algebra (the atoms + composition) (NEW)

```python
class Selector(Protocol):
    def mask(self, cat: "EventCatalog") -> np.ndarray: ...   # bool[N]

# atoms
Box(feature, lo, hi)                       # a_j ≤ x_j ≤ b_j
TopN(feature, n, *, largest=True)          # rank cap (order statistic)
Cat(feature, values)                       # x_k ∈ A_k
Quantile(feature, q, *, population=None)   # F_j^P(x_j) ≥ q
Ball(event_id, r, *, metric="mahalanobis", space="u")   # "like this event"
Density(level, *, mode="modes"|"outliers", population=None)
# composition
And(*sel), Or(*sel), Not(sel)
```

Both the validator and the viewer instantiate the *same* selectors; the drawn
region (box → `Box`, lasso → polygon `Region`, indices → `E_π`) maps 1:1.

### 2.5 `.embed()` — embedding as part of the contract

```python
def embed(
    catalog: "EventCatalog", *,
    features: list[str] | None = None,
    normalize: Literal["copula", "z"] = "copula",
    method: Literal["umap", "pca"] = "umap",
    fit: "EmbeddingModel | None" = None,        # None → fit; else transform-only
    n_neighbors: int = 15, min_dist: float = 0.1, seed: int = 0,
) -> "EventCatalog":
    """Write emb_x, emb_y (+ emb_order, a 1-D seriation for stepping); store the
    fitted EmbeddingModel + params in meta['embedding'] so NEW events from the same
    detector project into the SAME space (fit=model → transform-only)."""
```

`EmbeddingModel` is serializable (the fitted transform). `emb_order` = a 1-D
seriation (spectral / snake) of the 2-D embedding so stepping visits
*similar→gradually-different* events.

## 3. Precompute (pixecog manifest_assemble pipeline)

Per detector, after detection + derived features: run `embed(catalog)`, persist
`emb_x/emb_y/emb_order` + `feature_schema` + the `EmbeddingModel` alongside the
catalog. Datashader for the ≳10k over-fire pools (per the note's tooling decision).

## 4. TensorScope viewer — "Event Explorer"

Generalizes the current [`EventFilterPanel`](../../frontend/src/components/views/EventFilterPanel.tsx) /
`eventFilterLogic` (today's ad-hoc conjunction) into the `R`/`E_π` model:

- **Feature-pair scatter** (any two canonical features) + **embedding view**
  (`emb_x/emb_y`) — brush/lasso → region; **linked brushing across panes = `∧`**.
- Existing categorical/range filter controls = `Cat`/`Box` atoms; **sort** =
  `TopN`/feature order; **"like this"** = `Ball` (v2); modes/outliers = `Density`.
- Render: **deck.gl** scatter (vendored, ≤~100k points) or server **datashader**
  for bigger pools — same `R`/`E_π` either way.
- **`E_π` → region loader:** click = load one full-res; **step = prev/next in
  `emb_order`**; lasso-cluster = **montage**.

## 5. Inspection geometry (decision on #4)

The geometry follows the question; default to stepping, add montage:

| want to… | geometry | note |
|---|---|---|
| inspect/curate each | **single, stepped, full-res** (in `emb_order`) | the workhorse |
| compare a handful | **small-multiples montage** | after a lasso-cluster |
| assess stereotypy of many | event-triggered overlay/average | = existing `event_average` |

So: **stepped-single default + montage toggle**; the aggregate already exists.

## 6. Staging (mirrors the note's v1/v2/v3)

- **v1** — canonical cols + `FeatureSchema` + `Box`/`Cat`/`TopN`/`Quantile` +
  scatter/embedding views + select→load/step. Subsumes all current filters.
- **v2** — `Ball` ("like this") + `Density` (modes/outliers).
- **v3** — learned gate: fit `s` (logistic / density-ratio) on curated
  good/spurious → `score` column + decision-region overlay → threshold selector.

## 7. Open decisions (for sign-off)

1. **Categorical encoding** in `feature_matrix` for the embedding — one-hot vs codes
   (one-hot is safer for UMAP distances; codes are cheaper).
2. **Where the fitted `EmbeddingModel` serializes** — in the catalog sidecar (joblib)
   vs inlined in `meta`.
3. **TensorScope surface** — a new "Event Explorer" panel vs. extending
   `EventTableView` + `EventFilterPanel` in place.
4. **Doc home** — promote §1–§2 (the contract) into a cogpy doc, leaving §4–§5
   (the viewer) here and cross-referencing the pixecog note.

## Cross-refs

- pixecog: `docs/log/idea/idea-arash-20260605-202414-361213.md` (formalization + tooling decision)
- cogpy: `src/cogpy/datasets/schemas.py` (`EventCatalog`), `src/cogpy/events/{catalog,stream}.py`
- TensorScope: region loader (this thread), `eventFilterLogic.ts` / `EventFilterPanel.tsx`,
  `useEventNavigation.ts`, deck.gl (vendored)
