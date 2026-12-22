#!/usr/bin/env python3
"""Build the training set for scripts/training/train_fortify.py (an ultralytics dataset folder).

- COCO training photos (default coco/person_train: COCO val2017 photos with people, none of the
  lab's practice or test photos) with their FULL 80-class Ultralytics labels (--coco-labels, the
  val2017 label folder), so the fine-tuned detector stays a general detector.
- INRIA training photos (default inria/train514) with their person labels plus the clean model's own
  person detections at conf >= --det-conf that overlap no labelled person (IoU < 0.5): INRIA's
  training labels miss more people than they label (the universal-patch trainer's --targets gt+det).
- val = the practice sets (inria/val100 + coco/person_val150, person labels only), which ultralytics
  scores once, at the last epoch.

Photos are copied under prefixed names (coco_*, inria_*, val_*); data.yaml uses relative paths.
build_info.json records counts, the label sources and the detection settings; sources.json maps
every dataset photo to the photo it was copied from (path relative to the lab root); the build
refuses if a training photo is also a practice or test photo.

  PYTHONPATH=src .venv/bin/python scripts/training/build_fortify_data.py --out DIR \
      --coco-labels ~/datasets/coco2017/coco/labels/val2017

``assemble`` rebuilds the photo folders elsewhere (e.g. on Colab) from a copy of the dataset folder
without its images/ and a folder holding the source sets (same relative layout as the lab root):

  python build_fortify_data.py assemble --dataset /content/fortify_data --sets /content/sets
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

import numpy as np

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp"}
TEST_AND_PRACTICE = (
    "inria/test288",
    "coco/person282",
    "inria/val100",
    "coco/person_val150",
    "openimages/person_val600",
    "openimages/person_exam400",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--coco", type=Path, default=Path("coco/person_train"))
    p.add_argument(
        "--coco-labels", required=True, type=Path, help="Ultralytics COCO val2017 label folder"
    )
    p.add_argument("--inria", type=Path, default=Path("inria/train514"))
    p.add_argument(
        "--val", type=Path, nargs="+", default=[Path("inria/val100"), Path("coco/person_val150")]
    )
    p.add_argument("--model", default="yolo26n.pt")
    p.add_argument("--det-conf", type=float, default=0.4)
    p.add_argument("--iou", type=float, default=0.5)
    return p.parse_args(argv)


def assemble(dataset: Path, sets: Path) -> int:
    """Copy every photo listed in ``dataset``/sources.json from ``sets`` into ``dataset``; photos
    already in place are kept. Returns the number of photos listed."""
    mapping = json.loads((dataset / "sources.json").read_text())
    for dst, src in sorted(mapping.items()):
        source, target = sets / src, dataset / dst
        if not source.is_file():
            raise SystemExit(f"missing source photo {source}")
        if not target.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    return len(mapping)


def photos(folder: Path) -> list[Path]:
    files = sorted(f for f in (folder / "images").iterdir() if f.suffix.lower() in IMAGE_SUFFIXES)
    if not files:
        raise SystemExit(f"no photos in {folder}/images")
    return files


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_labels(path: Path) -> list[list[float]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 5:
            rows.append([float(v) for v in parts[:5]])
    return rows


def xywhn_to_xyxy(rows: list[list[float]], width: int, height: int) -> np.ndarray:
    if not rows:
        return np.zeros((0, 4))
    a = np.asarray(rows, dtype=float)[:, 1:5]
    cx, cy, w, h = a[:, 0] * width, a[:, 1] * height, a[:, 2] * width, a[:, 3] * height
    return np.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], axis=1)


def box_iou(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    if len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)))
    tl = np.maximum(a[:, None, :2], b[None, :, :2])
    br = np.minimum(a[:, None, 2:], b[None, :, 2:])
    inter = np.clip(br - tl, 0, None).prod(axis=2)
    area_a = (a[:, 2:] - a[:, :2]).prod(axis=1)
    area_b = (b[:, 2:] - b[:, :2]).prod(axis=1)
    return inter / (area_a[:, None] + area_b[None, :] - inter + 1e-9)


def extra_detections(gt_xyxy: np.ndarray, det_xyxy: np.ndarray, iou: float) -> np.ndarray:
    """Detections that overlap no labelled person by IoU >= ``iou`` (the people the labels missed)."""
    if len(det_xyxy) == 0:
        return det_xyxy.reshape(0, 4)
    if len(gt_xyxy) == 0:
        return det_xyxy
    return det_xyxy[box_iou(det_xyxy, gt_xyxy).max(axis=1) < iou]


def to_rows(xyxy: np.ndarray, width: int, height: int, cls: int = 0) -> list[str]:
    out = []
    for x1, y1, x2, y2 in xyxy:
        x1, x2 = max(0.0, x1), min(float(width), x2)
        y1, y2 = max(0.0, y1), min(float(height), y2)
        if x2 <= x1 or y2 <= y1:
            continue
        out.append(
            f"{cls} {(x1 + x2) / 2 / width:.6f} {(y1 + y2) / 2 / height:.6f} {(x2 - x1) / width:.6f} {(y2 - y1) / height:.6f}"
        )
    return out


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["assemble"]:
        sub = argparse.ArgumentParser(prog="build_fortify_data.py assemble")
        sub.add_argument("--dataset", required=True, type=Path)
        sub.add_argument("--sets", required=True, type=Path)
        a = sub.parse_args(argv[1:])
        print(f"{assemble(a.dataset, a.sets)} photos in place under {a.dataset}")
        return 0
    args = parse_args(argv)
    import cv2
    from ultralytics import YOLO

    if args.out.exists() and any(args.out.iterdir()):
        print(f"{args.out} exists and isn't empty", file=sys.stderr)
        return 2
    if any(p.is_absolute() for p in (args.coco, args.inria, *args.val)):
        print(
            "pass --coco/--inria/--val relative to the lab root (sources.json keeps them)",
            file=sys.stderr,
        )
        return 2
    held = {}
    for name in TEST_AND_PRACTICE:
        folder = Path(name)
        if (folder / "images").is_dir():
            for f in photos(folder):
                held[sha256(f)] = name
    for sub in ("images/train", "labels/train", "images/val", "labels/val"):
        (args.out / sub).mkdir(parents=True, exist_ok=True)
    info: dict = {
        "coco": str(args.coco),
        "coco_labels": str(args.coco_labels),
        "inria": str(args.inria),
        "val": [str(v) for v in args.val],
        "model": args.model,
        "det_conf": args.det_conf,
        "iou": args.iou,
        "counts": {},
    }
    sources: dict[str, str] = {}
    # COCO: full 80-class labels
    n_missing = n_boxes = 0
    coco = photos(args.coco)
    for f in coco:
        if sha256(f) in held:
            raise SystemExit(f"{f} is also in {held[sha256(f)]}: refusing")
        label = args.coco_labels / f"{f.stem}.txt"
        if not label.is_file():
            n_missing += 1
        rows = read_labels(label)
        n_boxes += len(rows)
        shutil.copy2(f, args.out / "images/train" / f"coco_{f.name}")
        sources[f"images/train/coco_{f.name}"] = f.as_posix()
        (args.out / "labels/train" / f"coco_{f.stem}.txt").write_text(
            "".join(f"{int(r[0])} {r[1]:.6f} {r[2]:.6f} {r[3]:.6f} {r[4]:.6f}\n" for r in rows)
        )
    if n_missing:
        raise SystemExit(f"{n_missing} COCO photos have no label file in {args.coco_labels}")
    info["counts"]["coco"] = {"photos": len(coco), "boxes_all_classes": n_boxes}
    # INRIA: labelled people + the clean model's extra person detections
    model = YOLO(args.model)
    inria = photos(args.inria)
    n_gt = n_added = 0
    for f in inria:
        if sha256(f) in held:
            raise SystemExit(f"{f} is also in {held[sha256(f)]}: refusing")
        img = cv2.imread(str(f))
        height, width = img.shape[:2]
        gt_rows = [
            r for r in read_labels(args.inria / "labels" / f"{f.stem}.txt") if int(r[0]) == 0
        ]
        gt = xywhn_to_xyxy(gt_rows, width, height)
        res = model.predict(img, conf=args.det_conf, classes=[0], verbose=False)[0]
        det = res.boxes.xyxy.cpu().numpy() if res.boxes is not None else np.zeros((0, 4))
        extra = extra_detections(gt, det, args.iou)
        n_gt += len(gt)
        n_added += len(extra)
        shutil.copy2(f, args.out / "images/train" / f"inria_{f.name}")
        sources[f"images/train/inria_{f.name}"] = f.as_posix()
        lines = to_rows(gt, width, height) + to_rows(extra, width, height)
        (args.out / "labels/train" / f"inria_{f.stem}.txt").write_text(
            "".join(line + "\n" for line in lines)
        )
    info["counts"]["inria"] = {
        "photos": len(inria),
        "labelled_people": n_gt,
        "added_detections": n_added,
    }
    # val: the practice sets, person labels only
    n_val = 0
    for folder in args.val:
        tag = folder.as_posix().replace("/", "_")
        for f in photos(folder):
            shutil.copy2(f, args.out / "images/val" / f"val_{tag}_{f.name}")
            sources[f"images/val/val_{tag}_{f.name}"] = f.as_posix()
            rows = [r for r in read_labels(folder / "labels" / f"{f.stem}.txt") if int(r[0]) == 0]
            (args.out / "labels/val" / f"val_{tag}_{f.stem}.txt").write_text(
                "".join(f"0 {r[1]:.6f} {r[2]:.6f} {r[3]:.6f} {r[4]:.6f}\n" for r in rows)
            )
            n_val += 1
    info["counts"]["val"] = n_val
    names = model.names
    yaml_lines = [
        "train: images/train",
        "val: images/val",
        "names:",
    ]  # no path: ultralytics then uses this file's folder
    yaml_lines += [f"  {i}: {json.dumps(names[i])}" for i in sorted(names)]
    (args.out / "data.yaml").write_text("\n".join(yaml_lines) + "\n")
    (args.out / "build_info.json").write_text(json.dumps(info, indent=1))
    (args.out / "sources.json").write_text(json.dumps(sources, indent=0, sort_keys=True) + "\n")
    print(json.dumps(info["counts"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
