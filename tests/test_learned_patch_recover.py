from __future__ import annotations

import hashlib
import os
from pathlib import Path

import numpy as np
import pytest
import torch

from lab.defenses import patch_finder
from lab.defenses.framework_registry import build_defense_plugin, list_available_defense_plugins

SAC_ROOT = Path(os.environ.get("SAC_ROOT", "~/third_party/SegmentAndComplete")).expanduser()


class _FixedMapNet(torch.nn.Module):
    """Stands in for a patch segmenter: high logits inside one box (except an optional missed
    hole), low everywhere else."""

    def __init__(
        self,
        box: tuple[int, int, int, int] | None,
        hole: tuple[int, int, int, int] | None = None,
    ) -> None:
        super().__init__()
        self.box = box
        self.hole = hole

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = torch.full((x.shape[0], 1, x.shape[-2], x.shape[-1]), -10.0)
        if self.box is not None:
            top, left, bottom, right = self.box
            out[..., top:bottom, left:right] = 10.0
        if self.hole is not None:
            top, left, bottom, right = self.hole
            out[..., top:bottom, left:right] = -10.0
        return out


def _defense(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, box, hole=None, **params):
    checkpoint = tmp_path / "finder.pth"
    checkpoint.write_bytes(b"fake weights")
    monkeypatch.setattr(patch_finder, "load_patch_finder", lambda *a, **k: _FixedMapNet(box, hole))
    return build_defense_plugin(
        "learned_patch_recover", checkpoint_path=str(checkpoint), sac_root=str(tmp_path), **params
    )


def test_registered_as_extra_defense() -> None:
    assert "learned_patch_recover" in set(list_available_defense_plugins())
    assert "learned_patch_recover" not in set(list_available_defense_plugins(include_extra=False))


def test_regions_complete_a_partly_found_patch_and_drop_specks() -> None:
    prob = np.zeros((100, 100), np.float32)
    prob[10:30, 10:30] = 0.9
    prob[15:25, 15:25] = 0.1  # hole in the middle of a found patch -> bbox completion fills it
    prob[60:62, 60:62] = 0.9  # 4 px speck -> below min_area_px
    mask, boxes = patch_finder.regions_from_probability(
        prob, threshold=0.5, min_area_px=16, complete="bbox", close_px=0
    )
    assert boxes == [[10, 10, 20, 20]]
    assert mask[20, 20] == 255
    assert mask[61, 61] == 0
    _, raw_boxes = patch_finder.regions_from_probability(prob, complete="none", close_px=0)
    assert raw_boxes == [[10, 10, 20, 20]]


def test_regions_keep_every_patch_but_reject_huge_areas() -> None:
    prob = np.zeros((100, 100), np.float32)
    prob[5:15, 5:15] = 0.9
    prob[50:70, 40:60] = 0.9
    _, boxes = patch_finder.regions_from_probability(prob, min_area_px=16, close_px=0)
    assert sorted(boxes) == [[5, 5, 10, 10], [40, 50, 20, 20]]
    everything = np.full((100, 100), 0.9, np.float32)
    assert patch_finder.regions_from_probability(everything, max_area_frac=0.25)[1] == []
    with pytest.raises(ValueError):
        patch_finder.regions_from_probability(prob, complete="convex")


def test_defense_erases_found_region_only_and_never_reads_attack_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    defense = _defense(
        monkeypatch, tmp_path, (8, 8, 24, 24), dilate_px=0, inpaint_radius=3, min_area_px=4
    )
    image = np.full((40, 40, 3), 90, dtype=np.uint8)
    image[8:24, 8:24] = (0, 0, 255)

    processed, meta = defense.preprocess(image)

    assert meta["defense"] == "learned_patch_recover"
    assert meta["applied"] is True
    assert meta["regions_found"] == 1
    assert meta["region_boxes_xywh"] == [[8, 8, 16, 16]]
    assert not np.array_equal(processed[16, 16], image[16, 16])
    np.testing.assert_array_equal(processed[30:, 30:], image[30:, 30:])
    assert not getattr(type(defense), "consumes_attack_metadata", False)
    lying_metadata = {"placements": [{"top": 0, "left": 0, "size": [40, 40]}]}
    processed_again, _ = defense.preprocess(image, attack_metadata=lying_metadata)
    np.testing.assert_array_equal(processed_again, processed)
    provenance = defense.checkpoint_provenance()
    assert provenance[0]["sha256"] == hashlib.sha256(b"fake weights").hexdigest()


def test_defense_square_completion_also_erases_what_the_finder_missed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The finder marks a 24 px patch but misses a 10 px hole in its middle.
    image = np.full((64, 64, 3), 90, dtype=np.uint8)
    image[8:32, 8:32] = (0, 0, 255)
    box, hole = (8, 8, 32, 32), (15, 15, 25, 25)
    settings = {"dilate_px": 0, "inpaint_radius": 3, "close_px": 0, "min_area_px": 4}
    marked_only = _defense(monkeypatch, tmp_path, box, hole, complete="none", **settings)
    kept, _ = marked_only.preprocess(image)
    np.testing.assert_array_equal(kept[20, 20], image[20, 20])
    square = _defense(monkeypatch, tmp_path, box, hole, complete="square", **settings)
    processed, meta = square.preprocess(image)
    assert meta["complete"] == "square"
    assert meta["regions_found"] == 1
    assert not np.array_equal(processed[20, 20], image[20, 20])
    np.testing.assert_array_equal(processed[48:, 48:], image[48:, 48:])


def test_defense_passes_image_through_when_nothing_is_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    defense = _defense(monkeypatch, tmp_path, None)
    image = np.full((32, 32, 3), 17, dtype=np.uint8)
    processed, meta = defense.preprocess(image)
    np.testing.assert_array_equal(processed, image)
    assert meta["applied"] is False
    assert meta["regions_found"] == 0


def test_defense_rejects_bad_settings(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="checkpoint_path"):
        build_defense_plugin("learned_patch_recover")
    with pytest.raises(ValueError, match="complete"):
        build_defense_plugin(
            "learned_patch_recover", checkpoint_path=str(tmp_path / "x.pth"), complete="hull"
        )
    with pytest.raises(ValueError, match="threshold"):
        build_defense_plugin(
            "learned_patch_recover", checkpoint_path=str(tmp_path / "x.pth"), threshold=1.5
        )


@pytest.mark.skipif(
    not (SAC_ROOT / "ckpts" / "coco_at.pth").is_file(), reason="SegmentAndComplete clone not found"
)
def test_real_sac_unet_loads_and_handles_odd_image_sizes() -> None:
    net = patch_finder.load_patch_finder(
        "sac_unet", SAC_ROOT / "ckpts" / "coco_at.pth", sac_root=SAC_ROOT
    )
    prob = patch_finder.patch_probability(net, np.zeros((61, 83, 3), dtype=np.uint8))
    assert prob.shape == (61, 83)
    assert 0.0 <= float(prob.min()) <= float(prob.max()) <= 1.0
