"""Tests for scripts/patch_only_fp.py helpers (no model needed)."""

from __future__ import annotations

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

import numpy as np

_SPEC = importlib.util.spec_from_file_location(
    "patch_only_fp", Path(__file__).resolve().parents[1] / "scripts" / "patch_only_fp.py"
)
assert _SPEC is not None and _SPEC.loader is not None
pof = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pof)


class _Boxes:
    def __init__(self, xyxy: list[list[float]]) -> None:
        self.xyxy = _Arr(xyxy)


class _Arr:
    def __init__(self, data: list[list[float]]) -> None:
        self._data = np.asarray(data, dtype=float).reshape(-1, 4)

    def cpu(self) -> _Arr:
        return self

    def numpy(self) -> np.ndarray:
        return self._data


class _Result:
    def __init__(self, xyxy: list[list[float]]) -> None:
        self.boxes = _Boxes(xyxy)


class _Model:
    def __init__(self, xyxy: list[list[float]]) -> None:
        self.xyxy = xyxy

    def predict(self, **kwargs: object) -> list[_Result]:
        return [_Result(self.xyxy)]


class PatchOnlyFpTest(unittest.TestCase):
    def test_paste_centre_places_square_patch_in_the_middle(self) -> None:
        image = np.zeros((100, 200, 3), np.uint8)
        patch = np.full((10, 10, 3), 255, np.uint8)
        out, region = pof.paste_centre(image, patch, 0.25)
        self.assertEqual(region, [87, 37, 112, 62])  # side 25 = 0.25 * 100
        self.assertEqual(int(out[50, 100, 0]), 255)
        self.assertEqual(int(out[0, 0, 0]), 0)

    def test_overlaps_counts_box_covering_patch_and_ignores_far_box(self) -> None:
        region = [40, 40, 60, 60]
        self.assertTrue(pof.overlaps([30, 20, 70, 100], region))
        self.assertFalse(pof.overlaps([0, 0, 10, 10], region))

    def test_count_person_boxes_uses_overlap(self) -> None:
        model = _Model([[30, 20, 70, 100], [0, 0, 10, 10]])
        self.assertEqual(
            pof.count_person_boxes(model, np.zeros((5, 5, 3)), [40, 40, 60, 60], 0.25), 1
        )

    def test_person_free_images_skips_images_with_person_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            images, labels = Path(tmp) / "images", Path(tmp) / "labels"
            images.mkdir()
            labels.mkdir()
            for stem, text in (
                ("a", "0 0.5 0.5 0.1 0.1\n"),
                ("b", "2 0.5 0.5 0.1 0.1\n"),
                ("c", ""),
            ):
                (images / f"{stem}.jpg").write_bytes(b"")
                (labels / f"{stem}.txt").write_text(text)
            picked = [p.stem for p in pof.person_free_images(images, labels)]
        self.assertEqual(picked, ["b", "c"])

    def test_person_free_images_counts_a_photo_without_a_label_file_as_person_free(self) -> None:
        # YOLO convention: no label file = no objects (4 of the 500 COCO subset photos).
        with tempfile.TemporaryDirectory() as tmp:
            images, labels = Path(tmp) / "images", Path(tmp) / "labels"
            images.mkdir()
            labels.mkdir()
            (images / "a.jpg").write_bytes(b"")
            (images / "b.jpg").write_bytes(b"")
            (labels / "a.txt").write_text("0 0.5 0.5 0.1 0.1\n")
            picked = [p.stem for p in pof.person_free_images(images, labels)]
        self.assertEqual(picked, ["b"])

    def test_person_free_images_fails_when_the_labels_folder_is_missing(self) -> None:
        # Without labels every photo would count as person-free, people included.
        with tempfile.TemporaryDirectory() as tmp:
            images, labels = Path(tmp) / "images", Path(tmp) / "labels"
            images.mkdir()
            (images / "a.jpg").write_bytes(b"")
            with self.assertRaisesRegex(FileNotFoundError, re.escape(str(labels))):
                pof.person_free_images(images, labels)

    def test_person_free_images_fails_when_no_label_file_matches_a_photo(self) -> None:
        # A wrong or empty labels folder (YBT run dirs rename photos crop_*.png) passes every photo too.
        with tempfile.TemporaryDirectory() as tmp:
            images, labels = Path(tmp) / "images", Path(tmp) / "labels"
            images.mkdir()
            labels.mkdir()
            (images / "crop_a.png").write_bytes(b"")
            (labels / "a.txt").write_text("0 0.5 0.5 0.1 0.1\n")
            with self.assertRaisesRegex(ValueError, "no label file"):
                pof.person_free_images(images, labels)


if __name__ == "__main__":
    unittest.main()
