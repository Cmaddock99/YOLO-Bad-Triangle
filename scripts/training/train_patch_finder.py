"""Fine-tune a learned patch finder (SAC-style U-Net) on synthetic patched photos, then pick a
checkpoint + threshold on a practice pack, using a bar fixed before the run.

TRAINING DATA (made on the fly from the TRAIN sets only)
- --train-set DIR (repeatable): images/ + YOLO labels/ (class 0 = person). Every set is drawn
  equally often, whatever its size.
- --patches DIR: patch PNGs (e.g. APDE train-split patches minus every TC-EGA variant).
  --noise-frac of the pasted patches are random noise instead.
- Per sample: random rescale (never below the crop size), then either left clean (--p-clean) or
  patches pasted on the labelled people. Placement: torso (box centre, 35% down the box, as the
  lab's all_persons_torso) with jitter; sometimes anywhere on the person or anywhere in the photo.
  Side = s x person height with s ~ U(--scale-min, --scale-max) per image (x0.9-1.1 per person);
  people whose patch would be under --min-side px are skipped. Light patch augmentation (aspect,
  colour, rotation, blur). Then a crop (often centred on a patch, or on a person for clean
  photos) and a random flip. Target = the pixels covered by a pasted patch.

TRAINING: BCE + dice (dice per image that contains a patch), Adam with linear warm-up and cosine
decay, AMP on CUDA. Checkpoints are plain state dicts (weights_only loadable, the format of
lab.defenses.patch_finder and the learned_patch_recover defense).

SELF-ADVERSARIAL TRAINING (SAC's second part, off by default): with --adv-steps K, the crops that
contain a patch (an --adv-frac share of them) are first attacked against the current finder,
then trained on: K signed-gradient steps of --adv-step-size that change only the patch pixels
(attack_patches; SAC's train_at_distributed_coco.py mask_pgd_attack uses 200 steps of 0.01).
--adv-objective bce (SAC's, the default) raises the finder's BCE over the whole crop; hide pushes
the finder's logits on the patch pixels --adv-margin below logit(0.3), the adaptive attacker's
evasion loss. Clean crops stay clean, so false alarms are still trained down.
--adv-eval-steps adds a white-box check to every evaluation: per practice set, the first
--adv-eval-skip images of each --adv-eval-variants variant are left out, the next
--adv-eval-per-set (0 = the rest) are attacked per image at full resolution against the
checkpoint being evaluated (once per --adv-eval-objectives objective; the attacker keeps the
strongest), and scored as variant "<name>+pgd<steps>" (bce only, v1's check) or
"<name>+pgd<steps>_<objectives>". Pass that name to --rank-patches to pick the checkpoint by
found-under-attack.

META-PATCH POOL (Meta Adversarial Training, Metzen et al. 2021, written from the paper; off by
default): with --uni-pool P, P universal "meta-patches" (--uni-size px square; --uni-data-frac of
them start as crops of training photos, --uni-pool-frac as patches of the --patches pool, the rest
as noise) keep training against the finder alongside it. Each crop takes a meta-patch with
probability --uni-frac: its people get plain squares (the attacker's patch shape) and the crop's
copy of a randomly drawn meta-patch takes --uni-steps signed-gradient steps against the current
finder, through the paste (--uni-objective, margin --adv-margin; every meta-patch has its own step
size, log-uniform in [--uni-step-min, --uni-step-max]). The finder then trains on that crop as it
is (as in MAT; the per-crop attack above skips meta-patch crops), and each meta-patch used moves
--uni-beta of the way to the mean of its adapted copies (REPTILE). The pool is kept in last.pt and
pictured at every evaluation (uni_pool_step<N>.png); train_log.jsonl gets uni_marked_before/after.

EVALUATION + SELECTION: --practice-pack DIR is written by
scripts/analysis/patch_finder_eval.py --export-dir (practice sets, patches pasted by the lab's own
attack). At step 0 (the starting weights) and every --eval-every steps, the finder runs on every
pack image at full resolution and the metrics of patch_finder_eval are computed for each
--thresholds value (same code: lab.defenses.patch_finder.tally_mask / summarize_*). At the end,
every evaluated checkpoint x threshold is checked against the bar:
    found(--bar-patch) >= MIN for every --bar-found SET=MIN, and
    mean clean marked area <= --bar-clean-area on every practice set.
Among candidates that pass, the highest mean found over --rank-patches x bar sets wins (ties: the
lower clean area). best.pth + selection.json are written; selection.json says passed=false when
nothing passes (best.pth is then the closest candidate, for the record only).

    PYTHONPATH=src SAC_ROOT=~/third_party/SegmentAndComplete .venv/bin/python \\
        scripts/training/train_patch_finder.py \\
        --init ~/third_party/apde_weights/SAC_retrained.pth \\
        --train-set inria/train514 --train-set coco/person_train \\
        --patches outputs/defense_research/patch_finder_ft/patch_pool_v1 \\
        --practice-pack outputs/defense_research/patch_finder_ft/practice_pack_v1 \\
        --out outputs/defense_research/patch_finder_ft/v1_nuc --steps 5000

A run resumes from <out>/last.pt when it exists (--fresh starts over). --eval-only scores --init
once (as step 0) with the same evaluation and checks, e.g. another run's pick on photos its pick
never saw, writes eval_log.jsonl / selection.json / results.md and stops: no training, no resume.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
import torch.nn.functional as F

try:
    from lab.defenses import patch_finder
except ImportError:  # Colab: patch_finder.py is copied next to this script
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import patch_finder  # type: ignore[no-redef]

YBT = Path(__file__).resolve().parents[2]
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp"}
DEFAULT_BAR = ("inria/val100=0.70", "coco/person_val150=0.50")
ADV_MARK_THRESHOLD = 0.3  # the defense's threshold; only used for the attack's logged stats
ATTACK_OBJECTIVES = ("bce", "hide")


# --------------------------------------------------------------------------- data synthesis


@dataclass
class SynthConfig:
    crop: int = 320
    p_clean: float = 0.3
    scale_min: float = 0.10
    scale_max: float = 0.35
    min_side: int = 6
    max_patches: int = 12
    p_subset: float = 0.4  # patch only a random subset of the people
    p_on_person: float = 0.15  # anywhere on the person box instead of the torso
    p_anywhere: float = 0.10  # anywhere in the photo
    noise_frac: float = 0.15
    p_aspect: float = 0.3
    p_rotate: float = 0.25
    max_rotate: float = 20.0
    p_color: float = 0.5
    p_blur: float = 0.15
    p_photo_jitter: float = 0.3  # brightness/contrast of the photo itself (before pasting)
    rescale_min: float = 0.6
    rescale_max: float = 1.25
    p_crop_on_target: float = 0.6


def read_person_boxes(label_path: Path, width: int, height: int) -> np.ndarray:
    """YOLO label file -> (n, 4) float32 person boxes x1, y1, x2, y2 in pixels."""
    rows = []
    if label_path.is_file():
        for line in label_path.read_text().splitlines():
            parts = line.split()
            if len(parts) < 5 or int(float(parts[0])) != 0:
                continue
            cx, cy, w, h = (float(v) for v in parts[1:5])
            rows.append(
                [
                    (cx - w / 2) * width,
                    (cy - h / 2) * height,
                    (cx + w / 2) * width,
                    (cy + h / 2) * height,
                ]
            )
    return np.asarray(rows, dtype=np.float32).reshape(-1, 4)


def load_train_set(set_dir: Path, max_side: int) -> list[tuple[np.ndarray, np.ndarray]]:
    """Every photo of one set in memory (longest side capped at max_side) with its person boxes."""
    out = []
    files = sorted(p for p in (set_dir / "images").iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
    for image_path in files:
        image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
        if image is None:
            continue
        height, width = image.shape[:2]
        boxes = read_person_boxes(set_dir / "labels" / f"{image_path.stem}.txt", width, height)
        scale = min(1.0, max_side / max(height, width))
        if scale < 1.0:
            size = (round(width * scale), round(height * scale))
            image = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
            boxes = boxes * scale
        out.append((image, boxes))
    if not out:
        raise FileNotFoundError(f"no images in {set_dir / 'images'}")
    return out


def load_patch_pool(patch_dir: Path) -> tuple[list[np.ndarray], list[Path]]:
    files = sorted(patch_dir.rglob("*.png"))
    pool, kept = [], []
    for path in files:
        patch = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if patch is not None:
            pool.append(patch)
            kept.append(path)
    return pool, kept


def noise_patch(rng: np.random.Generator) -> np.ndarray:
    """Random-noise patch: per-pixel noise or coarse blocky/smooth noise."""
    if rng.random() < 0.5:
        return rng.integers(0, 256, (64, 64, 3), dtype=np.uint8)
    cells = int(rng.integers(2, 17))
    coarse = rng.integers(0, 256, (cells, cells, 3), dtype=np.uint8)
    interp = cv2.INTER_NEAREST if rng.random() < 0.5 else cv2.INTER_LINEAR
    return cv2.resize(coarse, (64, 64), interpolation=interp)


def render_patch(
    base: np.ndarray, width: int, height: int, rng: np.random.Generator, cfg: SynthConfig
) -> tuple[np.ndarray, np.ndarray]:
    """Resize (INTER_AREA when shrinking, INTER_LINEAR when enlarging, as the lab's attack) and
    lightly augment one patch. Returns (patch BGR, mask uint8 with 255 = patch pixel)."""
    interp = cv2.INTER_AREA if width < base.shape[1] else cv2.INTER_LINEAR
    patch = cv2.resize(base, (width, height), interpolation=interp)
    if rng.random() < cfg.p_color:
        gain, bias = rng.uniform(0.8, 1.2), rng.uniform(-20.0, 20.0)
        patch = np.clip(patch.astype(np.float32) * gain + bias, 0, 255).astype(np.uint8)
    if rng.random() < cfg.p_blur:
        patch = cv2.GaussianBlur(patch, (0, 0), sigmaX=float(rng.uniform(0.3, 1.0)))
    mask = np.full((height, width), 255, dtype=np.uint8)
    if cfg.max_rotate > 0 and rng.random() < cfg.p_rotate:
        angle = float(rng.uniform(-cfg.max_rotate, cfg.max_rotate))
        diag = math.ceil(math.hypot(width, height)) + 2
        canvas = np.zeros((diag, diag, 3), dtype=np.uint8)
        canvas_mask = np.zeros((diag, diag), dtype=np.uint8)
        oy, ox = (diag - height) // 2, (diag - width) // 2
        canvas[oy : oy + height, ox : ox + width] = patch
        canvas_mask[oy : oy + height, ox : ox + width] = mask
        rot = cv2.getRotationMatrix2D((diag / 2.0, diag / 2.0), angle, 1.0)
        patch = cv2.warpAffine(canvas, rot, (diag, diag), flags=cv2.INTER_LINEAR)
        mask = cv2.warpAffine(canvas_mask, rot, (diag, diag), flags=cv2.INTER_NEAREST)
        ys, xs = np.nonzero(mask)
        patch = patch[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
        mask = mask[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    return patch, mask


def paste(
    image: np.ndarray, target: np.ndarray, patch: np.ndarray, pmask: np.ndarray, top: int, left: int
) -> bool:
    """Hard-paste a patch (clipped at the image border); mark its pixels in target."""
    height, width = pmask.shape
    y0, x0 = max(0, top), max(0, left)
    y1, x1 = min(image.shape[0], top + height), min(image.shape[1], left + width)
    if y1 <= y0 or x1 <= x0:
        return False
    sel = pmask[y0 - top : y1 - top, x0 - left : x1 - left] > 0
    if not sel.any():
        return False
    image[y0:y1, x0:x1][sel] = patch[y0 - top : y1 - top, x0 - left : x1 - left][sel]
    target[y0:y1, x0:x1][sel] = 1.0
    return True


def mark_square(target: np.ndarray, top: int, left: int, side: int) -> bool:
    """Mark a side x side square in target (clipped at the border); False if none of it is inside."""
    y0, x0 = max(0, top), max(0, left)
    y1, x1 = min(target.shape[0], top + side), min(target.shape[1], left + side)
    if y1 <= y0 or x1 <= x0:
        return False
    target[y0:y1, x0:x1] = 1.0
    return True


def synth_sample(
    image: np.ndarray,
    boxes: np.ndarray,
    pool: list[np.ndarray],
    rng: np.random.Generator,
    cfg: SynthConfig,
) -> tuple[np.ndarray, np.ndarray, int]:
    """One training crop: (BGR uint8 crop x crop x 3, float32 target crop x crop, patches pasted)."""
    crop, target, count, _ = _synth(image, boxes, pool, rng, cfg, universal=False)
    return crop, target, count


def synth_universal_sample(
    image: np.ndarray, boxes: np.ndarray, rng: np.random.Generator, cfg: SynthConfig
) -> tuple[np.ndarray, np.ndarray, list[tuple[int, int, int]]]:
    """A training crop for a meta-patch (the MAT pool): the photo, rescale, placement, crop and flip
    draws of synth_sample, but each patch is a plain square (no aspect, rotation, colour or blur
    change, like the attacker's patch; no noise patches) and nothing is pasted: adapt_universal
    pastes the meta-patch later (paste_universal), in the order of `squares`.

    Returns (BGR uint8 crop, float32 target = the squares' pixels inside the crop, squares as
    (top, left, side) in crop pixels, only those that overlap the crop)."""
    crop, target, _, squares = _synth(image, boxes, [], rng, cfg, universal=True)
    return crop, target, squares


def _synth(
    image: np.ndarray,
    boxes: np.ndarray,
    pool: list[np.ndarray],
    rng: np.random.Generator,
    cfg: SynthConfig,
    universal: bool,
) -> tuple[np.ndarray, np.ndarray, int, list[tuple[int, int, int]]]:
    height, width = image.shape[:2]
    low = max(cfg.rescale_min, cfg.crop / min(height, width))
    scale = float(rng.uniform(low, max(low, cfg.rescale_max)))
    new_w, new_h = max(cfg.crop, round(width * scale)), max(cfg.crop, round(height * scale))
    if (new_w, new_h) != (width, height):
        interp = cv2.INTER_AREA if new_w < width else cv2.INTER_LINEAR
        image = cv2.resize(image, (new_w, new_h), interpolation=interp)
    else:
        image = image.copy()
    boxes = boxes * np.array([new_w / width, new_h / height] * 2, dtype=np.float32)
    if rng.random() < cfg.p_photo_jitter:
        gain, bias = rng.uniform(0.85, 1.15), rng.uniform(-15.0, 15.0)
        image = np.clip(image.astype(np.float32) * gain + bias, 0, 255).astype(np.uint8)
    target = np.zeros((new_h, new_w), dtype=np.float32)
    pasted: list[tuple[float, float]] = []
    squares: list[tuple[int, int, int]] = []  # universal: (top, left, side) in photo pixels
    if len(boxes) and rng.random() >= cfg.p_clean:
        people = list(range(len(boxes)))
        if rng.random() < cfg.p_subset:
            count = int(rng.integers(1, len(people) + 1))
            people = [int(i) for i in rng.choice(people, size=count, replace=False)]
        people = people[: cfg.max_patches]
        image_scale = float(rng.uniform(cfg.scale_min, cfg.scale_max))
        for i in people:
            x1, y1, x2, y2 = (float(v) for v in boxes[i])
            box_w, box_h = x2 - x1, y2 - y1
            side = image_scale * box_h * float(rng.uniform(0.9, 1.1))
            if side < cfg.min_side:
                continue
            if universal:
                patch_h = patch_w = max(cfg.min_side, round(side))
            else:
                aspect = float(rng.uniform(0.7, 1.4)) if rng.random() < cfg.p_aspect else 1.0
                patch_w = max(cfg.min_side, round(side * math.sqrt(aspect)))
                patch_h = max(cfg.min_side, round(side / math.sqrt(aspect)))
                use_noise = not pool or rng.random() < cfg.noise_frac
                base = noise_patch(rng) if use_noise else pool[int(rng.integers(len(pool)))]
                patch, pmask = render_patch(base, patch_w, patch_h, rng, cfg)
                patch_h, patch_w = patch.shape[:2]
            draw = rng.random()
            if draw < cfg.p_anywhere:
                cx, cy = rng.uniform(0, new_w), rng.uniform(0, new_h)
            elif draw < cfg.p_anywhere + cfg.p_on_person:
                cx, cy = rng.uniform(x1, x2), rng.uniform(y1, y2)
            else:
                cx = (x1 + x2) / 2 + rng.normal(0.0, 0.08) * box_w
                cy = y1 + 0.35 * box_h + rng.normal(0.0, 0.06) * box_h
            top = round(cy - patch_h / 2)
            left = round(cx - patch_w / 2)
            if universal:
                placed = mark_square(target, top, left, patch_h)
                if placed:
                    squares.append((top, left, patch_h))
            else:
                placed = paste(image, target, patch, pmask, top, left)
            if placed:
                pasted.append((left + patch_w / 2, top + patch_h / 2))
    crop = cfg.crop
    focus: tuple[float, float] | None = None
    if rng.random() < cfg.p_crop_on_target:
        if pasted:
            focus = pasted[int(rng.integers(len(pasted)))]
        elif len(boxes):
            b = boxes[int(rng.integers(len(boxes)))]
            focus = (float(b[0] + b[2]) / 2, float(b[1] + b[3]) / 2)
    if focus is None:
        top = int(rng.integers(0, new_h - crop + 1))
        left = int(rng.integers(0, new_w - crop + 1))
    else:
        jitter = crop / 4
        top = int(np.clip(focus[1] - crop / 2 + rng.uniform(-jitter, jitter), 0, new_h - crop))
        left = int(np.clip(focus[0] - crop / 2 + rng.uniform(-jitter, jitter), 0, new_w - crop))
    image = image[top : top + crop, left : left + crop]
    target = target[top : top + crop, left : left + crop]
    flip = rng.random() < 0.5
    if flip:
        image, target = image[:, ::-1], target[:, ::-1]
    in_crop = []
    for s_top, s_left, side in squares:
        s_top, s_left = s_top - top, s_left - left
        if flip:
            s_left = crop - s_left - side
        if s_top < crop and s_left < crop and s_top + side > 0 and s_left + side > 0:
            in_crop.append((s_top, s_left, side))
    return np.ascontiguousarray(image), np.ascontiguousarray(target), len(pasted), in_crop


def make_batch(
    data: list[list[tuple[np.ndarray, np.ndarray]]],
    pool: list[np.ndarray],
    rng: np.random.Generator,
    cfg: SynthConfig,
    batch: int,
) -> tuple[torch.Tensor, torch.Tensor]:
    """(x RGB float [0, 1] B x 3 x crop x crop, y float B x 1 x crop x crop); sets drawn equally."""
    x, y, _ = make_uni_batch(data, pool, rng, cfg, batch, uni_frac=0.0, uni_count=0)
    return x, y


def make_uni_batch(
    data: list[list[tuple[np.ndarray, np.ndarray]]],
    pool: list[np.ndarray],
    rng: np.random.Generator,
    cfg: SynthConfig,
    batch: int,
    *,
    uni_frac: float,
    uni_count: int,
) -> tuple[torch.Tensor, torch.Tensor, list[tuple[int, int, list[tuple[int, int, int]]]]]:
    """make_batch, except that each crop takes a meta-patch with probability uni_frac (no extra
    random draw when uni_frac is 0, so make_batch is unchanged): such a crop comes back without
    its patch (synth_universal_sample) and is listed in items as (batch index, meta-patch index,
    squares) for adapt_universal to paste. One with no square in view stays a clean crop."""
    xs, ys = [], []
    items: list[tuple[int, int, list[tuple[int, int, int]]]] = []
    for index in range(batch):
        photos = data[int(rng.integers(len(data)))]
        image, boxes = photos[int(rng.integers(len(photos)))]
        if uni_frac > 0 and rng.random() < uni_frac:
            crop, target, squares = synth_universal_sample(image, boxes, rng, cfg)
            if squares:
                items.append((index, int(rng.integers(uni_count)), squares))
        else:
            crop, target, _ = synth_sample(image, boxes, pool, rng, cfg)
        xs.append(crop[..., ::-1])  # BGR -> RGB, as patch_finder.patch_probability feeds the net
        ys.append(target)
    x = torch.from_numpy(np.ascontiguousarray(np.stack(xs))).permute(0, 3, 1, 2).float().div_(255.0)
    y = torch.from_numpy(np.stack(ys)).unsqueeze(1)
    return x, y, items


def save_sample_grid(x: torch.Tensor, y: torch.Tensor, path: Path, columns: int = 4) -> None:
    """Training crops with their target outlined in red (for a quick look before a long run)."""
    tiles = []
    for img, tgt in zip(x, y, strict=True):
        rgb = (img.permute(1, 2, 0).numpy() * 255).astype(np.uint8)
        bgr = np.ascontiguousarray(rgb[..., ::-1])
        mask = (tgt[0].numpy() > 0.5).astype(np.uint8)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(bgr, contours, -1, (0, 0, 255), 1)
        tiles.append(bgr)
    while len(tiles) % columns:
        tiles.append(np.zeros_like(tiles[0]))
    rows = [np.concatenate(tiles[i : i + columns], axis=1) for i in range(0, len(tiles), columns)]
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), np.concatenate(rows, axis=0), [cv2.IMWRITE_JPEG_QUALITY, 90])


# --------------------------------------------------------------------------- loss + schedule


def finder_loss(
    logits: torch.Tensor, target: torch.Tensor, dice_weight: float
) -> tuple[torch.Tensor, float, float]:
    """BCE over every pixel + dice_weight x (1 - soft dice), dice averaged over images that
    contain a patch (clean images are covered by BCE alone)."""
    logits = logits.float()
    bce = F.binary_cross_entropy_with_logits(logits, target)
    prob = torch.sigmoid(logits)
    dims = (1, 2, 3)
    has_patch = target.sum(dims) > 0
    if bool(has_patch.any()):
        inter = (prob * target).sum(dims)
        denom = prob.sum(dims) + target.sum(dims)
        dice = 1.0 - ((2.0 * inter + 1.0) / (denom + 1.0))[has_patch].mean()
    else:
        dice = logits.new_zeros(())
    loss = bce + dice_weight * dice
    return loss, float(bce.detach()), float(dice.detach())


def lr_factor(step: int, total: int, warmup: int, floor: float = 0.02) -> float:
    if warmup > 0 and step < warmup:
        return 0.1 + 0.9 * step / warmup
    progress = min(1.0, (step - warmup) / max(1, total - warmup))
    return floor + (1.0 - floor) * 0.5 * (1.0 + math.cos(math.pi * progress))


# --------------------------------------------------------------------------- self-adversarial


def attack_patches(
    net: torch.nn.Module,
    x: torch.Tensor,
    target: torch.Tensor,
    *,
    steps: int,
    step_size: float,
    amp: bool = False,
    objective: str = "bce",
    margin: float = 1.0,
) -> tuple[torch.Tensor, dict[str, float]]:
    """SAC's self-adversarial attack (train_at_distributed_coco.py, mask_pgd_attack): signed-gradient
    steps against the finder, changing only the patch pixels (target > 0.5). Unbounded inside the
    patch (SAC's eps = 1), kept in [0, 1] and rounded to the uint8 grid at the end, since the
    defense sees saved 8-bit images. The net runs in eval mode with its parameters frozen; both are
    restored afterwards.

    objective "bce" (SAC's): raise the finder's BCE against the target over every pixel. It can
    also raise that loss by making the finder mark MORE around the patch, which is where v1's
    training attack drifted once hiding got hard (marked share after > before).
    objective "hide": lower the finder's logits on the patch pixels only, until each sits `margin`
    logits below logit(ADV_MARK_THRESHOLD), the evasion term of the adaptive attacker
    (AP experiments/defense_in_loop.py, evasion_loss), so hiding is its only way to win.

    Returns (x_adv, stats): stats = share of patch pixels the finder marks (probability >
    ADV_MARK_THRESHOLD) before and after the attack; empty when nothing was attacked."""
    if objective not in ATTACK_OBJECTIVES:
        raise ValueError(f"objective must be one of {list(ATTACK_OBJECTIVES)}, got {objective!r}")
    region = target > 0.5
    if steps <= 0 or not bool(region.any()):
        return x, {}
    floor = math.log(ADV_MARK_THRESHOLD / (1.0 - ADV_MARK_THRESHOLD)) - margin
    was_training = net.training
    frozen = [p for p in net.parameters() if p.requires_grad]
    net.eval()
    for p in frozen:
        p.requires_grad_(False)
    pixels = region.expand_as(x)
    x0 = x.detach()
    x_adv = x0.clone()
    before = 0.0
    try:
        with torch.enable_grad():
            for i in range(steps):
                x_adv.requires_grad_(True)
                with torch.autocast(device_type=x.device.type, dtype=torch.float16, enabled=amp):
                    logits = net(x_adv)
                logits = logits.float()
                if i == 0:
                    before = marked_share(logits.detach(), region)
                if objective == "bce":
                    loss = F.binary_cross_entropy_with_logits(logits, target, reduction="sum")
                else:
                    loss = -(F.relu(logits - floor) * region).sum()
                (grad,) = torch.autograd.grad(loss, [x_adv])
                grad = torch.nan_to_num(grad, nan=0.0, posinf=0.0, neginf=0.0)  # fp16 overflow
                direction = torch.where(pixels, grad.sign(), torch.zeros_like(grad))
                x_adv = (x_adv.detach() + step_size * direction).clamp_(0.0, 1.0)
        x_adv = torch.where(pixels, torch.round(x_adv * 255.0) / 255.0, x0)
        with torch.no_grad():
            with torch.autocast(device_type=x.device.type, dtype=torch.float16, enabled=amp):
                after_logits = net(x_adv)
            after = marked_share(after_logits.float(), region)
    finally:
        for p in frozen:
            p.requires_grad_(True)
        net.train(was_training)
    return x_adv, {"marked_before": before, "marked_after": after}


def marked_share(logits: torch.Tensor, region: torch.Tensor) -> float:
    """Share of the region's pixels with patch probability above ADV_MARK_THRESHOLD."""
    marked = torch.sigmoid(logits) > ADV_MARK_THRESHOLD
    return round(float(marked[region].float().mean()), 4)


# --------------------------------------------------------------------------- meta-patch pool (MAT)


def init_uni_pool(
    count: int,
    size: int,
    data: list[list[tuple[np.ndarray, np.ndarray]]],
    rng: np.random.Generator,
    *,
    data_frac: float,
    step_min: float,
    step_max: float,
    pool: list[np.ndarray] | None = None,
    pool_frac: float = 0.0,
) -> tuple[torch.Tensor, np.ndarray]:
    """The starting meta-patches of Meta Adversarial Training (Metzen et al. 2021, written from the
    paper): the first round(count x data_frac) are random square crops of training photos (MAT's
    data init), the next round(count x pool_frac) distinct patches of the fixed training pool (the
    published patches an attacker warm-starts from), the rest uniform noise (MAT's random init).
    Each meta-patch gets its own fixed step size, log-uniform in [step_min, step_max]. Returns
    (patches P x 3 x size x size, RGB float in [0, 1]; step sizes)."""
    n_data = round(count * data_frac)
    n_pool = min(count - n_data, round(count * pool_frac)) if pool else 0
    from_pool = []
    if n_pool:
        assert pool is not None
        picks = rng.choice(len(pool), size=n_pool, replace=n_pool > len(pool))
        from_pool = [pool[int(i)] for i in picks]
    tiles = []
    for k in range(count):
        if k < n_data:
            photos = data[int(rng.integers(len(data)))]
            image, _ = photos[int(rng.integers(len(photos)))]
            height, width = image.shape[:2]
            short = min(height, width)
            side = int(rng.integers(max(1, short // 4), short + 1))
            top = int(rng.integers(0, height - side + 1))
            left = int(rng.integers(0, width - side + 1))
            crop = image[top : top + side, left : left + side]
            interp = cv2.INTER_AREA if side > size else cv2.INTER_LINEAR
            crop = cv2.resize(crop, (size, size), interpolation=interp)
            tiles.append(crop[..., ::-1].astype(np.float32) / 255.0)  # BGR -> RGB
        elif k < n_data + n_pool:
            base = from_pool[k - n_data]
            interp = cv2.INTER_AREA if max(base.shape[:2]) > size else cv2.INTER_LINEAR
            tile = cv2.resize(base, (size, size), interpolation=interp)
            tiles.append(tile[..., ::-1].astype(np.float32) / 255.0)
        else:
            tiles.append(rng.random((size, size, 3), dtype=np.float32))
    patches = torch.from_numpy(np.ascontiguousarray(np.stack(tiles))).permute(0, 3, 1, 2)
    steps = np.exp(rng.uniform(math.log(step_min), math.log(step_max), count))
    return patches.contiguous(), steps


def paste_universal(
    background: torch.Tensor, patch: torch.Tensor, squares: list[tuple[int, int, int]]
) -> torch.Tensor:
    """The crop (3 x H x W) with the patch (3 x S x S, RGB in [0, 1]) resized onto each (top, left,
    side) square in order, clipped at the border. Differentiable with respect to the patch.
    Shrinking is antialiased (as the attacker's trainer, AP universal_patch.py): plain bilinear
    reads only a few stored pixels, so most of the patch would get no gradient."""
    out = background.clone()
    height, width = out.shape[-2:]
    for top, left, side in squares:
        y0, x0 = max(0, top), max(0, left)
        y1, x1 = min(height, top + side), min(width, left + side)
        if y1 <= y0 or x1 <= x0:
            continue
        shrink = side < patch.shape[-1]
        resized = F.interpolate(
            patch[None], size=(side, side), mode="bilinear", align_corners=False, antialias=shrink
        )[0]
        out[:, y0:y1, x0:x1] = resized[:, y0 - top : y1 - top, x0 - left : x1 - left]
    return out


def adapt_universal(
    net: torch.nn.Module,
    background: torch.Tensor,
    target: torch.Tensor,
    copies: torch.Tensor,
    squares: list[list[tuple[int, int, int]]],
    *,
    steps: int,
    step_sizes: np.ndarray | list[float],
    amp: bool = False,
    objective: str = "hide",
    margin: float = 1.0,
) -> tuple[torch.Tensor, torch.Tensor, dict[str, float]]:
    """MAT's inner loop: crop i gets its own copy of the meta-patch it drew (copies[i]), pasted on
    its squares (paste_universal), and the copy takes `steps` signed-gradient steps of its own step
    size (step_sizes[i]) against the finder, through the paste, with attack_patches' objectives
    (hide: the crop's patch-pixel logits pushed `margin` below logit(ADV_MARK_THRESHOLD); bce:
    the finder's BCE). The net runs in eval mode with its parameters frozen; both are restored.

    Returns (the crops with their adapted copy pasted, rounded to the uint8 grid; the adapted
    copies, for the meta update; stats = marked share of the squares' pixels before and after)."""
    if objective not in ATTACK_OBJECTIVES:
        raise ValueError(f"objective must be one of {list(ATTACK_OBJECTIVES)}, got {objective!r}")
    region = target > 0.5
    floor = math.log(ADV_MARK_THRESHOLD / (1.0 - ADV_MARK_THRESHOLD)) - margin
    alpha = torch.as_tensor(np.asarray(step_sizes, dtype=np.float32), device=copies.device)
    alpha = alpha.view(-1, 1, 1, 1)
    was_training = net.training
    frozen = [p for p in net.parameters() if p.requires_grad]
    net.eval()
    for p in frozen:
        p.requires_grad_(False)

    def compose(patches: torch.Tensor) -> torch.Tensor:
        return torch.stack(
            [paste_universal(background[i], patches[i], squares[i]) for i in range(len(patches))]
        )

    adapted = copies.detach().clone()
    before: float | None = None
    try:
        with torch.enable_grad():
            for i in range(steps):
                adapted.requires_grad_(True)
                with torch.autocast(
                    device_type=adapted.device.type, dtype=torch.float16, enabled=amp
                ):
                    logits = net(compose(adapted))
                logits = logits.float()
                if i == 0:
                    before = marked_share(logits.detach(), region)
                if objective == "bce":
                    loss = F.binary_cross_entropy_with_logits(logits, target, reduction="sum")
                else:
                    loss = -(F.relu(logits - floor) * region).sum()
                (grad,) = torch.autograd.grad(loss, [adapted])
                grad = torch.nan_to_num(grad, nan=0.0, posinf=0.0, neginf=0.0)  # fp16 overflow
                adapted = (adapted.detach() + alpha * grad.sign()).clamp_(0.0, 1.0)
        with torch.no_grad():
            x = torch.round(compose(adapted) * 255.0) / 255.0
            with torch.autocast(device_type=x.device.type, dtype=torch.float16, enabled=amp):
                after_logits = net(x)
            after = marked_share(after_logits.float(), region)
    finally:
        for p in frozen:
            p.requires_grad_(True)
        net.train(was_training)
    return (
        x,
        adapted.detach(),
        {"marked_before": after if before is None else before, "marked_after": after},
    )


def reptile_update(
    pool: torch.Tensor, indices: list[int] | np.ndarray, adapted: torch.Tensor, beta: float
) -> torch.Tensor:
    """MAT's meta update (REPTILE): each meta-patch used this step moves beta of the way toward
    the mean of its adapted copies; the others stay. Returns a new pool tensor."""
    new = pool.clone()
    idx = torch.as_tensor(np.asarray(indices), device=pool.device)
    for j in torch.unique(idx).tolist():
        mean = adapted[idx == j].mean(0)
        new[j] = pool[j] + beta * (mean - pool[j])
    return new


def save_pool_grid(patches: torch.Tensor, path: Path, columns: int = 4) -> None:
    """The meta-patches side by side, in rows of `columns`, as a lossless PNG."""
    tiles = [
        np.ascontiguousarray(
            (p.detach().permute(1, 2, 0).cpu().numpy() * 255.0)
            .round()
            .clip(0, 255)
            .astype(np.uint8)[..., ::-1]
        )
        for p in patches
    ]
    while len(tiles) % columns:
        tiles.append(np.zeros_like(tiles[0]))
    rows = [np.concatenate(tiles[i : i + columns], axis=1) for i in range(0, len(tiles), columns)]
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), np.concatenate(rows, axis=0))


# --------------------------------------------------------------------------- evaluation


def load_pack(pack_dir: Path, variants: list[str] | None) -> tuple[dict[str, Any], list[dict]]:
    index = json.loads((pack_dir / "index.json").read_text())
    entries = [e for e in index["entries"] if not variants or e["variant"] in variants]
    if not entries:
        raise ValueError(f"no practice-pack entries for variants {variants} in {pack_dir}")
    if not any(e["variant"] == "clean" for e in entries):
        raise ValueError("the practice pack needs the clean variant (false alarms)")
    return index, entries


def evaluate(
    net: torch.nn.Module,
    pack_dir: Path,
    entries: list[dict],
    thresholds: list[float],
    post: dict[str, Any],
    device: str,
    *,
    adv_steps: int = 0,
    adv_step_size: float = 0.01,
    adv_variants: list[str] | tuple[str, ...] = (),
    adv_per_set: int = 0,
    amp: bool = False,
    adv_objectives: list[str] | tuple[str, ...] = ("bce",),
    adv_skip: int = 0,
    adv_margin: float = 1.0,
) -> dict[str, list[dict[str, Any]]]:
    """Run the finder on every pack image (full resolution) and tally like patch_finder_eval.

    With adv_steps > 0, images of each adv_variants variant are also attacked per image against
    the current net (attack_patches on the patch pixels, at full resolution) and tallied as
    variant attacked_variant_name(...): found under a white-box attack on the finder alone. Per
    set, the first adv_skip such images are left out, then the next adv_per_set (0 = all the rest)
    are attacked, so a check can use photos that another check never saw. Each image is attacked
    once per objective in adv_objectives and the attacker keeps the one with the lowest mean patch
    probability. The attack never looks at the detector."""
    was_training = net.training
    net.eval()
    patched: dict[tuple, dict[str, Any]] = defaultdict(patch_finder.new_patched_tally)
    clean: dict[tuple, dict[str, list]] = defaultdict(patch_finder.new_clean_tally)
    seen: dict[tuple[str, str], int] = defaultdict(int)
    attacked: dict[tuple[str, str], int] = defaultdict(int)
    if adv_steps > 0 and not adv_objectives:
        raise ValueError("adv_objectives needs at least one attack objective")

    def tally(prob: np.ndarray, entry: dict, variant: str) -> None:
        for thr in thresholds:
            mask, _ = patch_finder.regions_from_probability(prob, threshold=thr, **post)
            marked = mask > 0
            if variant == "clean":
                patch_finder.tally_mask(clean[(thr, entry["set"])], marked, [], clean=True)
            else:
                key = (thr, entry["set"], variant)
                patch_finder.tally_mask(patched[key], marked, entry["placements"], clean=False)

    try:
        for entry in entries:
            image = cv2.imread(str(pack_dir / entry["file"]), cv2.IMREAD_COLOR)
            if image is None:
                raise FileNotFoundError(pack_dir / entry["file"])
            tally(
                patch_finder.patch_probability(net, image, device=device), entry, entry["variant"]
            )
            if adv_steps <= 0 or entry["variant"] not in adv_variants or not entry["placements"]:
                continue
            count_key = (entry["set"], entry["variant"])
            seen[count_key] += 1
            if seen[count_key] <= adv_skip:
                continue
            if 0 < adv_per_set <= attacked[count_key]:
                continue
            attacked[count_key] += 1
            region = patch_finder.owner_map(image.shape, entry["placements"]) >= 0
            best: np.ndarray | None = None
            for objective in adv_objectives:
                adv_image = attack_image(
                    net,
                    image,
                    entry["placements"],
                    adv_steps,
                    adv_step_size,
                    device,
                    amp,
                    objective=objective,
                    margin=adv_margin,
                )
                prob = patch_finder.patch_probability(net, adv_image, device=device)
                if best is None or float(prob[region].mean()) < float(best[region].mean()):
                    best = prob
            assert best is not None
            name = attacked_variant_name(entry["variant"], adv_steps, adv_objectives)
            tally(best, entry, name)
    finally:
        if was_training:
            net.train()
    return {
        "patched": [
            {"threshold": t, "set": s, "patch": p, **patch_finder.summarize_patched(acc)}
            for (t, s, p), acc in sorted(patched.items())
        ],
        "clean": [
            {"threshold": t, "set": s, **patch_finder.summarize_clean(acc)}
            for (t, s), acc in sorted(clean.items())
        ],
    }


def attacked_variant_name(variant: str, steps: int, objectives: list[str] | tuple[str, ...]) -> str:
    """'<variant>+pgd<steps>' for v1's bce-only check, else the objectives appended
    (e.g. 'r3_20k+pgd100_hide_bce')."""
    suffix = "" if tuple(objectives) == ("bce",) else "_" + "_".join(objectives)
    return f"{variant}+pgd{steps}{suffix}"


def attack_image(
    net: torch.nn.Module,
    image_bgr: np.ndarray,
    placements: list[dict[str, Any]],
    steps: int,
    step_size: float,
    device: str,
    amp: bool = False,
    *,
    objective: str = "bce",
    margin: float = 1.0,
) -> np.ndarray:
    """A practice image with its visible patch pixels attacked against the net (attack_patches at
    full resolution, RGB in [0, 1] as patch_probability feeds the net). Returns BGR uint8."""
    region = patch_finder.owner_map(image_bgr.shape, placements) >= 0
    rgb = np.ascontiguousarray(image_bgr[..., ::-1])
    x = torch.from_numpy(rgb).permute(2, 0, 1).float().div(255.0).unsqueeze(0).to(device)
    target = torch.from_numpy(region.astype(np.float32))[None, None].to(device)
    x_adv, _ = attack_patches(
        net,
        x,
        target,
        steps=steps,
        step_size=step_size,
        amp=amp,
        objective=objective,
        margin=margin,
    )
    out = (x_adv[0].permute(1, 2, 0).cpu().numpy() * 255.0).round().clip(0, 255).astype(np.uint8)
    return np.ascontiguousarray(out[..., ::-1])


def select_candidate(
    evals: list[dict[str, Any]],
    bar_found: dict[str, float],
    bar_patch: str,
    bar_clean_area: float,
    rank_patches: list[str],
) -> dict[str, Any]:
    """Apply the pre-set bar to every evaluated checkpoint x threshold (see module docstring)."""
    candidates = []
    for ev in evals:
        res = ev["results"]
        for thr in sorted({row["threshold"] for row in res["clean"]}):
            found = {
                (r["set"], r["patch"]): r["found"] for r in res["patched"] if r["threshold"] == thr
            }
            area = {r["set"]: r["marked_area"] for r in res["clean"] if r["threshold"] == thr}
            checks: dict[str, bool] = {}
            for set_name, minimum in bar_found.items():
                value = found.get((set_name, bar_patch))
                checks[f"found {bar_patch} {set_name} >= {minimum}"] = (
                    value is not None and value >= minimum
                )
            for set_name in sorted(area):
                value = area[set_name]
                checks[f"clean area {set_name} <= {bar_clean_area}"] = (
                    value is not None and value <= bar_clean_area
                )
            ranked = [found.get((s, p)) for s in bar_found for p in rank_patches]
            ranked_values = [v for v in ranked if v is not None]
            areas = [v for v in area.values() if v is not None]
            candidates.append(
                {
                    "step": ev["step"],
                    "checkpoint": ev["checkpoint"],
                    "threshold": thr,
                    "passed": bool(checks) and all(checks.values()),
                    "checks": checks,
                    "score": round(float(np.mean(ranked_values)), 4) if ranked_values else 0.0,
                    "max_clean_area": max(areas) if areas else 1.0,
                    "found": {f"{s}|{p}": v for (s, p), v in sorted(found.items())},
                    "clean_area": area,
                }
            )
    if not candidates:
        raise ValueError("nothing was evaluated")
    passing = [c for c in candidates if c["passed"]]
    if passing:
        best = max(passing, key=lambda c: (c["score"], -c["max_clean_area"]))
        reason = "passed the bar; highest mean found over the ranking patches"
    else:
        within = [c for c in candidates if c["max_clean_area"] <= bar_clean_area]
        if within:
            best = max(within, key=lambda c: (c["score"], -c["max_clean_area"]))
            reason = "NO candidate passed; closest = best found among those within the area limit"
        else:
            best = min(candidates, key=lambda c: (c["max_clean_area"], -c["score"]))
            reason = "NO candidate passed; closest = lowest clean marked area"
    return {
        "passed": best["passed"],
        "reason": reason,
        "bar": {
            "found": bar_found,
            "patch": bar_patch,
            "clean_area": bar_clean_area,
            "rank_patches": rank_patches,
        },
        "best": best,
        "n_candidates": len(candidates),
        "n_passing": len(passing),
        "candidates": candidates,
    }


def eval_line(results: dict[str, list[dict[str, Any]]], patches: list[str]) -> str:
    """One compact line per threshold: found per set x patch, then clean area per set."""
    lines = []
    for thr in sorted({r["threshold"] for r in results["clean"]}):
        found = [
            f"{r['set'].split('/')[0]}:{r['patch']}={r['found']}"
            for r in results["patched"]
            if r["threshold"] == thr and r["patch"] in patches
        ]
        area = [
            f"{r['set'].split('/')[0]}={r['marked_area']}"
            for r in results["clean"]
            if r["threshold"] == thr
        ]
        lines.append(f"  thr {thr}: found {' '.join(found)} | clean area {' '.join(area)}")
    return "\n".join(lines)


def write_summary(out: Path, selection: dict[str, Any]) -> None:
    bar = selection["bar"]
    sets = list(bar["found"])
    patches = list(dict.fromkeys([bar["patch"], *bar["rank_patches"]]))
    head = ["step", "threshold"]
    head += [f"found {p} {s.split('/')[0]}" for p in patches for s in sets]
    head += [f"clean area {s.split('/')[0]}" for s in sets] + ["passes bar"]
    lines = [
        "# Patch-finder fine-tune: practice-pack results",
        "",
        f"Bar (set before the run): found {bar['patch']} >= "
        + ", ".join(f"{v:.2f} on {s}" for s, v in bar["found"].items())
        + f"; clean marked area <= {bar['clean_area']} on every practice set. Ranking among "
        f"passing candidates: mean found over {', '.join(bar['rank_patches'])}.",
        "",
        f"**Selected:** step {selection['best']['step']}, threshold "
        f"{selection['best']['threshold']}, passed = {selection['passed']} "
        f"({selection['reason']}; {selection['n_passing']} of {selection['n_candidates']} "
        "candidates passed).",
        "",
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
    ]
    for cand in selection["candidates"]:
        row = [str(cand["step"]), str(cand["threshold"])]
        row += [str(cand["found"].get(f"{s}|{p}")) for p in patches for s in sets]
        row += [str(cand["clean_area"].get(s)) for s in sets]
        row.append("yes" if cand["passed"] else "no")
        lines.append("| " + " | ".join(row) + " |")
    (out / "results.md").write_text("\n".join(lines) + "\n")


# --------------------------------------------------------------------------- bookkeeping


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(root: Path, *cmd: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(root), *cmd], capture_output=True, text=True)
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def versions(sac_root: Path, device: str) -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "torch": torch.__version__,
        "numpy": np.__version__,
        "opencv": cv2.__version__,
        "device": torch.cuda.get_device_name(0) if device == "cuda" else platform.processor(),
        "ybt_commit": _git(YBT, "rev-parse", "--short", "HEAD"),
        "ybt_dirty": bool(_git(YBT, "status", "--porcelain", "--untracked-files=no")),
        "sac_commit": _git(sac_root, "rev-parse", "--short", "HEAD"),
    }


def bar_pair(text: str) -> tuple[str, float]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"expected SET=MIN, got {text!r}")
    name, value = text.rsplit("=", 1)
    return name, float(value)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Fine-tune a patch finder (see module docstring).")
    ap.add_argument("--init", type=Path, required=True, help="starting SAC-format state dict")
    ap.add_argument("--train-set", action="append", required=True, help="dir with images/ labels/")
    ap.add_argument("--patches", type=Path, required=True, help="dir of patch PNGs (recursive)")
    ap.add_argument("--practice-pack", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--sac-root", default=os.environ.get("SAC_ROOT", "~/third_party/SegmentAndComplete")
    )
    ap.add_argument("--base-filter", type=int, default=16)
    ap.add_argument("--steps", type=int, default=5000)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--weight-decay", type=float, default=0.0)
    ap.add_argument("--warmup", type=int, default=200)
    ap.add_argument("--dice-weight", type=float, default=0.5)
    ap.add_argument("--max-side", type=int, default=800, help="cap on stored training photos")
    for f in fields(SynthConfig):
        ap.add_argument(f"--{f.name.replace('_', '-')}", type=type(f.default), default=f.default)
    ap.add_argument("--eval-every", type=int, default=1000)
    ap.add_argument("--save-every", type=int, default=250, help="resume point (last.pt)")
    ap.add_argument("--log-every", type=int, default=50)
    ap.add_argument(
        "--eval-variants",
        nargs="+",
        default=["clean", "r3_20k", "advcloak_v2_unseen", "grey"],
        help="pack variants to evaluate (clean is required)",
    )
    ap.add_argument("--thresholds", type=float, nargs="+", default=[0.3, 0.5, 0.7, 0.9])
    ap.add_argument("--min-area-px", type=int, default=16)
    ap.add_argument("--max-area-frac", type=float, default=0.25)
    ap.add_argument("--close-px", type=int, default=2)
    ap.add_argument("--complete", default="bbox", choices=list(patch_finder.COMPLETE_MODES))
    ap.add_argument("--bar-found", action="append", type=bar_pair, default=None, metavar="SET=MIN")
    ap.add_argument("--bar-patch", default="r3_20k")
    ap.add_argument("--bar-clean-area", type=float, default=0.02)
    ap.add_argument("--rank-patches", nargs="+", default=["r3_20k", "advcloak_v2_unseen"])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument(
        "--adv-steps",
        type=int,
        default=0,
        help="self-adversarial training: PGD steps against the finder per batch (0 = off)",
    )
    ap.add_argument("--adv-step-size", type=float, default=0.01, help="per PGD step (SAC: 0.01)")
    ap.add_argument("--adv-frac", type=float, default=1.0, help="share of patched crops attacked")
    ap.add_argument(
        "--adv-objective",
        choices=ATTACK_OBJECTIVES,
        default="bce",
        help="attack loss: bce = SAC's whole-image BCE; hide = patch-pixel evasion (attack_patches)",
    )
    ap.add_argument(
        "--adv-margin",
        type=float,
        default=1.0,
        help="hide objective: logits pushed this far below logit(0.3) (the adaptive attacker's 1)",
    )
    ap.add_argument(
        "--adv-eval-steps",
        type=int,
        default=0,
        help="at every eval, also score per-image attacked copies (variant <name>+pgd<steps>)",
    )
    ap.add_argument("--adv-eval-step-size", type=float, default=0.01)
    ap.add_argument("--adv-eval-variants", nargs="+", default=["r3_20k"])
    ap.add_argument(
        "--adv-eval-per-set", type=int, default=40, help="attacked images per set (0 = all)"
    )
    ap.add_argument(
        "--adv-eval-objectives",
        nargs="+",
        choices=ATTACK_OBJECTIVES,
        default=["bce"],
        help="attack each check image once per objective; the attacker keeps the strongest",
    )
    ap.add_argument(
        "--adv-eval-skip",
        type=int,
        default=0,
        help="leave out the first N attackable images per set (photos kept for another check)",
    )
    ap.add_argument("--threads", type=int, default=4, help="CPU threads (CPU runs)")
    ap.add_argument("--cpu", action="store_true", help="stay on CPU even if CUDA is available")
    ap.add_argument("--no-amp", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="ignore <out>/last.pt and start over")
    ap.add_argument(
        "--eval-only",
        action="store_true",
        help="score --init once (as step 0) with the configured checks, select, stop: no training",
    )
    ap.add_argument("--samples", type=int, default=16, help="training crops saved to samples.jpg")
    ap.add_argument(
        "--uni-pool",
        type=int,
        default=0,
        help="meta-patch pool size (Meta Adversarial Training; 0 = off): universal patches that "
        "keep training against the finder alongside it",
    )
    ap.add_argument("--uni-frac", type=float, default=0.5, help="share of crops given a meta-patch")
    ap.add_argument(
        "--uni-steps", type=int, default=5, help="signed-gradient steps per use (MAT's K)"
    )
    ap.add_argument("--uni-step-min", type=float, default=0.002, help="step sizes: log-uniform")
    ap.add_argument("--uni-step-max", type=float, default=0.05)
    ap.add_argument("--uni-beta", type=float, default=0.25, help="REPTILE meta step (MAT's beta)")
    ap.add_argument(
        "--uni-data-frac",
        type=float,
        default=0.5,
        help="share of meta-patches started from training-photo crops (MAT's data init)",
    )
    ap.add_argument(
        "--uni-pool-frac",
        type=float,
        default=0.0,
        help="share started from --patches pool patches; the rest start as uniform noise",
    )
    ap.add_argument("--uni-size", type=int, default=300, help="meta-patch side (px)")
    ap.add_argument(
        "--uni-objective",
        choices=ATTACK_OBJECTIVES,
        default="hide",
        help="the meta-patches' attack loss (attack_patches' objectives; margin = --adv-margin)",
    )
    args = ap.parse_args(argv)
    if args.bar_found is None:
        args.bar_found = [bar_pair(text) for text in DEFAULT_BAR]
    if args.eval_every < 1 or args.steps < 1 or args.batch < 1:
        ap.error("--steps, --batch and --eval-every must be >= 1")
    if args.adv_steps < 0 or not 0.0 <= args.adv_frac <= 1.0:
        ap.error("--adv-steps must be >= 0 and --adv-frac within [0, 1]")
    if args.adv_margin < 0:
        ap.error("--adv-margin must be >= 0")
    if args.adv_eval_skip < 0:
        ap.error("--adv-eval-skip must be >= 0")
    if args.adv_eval_steps > 0:
        missing = [v for v in args.adv_eval_variants if v not in args.eval_variants]
        if missing:
            ap.error(f"--adv-eval-variants {missing} are not among --eval-variants")
    if args.uni_pool < 0:
        ap.error("--uni-pool must be >= 0")
    if args.uni_pool > 0:
        if args.eval_only:
            ap.error("--uni-pool trains meta-patches; it can't be used with --eval-only")
        if not 0.0 < args.uni_frac <= 1.0 or not 0.0 <= args.uni_data_frac <= 1.0:
            ap.error("--uni-frac must be within (0, 1] and --uni-data-frac within [0, 1]")
        if not 0.0 <= args.uni_pool_frac <= 1.0 - args.uni_data_frac:
            ap.error("--uni-pool-frac must be >= 0, and --uni-data-frac + --uni-pool-frac <= 1")
        if args.uni_steps < 0 or not 0.0 < args.uni_beta <= 1.0 or args.uni_size < 8:
            ap.error("--uni-steps must be >= 0, --uni-beta within (0, 1], --uni-size >= 8")
        if not 0.0 < args.uni_step_min <= args.uni_step_max:
            ap.error("need 0 < --uni-step-min <= --uni-step-max")
    return args


def synth_config(args: argparse.Namespace) -> SynthConfig:
    return SynthConfig(**{f.name: getattr(args, f.name) for f in fields(SynthConfig)})


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    device = "cuda" if torch.cuda.is_available() and not args.cpu else "cpu"
    if device == "cpu":
        torch.set_num_threads(args.threads)
    amp = device == "cuda" and not args.no_amp
    sac_root = Path(args.sac_root).expanduser()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    cfg = synth_config(args)
    post = {
        "min_area_px": args.min_area_px,
        "max_area_frac": args.max_area_frac,
        "complete": args.complete,
        "close_px": args.close_px,
    }

    net = patch_finder.load_patch_finder(
        "sac_unet",
        args.init.expanduser(),
        sac_root=sac_root,
        base_filter=args.base_filter,
        device=device,
    )
    net.train()
    opt = torch.optim.Adam(net.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: lr_factor(s, args.steps, args.warmup))
    scaler = torch.amp.GradScaler("cuda", enabled=amp)
    rng = np.random.default_rng(args.seed)
    torch.manual_seed(args.seed)
    step = 0
    evals: list[dict[str, Any]] = []
    eval_log = out / "eval_log.jsonl"
    last = out / "last.pt"
    state: dict[str, Any] | None = None
    if last.exists() and not args.fresh and not args.eval_only:
        state = torch.load(last, map_location=device, weights_only=False)  # our own file
        net.load_state_dict(state["model"])
        opt.load_state_dict(state["opt"])
        sched.load_state_dict(state["sched"])
        scaler.load_state_dict(state["scaler"])
        rng.bit_generator.state = state["rng"]
        step = int(state["step"])
        if eval_log.exists():
            logged = [json.loads(line) for line in eval_log.read_text().splitlines() if line]
            # an eval logged after the last save gets redone; keep one record per step
            by_step = {e["step"]: e for e in logged if e["step"] <= step}
            evals = [by_step[s] for s in sorted(by_step)]
            eval_log.write_text("".join(json.dumps(e) + "\n" for e in evals))
        print(f"resumed from {last} at step {step} ({len(evals)} evals so far)", flush=True)
    else:
        for stale in (eval_log, out / "train_log.jsonl"):
            stale.unlink(missing_ok=True)

    data = (
        []
        if args.eval_only
        else [
            load_train_set(Path(d) if Path(d).is_absolute() else YBT / d, args.max_side)
            for d in args.train_set
        ]
    )
    pool, pool_files = ([], []) if args.eval_only else load_patch_pool(args.patches)
    pack_index, entries = load_pack(args.practice_pack, args.eval_variants)
    uni_on = args.uni_pool > 0
    uni_patches = torch.zeros(0)
    uni_step_sizes = np.zeros(0)
    if uni_on and state is not None:
        shape = (args.uni_pool, 3, args.uni_size, args.uni_size)
        if "uni_pool" not in state or tuple(state["uni_pool"].shape) != shape:
            raise SystemExit(
                f"{last} has no meta-patch pool of shape {shape}: resume with the run's own "
                "settings, or start over with --fresh"
            )
        uni_patches = state["uni_pool"].to(device)
        uni_step_sizes = np.asarray(state["uni_step_sizes"], dtype=np.float64)
    elif uni_on:
        uni_patches, uni_step_sizes = init_uni_pool(
            args.uni_pool,
            args.uni_size,
            data,
            np.random.default_rng([args.seed, 1]),
            data_frac=args.uni_data_frac,
            step_min=args.uni_step_min,
            step_max=args.uni_step_max,
            pool=pool,
            pool_frac=args.uni_pool_frac,
        )
        uni_patches = uni_patches.to(device)
    if step == 0:
        record = {
            "args": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
            "synth": asdict(cfg),
            "versions": versions(sac_root, device),
            "init_sha256": patch_finder.sha256_file(args.init.expanduser()),
            "train_sets": (
                {} if args.eval_only else dict(zip(args.train_set, map(len, data), strict=True))
            ),
            "patch_pool": None
            if args.eval_only
            else {
                "count": len(pool),
                "files": [str(p.relative_to(args.patches)) for p in pool_files],
                "sha256_of_files": sha256_bytes(b"".join(p.read_bytes() for p in pool_files)),
            },
            "practice_pack": {
                "dir": str(args.practice_pack),
                "index_sha256": patch_finder.sha256_file(args.practice_pack / "index.json"),
                "entries_evaluated": len(entries),
                "pack_settings": pack_index.get("settings"),
                "pack_versions": pack_index.get("versions"),
            },
            "uni_pool": {
                "count": args.uni_pool,
                "size": args.uni_size,
                "from_photos": round(args.uni_pool * args.uni_data_frac),
                "from_pool": min(
                    args.uni_pool - round(args.uni_pool * args.uni_data_frac),
                    round(args.uni_pool * args.uni_pool_frac),
                ),
                "step_sizes": [round(float(s), 6) for s in uni_step_sizes],
            }
            if uni_on
            else None,
            "started": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        }
        (out / "run.json").write_text(json.dumps(record, indent=1))
        if not args.eval_only:
            sample_x, sample_y = make_batch(
                data, pool, np.random.default_rng(args.seed + 1), cfg, args.samples
            )
            save_sample_grid(sample_x, sample_y, out / "samples.jpg")
    print(
        f"device {device} (amp {amp}); train photos {[len(s) for s in data]}; patch pool "
        f"{len(pool)}; practice entries {len(entries)}; steps {step}->{args.steps}",
        flush=True,
    )

    def do_eval(at_step: int) -> None:
        started = time.time()
        ckpt = out / f"ckpt_step{at_step:06d}.pth"
        torch.save({k: v.detach().cpu() for k, v in net.state_dict().items()}, ckpt)
        if uni_on:
            save_pool_grid(uni_patches, out / f"uni_pool_step{at_step:06d}.png")
        results = evaluate(
            net,
            args.practice_pack,
            entries,
            args.thresholds,
            post,
            device,
            adv_steps=args.adv_eval_steps,
            adv_step_size=args.adv_eval_step_size,
            adv_variants=args.adv_eval_variants,
            adv_per_set=args.adv_eval_per_set,
            amp=amp,
            adv_objectives=args.adv_eval_objectives,
            adv_skip=args.adv_eval_skip,
            adv_margin=args.adv_margin,
        )
        record = {
            "step": at_step,
            "checkpoint": str(ckpt),
            "results": results,
            "seconds": round(time.time() - started, 1),
        }
        evals.append(record)
        with eval_log.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
        print(f"[eval] step {at_step} ({record['seconds']}s)", flush=True)
        print(eval_line(results, [args.bar_patch, *args.rank_patches]), flush=True)

    def save_state() -> None:
        state = {
            "model": net.state_dict(),
            "opt": opt.state_dict(),
            "sched": sched.state_dict(),
            "scaler": scaler.state_dict(),
            "rng": rng.bit_generator.state,
            "step": step,
        }
        if uni_on:
            state["uni_pool"] = uni_patches.detach().cpu()
            state["uni_step_sizes"] = uni_step_sizes.tolist()
        torch.save(state, out / "last.tmp")
        os.replace(out / "last.tmp", last)

    if step == 0 and not any(e["step"] == 0 for e in evals):
        do_eval(0)
    t_last, losses = time.time(), []
    adv_stats: list[tuple[int, float, float]] = []  # (crops attacked, marked before, after)
    uni_stats: list[tuple[int, float, float]] = []  # (meta-patch crops, marked before, after)
    with (out / "train_log.jsonl").open("a") as train_log:
        while not args.eval_only and step < args.steps:
            items: list[tuple[int, int, list[tuple[int, int, int]]]] = []
            if uni_on:
                x, y, items = make_uni_batch(
                    data,
                    pool,
                    rng,
                    cfg,
                    args.batch,
                    uni_frac=args.uni_frac,
                    uni_count=args.uni_pool,
                )
            else:
                x, y = make_batch(data, pool, rng, cfg, args.batch)
            x, y = x.to(device, non_blocking=True), y.to(device, non_blocking=True)
            uni_update: tuple[list[int], torch.Tensor] | None = None
            if items:
                rows = torch.tensor([i for i, _, _ in items], device=device)
                metas = [j for _, j, _ in items]
                x_uni, adapted, uni_stat = adapt_universal(
                    net,
                    x[rows],
                    y[rows],
                    uni_patches[metas],
                    [squares for _, _, squares in items],
                    steps=args.uni_steps,
                    step_sizes=uni_step_sizes[metas],
                    amp=amp,
                    objective=args.uni_objective,
                    margin=args.adv_margin,
                )
                x = x.index_copy(0, rows, x_uni)
                uni_stats.append((len(items), uni_stat["marked_before"], uni_stat["marked_after"]))
                uni_update = (metas, adapted)
            if args.adv_steps > 0:
                patched = (y.flatten(1).amax(1) > 0.5).cpu().numpy()
                # meta-patch crops train on their adapted copy, as in MAT: no per-crop attack on top
                patched[[i for i, _, _ in items]] = False
                chosen = np.flatnonzero(patched & (rng.random(len(patched)) < args.adv_frac))
                if chosen.size:
                    idx = torch.from_numpy(chosen).to(device)
                    x_adv, stats = attack_patches(
                        net,
                        x[idx],
                        y[idx],
                        steps=args.adv_steps,
                        step_size=args.adv_step_size,
                        amp=amp,
                        objective=args.adv_objective,
                        margin=args.adv_margin,
                    )
                    x = x.index_copy(0, idx, x_adv)
                    adv_stats.append(
                        (int(chosen.size), stats["marked_before"], stats["marked_after"])
                    )
            with torch.autocast(device_type=device, dtype=torch.float16, enabled=amp):
                logits = net(x)
            loss, bce, dice = finder_loss(logits, y, args.dice_weight)
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            scaler.step(opt)
            scaler.update()
            sched.step()
            if uni_update is not None:
                uni_patches = reptile_update(uni_patches, *uni_update, args.uni_beta)
            step += 1
            losses.append((float(loss.detach()), bce, dice))
            if step % args.log_every == 0 or step == args.steps:
                per_step = (time.time() - t_last) / max(1, len(losses))
                mean = np.mean(np.asarray(losses), axis=0)
                row: dict[str, Any] = {
                    "step": step,
                    "loss": round(float(mean[0]), 5),
                    "bce": round(float(mean[1]), 5),
                    "dice": round(float(mean[2]), 5),
                    "lr": opt.param_groups[0]["lr"],
                    "s_per_step": round(per_step, 3),
                }
                adv_text = ""
                if args.adv_steps > 0:
                    arr = np.asarray(adv_stats, dtype=float).reshape(-1, 3)
                    row["adv_crops"] = round(float(arr[:, 0].sum()) / max(1, len(losses)), 2)
                    row["adv_marked_before"] = (
                        round(float(arr[:, 1].mean()), 4) if len(arr) else None
                    )
                    row["adv_marked_after"] = (
                        round(float(arr[:, 2].mean()), 4) if len(arr) else None
                    )
                    if len(arr):
                        adv_text = (
                            f" | attacked crops marked {row['adv_marked_before']:.2f}"
                            f" -> {row['adv_marked_after']:.2f}"
                        )
                    adv_stats = []
                if uni_on:
                    arr = np.asarray(uni_stats, dtype=float).reshape(-1, 3)
                    row["uni_crops"] = round(float(arr[:, 0].sum()) / max(1, len(losses)), 2)
                    row["uni_marked_before"] = (
                        round(float(arr[:, 1].mean()), 4) if len(arr) else None
                    )
                    row["uni_marked_after"] = (
                        round(float(arr[:, 2].mean()), 4) if len(arr) else None
                    )
                    if len(arr):
                        adv_text += (
                            f" | pool crops marked {row['uni_marked_before']:.2f}"
                            f" -> {row['uni_marked_after']:.2f}"
                        )
                    uni_stats = []
                train_log.write(json.dumps(row) + "\n")
                train_log.flush()
                eta_h = per_step * (args.steps - step) / 3600
                print(
                    f"step {step}/{args.steps} loss {row['loss']:.4f} (bce {row['bce']:.4f} dice "
                    f"{row['dice']:.4f}) lr {row['lr']:.2e} {per_step:.2f}s/step eta {eta_h:.1f}h"
                    + adv_text,
                    flush=True,
                )
                t_last, losses = time.time(), []
            if step % args.eval_every == 0 or step == args.steps:
                do_eval(step)
                save_state()
                t_last = time.time()
            elif step % args.save_every == 0:
                save_state()

    selection = select_candidate(
        evals, dict(args.bar_found), args.bar_patch, args.bar_clean_area, args.rank_patches
    )
    best = selection["best"]
    shutil.copyfile(best["checkpoint"], out / "best.pth")
    selection["best_path"] = str(out / "best.pth")
    selection["best_sha256"] = patch_finder.sha256_file(out / "best.pth")
    (out / "selection.json").write_text(json.dumps(selection, indent=1))
    write_summary(out, selection)
    print(
        f"SELECTED step {best['step']} threshold {best['threshold']} passed={selection['passed']} "
        f"({selection['reason']})",
        flush=True,
    )
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
