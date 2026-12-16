"""Build inria/test288: the 288 positive INRIA Person test images with YOLO person labels.

INRIA Person (Dalal & Triggs 2005) is the standard test set in person-patch papers (Thys 2019,
ODDR, PAD, NutNet, AntiStyler, UDF, LQA). Labels come from INRIA's own PASCAL-1.00 annotations
(not from clean detector predictions, which several papers use and which inflates results).
Images are copied (not symlinked) so the set survives backups to Windows. Score it with
configs/inria_test288.yaml and validation.params.classes=[0]. ``--split Train`` builds
inria/train614 (614 images) for training universal patches; never evaluate on it.

    PYTHONPATH=src ./.venv/bin/python scripts/make_inria_test.py \\
        --inria-root ~/datasets/INRIAPerson [--dest inria/test288]

Download (1.0 GB): ftp://ftp.inrialpes.fr/pub/lear/douze/data/INRIAPerson.tar
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from PIL import Image

PERSON = 0
_BOX = re.compile(
    r'Bounding box for object \d+ "PASperson" \(Xmin, Ymin\) - \(Xmax, Ymax\) : '
    r"\((\d+), (\d+)\) - \((\d+), (\d+)\)"
)
_SIZE = re.compile(r"Image size \(X x Y x C\) : (\d+) x (\d+)")
_FILE = re.compile(r'Image filename : "([^"]+)"')


def parse_annotation(text: str) -> tuple[str, tuple[int, int], list[tuple[int, int, int, int]]]:
    """Return (image path relative to the INRIA root, (width, height), person boxes xyxy)."""
    file_match = _FILE.search(text)
    size_match = _SIZE.search(text)
    if not file_match or not size_match:
        raise ValueError("not a PASCAL-1.00 INRIA annotation")
    boxes = [tuple(int(v) for v in m.groups()) for m in _BOX.finditer(text)]
    width, height = int(size_match.group(1)), int(size_match.group(2))
    return file_match.group(1), (width, height), boxes  # type: ignore[return-value]


def to_yolo_lines(boxes: list[tuple[int, int, int, int]], width: int, height: int) -> list[str]:
    lines = []
    for x1, y1, x2, y2 in boxes:
        x1, x2 = max(0, min(x1, width)), max(0, min(x2, width))
        y1, y2 = max(0, min(y1, height)), max(0, min(y2, height))
        if x2 <= x1 or y2 <= y1:
            continue
        cx, cy = (x1 + x2) / 2 / width, (y1 + y2) / 2 / height
        w, h = (x2 - x1) / width, (y2 - y1) / height
        lines.append(f"{PERSON} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--inria-root", required=True, help="extracted INRIAPerson directory")
    ap.add_argument(
        "--split",
        default="Test",
        choices=["Test", "Train"],
        help="Test = 288 images (evaluation); Train = 614 images (patch training)",
    )
    ap.add_argument("--dest", default=None, help="default inria/test288 or inria/train614")
    args = ap.parse_args()
    if args.dest is None:
        args.dest = "inria/test288" if args.split == "Test" else "inria/train614"

    root, dst = Path(args.inria_root).expanduser(), Path(args.dest)
    (dst / "images").mkdir(parents=True, exist_ok=True)
    (dst / "labels").mkdir(parents=True, exist_ok=True)
    n_images = n_boxes = 0
    for ann in sorted((root / args.split / "annotations").glob("*.txt")):
        rel, (width, height), boxes = parse_annotation(ann.read_text(encoding="latin-1"))
        image = root / rel
        if not image.exists():
            print(f"missing image for {ann.name}: {image}")
            continue
        with Image.open(image) as handle:
            if handle.size != (width, height):
                print(
                    f"size mismatch {image.name}: file {handle.size} vs annotation {(width, height)}"
                )
                width, height = handle.size
        lines = to_yolo_lines(boxes, width, height)
        shutil.copy2(image, dst / "images" / image.name)
        (dst / "labels" / f"{image.stem}.txt").write_text("\n".join(lines) + "\n")
        n_images += 1
        n_boxes += len(lines)
    print(f"{n_images} images, {n_boxes} person boxes -> {dst}")
    return 0 if n_images else 1


if __name__ == "__main__":
    raise SystemExit(main())
