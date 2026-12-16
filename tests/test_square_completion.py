"""SAC's robust square completion (Liu et al., CVPR 2022, Sec. 4.2) in lab.defenses.patch_finder."""

from __future__ import annotations

import importlib.util
import itertools
import os
import sys
import types
from pathlib import Path

import numpy as np
import pytest
import torch

from lab.defenses import patch_finder

SAC_ROOT = Path(os.environ.get("SAC_ROOT", "~/third_party/SegmentAndComplete")).expanduser()


def _sac_shape_completion():
    """SAC's own ``ShapeCompletionL1``, loaded from the clone at test time (never vendored: that
    repository has no license). Module-level imports the function doesn't use (kornia, sklearn,
    SAC's U-Net) get empty stand-ins while it loads, unless they're installed."""
    path = SAC_ROOT / "patch_detector.py"
    if not path.is_file():
        pytest.skip("SegmentAndComplete clone not found")
    stubs = {
        "kornia": {
            "kornia": {},
            "kornia.geometry": {},
            "kornia.geometry.transform": {"Resize": object},
        },
        "sklearn": {"sklearn": {}, "sklearn.cluster": {"KMeans": object}},
        "unet": {"unet": {"UNet": object}},
    }
    added = []
    for package, modules in stubs.items():
        if package in sys.modules or importlib.util.find_spec(package) is not None:
            continue
        for name, attrs in modules.items():
            module = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            sys.modules[name] = module
            added.append(name)
    try:
        spec = importlib.util.spec_from_file_location("_sac_patch_detector_reference", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name in added:
            sys.modules.pop(name, None)
    return module.ShapeCompletionL1


def _square(shape: tuple[int, int], top: int, left: int, side: int) -> np.ndarray:
    mask = np.zeros(shape, dtype=bool)
    mask[top : top + side, left : left + side] = True
    return mask


def test_fully_marked_square_is_covered_with_sacs_tolerance_border() -> None:
    # A perfectly marked 40 x 40 patch, candidate side 40. Windows shifted by one pixel (Hamming
    # distance 80 / 1600 = 0.05) pass SAC's first tolerance (0.1); two pixels (exactly 0.1) don't.
    mask = _square((100, 100), 30, 30, 40)
    out = patch_finder.square_completion(mask, [40])
    np.testing.assert_array_equal(out, _square((100, 100), 29, 29, 42))


def test_holes_get_filled_once_the_tolerance_loosens() -> None:
    # A quarter of the patch's pixels unmarked: no square passes SAC's first tolerance (0.1), so it
    # loosens (0.9 x 0.7 per step) until the full square passes and gets painted back.
    rng = np.random.default_rng(0)
    patch = _square((100, 100), 30, 30, 40)
    mask = patch.copy()
    rows, cols = np.nonzero(patch)
    drop = rng.choice(rows.size, size=rows.size // 4, replace=False)
    mask[rows[drop], cols[drop]] = False
    out = patch_finder.square_completion(mask, [40])
    assert out[patch].all()
    assert out.sum() < 2 * patch.sum()  # one filled square, not the whole image


def test_size_grid_steps_about_10_percent_from_the_smallest_patch() -> None:
    assert patch_finder.square_sizes(60) == [16, 18, 19, 21, 23, 26, 28, 31, 34, 38, 41, 46, 50, 55]
    assert patch_finder.square_sizes(15) == []
    big = patch_finder.square_sizes(600)
    assert big[-1] <= 600
    assert all(b / a <= 1.14 for a, b in itertools.pairwise(big))
    with pytest.raises(ValueError):
        patch_finder.square_sizes(60, ratio=1.0)


def test_regions_complete_each_patch_on_its_own() -> None:
    # Two 30 px patches 10 px apart, each with a quarter of its pixels missed. Completing the whole
    # map at once (SAC's one-patch version) would cover the gap; completing each region doesn't.
    rng = np.random.default_rng(1)
    prob = np.zeros((120, 160), np.float32)
    for left in (40, 80):
        prob[45:75, left : left + 30] = np.where(rng.random((30, 30)) < 0.25, 0.1, 0.9)
    mask, boxes = patch_finder.regions_from_probability(
        prob, threshold=0.5, complete="square", close_px=0
    )
    assert (mask[45:75, 40:70] == 255).all()
    assert (mask[45:75, 80:110] == 255).all()
    assert (mask[:, 73:77] == 0).all()  # the middle of the gap stays
    assert len(boxes) == 2


def test_square_mode_never_erases_less_than_the_marked_pixels() -> None:
    # An L shape: completion squares off the block; the far end of the tail is kept as marked.
    prob = np.zeros((120, 160), np.float32)
    prob[30:70, 30:70] = 0.9
    prob[30:36, 70:130] = 0.9
    marked, _ = patch_finder.regions_from_probability(prob, complete="none", close_px=0)
    filled, _ = patch_finder.regions_from_probability(prob, complete="square", close_px=0)
    assert (filled[marked == 255] == 255).all()
    assert (filled == 255).sum() > (marked == 255).sum()


def test_square_mode_keeps_the_marked_pixels_when_the_square_breaks_the_area_cap() -> None:
    # A 30 x 70 bar (2,100 px) under a 2,500 px cap: its completion (union of the 50 px squares
    # along it, about 70 x 74) is over the cap, so only the marked bar gets erased, as with none.
    prob = np.zeros((100, 100), np.float32)
    prob[35:65, 15:85] = 0.9
    marked, marked_boxes = patch_finder.regions_from_probability(
        prob, complete="none", close_px=0, max_area_frac=0.25
    )
    capped, capped_boxes = patch_finder.regions_from_probability(
        prob, complete="square", close_px=0, max_area_frac=0.25
    )
    np.testing.assert_array_equal(capped, marked)
    assert capped_boxes == marked_boxes == [[15, 35, 70, 30]]


def test_square_reach_is_the_largest_side_that_could_ever_pass() -> None:
    # 25 marked px: a 64 px square is 4071 / 4096 = 0.9939 off, just inside the loosest
    # tolerance (1 - 0.9 * 0.7**14 = 0.99390); a 65 px one (0.99408) is outside.
    assert patch_finder.square_reach(25, [16, 64, 65]) == 63
    assert patch_finder.square_reach(25, [16, 65]) == 15
    assert patch_finder.square_reach(0, [16, 64]) == 0


def test_empty_mask_stays_empty() -> None:
    out = patch_finder.square_completion(np.zeros((50, 60), dtype=bool), [16, 25])
    assert out.shape == (50, 60)
    assert not out.any()


def test_gives_up_after_sacs_15_steps() -> None:
    # One marked pixel vs a 40 px square: distance 1599 / 1600 first passes at step 21.
    mask = np.zeros((100, 100), dtype=bool)
    mask[50, 50] = True
    assert not patch_finder.square_completion(mask, [40]).any()
    assert patch_finder.square_completion(mask, [40], steps=25)[50, 50]


def _random_mask(seed: int, shape: tuple[int, int], margin: int) -> np.ndarray:
    """A few blobs with holes plus stray pixels, kept ``margin`` px from every border."""
    rng = np.random.default_rng(seed)
    mask = np.zeros(shape, dtype=bool)
    inner = mask[margin:-margin, margin:-margin]
    for _ in range(int(rng.integers(1, 4))):
        h, w = (int(v) for v in rng.integers(4, 45, size=2))
        top = int(rng.integers(0, inner.shape[0] - h))
        left = int(rng.integers(0, inner.shape[1] - w))
        inner[top : top + h, left : left + w] = True
    inner &= rng.random(inner.shape) >= rng.uniform(0.0, 0.6)  # holes
    inner |= rng.random(inner.shape) < rng.uniform(0.0, 0.002)  # stray pixels
    return mask


@pytest.mark.parametrize("seed", range(12))
def test_matches_sacs_own_code_up_to_its_one_pixel_shift(seed: int) -> None:
    sizes = [50, 37, 25, 12]
    # Marks stay > max(sizes) px from the top/left border, so no candidate square SAC skips (it
    # never measures squares that start in row 0 or column 0) could pass the test anyway.
    _assert_matches_sac(_random_mask(seed, (160, 192), margin=max(sizes) + 1), sizes)


def test_matches_sacs_own_code_on_sparse_marks_and_a_lone_pixel() -> None:
    sparse = np.zeros((160, 192), dtype=bool)
    sparse[60:100:4, 70:110:4] = True  # every 4th pixel of a 40 x 40 block: passes at step 9
    _assert_matches_sac(sparse, [50, 37, 25, 12])
    lone = np.zeros((160, 192), dtype=bool)
    lone[80, 96] = True  # 143 / 144 off a 12 px square: passes at step 15, the last one
    _assert_matches_sac(lone, [50, 37, 25, 12])


def _assert_matches_sac(mask: np.ndarray, sizes: list[int]) -> None:
    sac_completion = _sac_shape_completion()
    ours = patch_finder.square_completion(mask, sizes)
    theirs = sac_completion(
        torch.from_numpy(mask.astype(np.float32))[None, None], square_sizes=sizes
    )
    theirs = theirs[0, 0].numpy() > 0
    # SAC paints each square one pixel up and left of the window it measured.
    np.testing.assert_array_equal(ours[1:, 1:], theirs[:-1, :-1])
    assert not ours[0].any() and not ours[:, 0].any()
    assert ours.any() == mask.any()
