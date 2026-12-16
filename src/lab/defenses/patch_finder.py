"""Learned patch finders: a segmentation net that marks adversarial-patch pixels, plus the
post-processing that turns its probability map into regions to erase.

Shared by the ``learned_patch_recover`` defense and ``scripts/analysis/patch_finder_eval.py``.

Architectures
- ``sac_unet``: the U-Net patch segmenter from Segment and Complete (Liu et al., CVPR 2022).
  The network class is imported at runtime from a local clone of
  github.com/joellliu/SegmentAndComplete (``sac_root``, default ``$SAC_ROOT``). It is not vendored
  here because that repository carries no license. Any checkpoint with the same layout loads:
  SAC's ``ckpts/coco_at.pth``, APDE's ``SAC_retrained.pth``, or our own fine-tunes.

Post-processing
- ``regions_from_probability`` turns the probability map into regions to erase. Its ``square``
  mode is SAC's robust square completion (paper Sec. 4.2, ``square_completion``), written here from
  the paper. Tests compare it with SAC's own ``ShapeCompletionL1`` (loaded from the clone at test
  time): the outputs match except that SAC paints each square one pixel up and left of the window
  it measured, which this version doesn't.
"""

from __future__ import annotations

import hashlib
import importlib.util
import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
import torch.nn.functional as F

ARCHES = ("sac_unet",)
COMPLETE_MODES = ("bbox", "none", "square")
_SAC_PACKAGE = "_sac_unet_pkg"
# Localization scoring shared by scripts/analysis/patch_finder_eval.py and
# scripts/training/train_patch_finder.py, so both report identical numbers.
SIZE_BINS = (("lt32", 0, 32), ("32to95", 32, 96), ("ge96", 96, 1 << 30))
FOUND_AT = 0.5  # a patch is "found" when at least half of its visible pixels are marked
# SAC's robust square completion (Liu et al., CVPR 2022, Sec. 4.2): tolerance schedule.
SQUARE_ALPHA = 0.9
SQUARE_BETA = 0.7
SQUARE_STEPS = 15
# Candidate square sides, about 10% apart from the smallest patch in our threat model (the
# pretrained_patch attack's min_patch_px). SAC's own list (25-125 px) fits its 75-125 px patches.
SQUARE_MIN_PX = 16
SQUARE_RATIO = 1.1


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _import_sac_unet(sac_root: Path) -> Any:
    pkg_dir = Path(sac_root).expanduser().resolve() / "unet"
    init = pkg_dir / "__init__.py"
    if not init.is_file():
        raise FileNotFoundError(
            f"SAC U-Net code not found at {pkg_dir}. Clone github.com/joellliu/SegmentAndComplete "
            "and point sac_root (or $SAC_ROOT) at the clone."
        )
    module = sys.modules.get(_SAC_PACKAGE)
    if module is None:
        spec = importlib.util.spec_from_file_location(
            _SAC_PACKAGE, init, submodule_search_locations=[str(pkg_dir)]
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot import the SAC U-Net from {pkg_dir}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[_SAC_PACKAGE] = module
        spec.loader.exec_module(module)
    return module.UNet


def load_patch_finder(
    arch: str,
    checkpoint: Path,
    *,
    sac_root: Path | None = None,
    base_filter: int = 16,
    device: str = "cpu",
) -> torch.nn.Module:
    """Build the segmenter and load its weights (state dict only; ``weights_only=True``)."""
    if arch not in ARCHES:
        raise ValueError(f"arch must be one of {list(ARCHES)}, got {arch!r}")
    checkpoint = Path(checkpoint).expanduser().resolve()
    if not checkpoint.is_file():
        raise FileNotFoundError(f"patch-finder checkpoint not found: {checkpoint}")
    if sac_root is None:
        raise ValueError("arch sac_unet needs sac_root (or $SAC_ROOT): a SegmentAndComplete clone")
    unet_cls = _import_sac_unet(sac_root)
    net = unet_cls(3, 1, bilinear=True, base_filter=int(base_filter))
    state = torch.load(checkpoint, map_location="cpu", weights_only=True)
    if isinstance(state, dict) and isinstance(state.get("state_dict"), dict):
        state = state["state_dict"]
    state = {str(key).removeprefix("module."): value for key, value in state.items()}
    net.load_state_dict(state, strict=True)
    return net.eval().to(device)


@torch.no_grad()
def patch_probability(
    net: torch.nn.Module,
    image_bgr: np.ndarray,
    *,
    input_scale: float = 1.0,
    device: str = "cpu",
) -> np.ndarray:
    """Per-pixel patch probability (H x W float32 in [0, 1]) for a BGR uint8 image.

    SAC segmenters take RGB in [0, 1] at native resolution; ``input_scale`` < 1 runs the net on a
    downscaled copy and resizes the logits back (SAC's APRICOT model uses 0.5)."""
    rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
    x = torch.from_numpy(np.ascontiguousarray(rgb)).permute(2, 0, 1).float().div_(255.0)
    x = x.unsqueeze(0).to(device)
    height, width = int(x.shape[-2]), int(x.shape[-1])
    if input_scale != 1.0:
        x = F.interpolate(x, scale_factor=input_scale, mode="bilinear", align_corners=False)
    logits = net(x)
    if tuple(logits.shape[-2:]) != (height, width):
        logits = F.interpolate(logits, size=(height, width), mode="bilinear", align_corners=False)
    return torch.sigmoid(logits)[0, 0].float().cpu().numpy()


def _sac_accepts(l1: np.ndarray, side: int, thresh: float) -> np.ndarray:
    """SAC's test for a candidate square, in its float32 arithmetic: ``1.5 - l1 / side**2 - thresh
    > 0.5``, i.e. Hamming distance / side**2 below ``1 - thresh``."""
    ratio = l1.astype(np.float32) / np.float32(side * side)
    return (np.float32(1.5) - ratio) - np.float32(thresh) > np.float32(0.5)


def _paint_squares(top_left: np.ndarray, side: int) -> np.ndarray:
    """Union of ``side`` x ``side`` squares, one at every True entry of ``top_left`` (row, col):
    a mask of shape ``(rows + side - 1, cols + side - 1)``."""
    rows, cols = top_left.shape
    # Running sums of the corners, padded by side - 1 on every border: each output pixel counts
    # the corners in the side x side block that ends at it.
    sums = np.zeros((rows + 2 * side - 1, cols + 2 * side - 1), dtype=np.int32)
    sums[side : side + rows, side : side + cols] = top_left.cumsum(0, dtype=np.int32).cumsum(1)
    sums[side + rows :, side : side + cols] = sums[side + rows - 1, side : side + cols]
    sums[:, side + cols :] = sums[:, side + cols - 1 : side + cols]
    count = sums[side:, side:] - sums[:-side, side:] - sums[side:, :-side] + sums[:-side, :-side]
    return count > 0


def square_sizes(
    max_side: int, *, min_px: int = SQUARE_MIN_PX, ratio: float = SQUARE_RATIO
) -> list[int]:
    """Candidate square sides for ``square_completion``: about ``ratio`` apart, from ``min_px`` up
    to ``max_side``."""
    if min_px < 1 or ratio <= 1.0:
        raise ValueError(f"need min_px >= 1 and ratio > 1, got {min_px} and {ratio}")
    sizes: set[int] = set()
    step = 0
    while (side := round(min_px * ratio**step)) <= max_side:
        sizes.add(side)
        step += 1
    return sorted(sizes)


def _square_thresholds(alpha: float, beta: float, steps: int) -> list[float]:
    thresholds = [alpha] if steps > 0 else []
    while len(thresholds) < steps:
        thresholds.append(thresholds[-1] * beta)  # SAC multiplies step by step; keep its floats
    return thresholds


def _may_pass(side: int, total: int, thresh: float) -> bool:
    """A side x side square holds at most ``min(side**2, total)`` of a mask's ``total`` pixels, so
    it is at least ``|side**2 - total| / side**2`` from the mask: a side failing this can't pass
    at ``thresh`` (1e-5 covers float32 rounding)."""
    area = side * side
    return abs(area - total) / area < 1.0 - thresh + 1e-5


def square_reach(
    total: int,
    sizes: Sequence[int],
    *,
    alpha: float = SQUARE_ALPHA,
    beta: float = SQUARE_BETA,
    steps: int = SQUARE_STEPS,
) -> int:
    """How far past a region of ``total`` marked pixels its completion can reach: the largest
    candidate side that could pass at the loosest step, minus 1."""
    thresholds = _square_thresholds(alpha, beta, steps)
    if total < 1 or not thresholds:
        return 0
    return max((s for s in sizes if s >= 1 and _may_pass(s, total, thresholds[-1])), default=1) - 1


def square_completion(
    mask: np.ndarray,
    sizes: Sequence[int],
    *,
    alpha: float = SQUARE_ALPHA,
    beta: float = SQUARE_BETA,
    steps: int = SQUARE_STEPS,
) -> np.ndarray:
    """SAC's robust square completion of one binary mask: the union of every candidate square
    whose Hamming distance to the mask, divided by its area, is below the tolerance
    ``1 - alpha * beta**t``. The tolerance starts strict (0.1) and loosens one step at a time until
    some square passes; after ``steps`` steps without one, nothing is painted."""
    marked = np.asarray(mask, dtype=bool)
    height, width = marked.shape
    out = np.zeros((height, width), dtype=bool)
    rows, cols = np.nonzero(marked)
    total = int(rows.size)
    thresholds = _square_thresholds(alpha, beta, steps)
    if total == 0 or not thresholds:
        return out

    def may_pass(side: int, step: int) -> bool:
        return _may_pass(side, total, thresholds[step])

    candidates = sorted(
        s for s in set(sizes) if 1 <= s <= min(height, width) and may_pass(s, steps - 1)
    )
    if not candidates:
        return out
    top, bottom, left, right = int(rows.min()), int(rows.max()), int(cols.min()), int(cols.max())
    reach = candidates[-1] - 1
    r_lo, r_hi = max(0, top - reach), min(height, bottom + reach + 1)
    c_lo, c_hi = max(0, left - reach), min(width, right + reach + 1)
    integral = np.zeros((r_hi - r_lo + 1, c_hi - c_lo + 1), dtype=np.int64)
    integral[1:, 1:] = marked[r_lo:r_hi, c_lo:c_hi].cumsum(0).cumsum(1)
    first = steps  # first step at which some square passes (steps = none yet)
    measured = []
    for side in candidates:
        if not may_pass(side, min(first, steps - 1)):
            if side * side >= total:
                break  # larger sides are only farther from the mask
            continue  # too small to hold enough of the marks at this step
        # Top-left corners of the squares that can hold a marked pixel (any other square is
        # farther than 1 from the mask and never passes).
        r0, r1 = max(0, top - side + 1), min(height - side, bottom)
        c0, c1 = max(0, left - side + 1), min(width - side, right)
        a, b, p, q = r0 - r_lo, r1 - r_lo + 1, c0 - c_lo, c1 - c_lo + 1
        inside = (
            integral[a + side : b + side, p + side : q + side]
            - integral[a:b, p + side : q + side]
            - integral[a + side : b + side, p:q]
            + integral[a:b, p:q]
        )
        l1 = side * side + total - 2 * inside
        closest = l1.min(keepdims=True)
        for step in range(first):
            if _sac_accepts(closest, side, thresholds[step])[0]:
                first = step
                break
        measured.append((side, r0, c0, l1))
    if first == steps:
        return out
    for side, r0, c0, l1 in measured:
        accepted = _sac_accepts(l1, side, thresholds[first])
        if accepted.any():
            painted = _paint_squares(accepted, side)
            out[r0 : r0 + painted.shape[0], c0 : c0 + painted.shape[1]] |= painted
    return out


def regions_from_probability(
    prob: np.ndarray,
    *,
    threshold: float = 0.5,
    min_area_px: int = 16,
    max_area_frac: float = 0.25,
    complete: str = "bbox",
    close_px: int = 2,
) -> tuple[np.ndarray, list[list[int]]]:
    """Threshold, close small gaps, split into connected components, keep components whose size is
    within bounds, then fill each kept component's bounding box (``bbox``: patches are rectangles,
    so a partly found patch gets completed), keep its raw pixels (``none``), or add SAC's robust
    square completion to its raw pixels (``square``: ``square_completion`` on that component alone,
    sides from 16 px up to the area cap; a component whose completed area would pass the cap keeps
    just its raw pixels).

    Every kept component is returned, so several patches in one image are all handled.
    Returns ``(mask, boxes)``: uint8 mask with 255 = erase, and boxes as ``[x, y, w, h]``."""
    if complete not in COMPLETE_MODES:
        raise ValueError(f"complete must be one of {list(COMPLETE_MODES)}, got {complete!r}")
    mask = np.where(prob > threshold, 255, 0).astype(np.uint8)
    if close_px > 0 and mask.any():
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * close_px + 1, 2 * close_px + 1))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)  # type: ignore[assignment]
    out = np.zeros_like(mask)
    boxes: list[list[int]] = []
    if not mask.any():
        return out, boxes
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    max_area = max_area_frac * mask.size
    sizes = square_sizes(math.isqrt(int(max_area))) if complete == "square" else []
    for label in range(1, count):
        x, y, w, h, area = (int(v) for v in stats[label, :5])
        if area < min_area_px:
            continue
        if (w * h if complete == "bbox" else area) > max_area:
            continue
        if complete == "bbox":
            out[y : y + h, x : x + w] = 255
        elif complete == "square":
            # Cut the region out with the margin its squares can reach, then complete it there.
            reach = square_reach(area, sizes)
            r0, r1 = max(0, y - reach), min(out.shape[0], y + h + reach)
            c0, c1 = max(0, x - reach), min(out.shape[1], x + w + reach)
            component = labels[r0:r1, c0:c1] == label
            filled = square_completion(component, sizes) | component  # never less than none
            if np.count_nonzero(filled) > max_area:
                filled = component
            out[r0:r1, c0:c1][filled] = 255
            rows, cols = np.nonzero(filled)
            x, y = c0 + int(cols.min()), r0 + int(rows.min())
            w, h = int(cols.max() - cols.min()) + 1, int(rows.max() - rows.min()) + 1
        else:
            out[labels == label] = 255
        boxes.append([x, y, w, h])
    return out, boxes


def owner_map(shape: tuple[int, ...], placements: list[dict[str, Any]]) -> np.ndarray:
    """Index of the patch visible at each pixel (later placements cover earlier ones); -1 = none.

    ``placements`` use the pretrained_patch attack's metadata format: top, left, size [h, w]."""
    owner = np.full(shape[:2], -1, dtype=np.int32)
    for index, placement in enumerate(placements):
        top, left = int(placement["top"]), int(placement["left"])
        height, width = int(placement["size"][0]), int(placement["size"][1])
        owner[max(0, top) : top + height, max(0, left) : left + width] = index
    return owner


def patch_rows(
    marked: np.ndarray, owner: np.ndarray, placements: list[dict[str, Any]]
) -> list[tuple[int, float]]:
    """(patch side, share of its visible pixels marked) for every patch that is still visible."""
    rows = []
    for index, placement in enumerate(placements):
        visible = owner == index
        if visible.any():
            rows.append((int(placement["size"][0]), float(marked[visible].mean())))
    return rows


def new_patched_tally() -> dict[str, Any]:
    return {"cov": [], "side": [], "extra": [], "images": 0}


def new_clean_tally() -> dict[str, list]:
    return {"any": [], "area": []}


def tally_mask(
    tally: dict[str, Any], marked: np.ndarray, placements: list[dict[str, Any]], *, clean: bool
) -> None:
    """Add one erase mask (bool H x W) to a patched or clean tally."""
    if clean:
        tally["any"].append(bool(marked.any()))
        tally["area"].append(float(marked.mean()))
        return
    owner = owner_map(marked.shape, placements)
    tally["images"] += 1
    tally["extra"].append(float((marked & (owner < 0)).mean()))
    for side, coverage in patch_rows(marked, owner, placements):
        tally["side"].append(side)
        tally["cov"].append(coverage)


def summarize_patched(acc: dict[str, Any]) -> dict[str, Any]:
    cov = np.asarray(acc["cov"], dtype=float)
    side = np.asarray(acc["side"], dtype=int)

    def found(sel: np.ndarray) -> float | None:
        return round(float((cov[sel] >= FOUND_AT).mean()), 3) if sel.any() else None

    every = np.ones(cov.shape, dtype=bool)
    out: dict[str, Any] = {
        "images": acc["images"],
        "patches": int(cov.size),
        "found": found(every),
        "coverage": round(float(cov.mean()), 3) if cov.size else None,
        "extra_area": round(float(np.mean(acc["extra"])), 4) if acc["extra"] else None,
        "by_size": {},
    }
    for label, low, high in SIZE_BINS:
        sel = (side >= low) & (side < high)
        out["by_size"][label] = {"patches": int(sel.sum()), "found": found(sel)}
    return out


def summarize_clean(acc: dict[str, list]) -> dict[str, Any]:
    return {
        "images": len(acc["any"]),
        "any_marked": round(float(np.mean(acc["any"])), 3) if acc["any"] else None,
        "marked_area": round(float(np.mean(acc["area"])), 4) if acc["area"] else None,
    }
