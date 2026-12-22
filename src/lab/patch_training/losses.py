"""What the patch minimises, and how it is pasted during training."""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import torch
import torch.nn.functional as F

from lab.fortify.patches import boxmax_loss, resize_patch
from lab.patch_training.config import EotConfig, PatchTrainConfig


def person_loss(
    logits: torch.Tensor,
    centers: torch.Tensor,
    boxes: Sequence[np.ndarray],
    cfg: PatchTrainConfig,
) -> torch.Tensor:
    """Loss on the person logits (B, A). boxmax: per patched person, the top logit inside their box."""
    if cfg.loss == "boxmax":
        return boxmax_loss(logits, centers, boxes, cfg.hinge_margin)
    if cfg.loss == "topk":  # mean of the top-k scores
        k = min(cfg.topk, logits.shape[1])
        return logits.sigmoid().topk(k, dim=1).values.mean()
    if cfg.loss == "max":  # Thys et al. 2019: the highest score per photo
        return logits.sigmoid().max(dim=1).values.mean()
    if cfg.loss == "hinge":
        return (logits - cfg.hinge_margin).clamp(min=0).sum(dim=1).mean()
    raise ValueError(f"unknown loss {cfg.loss!r}")


def total_variation(patch: torch.Tensor) -> torch.Tensor:
    down = (patch[:, 1:, :] - patch[:, :-1, :]).abs().mean()
    return down + (patch[:, :, 1:] - patch[:, :, :-1]).abs().mean()


def rotate(t: torch.Tensor, degrees: float) -> torch.Tensor:
    """(C, S, S) rotated about its centre, zeros outside."""
    if degrees == 0:
        return t
    a = math.radians(degrees)
    theta = torch.tensor(
        [[math.cos(a), -math.sin(a), 0.0], [math.sin(a), math.cos(a), 0.0]],
        dtype=t.dtype,
        device=t.device,
    )[None]
    grid = F.affine_grid(theta, [1, *t.shape], align_corners=False)
    return F.grid_sample(t[None], grid, mode="bilinear", padding_mode="zeros", align_corners=False)[
        0
    ]


def paste_random(
    img: torch.Tensor,
    patch: torch.Tensor,
    spots: Sequence[tuple[int, int, int]],
    eot: EotConfig,
    rng: np.random.Generator,
    noise: torch.Generator,
) -> torch.Tensor:
    """``patch`` on every (top, left, side), each with its own contrast, brightness, pixel noise and
    rotation, drawn in that order (the order Adversarial_Patch draws them)."""
    _, height, width = img.shape
    out = img
    for top, left, side in spots:
        p = resize_patch(patch, side)
        if eot.contrast or eot.bright:
            c = 1 + rng.uniform(-eot.contrast, eot.contrast) if eot.contrast else 1.0
            b = rng.uniform(-eot.bright, eot.bright) if eot.bright else 0.0
            p = p * c + b
        if eot.noise:
            p = p + torch.empty_like(p).uniform_(-eot.noise, eot.noise, generator=noise)
        p = p.clamp(0, 1)
        m = torch.ones(1, side, side, dtype=img.dtype, device=img.device)
        if eot.rot_max:
            degrees = rng.uniform(-eot.rot_max, eot.rot_max)
            p, m = rotate(p, degrees), rotate(m, degrees)
        pad = (left, width - left - side, top, height - top - side)
        out = out * (1 - F.pad(m, pad)) + F.pad(p * m, pad)
    return out
