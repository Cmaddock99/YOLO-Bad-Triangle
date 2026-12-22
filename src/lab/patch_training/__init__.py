"""Patch training: one patch that hides every person it is put on (the lab's universal patch attack)."""

from lab.patch_training.config import EotConfig, PatchTrainConfig
from lab.patch_training.schedule import PlateauSchedule
from lab.patch_training.trainer import PatchTrainer

__all__ = ["EotConfig", "PatchTrainConfig", "PatchTrainer", "PlateauSchedule"]
