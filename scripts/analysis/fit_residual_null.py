#!/usr/bin/env python3
"""Fit the residual localiser's per-side clean null (Varela 2026 Part III) on clean photos.

His thresholds (t10/t11/t13; the paper sets them on 500 clean tuning frames): per window side, the
median, the population sd (+1e-9) and the 95th percentile (np.quantile) of each clean frame's best
one-sided window score. This script computes the same on a seeded sample of clean photos from the
given folders, with the same map and window search the defense plugin runs
(lab.defenses.residual_localiser). It refuses the lab's test and practice sets, so a check scored on
them stays out of sample. Maps go to --cache-dir (the plugin's cache format), so a later run on the
same photos reuses them.

  PYTHONPATH=src .venv/bin/python scripts/analysis/fit_residual_null.py \
      --images inria/train514/images --images coco/person_train/images --n-per-folder 100 \
      --weights ~/third_party/yolo26-purple-team-threat-map/weights/denoiser/run_seed42_v2/best/ema.pt \
      --sides 64,90,128,157,202 --cache-dir DIR --out DIR/null.json

The output JSON has ``null_per_side`` (the plugin's ``null_path`` format), the photo list and every
photo's per-side scores.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import torch

from lab.defenses import residual_localiser as rl

# Test and practice sets (folder names): thresholds must never be fitted on them.
REFUSED = ("test288", "person282", "val100", "person_val150")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--images",
        action="append",
        required=True,
        type=Path,
        help="folder of clean photos (repeatable)",
    )
    p.add_argument(
        "--n-per-folder", type=int, default=100, help="photos sampled per folder (0 = all)"
    )
    p.add_argument("--sample-seed", type=int, default=0)
    p.add_argument("--weights", required=True, type=Path)
    p.add_argument("--sides", default=",".join(str(s) for s in rl.T13_SIDES))
    p.add_argument("--stride", type=int, default=rl.STRIDE)
    p.add_argument("--seed", type=int, default=0, help="the map's noise seed (the plugin's seed)")
    p.add_argument("--cache-dir", type=Path, default=None)
    p.add_argument("--device", default="cpu")
    p.add_argument("--out", required=True, type=Path)
    return p.parse_args(argv)


def refused(folder: Path) -> bool:
    parts = {part.lower() for part in folder.resolve().parts}
    return any(name in parts for name in REFUSED)


def sample(folder: Path, n: int, seed: int) -> list[Path]:
    files = sorted(f for f in folder.iterdir() if f.suffix.lower() in IMAGE_SUFFIXES)
    if not files:
        raise SystemExit(f"no photos in {folder}")
    if n <= 0 or n >= len(files):
        return files
    picks = np.random.default_rng(seed).choice(len(files), size=n, replace=False)
    return [files[i] for i in sorted(picks)]


def git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except Exception:
        return ""


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    sides = tuple(int(s) for s in str(args.sides).replace(" ", "").split(",") if s)
    for folder in args.images:
        if refused(folder):
            print(
                f"refusing {folder}: thresholds are never fitted on a test or practice set",
                file=sys.stderr,
            )
            return 2
    photos: list[Path] = []
    for folder in args.images:
        photos += sample(folder, args.n_per_folder, args.sample_seed)
    mapper = rl.ResidualMapper(
        args.weights, device=args.device, seed=args.seed, probes=rl.PROBES, cache_dir=args.cache_dir
    )
    scores: dict[int, list[float]] = {s: [] for s in sides}
    rows = []
    start = time.time()
    for i, photo in enumerate(photos):
        image = cv2.imread(str(photo), cv2.IMREAD_COLOR)
        if image is None:
            raise SystemExit(f"unreadable photo {photo}")
        img640, _ = rl.letterbox(image)
        R, info = mapper.map(img640)
        per_side = {s: rl.best_window(R, s, args.stride)[2] for s in sides}
        for s in sides:
            scores[s].append(per_side[s])
        rows.append(
            {
                "image": str(photo),
                "scores": {str(s): per_side[s] for s in sides},
                "cache_hit": info["cache_hit"],
            }
        )
        if (i + 1) % 10 == 0 or i + 1 == len(photos):
            print(f"  [{i + 1}/{len(photos)}] {time.time() - start:.0f}s", flush=True)
    out = {
        "README": "Per-side clean null of the residual localiser (Varela 2026 Part III): median, population sd + 1e-9 "
        "and np.quantile 0.95 of each clean photo's best one-sided window score, as his t10/t11/t13 compute them.",
        "null_per_side": rl.null_from_scores(scores),
        "sides": list(sides),
        "stride": args.stride,
        "seed": args.seed,
        "probes": list(rl.PROBES),
        "n_images": len(photos),
        "folders": [str(f) for f in args.images],
        "n_per_folder": args.n_per_folder,
        "sample_seed": args.sample_seed,
        "weights": str(args.weights.resolve()),
        "weights_sha256": mapper.weights_sha256,
        "git_commit": git_commit(),
        "torch": torch.__version__,
        "seconds": round(time.time() - start, 1),
        "photos": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=1))
    print(json.dumps(out["null_per_side"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
