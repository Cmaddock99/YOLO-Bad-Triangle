from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import torch
from PIL import Image
from ultralytics import YOLO

from lab.eval.prediction_adapter import normalize_ultralytics_result
from lab.eval.prediction_schema import PredictionRecord
from lab.models.base_model import BaseModel
from lab.models.framework_registry import register_model
from lab.models.gradients import (
    ClassScores,
    HeadScores,
    build_head_scores,
    guard_batch_norms,
)
from lab.models.model_utils import model_label_from_path, normalize_model_path

#: Photos per forward pass when the config's ``predict.batch`` isn't set. Ultralytics runs a list
#: source as one batch, so unchunked memory grows with the number of photos.
DEFAULT_PREDICT_BATCH = 16


def _photo_size(path: str) -> tuple[int, int]:
    """(width, height) as ultralytics sees the photo after ``exif_transpose``, from the header."""
    with Image.open(path) as image:
        width, height = image.size
        if image.getexif().get(0x0112, 1) in (5, 6, 7, 8):  # EXIF orientations that swap the axes
            width, height = height, width
    return width, height


@dataclass
@register_model("yolo", "ultralytics_yolo")
class YOLOModelAdapter(BaseModel):
    """Framework YOLO model plugin."""

    model: str | None = None
    name: str = "yolo_adapter"
    _model: YOLO = field(init=False, repr=False)
    _model_label: str = field(init=False, repr=False)
    _grad: HeadScores | None = field(init=False, repr=False, default=None)

    def load(self) -> None:
        model_path = normalize_model_path(self.model)
        self._model_label = model_label_from_path(model_path)
        self._model = YOLO(model_path)
        network: Any = self._model.model
        guard_batch_norms(network)  # attacks with their own loss backpropagate through this copy
        self._grad = None

    def _ensure_loaded(self) -> None:
        if not hasattr(self, "_model"):
            self.load()

    def scores(self, x: torch.Tensor) -> ClassScores:
        """Differentiable class logits (``lab.models.gradients``). The first call loads a private copy of
        the weights: ``predict`` fuses the shared model in place, which shifts its logits slightly."""
        if self._grad is None:
            model: Any = YOLO(normalize_model_path(self.model)).model  # typed str | Module there
            self._grad = build_head_scores(model.eval().requires_grad_(False))
        self._grad.model.to(x.device)
        return self._grad(x)

    def predict(self, images: Iterable[Path], **kwargs: Any) -> list[PredictionRecord]:
        """Predict in chunks of ``batch`` photos (config ``predict.batch``, default 16).

        Ultralytics runs a list source as ONE batch (``LoadPilAndNumpy``), so a long list needed
        memory for every photo at once: 288 photos through yolo26m took about 15 GB. Chunked
        results match that single batch up to float rounding, and each record is named after its
        photo (for a list source ultralytics reports ``image0.jpg``, ``image1.jpg``, ...).
        """
        self._ensure_loaded()
        sources = [str(path) for path in images]
        batch = max(1, int(kwargs.pop("batch", None) or DEFAULT_PREDICT_BATCH))
        if "rect" not in kwargs and len({_photo_size(s) for s in sources}) > 1:
            # One batch of mixed sizes got the square letterbox (ultralytics' pre_transform sets
            # auto=False); a chunk of one size would get the tighter auto letterbox instead.
            kwargs["rect"] = False
        records: list[PredictionRecord] = []
        for start in range(0, len(sources), batch):
            chunk = sources[start : start + batch]
            results = self._model.predict(source=chunk, save=False, **kwargs)
            records.extend(
                normalize_ultralytics_result(result, model_name=self._model_label, image_path=path)
                for path, result in zip(chunk, results, strict=True)
            )
        return records

    def validate(self, dataset: Path | str, **kwargs: Any) -> dict[str, Any]:
        self._ensure_loaded()
        results = self._model.val(data=str(dataset), **kwargs)
        box = getattr(results, "box", None)
        if box is None:
            return {"precision": None, "recall": None, "mAP50": None, "mAP50-95": None}

        def _to_float_or_none(val: object) -> float | None:
            if val is None:
                return None
            return float(val)  # type: ignore[arg-type]

        return {
            "precision": _to_float_or_none(getattr(box, "mp", None)),
            "recall": _to_float_or_none(getattr(box, "mr", None)),
            "mAP50": _to_float_or_none(getattr(box, "map50", None)),
            "mAP50-95": _to_float_or_none(getattr(box, "map", None)),
        }
