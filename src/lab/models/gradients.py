"""The gradient path of a model plugin: ``BaseModel.scores(x)`` (legacy audit 2026-12-20, fix 6).

``predict`` and ``validate`` only report detections, so an attack that needs gradients had to reach
inside the ultralytics model. ``scores`` is the one supported way instead. Its contract:

- ``x`` is a float RGB batch (B, 3, H, W) in [0, 1], already letterboxed;
- ``sigmoid(logits[b, c, a])`` is the confidence the stock detector reports for class ``c`` at
  candidate ``a`` (before its confidence cut / NMS / top-k), and gradients flow back to ``x``;
- anything that can't meet that raises. It never returns numbers without a usable gradient, because
  an attacker with a dead or wrong gradient makes any defense look like it held.

``build_head_scores(model)`` picks the class for the model's head and refuses a head it doesn't know:

- ``DetectHeadScores``: the plain ultralytics ``Detect`` head (YOLOv8, YOLO11, YOLO26). It uses the
  lab's one head hook, ``lab.fortify.head_logits.HeadLogits``.
- ``WorldDetectScores``: the YOLO-World head, with the vocabulary stored in the weights file.

Another family (RT-DETR, DETR) needs its own subclass of ``HeadScores``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import torch
import torch.nn as nn
from ultralytics.nn.modules.head import Detect, WorldDetect

from lab.fortify.head_logits import HeadLogits, anchor_centers

#: Largest allowed gap between our numbers and the stock detector's own: logits for ``Detect``,
#: confidences for ``WorldDetect``. They are bit-identical on the CPU; the slack is for GPU kernels
#: that aren't deterministic.
STOCK_TOL = 1e-3


class GradientsUnavailable(RuntimeError):
    """This model (or this input) has no trustworthy gradient path."""


def _tidy_gradient(module: nn.Module, inputs: tuple, output: torch.Tensor) -> None:
    if output.requires_grad:
        output.register_hook(torch.Tensor.contiguous)


def guard_batch_norms(model: nn.Module) -> None:
    """Make ``model``'s input gradients right for a batch of one image.

    PyTorch 2.5.1's CPU batch norm silently returns a wrong gradient (wrong sign included) when the batch
    is exactly 1 and the gradient coming in is laid out channels-last, as an ``einsum`` hands it back.
    YOLO-World's text matching does that; YOLOv8, YOLO11 and YOLO26 don't. Batches of 2 or more and
    torch 2.11 are right. The guard puts that gradient in the normal layout first; where it already is,
    nothing changes. Found 2026-12-22 with a finite difference.
    """
    for module in model.modules():
        if isinstance(module, nn.BatchNorm2d):
            module.register_forward_hook(_tidy_gradient)


@dataclass(frozen=True)
class ClassScores:
    """Raw class logits (B, nc, A) and where each candidate looks: (A, 2) xy pixels of ``x``."""

    logits: torch.Tensor
    centers: torch.Tensor


class HeadScores:
    """``HeadScores(model)(x) -> ClassScores``: the checks every head shares. A subclass names its head
    class and computes the logits."""

    head_class: type[nn.Module]

    def __init__(self, model: nn.Module) -> None:
        head: Any = model.model[-1]  # type: ignore[index]
        # Exact class on purpose. A subclass can run HeadLogits without an error and return scrambled
        # numbers: YOLO-World's class branch outputs text embeddings, not class scores.
        if type(head) is not self.head_class:
            raise GradientsUnavailable(
                f"no gradient path for a {type(head).__name__} head "
                f"({type(self).__name__} reads only {self.head_class.__name__})"
            )
        guard_batch_norms(model)
        self.model = model
        self.head = head

    def _logits(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Class logits (B, nc, A) and centres (A, 2), checked against the stock detector's output."""
        raise NotImplementedError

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
        logits, centers = self._logits(x)
        if torch.is_grad_enabled() and x.requires_grad and not logits.requires_grad:
            raise GradientsUnavailable("the logits carry no gradient to the input")
        return ClassScores(logits=logits, centers=centers)


def _check_gap(ours: torch.Tensor, stock: torch.Tensor) -> None:
    gap = float((ours.detach() - stock.detach()).abs().max())
    if not gap <= STOCK_TOL:  # also catches NaN
        raise GradientsUnavailable(f"these scores differ from the stock detector's by {gap:g}")


class DetectHeadScores(HeadScores):
    """The plain ``Detect`` head. YOLO26 reports detections without a gradient, so the head is run
    again on its own input (``HeadLogits``) and compared with the stock pass."""

    head_class = Detect

    def __init__(self, model: nn.Module) -> None:
        super().__init__(model)
        self._hook = HeadLogits(model)
        self._stock: torch.Tensor | None = None

    def _grab_stock(self, module: Any, inputs: tuple, output: Any) -> None:
        preds = output[1]
        self._stock = (preds["one2one"] if self.head.end2end else preds)["scores"].detach()

    def _logits(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        handle = self.head.register_forward_hook(self._grab_stock)
        try:
            logits, centers = self._hook(x)
        finally:
            handle.remove()
        assert self._stock is not None
        _check_gap(logits, self._stock)
        self._stock = None
        return logits, centers


class WorldDetectScores(HeadScores):
    """The YOLO-World head. The stock pass itself carries the gradient: next to the confidences it
    reports, (B, 4 + nc, A), it returns the logits they come from."""

    head_class = WorldDetect

    def _logits(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        reported, side = self.model(x)
        logits = side["scores"]
        _check_gap(logits.sigmoid(), reported[:, 4:])
        return logits, anchor_centers(side["feats"], int(x.shape[-2]), int(x.shape[-1]))


def build_head_scores(model: nn.Module) -> HeadScores:
    """The gradient path for this model's head; raises ``GradientsUnavailable`` if there is none."""
    world = type(model.model[-1]) is WorldDetect  # type: ignore[index]
    return WorldDetectScores(model) if world else DetectHeadScores(model)
