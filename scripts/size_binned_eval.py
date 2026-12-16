"""Person AP50 and recall split by person size, for one finished run (or any image folder).

Ultralytics val reports one AP for all people. Patch results depend heavily on person size
(Bayer 2026; in coco/person282 a third of the people are under 10% of the image height, so a
patch at 25% of their height is a few pixels). This script re-predicts the run's saved images at
val-style settings (conf 0.001, iou 0.7, person class only) and scores them against the ground
truth per size bin, COCO-style: ground truth outside the bin is ignored, and detections that
match ignored ground truth, or are themselves outside the bin and unmatched, are ignored too.

    PYTHONPATH=src ./.venv/bin/python scripts/size_binned_eval.py \\
        --images outputs/.../<run>/images --labels coco/person282/labels [--out size_bins.json]

Bins are person-box height as a fraction of image height: tiny <0.10, small 0.10-0.20,
medium 0.20-0.40, large >=0.40, plus "all". Recall is also reported at conf 0.25 (the predict
threshold the runs use). Check: the "all" AP50 matched Ultralytics val on inria/test288
(0.9641 vs 0.9645) and came 1.3 points low on coco/person282 (0.723 vs 0.736; interpolation).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np

BINS: dict[str, tuple[float, float]] = {
    "all": (0.0, float("inf")),
    "tiny_lt10": (0.0, 0.10),
    "small_10_20": (0.10, 0.20),
    "medium_20_40": (0.20, 0.40),
    "large_ge40": (0.40, float("inf")),
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp"}


def iou_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """IoU between xyxy boxes a (N,4) and b (M,4)."""
    if len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)))
    x1 = np.maximum(a[:, None, 0], b[None, :, 0])
    y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    x2 = np.minimum(a[:, None, 2], b[None, :, 2])
    y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area_a = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1])
    area_b = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    return inter / np.maximum(area_a[:, None] + area_b[None, :] - inter, 1e-9)


def match_image(
    gt: np.ndarray,
    gt_ignore: np.ndarray,
    det: np.ndarray,
    scores: np.ndarray,
    det_out_of_bin: np.ndarray,
    iou_thr: float = 0.5,
) -> tuple[np.ndarray, np.ndarray]:
    """COCO-style greedy matching. Returns (is_tp, keep) per detection, in score order."""
    order = np.argsort(-scores, kind="stable")
    ious = iou_matrix(det[order], gt)
    taken = np.zeros(len(gt), dtype=bool)
    is_tp = np.zeros(len(order), dtype=bool)
    keep = np.ones(len(order), dtype=bool)
    for i in range(len(order)):
        best, best_j = iou_thr, -1
        # prefer non-ignored ground truth, then ignored
        for want_ignored in (False, True):
            for j in range(len(gt)):
                if taken[j] or gt_ignore[j] != want_ignored:
                    continue
                if ious[i, j] >= best:
                    best, best_j = ious[i, j], j
            if best_j >= 0:
                break
        if best_j >= 0:
            taken[best_j] = True
            if gt_ignore[best_j]:
                keep[i] = False
            else:
                is_tp[i] = True
        elif det_out_of_bin[order[i]]:
            keep[i] = False
    return is_tp, keep


def average_precision(tp: np.ndarray, scores: np.ndarray, n_gt: int) -> float:
    """101-point interpolated AP (COCO)."""
    if n_gt == 0:
        return float("nan")
    if len(tp) == 0:
        return 0.0
    order = np.argsort(-scores, kind="stable")
    tp = tp[order].astype(float)
    ctp, cfp = np.cumsum(tp), np.cumsum(1.0 - tp)
    recall = ctp / n_gt
    precision = ctp / np.maximum(ctp + cfp, 1e-9)
    precision = np.maximum.accumulate(precision[::-1])[::-1]
    points = np.linspace(0, 1, 101)
    idx = np.searchsorted(recall, points, side="left")
    return float(np.mean([precision[i] if i < len(precision) else 0.0 for i in idx]))


def load_labels(path: Path, width: int, height: int, person_class: int = 0) -> np.ndarray:
    boxes = []
    if path.exists():
        for line in path.read_text().splitlines():
            parts = line.split()
            if len(parts) >= 5 and int(float(parts[0])) == person_class:
                cx, cy, w, h = (float(v) for v in parts[1:5])
                boxes.append(
                    [
                        (cx - w / 2) * width,
                        (cy - h / 2) * height,
                        (cx + w / 2) * width,
                        (cy + h / 2) * height,
                    ]
                )
    return np.asarray(boxes, dtype=float).reshape(-1, 4)


def score_bins(
    per_image: list[dict[str, Any]], recall_conf: float = 0.25
) -> dict[str, dict[str, float]]:
    """per_image items: gt (N,4), det (M,4), scores (M,), img_h."""
    out: dict[str, dict[str, float]] = {}
    for name, (lo, hi) in BINS.items():
        all_tp, all_scores, n_gt, hits = [], [], 0, 0
        for item in per_image:
            gt, det, scores, img_h = item["gt"], item["det"], item["scores"], item["img_h"]
            gh = (gt[:, 3] - gt[:, 1]) / img_h if len(gt) else np.zeros(0)
            dh = (det[:, 3] - det[:, 1]) / img_h if len(det) else np.zeros(0)
            gt_ignore = ~((gh >= lo) & (gh < hi))
            det_out = ~((dh >= lo) & (dh < hi))
            is_tp, keep = match_image(gt, gt_ignore, det, scores, det_out)
            order = np.argsort(-scores, kind="stable")
            all_tp.append(is_tp[keep])
            all_scores.append(scores[order][keep])
            n_gt += int((~gt_ignore).sum())
            # recall at the operating threshold
            strong = scores >= recall_conf
            tp_s, _keep_s = match_image(gt, gt_ignore, det[strong], scores[strong], det_out[strong])
            hits += int(tp_s.sum())
        tp_cat = np.concatenate(all_tp) if all_tp else np.zeros(0, dtype=bool)
        sc_cat = np.concatenate(all_scores) if all_scores else np.zeros(0)
        out[name] = {
            "persons": n_gt,
            "AP50": round(average_precision(tp_cat, sc_cat, n_gt), 4) if n_gt else float("nan"),
            f"recall@{recall_conf}": round(hits / n_gt, 4) if n_gt else float("nan"),
        }
    return out


def predict_folder(
    images: Path, labels: Path, model_path: str, imgsz: int = 640
) -> list[dict[str, Any]]:
    from ultralytics import YOLO

    model = YOLO(model_path)
    items = []
    for img in sorted(p for p in images.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES):
        res = model.predict(
            source=str(img),
            conf=0.001,
            iou=0.7,
            imgsz=imgsz,
            classes=[0],
            max_det=300,
            verbose=False,
        )[0]
        h, w = res.orig_shape
        det = (
            res.boxes.xyxy.cpu().numpy().reshape(-1, 4)
            if res.boxes is not None
            else np.zeros((0, 4))
        )
        scores = res.boxes.conf.cpu().numpy().reshape(-1) if res.boxes is not None else np.zeros(0)
        items.append(
            {
                "gt": load_labels(labels / f"{img.stem}.txt", w, h),
                "det": det,
                "scores": scores,
                "img_h": float(h),
            }
        )
    return items


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--images", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--model", default="yolov8n.pt")
    ap.add_argument("--out", default=None, help="default: <images>/../size_bins.json")
    args = ap.parse_args()
    images, labels = Path(args.images), Path(args.labels)
    result = {
        "images": str(images),
        "labels": str(labels),
        "model": args.model,
        "bins": score_bins(predict_folder(images, labels, args.model)),
    }
    out = Path(args.out) if args.out else images.parent / "size_bins.json"
    out.write_text(json.dumps(result, indent=1))
    print(json.dumps(result["bins"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
