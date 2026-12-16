"""Tests for scripts/make_inria_test.py (INRIA PASCAL-1.00 annotation -> YOLO labels)."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "make_inria_test", Path(__file__).resolve().parents[1] / "scripts" / "make_inria_test.py"
)
assert _SPEC is not None and _SPEC.loader is not None
make_inria_test = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(make_inria_test)

SAMPLE = """# PASCAL Annotation Version 1.00

Image filename : "Test/pos/crop_000001.png"
Image size (X x Y x C) : 491 x 720 x 3
Objects with ground truth : 2 { "PASperson" "PASperson" }
Bounding box for object 1 "PASperson" (Xmin, Ymin) - (Xmax, Ymax) : (142, 66) - (340, 646)
Bounding box for object 2 "PASperson" (Xmin, Ymin) - (Xmax, Ymax) : (400, 100) - (520, 300)
"""


class MakeInriaTestTest(unittest.TestCase):
    def test_parse_annotation_reads_file_size_and_boxes(self) -> None:
        rel, size, boxes = make_inria_test.parse_annotation(SAMPLE)
        self.assertEqual(rel, "Test/pos/crop_000001.png")
        self.assertEqual(size, (491, 720))
        self.assertEqual(boxes, [(142, 66, 340, 646), (400, 100, 520, 300)])

    def test_to_yolo_lines_normalises_and_clips_to_image(self) -> None:
        lines = make_inria_test.to_yolo_lines([(142, 66, 340, 646), (400, 100, 520, 300)], 491, 720)
        self.assertEqual(len(lines), 2)
        cls, cx, _cy, _w, h = lines[0].split()
        self.assertEqual(cls, "0")
        self.assertAlmostEqual(float(cx), (142 + 340) / 2 / 491, places=5)
        self.assertAlmostEqual(float(h), (646 - 66) / 720, places=5)
        # second box runs past the right edge (520 > 491) and is clipped
        _, cx2, _, w2, _ = lines[1].split()
        self.assertAlmostEqual(float(w2), (491 - 400) / 491, places=5)
        self.assertAlmostEqual(float(cx2), (400 + 491) / 2 / 491, places=5)

    def test_parse_annotation_rejects_other_text(self) -> None:
        with self.assertRaises(ValueError):
            make_inria_test.parse_annotation("not an annotation")


if __name__ == "__main__":
    unittest.main()
