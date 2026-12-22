"""Gradient-free random search on the patch, the check for gradient masking (Athalye et al. 2018).

Sparse-RS universal patches (Croce et al., AAAI 2022) with Square Attack's proposals and size schedule
(Andriushchenko et al., ECCV 2020), as in Adversarial_Patch: a step sets one random square of the
patch to a random corner of the RGB cube and keeps it only if the loss on a fixed batch drops."""

from __future__ import annotations

import math

import numpy as np
import torch

# (last step of the stage in 1/10000 of the run, divisor of alpha_init)
STAGES = (
    (10, 1),
    (50, 2),
    (200, 4),
    (500, 8),
    (1000, 16),
    (2000, 32),
    (4000, 64),
    (6000, 128),
    (8000, 256),
)
SEED_TAG = 7919  # keeps the batch generators apart from the main one


def area_share(step: int, steps: int, alpha_init: float) -> float:
    """Share of the patch area one square covers at ``step`` of ``steps``."""
    i = int(step / steps * 10000)
    for last, divisor in STAGES:
        if i <= last:
            return alpha_init / divisor
    return alpha_init / 512


def square_side(alpha: float, patch_px: int) -> int:
    return min(patch_px, max(1, round(math.sqrt(alpha) * patch_px)))


def period_of(step: int, resample: int) -> int:
    """Which fixed batch a (1-based) step is scored on."""
    return (step - 1) // resample


def batch_rng(seed: int, period: int) -> np.random.Generator:
    return np.random.default_rng([seed, SEED_TAG, period])


def propose(patch: torch.Tensor, side: int, rng: np.random.Generator) -> torch.Tensor:
    """A copy of ``patch`` with one square changed. Draw order: top, left, colour."""
    size = patch.shape[-1]
    top = int(rng.integers(0, size - side + 1))
    left = int(rng.integers(0, size - side + 1))
    colour = torch.as_tensor(rng.integers(0, 2, size=3), dtype=patch.dtype, device=patch.device)
    out = patch.detach().clone()
    out[:, top : top + side, left : left + side] = colour[:, None, None]
    return out
