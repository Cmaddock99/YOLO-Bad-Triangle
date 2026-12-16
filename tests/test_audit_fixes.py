"""Tests for the 2026-11-20 audit fixes: lossless prepared images and blind-by-default defenses."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_framework_output_contract import (
    _DummyFrameworkModel,
    _RecordingAttack,
    _RecordingDefense,
)

from lab.runners.run_experiment import UnifiedExperimentRunner


class _ConsumingDefense(_RecordingDefense):
    consumes_attack_metadata = True


def _config(root: Path, source: Path, run_name: str, **runner: Any) -> dict[str, Any]:
    return {
        "model": {"name": "yolo", "params": {"model": "dummy.pt"}},
        "data": {"source_dir": str(source)},
        "attack": {"name": "fgsm", "params": {}},
        "defense": {"name": "median_preprocess", "params": {}},
        "predict": {"conf": 0.5, "iou": 0.7, "imgsz": 640},
        "validation": {"enabled": False, "dataset": "configs/coco_subset500.yaml", "params": {}},
        "runner": {"seed": 1, "output_root": str(root / "outputs"), "run_name": run_name, **runner},
    }


class AuditFixTests(unittest.TestCase):
    def _run(self, *, defense: Any, lossless: bool | None) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source = root / "images"
        source.mkdir()
        rng = np.random.default_rng(0)
        cv2.imwrite(str(source / "a.jpg"), rng.integers(0, 256, (32, 32, 3), dtype=np.uint8))
        runner = {} if lossless is None else {"lossless_images": lossless}
        with (
            patch("lab.runners.run_experiment.build_model", return_value=_DummyFrameworkModel()),
            patch("lab.runners.run_intent.build_attack_plugin", return_value=_RecordingAttack()),
            patch("lab.runners.run_intent.build_defense_plugin", return_value=defense),
        ):
            summary = UnifiedExperimentRunner(config=_config(root, source, "audit", **runner)).run()
        return Path(summary["run_dir"]) / "images"

    def test_legacy_default_keeps_source_name(self) -> None:
        images = self._run(defense=_RecordingDefense(), lossless=None)
        self.assertTrue((images / "a.jpg").exists())

    def test_lossless_images_writes_png(self) -> None:
        images = self._run(defense=_RecordingDefense(), lossless=True)
        self.assertTrue((images / "a.png").exists())
        self.assertFalse((images / "a.jpg").exists())

    def test_blind_defense_gets_no_attack_hint(self) -> None:
        defense = _RecordingDefense()
        self._run(defense=defense, lossless=True)
        self.assertEqual([hint for _, hint in defense.preprocess_inputs], [None])

    def test_consuming_defense_gets_attack_hint(self) -> None:
        defense = _ConsumingDefense()
        self._run(defense=defense, lossless=True)
        self.assertEqual([hint for _, hint in defense.preprocess_inputs], ["fgsm"])


if __name__ == "__main__":
    unittest.main()
