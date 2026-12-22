"""Where patches go: the placement plugin interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np

from lab.core.plugin_registry import PluginRegistry


@dataclass(frozen=True)
class Square:
    """A square patch at (top, left), ``side`` pixels wide. ``person`` is the row it was made for in
    the boxes given to ``squares`` (None = not on a person)."""

    top: int
    left: int
    side: int
    person: int | None = None

    def spot(self) -> tuple[int, int, int]:
        return self.top, self.left, self.side


class BasePlacement(ABC):
    """People in, squares out, in paste order (a later square covers an earlier one)."""

    name: str = "base_placement"

    @abstractmethod
    def squares(
        self,
        people_xyxy: np.ndarray,
        height: int,
        width: int,
        rng: np.random.Generator | None = None,
    ) -> list[Square]:
        """Squares for the people (n, 4 xyxy pixels) of one ``height`` x ``width`` photo. Every
        square lies wholly inside the photo."""


_registry: PluginRegistry[BasePlacement] = PluginRegistry("placement")
register_placement = _registry.register
list_placements = _registry.list


def build_placement(name: str, **params: object) -> BasePlacement:
    cls = _registry.get(name)
    if cls is None:
        raise ValueError(f"unknown placement {name!r}, choose from {list_placements()}")
    return cls(**params)
