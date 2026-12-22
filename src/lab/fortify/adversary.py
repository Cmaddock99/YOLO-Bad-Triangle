"""Adversaries for ``lab.fortify.trainer.FortifyTrainer``.

An adversary is any object with

- ``perturb(images, targets, logits_fn) -> (images, stats)``: images (B, 3, H, W) in [0, 1]; targets
  a list of (n_i, 4) xyxy pixel person boxes per image; ``logits_fn(x) -> (logits (B, nc, A),
  anchor centres (A, 2))``, differentiable (``lab.fortify.head_logits.HeadLogits``); it returns the
  batch to train on (no gradient attached) and a dict of numbers to log;
- ``state_dict()`` / ``load_state_dict(state)`` so a resumed run continues exactly.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch

from lab.fortify.patches import PERSON, background_squares, boxmax_loss, paste, torso_squares

LogitsFn = Callable[[torch.Tensor], tuple[torch.Tensor, torch.Tensor]]


class NoAdversary:
    """The control: train on the batch as it is."""

    name = "none"

    def perturb(
        self, images: torch.Tensor, targets: Sequence[torch.Tensor], logits_fn: LogitsFn
    ) -> tuple[torch.Tensor, dict[str, Any]]:
        del targets, logits_fn
        return images, {}

    def state_dict(self) -> dict[str, Any]:
        return {"name": self.name}

    def load_state_dict(self, state: dict[str, Any]) -> None:
        if state.get("name") != self.name:
            raise ValueError(f"adversary state is for {state.get('name')!r}, not {self.name!r}")


@dataclass
class PatchPoolConfig:
    patch_frac: float = 0.5  # share of images (with at least one person) that get patches
    inner_steps: int = 5  # signed-gradient steps on each image's copy of its meta-patch
    step_min: float = (
        0.004  # each meta-patch's fixed step size, log-uniform in [step_min, step_max]
    )
    step_max: float = 0.016
    beta: float = 0.25  # REPTILE meta step
    scale: float = 0.25  # patch side / person box height (the lab's threat model)
    # a range of sizes (off by default): each patched photo draws its own scale, log-uniform in
    # [lo, hi], and uses it for all its people; replaces ``scale``
    scale_range: tuple[float, float] | None = None
    min_px: int = 16
    margin: float = -1.5  # boxmax margin on the raw person logit
    size: int = 300  # stored meta-patch side
    seed: int = 0
    # background patches (off by default): a share of the images also get patches with nobody under
    # them and no label, so that a patch alone stops meaning "a person"
    bg_frac: float = 0.0  # share of images (with or without people) that get background patches
    bg_count: int = 2  # background patches per such image (fewer if the photo has no free spot)
    bg_min_px: int = 16
    bg_max_frac: float = 0.25  # largest background patch side, as a share of min(H, W)

    def check(self) -> None:
        if not 0.0 < self.patch_frac <= 1.0:
            raise ValueError("patch_frac must be in (0, 1]")
        if self.inner_steps < 0:
            raise ValueError("inner_steps must be >= 0")
        if not 0.0 < self.step_min <= self.step_max:
            raise ValueError("need 0 < step_min <= step_max")
        if not 0.0 <= self.beta <= 1.0:
            raise ValueError("beta must be in [0, 1]")
        if self.scale <= 0 or self.min_px < 1 or self.size < 8:
            raise ValueError("scale > 0, min_px >= 1 and size >= 8 are required")
        if self.scale_range is not None and not (
            len(self.scale_range) == 2 and 0.0 < self.scale_range[0] <= self.scale_range[1] <= 1.0
        ):
            raise ValueError(f"need 0 < lo <= hi <= 1 in scale_range, got {self.scale_range}")
        if not 0.0 <= self.bg_frac <= 1.0:
            raise ValueError("bg_frac must be in [0, 1]")
        if self.bg_count < 1 or self.bg_min_px < 1 or not 0.0 < self.bg_max_frac <= 1.0:
            raise ValueError("bg_count >= 1, bg_min_px >= 1 and 0 < bg_max_frac <= 1 are required")


def load_pool_images(patch_dir: Path, size: int) -> tuple[list[np.ndarray], list[str]]:
    """Every PNG under ``patch_dir`` (sorted), as RGB float32 size x size in [0, 1]."""
    tiles, names = [], []
    for path in sorted(Path(patch_dir).rglob("*.png")):
        bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if bgr is None:
            continue
        interp = cv2.INTER_AREA if max(bgr.shape[:2]) > size else cv2.INTER_LINEAR
        tile = cv2.resize(bgr, (size, size), interpolation=interp)
        tiles.append(tile[..., ::-1].astype(np.float32) / 255.0)
        names.append(str(path.relative_to(patch_dir)))
    return tiles, names


def reptile_update(
    pool: torch.Tensor, indices: np.ndarray, adapted: torch.Tensor, beta: float
) -> torch.Tensor:
    """MAT's meta update (REPTILE): each meta-patch used this step moves ``beta`` of the way toward
    the mean of its adapted copies; the others stay. Returns a new pool, clamped to [0, 1]."""
    new = pool.clone()
    idx = torch.as_tensor(np.asarray(indices), device=pool.device)
    adapted = adapted.to(pool.device, pool.dtype)
    for j in torch.unique(idx).tolist():
        mean = adapted[idx == j].mean(0)
        new[j] = (pool[j] + beta * (mean - pool[j])).clamp(0.0, 1.0)
    return new


class PatchPoolAdversary:
    """Meta Adversarial Training (Metzen et al. 2021) against a detector, with the lab's patch threat
    model. Each step, every image with people gets patches with probability ``patch_frac``: it
    draws a meta-patch from the pool, its copy takes ``inner_steps`` signed-gradient steps (the
    meta-patch's own step size) that lower the boxmax loss of its people under the current model,
    and the adapted copy is pasted on every person's torso. Each meta-patch used then moves ``beta``
    toward the mean of its adapted copies. The model trains on the result with the people's labels
    unchanged. With ``bg_frac`` > 0 a share of the images also gets background patches: squares on no
    person and no torso patch, with no label (``_background``), so the model can't learn that a patch
    alone means a person. With ``scale_range`` every patched photo gets its own patch size instead of
    the one ``scale`` (``_draw_scales``), so the model isn't hardened at a single size only."""

    name = "patch_pool"

    def __init__(
        self,
        pool: torch.Tensor,
        step_sizes: np.ndarray,
        cfg: PatchPoolConfig,
        sources: Sequence[str],
    ) -> None:
        cfg.check()
        if (
            pool.ndim != 4
            or pool.shape[1] != 3
            or pool.shape[-1] != cfg.size
            or pool.shape[-2] != cfg.size
        ):
            raise ValueError(
                f"pool must be P x 3 x {cfg.size} x {cfg.size}, got {tuple(pool.shape)}"
            )
        if len(step_sizes) != pool.shape[0] or len(sources) != pool.shape[0]:
            raise ValueError("one step size and one source name per meta-patch")
        self.pool = pool.float().clamp(0.0, 1.0).cpu()
        self.step_sizes = np.asarray(step_sizes, dtype=np.float64)
        self.cfg = cfg
        self.sources = list(sources)
        self.rng = np.random.default_rng(cfg.seed + 1)
        # background patches draw only from this stream, so the torso patches come out as without them
        self.bg_rng = np.random.default_rng(cfg.seed + 2)
        # patch sizes too: photo choice, patch choice and step sizes stay as with one size
        self.size_rng = np.random.default_rng(cfg.seed + 3)
        self.uses = np.zeros(pool.shape[0], dtype=np.int64)

    @classmethod
    def from_sources(
        cls, patch_dir: Path | None, n_noise: int, n_grey: int, cfg: PatchPoolConfig
    ) -> PatchPoolAdversary:
        """Pool = every PNG under ``patch_dir`` (e.g. published patches an attacker warm-starts from),
        then ``n_noise`` uniform-noise and ``n_grey`` mid-grey starts; step sizes log-uniform from
        ``cfg.seed``."""
        cfg.check()
        tiles, names = load_pool_images(patch_dir, cfg.size) if patch_dir else ([], [])
        rng = np.random.default_rng(cfg.seed)
        for k in range(n_noise):
            tiles.append(rng.random((cfg.size, cfg.size, 3), dtype=np.float32))
            names.append(f"noise_{k}")
        for k in range(n_grey):
            tiles.append(np.full((cfg.size, cfg.size, 3), 0.5, np.float32))
            names.append(f"grey_{k}")
        if not tiles:
            raise ValueError("empty patch pool")
        pool = (
            torch.from_numpy(np.ascontiguousarray(np.stack(tiles))).permute(0, 3, 1, 2).contiguous()
        )
        steps = np.exp(rng.uniform(math.log(cfg.step_min), math.log(cfg.step_max), len(tiles)))
        return cls(pool, steps, cfg, names)

    def _draw_scales(self, n: int) -> list[float]:
        """One patch scale (side / person height) per patched photo. The clip undoes exp(log(x))
        rounding, so lo == hi gives exactly that scale."""
        if self.cfg.scale_range is None:
            return [self.cfg.scale] * n
        lo, hi = self.cfg.scale_range
        draws = np.exp(self.size_rng.uniform(math.log(lo), math.log(hi), n))
        return [float(s) for s in np.clip(draws, lo, hi)]

    def perturb(
        self, images: torch.Tensor, targets: Sequence[torch.Tensor], logits_fn: LogitsFn
    ) -> tuple[torch.Tensor, dict[str, Any]]:
        cfg = self.cfg
        n_images = images.shape[0]
        chosen = [
            i for i in range(n_images) if len(targets[i]) and self.rng.random() < cfg.patch_frac
        ]
        if not chosen:
            stats: dict[str, Any] = {"patched_images": 0, "patched_persons": 0}
            if cfg.bg_frac <= 0:
                return images, stats
            out, bg = self._background(images.detach().clone(), targets, {}, {})
            return out, {**stats, **bg}
        height, width = int(images.shape[-2]), int(images.shape[-1])
        idx = self.rng.integers(self.pool.shape[0], size=len(chosen))
        scales = self._draw_scales(len(chosen))
        squares = [
            torso_squares(targets[i].detach().cpu().numpy(), height, width, scale, cfg.min_px)
            for i, scale in zip(chosen, scales, strict=True)
        ]
        boxes = [targets[i] for i in chosen]
        base = images[chosen].detach()
        copies = self.pool[idx].to(images.device, images.dtype).clone().requires_grad_(True)
        steps = torch.as_tensor(
            self.step_sizes[idx], device=images.device, dtype=images.dtype
        ).view(-1, 1, 1, 1)

        def loss_of(patches: torch.Tensor) -> torch.Tensor:
            batch = torch.stack(
                [paste(base[j], patches[j], squares[j]) for j in range(len(chosen))]
            )
            logits, centers = logits_fn(batch)
            return boxmax_loss(logits[:, PERSON], centers, boxes, cfg.margin)

        loss_before = None
        for _ in range(cfg.inner_steps):
            loss = loss_of(copies)
            if loss_before is None:
                loss_before = float(loss.detach())
            (grad,) = torch.autograd.grad(loss, copies)
            with torch.no_grad():
                copies -= steps * grad.sign()
                copies.clamp_(0.0, 1.0)
        adapted = copies.detach()
        with torch.no_grad():
            loss_after = float(loss_of(adapted))
            out = images.detach().clone()
            for j, i in enumerate(chosen):
                out[i] = paste(base[j], adapted[j], squares[j])
        if loss_before is None:
            loss_before = loss_after
        self.pool = reptile_update(self.pool, idx, adapted.cpu(), cfg.beta)
        np.add.at(self.uses, idx, 1)
        stats = {
            "patched_images": len(chosen),
            "patched_persons": int(sum(len(s) for s in squares)),
            "loss_before": round(loss_before, 5),
            "loss_after": round(loss_after, 5),
        }
        if cfg.scale_range is not None:
            stats["scale_min"], stats["scale_max"] = round(min(scales), 4), round(max(scales), 4)
        if cfg.bg_frac > 0:
            copies_by_image = {i: adapted[j] for j, i in enumerate(chosen)}
            squares_by_image = {i: squares[j] for j, i in enumerate(chosen)}
            out, bg = self._background(out, targets, copies_by_image, squares_by_image)
            stats.update(bg)
        return out, stats

    def _background(
        self,
        out: torch.Tensor,
        targets: Sequence[torch.Tensor],
        copies: dict[int, torch.Tensor],
        squares: dict[int, list[tuple[int, int, int]]],
    ) -> tuple[torch.Tensor, dict[str, int]]:
        """Background patches on a ``bg_frac`` share of the images: up to ``bg_count`` squares that
        overlap no person and no torso patch, with no label (MAT placed its patches off the objects;
        InsCAT trains on patch-only negatives). An image with torso patches gets its own adapted copy,
        so the only difference from its torso patches is that nobody is under it; the others get a
        random pool patch. Draws only from ``bg_rng``."""
        cfg = self.cfg
        height, width = int(out.shape[-2]), int(out.shape[-1])
        images_done = patches_done = 0
        with torch.no_grad():
            for i in range(out.shape[0]):
                if self.bg_rng.random() >= cfg.bg_frac:
                    continue
                people = targets[i].detach().cpu().numpy().reshape(-1, 4)
                torso = [
                    (left, top, left + side, top + side) for top, left, side in squares.get(i, [])
                ]
                avoid = np.concatenate([people, np.asarray(torso, dtype=float).reshape(-1, 4)])
                spots = background_squares(
                    avoid, height, width, cfg.bg_count, cfg.bg_min_px, cfg.bg_max_frac, self.bg_rng
                )
                if not spots:
                    continue
                if i in copies:
                    patch = copies[i]
                else:
                    pick = int(self.bg_rng.integers(self.pool.shape[0]))
                    patch = self.pool[pick].to(out.device, out.dtype)
                out[i] = paste(out[i], patch, spots)
                images_done += 1
                patches_done += len(spots)
        return out, {"bg_images": images_done, "bg_patches": patches_done}

    def state_dict(self) -> dict[str, Any]:
        state = {
            "name": self.name,
            "pool": self.pool.clone(),
            "step_sizes": self.step_sizes.copy(),
            "sources": list(self.sources),
            "uses": self.uses.copy(),
            "rng": self.rng.bit_generator.state,
            "cfg": asdict(self.cfg),
        }
        if self.cfg.bg_frac > 0:
            state["bg_rng"] = self.bg_rng.bit_generator.state
        if self.cfg.scale_range is not None:
            state["size_rng"] = self.size_rng.bit_generator.state
        return state

    def load_state_dict(self, state: dict[str, Any]) -> None:
        if state.get("name") != self.name:
            raise ValueError(f"adversary state is for {state.get('name')!r}, not {self.name!r}")
        saved = {
            **asdict(PatchPoolConfig()),
            **state["cfg"],
        }  # states from before bg_* and scale_range existed
        if saved != asdict(self.cfg):
            raise ValueError("adversary settings differ from the saved run's; refusing to resume")
        if (
            tuple(state["pool"].shape) != tuple(self.pool.shape)
            or list(state["sources"]) != self.sources
        ):
            raise ValueError("saved patch pool doesn't match this pool's sources")
        self.pool = state["pool"].float().cpu()
        self.step_sizes = np.asarray(state["step_sizes"], dtype=np.float64)
        self.uses = np.asarray(state["uses"], dtype=np.int64)
        self.rng.bit_generator.state = state["rng"]
        if "bg_rng" in state:
            self.bg_rng.bit_generator.state = state["bg_rng"]
        if "size_rng" in state:
            self.size_rng.bit_generator.state = state["size_rng"]
