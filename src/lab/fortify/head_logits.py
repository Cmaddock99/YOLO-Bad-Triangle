"""Differentiable class logits of the branch a YOLO detector's stock inference reports.

In ultralytics 8.4.x a YOLO26 (end-to-end) Detect head feeds its one2one branch detached features in
every mode, so a loss on the stock output has no gradient to the input. ``HeadLogits`` captures the
head's input with a forward pre-hook and re-runs ``head.forward_head`` on it with the one2one heads
(the one2many heads for older models): the same values as the stock branch, with gradients. The same
handle as Adversarial_Patch's ``universal_patch.Handle``, but on any DetectionModel (e.g. the one being
trained), without freezing its weights.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import torch
import torch.nn as nn


def detect_head(model: nn.Module) -> nn.Module:
    """The Detect head of an ultralytics DetectionModel (its last layer)."""
    return model.model[-1]  # type: ignore[index]


def anchor_centers(feats: Sequence[torch.Tensor], img_h: int, img_w: int) -> torch.Tensor:
    """(A, 2) xy pixel centres of the head's anchors, in the order forward_head flattens them
    (per level, row-major over the h x w grid)."""
    out = []
    for f in feats:
        h, w = f.shape[-2:]
        sy, sx = img_h / h, img_w / w
        ys, xs = torch.meshgrid(
            torch.arange(h, device=f.device), torch.arange(w, device=f.device), indexing="ij"
        )
        out.append(torch.stack([(xs.reshape(-1) + 0.5) * sx, (ys.reshape(-1) + 0.5) * sy], dim=1))
    return torch.cat(out).float()


class HeadLogits:
    """``logits, centers = HeadLogits(model)(x)``: raw class logits (B, nc, A) of the branch stock
    inference uses, and the anchor centres (A, 2). Put the model in eval() first (BatchNorm uses its
    running statistics); gradients flow to ``x`` and to the weights."""

    def __init__(self, model: nn.Module) -> None:
        self.model = model
        self.head = detect_head(model)
        self._feats: list[torch.Tensor] | None = None

    def _grab(self, module: Any, inputs: tuple) -> None:
        self._feats = list(inputs[0])

    def branch(self) -> dict[str, Any]:
        return self.head.one2one if getattr(self.head, "end2end", False) else self.head.one2many

    def __call__(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        handle = self.head.register_forward_pre_hook(self._grab)
        try:
            self.model(x)
        finally:
            handle.remove()
        assert self._feats is not None
        scores = self.head.forward_head(self._feats, **self.branch())["scores"]
        return scores, anchor_centers(self._feats, int(x.shape[-2]), int(x.shape[-1]))
