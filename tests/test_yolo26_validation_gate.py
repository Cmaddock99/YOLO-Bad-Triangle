"""Tests for scripts/diagnostics/yolo26_validation_gate.py helpers (no model weights needed)."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

import numpy as np
import torch

_SPEC = importlib.util.spec_from_file_location(
    "yolo26_validation_gate",
    Path(__file__).resolve().parents[1] / "scripts" / "diagnostics" / "yolo26_validation_gate.py",
)
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gate)


class Yolo26GateHelpersTest(unittest.TestCase):
    def test_letterbox_keeps_aspect_and_pads_to_square(self) -> None:
        img = np.zeros((320, 640, 3), np.uint8)
        out = gate.letterbox(img, 640)
        self.assertEqual(out.shape, (640, 640, 3))
        self.assertEqual(int(out[0, 0, 0]), 114)  # padding row
        self.assertEqual(int(out[320, 320, 0]), 0)  # image content

    def test_hinge_loss_is_zero_when_all_logits_below_margin(self) -> None:
        self.assertEqual(float(gate.hinge_loss(torch.tensor([-5.0, -4.0]))), 0.0)
        self.assertAlmostEqual(float(gate.hinge_loss(torch.tensor([-1.0, -4.0]))), 2.0)

    def test_sigmoid_topk_loss_averages_top_scores(self) -> None:
        logits = torch.tensor([0.0, 0.0, -100.0])
        self.assertAlmostEqual(float(gate.sigmoid_topk_loss(logits, k=2)), 0.5, places=5)

    def test_kept_and_fake_matches_by_iou(self) -> None:
        clean = np.array([[0, 0, 10, 10], [20, 20, 30, 30]], float)
        after = np.array([[0, 0, 10, 11], [50, 50, 60, 60]], float)
        self.assertEqual(gate.kept_and_fake(clean, after), (1, 1))
        self.assertEqual(gate.kept_and_fake(clean, np.zeros((0, 4))), (0, 0))

    def test_torso_mask_sizes_square_to_box_height(self) -> None:
        mask = gate.torso_mask(np.array([[100, 100, 200, 500]], float), 0.25, size=640)
        self.assertEqual(int(mask.sum()), 100 * 100)  # side = 0.25 * 400
        self.assertEqual(float(mask[240, 150]), 1.0)  # torso centre (y1 + 0.35 h)

    def test_uint8_round_trip_is_lossless(self) -> None:
        bgr = np.random.default_rng(0).integers(0, 256, (8, 8, 3), dtype=np.uint8)
        np.testing.assert_array_equal(gate.to_bgr_uint8(gate.to_tensor(bgr)), bgr)


if __name__ == "__main__":
    unittest.main()
