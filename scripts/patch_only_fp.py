"""Patch-only false person boxes: does a patch on an empty scene make YOLO see a person?

InsCAT (2026) and APDE report this alongside AP: a defense or attack study should know whether
a patch by itself triggers person detections (a "hallucinated person"), because that changes
how AP drops and alarm-style defenses should be read. This pastes each patch, at a fixed size
(default 25% of the image's shorter side), in the centre of every person-free image in a folder
(default: the COCO val subset images without a person label), and counts person boxes at the
run threshold (conf 0.25) that overlap the patch. The same images without a patch give the
baseline, so the reported rate is the extra false alarms the patch causes.

    PYTHONPATH=src ./.venv/bin/python scripts/patch_only_fp.py --patch a.png [--patch b.png ...] \\
        [--images coco/val2017_subset500/images --labels coco/val2017_subset500/labels] \\
        [--scale 0.25] [--out patch_only_fp.json]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np

PERSON = 0


def person_free_images(images: Path, labels: Path) -> list[Path]:
    if not labels.is_dir():
        raise FileNotFoundError(
            f"labels folder {labels} not found; without it every photo counts as person-free"
        )
    picked, matched = [], 0
    for img in sorted(images.iterdir()):
        if img.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            continue
        label = labels / f"{img.stem}.txt"
        if label.exists():
            matched += 1
            text = label.read_text()
        else:
            text = ""
        if not any(line.split()[:1] == [str(PERSON)] for line in text.splitlines()):
            picked.append(img)
    if not matched:
        raise ValueError(f"no label file in {labels} matches a photo in {images}; wrong --labels?")
    return picked


def paste_centre(
    image: np.ndarray, patch: np.ndarray, scale: float
) -> tuple[np.ndarray, list[int]]:
    h, w = image.shape[:2]
    side = max(8, round(scale * min(h, w)))
    resized = cv2.resize(patch, (side, side), interpolation=cv2.INTER_AREA)
    top, left = (h - side) // 2, (w - side) // 2
    out = image.copy()
    out[top : top + side, left : left + side] = resized
    return out, [left, top, left + side, top + side]


def overlaps(box: list[float], region: list[int], min_frac: float = 0.3) -> bool:
    """True if at least min_frac of the region (the patch) lies inside the box, or vice versa."""
    x1, y1 = max(box[0], region[0]), max(box[1], region[1])
    x2, y2 = min(box[2], region[2]), min(box[3], region[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area_r = (region[2] - region[0]) * (region[3] - region[1])
    area_b = max((box[2] - box[0]) * (box[3] - box[1]), 1e-9)
    return inter >= min_frac * min(area_r, area_b)


def count_person_boxes(model: Any, image: np.ndarray, region: list[int], conf: float) -> int:
    res = model.predict(source=image, conf=conf, iou=0.7, classes=[PERSON], verbose=False)[0]
    if res.boxes is None:
        return 0
    return sum(overlaps(b, region) for b in res.boxes.xyxy.cpu().numpy().tolist())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--patch", action="append", required=True)
    ap.add_argument("--images", default="coco/val2017_subset500/images")
    ap.add_argument("--labels", default="coco/val2017_subset500/labels")
    ap.add_argument("--model", default="yolov8n.pt")
    ap.add_argument("--scale", type=float, default=0.25)
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--out", default="patch_only_fp.json")
    args = ap.parse_args()

    from ultralytics import YOLO

    model = YOLO(args.model)
    imgs = person_free_images(Path(args.images), Path(args.labels))
    frames = [cv2.imread(str(p)) for p in imgs]
    # Baseline: person boxes already overlapping the centre region with no patch.
    baseline = []
    for frame in frames:
        _, region = paste_centre(frame, np.zeros((8, 8, 3), np.uint8), args.scale)
        baseline.append(count_person_boxes(model, frame, region, args.conf))
    results: dict[str, Any] = {
        "images": len(frames),
        "scale_of_short_side": args.scale,
        "conf": args.conf,
        "model": args.model,
        "baseline_images_with_person_at_centre": int(sum(b > 0 for b in baseline)),
        "patches": {},
    }
    for patch_path in args.patch:
        patch = cv2.imread(patch_path)  # BGR, like the frames
        hit_images, extra = 0, 0
        for frame, base in zip(frames, baseline, strict=True):
            patched, region = paste_centre(frame, patch, args.scale)
            n = count_person_boxes(model, patched, region, args.conf)
            extra += max(0, n - base)
            hit_images += int(n > base)
        results["patches"][patch_path] = {
            "images_with_new_person": hit_images,
            "rate": round(hit_images / max(len(frames), 1), 4),
            "extra_person_boxes": extra,
        }
        print(patch_path, results["patches"][patch_path], flush=True)
    Path(args.out).write_text(json.dumps(results, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
