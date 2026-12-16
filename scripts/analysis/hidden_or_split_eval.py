"""Hidden or split up? For each labelled person, did the detector draw (a) a proper box
(IoU >= 0.5), or (b) at least some person box touching them (IoU >= 0.1, or >= 50% of the
predicted box inside the person), or (c) nothing at all?

Patches often turn one full-body box into head/leg boxes. AP50 and recall count that as a miss,
but a system that only asks "is anyone there?" still notices. Report this next to AP50.

Works on any YBT run folder that holds images/ + labels/ (YOLO txt, as YBT saves for attacked runs;
images are renamed crop_*.png there, so labels must come from the same folder).

    python scripts/analysis/hidden_or_split_eval.py --model yolo26n.pt --out result.json \
        --run grey=outputs/.../ctrl_grey --run r3=outputs/.../r3_best
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp"}


def iou_and_inside(gt: np.ndarray, pred: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """gt (n,4), pred (m,4) xyxy -> IoU (n,m) and fraction of each predicted box inside each gt box."""
    gt = np.asarray(gt, np.float64).reshape(-1, 4)
    pred = np.asarray(pred, np.float64).reshape(-1, 4)
    x1 = np.maximum(gt[:, None, 0], pred[None, :, 0])
    y1 = np.maximum(gt[:, None, 1], pred[None, :, 1])
    x2 = np.minimum(gt[:, None, 2], pred[None, :, 2])
    y2 = np.minimum(gt[:, None, 3], pred[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    ag = (gt[:, 2] - gt[:, 0]) * (gt[:, 3] - gt[:, 1])
    ap = (pred[:, 2] - pred[:, 0]) * (pred[:, 3] - pred[:, 1])
    return inter / (ag[:, None] + ap[None] - inter + 1e-9), inter / (ap[None] + 1e-9)


def classify_people(
    gt: np.ndarray,
    pred: np.ndarray,
    proper_iou: float = 0.5,
    touch_iou: float = 0.1,
    inside_frac: float = 0.5,
) -> tuple[int, int]:
    """Return (people with a proper box, people with any touching box)."""
    gt = np.asarray(gt).reshape(-1, 4)
    pred = np.asarray(pred).reshape(-1, 4)
    if len(gt) == 0 or len(pred) == 0:
        return 0, 0
    io, inside = iou_and_inside(gt, pred)
    proper = int((io >= proper_iou).any(1).sum())
    touched = int(((io >= touch_iou) | (inside >= inside_frac)).any(1).sum())
    return proper, touched


def yolo_to_xyxy(lines: list[str], w: int, h: int, cls: int = 0) -> np.ndarray:
    rows = [
        [float(v) for v in ln.split()[1:5]]
        for ln in lines
        if ln.strip() and int(float(ln.split()[0])) == cls
    ]
    g = np.array(rows, np.float64).reshape(-1, 4)
    return (
        np.stack(
            [
                (g[:, 0] - g[:, 2] / 2) * w,
                (g[:, 1] - g[:, 3] / 2) * h,
                (g[:, 0] + g[:, 2] / 2) * w,
                (g[:, 1] + g[:, 3] / 2) * h,
            ],
            1,
        )
        if len(g)
        else g
    )


def eval_run(model, run_dir: Path, conf: float) -> dict:
    imgs = sorted(p for p in (run_dir / "images").iterdir() if p.suffix.lower() in IMG_EXT)
    n = proper = touched = boxes = used = 0
    for p in imgs:
        lf = run_dir / "labels" / (p.stem + ".txt")
        if not lf.exists():
            continue
        r = model.predict(str(p), conf=conf, classes=[0], verbose=False)[0]
        h, w = r.orig_shape
        g = yolo_to_xyxy(lf.read_text().splitlines(), w, h)
        if not len(g):
            continue
        pr = r.boxes.xyxy.cpu().numpy().reshape(-1, 4)
        a, b = classify_people(g, pr)
        n += len(g)
        proper += a
        touched += b
        boxes += len(pr)
        used += 1
    if n == 0:
        return {"persons": 0}
    return {
        "persons": n,
        "images": used,
        "proper_box": round(proper / n, 4),
        "any_box": round(touched / n, 4),
        "fully_missed": round(1 - touched / n, 4),
        "person_boxes_per_image": round(boxes / used, 2),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Hidden-or-split-up check on YBT run folders.")
    ap.add_argument("--run", action="append", required=True, help="NAME=RUN_DIR (repeatable)")
    ap.add_argument("--model", default="yolo26n.pt")
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--out", type=Path, required=True)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    from ultralytics import YOLO

    model = YOLO(args.model)
    res = {"model": args.model, "conf": args.conf, "runs": {}}
    for spec in args.run:
        name, d = spec.split("=", 1)
        res["runs"][name] = eval_run(model, Path(d), args.conf)
        print(name, res["runs"][name], flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
