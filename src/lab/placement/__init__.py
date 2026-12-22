"""Patch placement: which people get a patch, where on them, and how big."""

from lab.placement.base import (
    BasePlacement,
    Square,
    build_placement,
    list_placements,
    register_placement,
)
from lab.placement.people import label_file, read_people, tall_enough
from lab.placement.torso import AnywhereOnPerson, TorsoLab, TorsoTrainer

__all__ = [
    "AnywhereOnPerson",
    "BasePlacement",
    "Square",
    "TorsoLab",
    "TorsoTrainer",
    "build_placement",
    "label_file",
    "list_placements",
    "read_people",
    "register_placement",
    "tall_enough",
]
