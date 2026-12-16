"""Tests for scripts/size_binned_eval.py (COCO-style per-size-bin AP50 and recall)."""

from __future__ import annotations

import importlib.util
import math
import unittest
from pathlib import Path

import numpy as np

_SPEC = importlib.util.spec_from_file_location(
    "size_binned_eval", Path(__file__).resolve().parents[1] / "scripts" / "size_binned_eval.py"
)
assert _SPEC is not None and _SPEC.loader is not None
sbe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sbe)


def _item(gt: list[list[float]], det: list[list[float]], scores: list[float], img_h: float = 100.0):
    return {
        "gt": np.asarray(gt, dtype=float).reshape(-1, 4),
        "det": np.asarray(det, dtype=float).reshape(-1, 4),
        "scores": np.asarray(scores, dtype=float),
        "img_h": img_h,
    }


class SizeBinnedEvalTest(unittest.TestCase):
    def test_perfect_detections_give_ap_one_in_every_populated_bin(self) -> None:
        gt = [[0, 0, 10, 5], [0, 0, 10, 50]]  # heights 5% (tiny) and 50% (large)
        bins = sbe.score_bins([_item(gt, gt, [0.9, 0.8])])
        self.assertAlmostEqual(bins["all"]["AP50"], 1.0)
        self.assertAlmostEqual(bins["tiny_lt10"]["AP50"], 1.0)
        self.assertAlmostEqual(bins["large_ge40"]["AP50"], 1.0)
        self.assertEqual(bins["small_10_20"]["persons"], 0)
        self.assertTrue(math.isnan(bins["small_10_20"]["AP50"]))

    def test_missed_tiny_person_only_hurts_the_tiny_bin(self) -> None:
        gt = [[0, 0, 10, 5], [0, 0, 10, 50]]
        bins = sbe.score_bins([_item(gt, [[0, 0, 10, 50]], [0.9])])
        self.assertAlmostEqual(bins["large_ge40"]["AP50"], 1.0)
        self.assertAlmostEqual(bins["tiny_lt10"]["AP50"], 0.0)
        self.assertAlmostEqual(bins["all"]["recall@0.25"], 0.5)

    def test_detection_of_out_of_bin_person_is_not_a_false_positive(self) -> None:
        # Large person detected; in the tiny bin that detection matches ignored GT -> ignored.
        gt = [[0, 0, 10, 5], [0, 0, 10, 50]]
        bins = sbe.score_bins([_item(gt, [[0, 0, 10, 50], [0, 0, 10, 5]], [0.95, 0.5])])
        self.assertAlmostEqual(bins["tiny_lt10"]["AP50"], 1.0)

    def test_low_confidence_hits_count_for_ap_but_not_recall_at_threshold(self) -> None:
        gt = [[0, 0, 10, 50]]
        bins = sbe.score_bins([_item(gt, gt, [0.1])])
        self.assertAlmostEqual(bins["all"]["AP50"], 1.0)
        self.assertAlmostEqual(bins["all"]["recall@0.25"], 0.0)

    def test_load_labels_keeps_person_class_only(self) -> None:
        with self.subTest("labels"):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "a.txt"
                path.write_text("0 0.5 0.5 0.2 0.4\n2 0.5 0.5 0.1 0.1\n")
                boxes = sbe.load_labels(path, 100, 200)
        np.testing.assert_allclose(boxes, [[40, 60, 60, 140]])


if __name__ == "__main__":
    unittest.main()
