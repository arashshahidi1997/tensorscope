"""
TensorScope state model.

Unified state with a tensor registry and a single global selection object.
No UI dependencies — Pydantic is used for validation and API serialization.
"""

from __future__ import annotations

import mmap
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import xarray as xr
from pydantic import BaseModel, ConfigDict, Field

__all__ = ["TensorNode", "TensorRegistry", "SelectionState", "Viewport", "TensorScopeState"]


def _is_readonly_memmap_backed(data: xr.DataArray) -> bool:
    """True when ``data`` wraps a read-only buffer that lives in an ``np.memmap``.

    Inspects the Variable's raw backing array (never ``data.values``, which could
    trigger a load for lazily-indexed backends) and walks its ``.base`` chain, so
    reshapes/views/``np.asarray`` wrappers of a memmap are recognised too.
    """
    arr = getattr(data.variable, "_data", None)
    if not isinstance(arr, np.ndarray) or arr.flags.writeable:
        return False
    node: Any = arr
    while node is not None:
        if isinstance(node, (np.memmap, mmap.mmap)):
            return True
        node = getattr(node, "base", None)
    return False


@dataclass(frozen=True, slots=True)
class TensorNode:
    """
    Immutable tensor with lineage metadata.

    Parameters
    ----------
    name
        Unique tensor identifier.
    data
        Tensor data with labeled dimensions.
        Convention: (time, AP, ML) for grids, (time, channel) for linear arrays.
    source
        Parent tensor name (None for root/original).
    transform
        Transform type: 'signal', 'psd', 'spectrogram', etc.
    params
        Transform parameters (empty for original signals).
    """

    name: str
    data: xr.DataArray
    source: str | None = None
    transform: str = "signal"
    params: dict[str, Any] = field(default_factory=dict)

    def __deepcopy__(self, memo: dict[int, Any]) -> "TensorNode":
        """Deep-copy lineage metadata but SHARE a lazy/memmap-backed tensor.

        Per-session state is built via ``deepcopy(template_state)`` (see
        ``server/session.py``). A large recording served as a raw ``np.memmap``
        (Neuroscope2 model, marked ``attrs['_lazy_source']``) must NOT be cloned
        per session: ``copy.deepcopy`` of an ``np.memmap`` reads the entire file
        into RAM (measured ~1.9 GB for a 1 GB recording), so a non-``--pair``
        session would OOM on creation. The underlying buffer is read-only \u2014 every
        view slices a fresh window and never mutates the source in place \u2014 so all
        sessions can safely share the SAME DataArray. Copy the lightweight fields
        and share ``data`` by reference for lazy sources; eager (in-RAM) tensors
        keep the normal deep copy so per-session isolation is unchanged.

        A *read-only* memmap-backed array is shared even WITHOUT the
        ``_lazy_source`` marker (any loader other than ``cli._load_lfp`` that
        hands over an ``np.memmap``): cloning it would materialise the file per
        session just the same, and a read-only buffer cannot be mutated by a
        session anyway. Writable memmaps keep the deep copy (isolation first).
        """
        data = self.data
        is_lazy = (
            bool(data.attrs.get("_lazy_source"))
            or getattr(data, "chunks", None) is not None
            or _is_readonly_memmap_backed(data)
        )
        node = TensorNode(
            name=self.name,
            data=data if is_lazy else deepcopy(data, memo),
            source=self.source,
            transform=self.transform,
            params=deepcopy(self.params, memo),
        )
        memo[id(self)] = node
        return node

    def lineage_str(self) -> str:
        if self.source is None:
            return f"{self.name} (original)"
        return f"{self.name} \u2190 {self.transform}({self.source})"

    @property
    def dims(self) -> tuple[str, ...]:
        return tuple(str(d) for d in self.data.dims)

    @property
    def shape(self) -> tuple[int, ...]:
        return tuple(int(s) for s in self.data.shape)


class TensorRegistry:
    """Registry of named tensors."""

    def __init__(self) -> None:
        self._tensors: dict[str, TensorNode] = {}

    def add(self, node: TensorNode) -> None:
        if node.name in self._tensors:
            raise ValueError(f"Tensor {node.name!r} already registered")
        self._tensors[str(node.name)] = node

    def replace(self, node: TensorNode) -> None:
        """Insert or overwrite a tensor by name. Used by runtime injection."""
        self._tensors[str(node.name)] = node

    def remove(self, name: str) -> None:
        self._tensors.pop(str(name), None)

    def get(self, name: str) -> TensorNode:
        key = str(name)
        if key not in self._tensors:
            raise KeyError(f"Tensor {key!r} not found in registry")
        return self._tensors[key]

    def list(self) -> list[str]:
        return list(self._tensors.keys())

    def lineage_str(self, name: str) -> str:
        return self.get(name).lineage_str()

    def __contains__(self, name: object) -> bool:
        try:
            key = str(name)
        except Exception:  # noqa: BLE001
            return False
        return key in self._tensors

    def __len__(self) -> int:
        return len(self._tensors)


class SelectionState(BaseModel):
    """
    Global selection coordinates.

    Used as both the internal state object and the FastAPI request/response model.
    Assignment is validated via Pydantic (validate_assignment=True).
    """

    model_config = ConfigDict(validate_assignment=True)

    time: float = Field(default=0.0, ge=0.0, description="Time coordinate (seconds)")
    freq: float = Field(default=0.0, ge=0.0, description="Frequency coordinate (Hz)")
    ap: int = Field(default=0, ge=0, description="AP spatial index")
    ml: int = Field(default=0, ge=0, description="ML spatial index")
    channel: int | None = Field(default=None, description="Channel index (for linear arrays)")

    def update(self, **kwargs: Any) -> None:
        """Update fields in-place. Unknown keys are silently ignored."""
        fields = type(self).model_fields
        for key, value in kwargs.items():
            if key in fields:
                setattr(self, key, value)


class Viewport(BaseModel):
    """
    Visible window state — what range is shown, decoupled from where the
    cursor / playhead is.

    See ``docs/log/issue/issue-arash-20260508-142724-956601.md`` for the
    selection-vs-viewport distinction. Only ``time_range`` is modelled in
    v1; spatial / freq viewport slots are deferred until views need them.
    """

    model_config = ConfigDict(validate_assignment=True)

    time_range: tuple[float, float] | None = Field(
        default=None,
        description="Visible time window (t_lo, t_hi) in seconds, or None when unset.",
    )


class TensorScopeState:
    """
    Unified TensorScope state.

    Single source of truth for:
    - tensor registry (all tensors)
    - selection state (global coordinates)
    - active tensor (current tab)
    """

    def __init__(self) -> None:
        self.tensors = TensorRegistry()
        self.selection = SelectionState()
        self.viewport = Viewport()
        self.active_tensor: str = ""

    def set_active_tensor(self, name: str) -> None:
        if name not in self.tensors:
            raise ValueError(f"Tensor {name!r} not in registry. Available: {self.tensors.list()}")
        self.active_tensor = str(name)

    def get_active_node(self) -> TensorNode:
        return self.tensors.get(self.active_tensor)

    def update_selection(self, **kwargs: Any) -> None:
        self.selection.update(**kwargs)
