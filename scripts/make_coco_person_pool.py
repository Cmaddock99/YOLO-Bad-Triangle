"""Build a COCO person pool for patch training: val2017 images with people, minus every image the
lab already uses for testing (coco/val2017_subset500, which contains person282 and the person-free
images used by patch_only_fp.py).

Keeps images with at least one person box at least ``--min-person-frac`` of the image height
(default 0.10), so the patch has someone big enough to sit on. Labels are written person-only
(class 0) from Ultralytics' YOLO-format COCO labels (which already drop crowd boxes). Images are
copied (no symlinks, so the set survives backups to Windows). Split it with split_yolo_set.py.

    PYTHONPATH=src ./.venv/bin/python scripts/make_coco_person_pool.py \\
        --images ~/datasets/coco2017/val2017 --labels ~/datasets/coco2017/coco/labels/val2017 \\
        [--exclude coco/val2017_subset500/images] [--dest coco/person_pool]
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

PERSON = 0


def person_lines(text: str) -> list[str]:
    """Person rows (class 0, first 5 fields) of a YOLO label file."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and int(float(parts[0])) == PERSON:
            out.append(" ".join(parts[:5]))
    return out


def keep(lines: list[str], min_person_frac: float) -> bool:
    return any(float(line.split()[4]) >= min_person_frac for line in lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--images", required=True, type=Path)
    ap.add_argument("--labels", required=True, type=Path)
    ap.add_argument(
        "--exclude",
        action="append",
        type=Path,
        default=None,
        help="image folders whose file names must not be used (default coco/val2017_subset500/images)",
    )
    ap.add_argument("--dest", default="coco/person_pool", type=Path)
    ap.add_argument("--min-person-frac", type=float, default=0.10)
    args = ap.parse_args()
    excluded_dirs = args.exclude or [Path("coco/val2017_subset500/images")]
    excluded = {p.stem for d in excluded_dirs for p in d.expanduser().iterdir()}
    (args.dest / "images").mkdir(parents=True, exist_ok=True)
    (args.dest / "labels").mkdir(parents=True, exist_ok=True)
    n_img = n_box = n_skipped = 0
    for label in sorted(args.labels.expanduser().glob("*.txt")):
        if label.stem in excluded:
            n_skipped += 1
            continue
        lines = person_lines(label.read_text())
        if not lines or not keep(lines, args.min_person_frac):
            continue
        image = args.images.expanduser() / f"{label.stem}.jpg"
        if not image.exists():
            continue
        shutil.copy2(image, args.dest / "images" / image.name)
        (args.dest / "labels" / label.name).write_text("\n".join(lines) + "\n")
        n_img += 1
        n_box += len(lines)
    print(
        f"{n_img} images, {n_box} person boxes -> {args.dest} ({n_skipped} excluded test images skipped)"
    )
    return 0 if n_img else 1


if __name__ == "__main__":
    raise SystemExit(main())
