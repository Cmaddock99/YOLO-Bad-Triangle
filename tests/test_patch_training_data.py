"""Tests for scripts/make_coco_person_pool.py and scripts/split_yolo_set.py helpers."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pool = _load("make_coco_person_pool")
split = _load("split_yolo_set")


class PatchTrainingDataTest(unittest.TestCase):
    def test_person_lines_keeps_only_class_zero_boxes(self) -> None:
        text = "0 0.5 0.5 0.2 0.4\n2 0.1 0.1 0.1 0.1\n0 0.3 0.3 0.1 0.05 0.9\n"
        self.assertEqual(pool.person_lines(text), ["0 0.5 0.5 0.2 0.4", "0 0.3 0.3 0.1 0.05"])

    def test_keep_requires_one_person_tall_enough(self) -> None:
        self.assertTrue(pool.keep(["0 0.5 0.5 0.1 0.12", "0 0.5 0.5 0.1 0.02"], 0.10))
        self.assertFalse(pool.keep(["0 0.5 0.5 0.1 0.05"], 0.10))

    def test_split_is_deterministic_and_disjoint(self) -> None:
        names = [f"img{i}" for i in range(20)]
        tr1, va1 = split.split_names(names, 5, seed=0)
        tr2, va2 = split.split_names(list(reversed(names)), 5, seed=0)
        self.assertEqual((tr1, va1), (tr2, va2))
        self.assertEqual(len(va1), 5)
        self.assertFalse(set(tr1) & set(va1))
        self.assertEqual(set(tr1) | set(va1), set(names))


if __name__ == "__main__":
    unittest.main()
