"""Regression tests: YOLOv8/YOLO11 channels-first output (B, 4 + nc, N) must drive the attack losses.

Before 2026-11-20 the untargeted loss read ``out[..., 4]`` (the YOLOv5 objectness column), which on
this layout picks anchor #4's channel vector, so default PGD/FGSM/EOT-PGD barely affected detections.
"""

from __future__ import annotations

import torch

from lab.plugins.core.attacks.fgsm_adapter import FGSMAttack
from lab.plugins.core.attacks.pgd_adapter import PGDAttack


def _v8_output(batch: int = 1, nc: int = 3, anchors: int = 50) -> torch.Tensor:
    out = torch.zeros(batch, 4 + nc, anchors)
    out[:, 4 + 1, 7] = 0.9  # anchor 7, class 1
    out[:, 4 + 0, 20] = 0.6  # anchor 20, class 0
    return out


def test_anchor_confidence_reads_class_channels_for_channels_first_layout() -> None:
    conf = FGSMAttack._anchor_confidence([_v8_output()])
    assert conf is not None
    assert conf.shape == (1, 50)
    assert torch.isclose(conf[0, 7], torch.tensor(0.9))
    assert torch.isclose(conf[0, 20], torch.tensor(0.6))
    assert float(conf[0, 4]) == 0.0  # anchor 4 is NOT special


def test_anchor_confidence_leaves_yolov5_layout_to_legacy_path() -> None:
    assert FGSMAttack._anchor_confidence([torch.zeros(1, 1, 85)]) is None
    assert FGSMAttack._anchor_confidence([torch.zeros(1, 300, 6)]) is None


class _ChannelsFirstDetector(torch.nn.Module):
    """Person score at one anchor grows with the image's mean brightness."""

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = torch.zeros(x.shape[0], 4 + 10, 40, dtype=x.dtype)
        person = torch.sigmoid(10.0 * (x.mean(dim=(1, 2, 3)) - 0.5))
        out = out.clone()
        out[:, 4, 11] = person
        return out


def test_default_pgd_suppresses_channels_first_detection() -> None:
    model = _ChannelsFirstDetector()
    x = torch.full((1, 3, 32, 32), 0.55)
    before = float(model(x)[0, 4, 11])
    attack = PGDAttack(epsilon=0.05, alpha=0.01, steps=10, random_start=False)
    adv = attack._apply_to_tensor(x, model, seed=0)
    after = float(model(adv)[0, 4, 11])
    assert after < before - 0.1, (before, after)  # eps bounds the drop to ~0.12 here
