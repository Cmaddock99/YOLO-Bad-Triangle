from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lab.eval.prediction_schema import PredictionRecord

if TYPE_CHECKING:
    import torch

    from lab.models.gradients import ClassScores


class BaseModel(ABC):
    """Framework-level model interface for normalized inference/validation."""

    name: str = "base_model"

    @abstractmethod
    def load(self) -> None:
        """Load model resources and make the model ready for use."""

    @abstractmethod
    def predict(self, images: Iterable[Path], **kwargs: Any) -> Sequence[PredictionRecord]:
        """Run inference and return predictions in framework schema."""

    @abstractmethod
    def validate(self, dataset: Path | str, **kwargs: Any) -> dict[str, Any]:
        """Run validation and return framework-level metric payload."""

    def scores(self, x: torch.Tensor) -> ClassScores:
        """Differentiable class logits for a float RGB batch (B, 3, H, W) in [0, 1].

        Optional: the contract is in ``lab.models.gradients``. A model without a gradient path keeps
        this default and refuses, so an attack can't mistake "no gradient" for "robust".
        """
        from lab.models.gradients import GradientsUnavailable

        raise GradientsUnavailable(f"{type(self).__name__} has no gradient path (scores)")
