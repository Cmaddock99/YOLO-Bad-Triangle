"""Patch placement, pasting and the hiding loss used by the fortify adversaries."""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import torch
import torch.nn.functional as F

PERSON = 0


def torso_squares(
    boxes_xyxy: np.ndarray | Sequence[Sequence[float]],
    height: int,
    width: int,
    scale: float = 0.25,
    min_px: int = 16,
) -> list[tuple[int, int, int]]:
    """(top, left, side) of a square patch on every person, as the lab's ``pretrained_patch`` attack
    (``all_persons_torso``) places them: side = round(scale x box height) clipped to
    [min_px, min(H, W)]; centre x = int((x1 + x2) / 2), centre y = int(y1 + 0.35 x box height); kept
    inside the image; smallest box first, so a larger (usually nearer) person's patch lands on top."""
    boxes = [tuple(float(v) for v in b) for b in np.asarray(boxes_xyxy, dtype=float).reshape(-1, 4)]
    boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    out = []
    for x1, y1, x2, y2 in boxes:
        side = int(np.clip(round(scale * (y2 - y1)), min_px, min(height, width)))
        cx = int((x1 + x2) / 2)
        cy = int(y1 + 0.35 * (y2 - y1))
        top = int(np.clip(cy - side // 2, 0, height - side))
        left = int(np.clip(cx - side // 2, 0, width - side))
        out.append((top, left, side))
    return out


def background_squares(
    avoid_xyxy: np.ndarray | Sequence[Sequence[float]],
    height: int,
    width: int,
    count: int,
    min_px: int,
    max_frac: float,
    rng: np.random.Generator,
    tries: int = 50,
) -> list[tuple[int, int, int]]:
    """(top, left, side) of up to ``count`` squares that overlap none of the ``avoid_xyxy`` boxes (xyxy
    pixels: the people and their torso patches) and none of each other: background patches, which
    show a hardened model a patch with nobody under it. Sides are log-uniform in
    [min_px, max_frac x min(H, W)]; each square gets ``tries`` random spots before it's skipped, so a
    crowded photo can get fewer (or none)."""
    taken = [tuple(float(v) for v in b) for b in np.asarray(avoid_xyxy, dtype=float).reshape(-1, 4)]
    hi = max(1, min(height, width, max(min_px, int(max_frac * min(height, width)))))
    lo = max(1, min(min_px, hi))
    out: list[tuple[int, int, int]] = []
    for _ in range(count):
        for _ in range(tries):
            side = lo if hi == lo else round(math.exp(rng.uniform(math.log(lo), math.log(hi))))
            top = int(rng.integers(0, height - side + 1))
            left = int(rng.integers(0, width - side + 1))
            box = (left, top, left + side, top + side)
            if not any(
                min(box[2], b[2]) > max(box[0], b[0]) and min(box[3], b[3]) > max(box[1], b[1])
                for b in taken
            ):
                out.append((top, left, side))
                taken.append(box)
                break
    return out


def resize_patch(patch: torch.Tensor, side: int) -> torch.Tensor:
    """(3, S, S) -> (3, side, side), antialiased when shrinking (plain bilinear shrinking samples
    only a few stored pixels, so most of the patch would get no gradient)."""
    return F.interpolate(
        patch[None],
        size=(side, side),
        mode="bilinear",
        align_corners=False,
        antialias=side < patch.shape[-1],
    )[0]


def paste(
    img: torch.Tensor, patch: torch.Tensor, squares: Sequence[tuple[int, int, int]]
) -> torch.Tensor:
    """``img`` (3, H, W) with ``patch`` (3, S, S, in [0, 1]) resized into every (top, left, side)
    square, in order (later squares cover earlier ones). Gradients flow to the patch and to the
    uncovered image pixels."""
    if not squares:
        return img
    out = img.clone()
    for top, left, side in squares:
        out[:, top : top + side, left : left + side] = resize_patch(patch, side).to(out.dtype)
    return out


def boxmax_loss(
    logits: torch.Tensor,
    centers: torch.Tensor,
    boxes: Sequence[torch.Tensor | np.ndarray],
    margin: float = -1.5,
) -> torch.Tensor:
    """Mean over the given people of relu(max person logit among anchors centred in that person's
    box - margin): the universal-patch trainer's ``boxmax`` loss (Adversarial_Patch
    universal_patch.py). logits: (B, A) person logits; boxes: per image (n, 4) xyxy pixels."""
    terms = []
    for b, bx in enumerate(boxes):
        arr = bx.detach().cpu().numpy() if isinstance(bx, torch.Tensor) else np.asarray(bx)
        for x1, y1, x2, y2 in arr.reshape(-1, 4):
            inside = (
                (centers[:, 0] >= x1)
                & (centers[:, 0] <= x2)
                & (centers[:, 1] >= y1)
                & (centers[:, 1] <= y2)
            )
            if bool(inside.any()):
                terms.append((logits[b][inside].max() - margin).clamp(min=0))
    return torch.stack(terms).mean() if terms else logits.sum() * 0.0
