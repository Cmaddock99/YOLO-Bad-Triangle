"""Split a YOLO-format folder (images/ + labels/) into fixed train / val folders by a seeded shuffle.

Used for patch training: decisions are made on the val part, never on the lab's test sets
(inria/test288, coco/person282). Files are copied.

    PYTHONPATH=src ./.venv/bin/python scripts/split_yolo_set.py --src inria/train614 \\
        --val-n 100 --train-dest inria/train514 --val-dest inria/val100 [--seed 0]
"""

from __future__ import annotations

import argparse
import random
import shutil
from pathlib import Path

EXTS = {".jpg", ".jpeg", ".png", ".bmp"}


def split_names(names: list[str], val_n: int, seed: int) -> tuple[list[str], list[str]]:
    """(train, val) names; deterministic for a given seed and name set."""
    order = sorted(names)
    random.Random(seed).shuffle(order)
    return sorted(order[val_n:]), sorted(order[:val_n])


def copy_part(src: Path, dest: Path, stems: list[str], by_stem: dict[str, Path]) -> None:
    (dest / "images").mkdir(parents=True, exist_ok=True)
    (dest / "labels").mkdir(parents=True, exist_ok=True)
    for stem in stems:
        shutil.copy2(by_stem[stem], dest / "images" / by_stem[stem].name)
        shutil.copy2(src / "labels" / f"{stem}.txt", dest / "labels" / f"{stem}.txt")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", required=True, type=Path)
    ap.add_argument("--val-n", required=True, type=int)
    ap.add_argument("--train-dest", required=True, type=Path)
    ap.add_argument("--val-dest", required=True, type=Path)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    by_stem = {
        p.stem: p
        for p in (args.src / "images").iterdir()
        if p.suffix.lower() in EXTS and (args.src / "labels" / f"{p.stem}.txt").exists()
    }
    train, val = split_names(list(by_stem), args.val_n, args.seed)
    copy_part(args.src, args.train_dest, train, by_stem)
    copy_part(args.src, args.val_dest, val, by_stem)
    print(f"{len(train)} train -> {args.train_dest}, {len(val)} val -> {args.val_dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
