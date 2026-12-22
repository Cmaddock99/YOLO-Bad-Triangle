"""The gradient path of a model plugin: ``BaseModel.scores(x)`` (legacy audit 2026-12-20, fix 6).

``predict`` and ``validate`` only report detections, so an attack that needs gradients had to reach
inside the ultralytics model. ``scores`` is the one supported way instead. Its contract:

- ``x`` is a float RGB batch (B, 3, H, W) in [0, 1], already letterboxed;
- ``sigmoid(logits[b, c, a])`` is the confidence the stock detector reports for class ``c`` at
  candidate ``a`` (before its confidence cut / NMS / top-k), and gradients flow back to ``x``;
- anything that can't meet that raises. It never returns numbers without a usable gradient, because
  an attacker with a dead or wrong gradient makes any defense look like it held.

``DetectHeadScores`` implements it for the plain ultralytics ``Detect`` head (YOLOv8, YOLO11,
YOLO26). It uses the lab's one head hook, ``lab.fortify.head_logits.HeadLogits``, and adds the
checks. Another family (YOLO-World, RT-DETR, DETR) needs its own class with the same call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import torch
import torch.nn as nn
from ultralytics.nn.modules.head import Detect

from lab.fortify.head_logits import HeadLogits

#: Largest allowed gap between the re-run logits and the stock forward pass's own logits. They are
#: bit-identical on the CPU; the slack is for GPU kernels that aren't deterministic.
STOCK_TOL = 1e-3


class GradientsUnavailable(RuntimeError):
    """This model (or this input) has no trustworthy gradient path."""


@dataclass(frozen=True)
class ClassScores:
    """Raw class logits (B, nc, A) and where each candidate looks: (A, 2) xy pixels of ``x``."""

    logits: torch.Tensor
    centers: torch.Tensor


class DetectHeadScores:
    """``DetectHeadScores(model)(x) -> ClassScores`` for an ultralytics model with a ``Detect`` head."""

    def __init__(self, model: nn.Module) -> None:
        head = model.model[-1]  # type: ignore[index]
        # Exact class on purpose. A subclass can run HeadLogits without an error and return scrambled
        # numbers: YOLO-World's class branch outputs text embeddings, not class scores.
        if type(head) is not Detect:
            raise GradientsUnavailable(
                f"no gradient path for a {type(head).__name__} head (only ultralytics Detect)"
            )
        self.model = model
        self.head = head
        self._hook = HeadLogits(model)
        self._stock: torch.Tensor | None = None

    def _grab_stock(self, module: Any, inputs: tuple, output: Any) -> None:
        preds = output[1]
        self._stock = (preds["one2one"] if self.head.end2end else preds)["scores"].detach()

    def _check_input(self, x: torch.Tensor) -> None:
        if x.ndim != 4 or x.shape[1] != 3 or not x.is_floating_point():
            raise ValueError(
                f"scores() wants a float (B, 3, H, W) batch, got {tuple(x.shape)} {x.dtype}"
            )
        stride = int(self.head.stride.max())
        if x.shape[2] % stride or x.shape[3] % stride:
            raise ValueError(f"image sides must be multiples of {stride}, got {tuple(x.shape[2:])}")
        low, high = float(x.detach().min()), float(x.detach().max())
        if not (low >= -1e-3 and high <= 1 + 1e-3):  # also catches NaN
            raise ValueError(f"scores() wants pixels in [0, 1], got [{low:g}, {high:g}]")

    def __call__(self, x: torch.Tensor) -> ClassScores:
        self._check_input(x)
        if any(m.training for m in self.model.modules()):
            raise GradientsUnavailable(
                "the model is in train mode: BatchNorm would use batch statistics"
            )
        handle = self.head.register_forward_hook(self._grab_stock)
        try:
            logits, centers = self._hook(x)
        finally:
            handle.remove()
        assert self._stock is not None
        gap = float((logits.detach() - self._stock).abs().max())
        self._stock = None
        if not gap <= STOCK_TOL:
            raise GradientsUnavailable(f"re-run logits differ from the stock detector's by {gap:g}")
        if torch.is_grad_enabled() and x.requires_grad and not logits.requires_grad:
            raise GradientsUnavailable("the logits carry no gradient to the input")
        return ClassScores(logits=logits, centers=centers)
