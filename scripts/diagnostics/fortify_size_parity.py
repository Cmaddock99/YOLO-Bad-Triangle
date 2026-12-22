#!/usr/bin/env python3
"""Does hardening train exactly as before when the size range is off, or holds a single size?

Trains yolo26n for one tiny seeded CPU epoch on real training photos (patch pool + background patches +
held loss), four times at once, each in its own process:

- ``old``: the trainer of another checkout (``--old``, e.g. the main branch), no range option;
- ``off``: this checkout, range off;
- ``one``: this checkout, ``--person-scale-range 0.25 0.25``;
- ``range``: this checkout, ``--person-scale-range 0.15 0.45`` (must differ, or the option does nothing).

Weights, adversary state (patch pool, random streams) and log numbers of ``off`` and ``one`` must equal
``old`` bit for bit. MLflow's usage reporting is off in every arm: its background thread draws once from
Python's shared random generator, after a web request with a 1 s timeout, so with it on the same seed
can train differently from run to run (found with this script, 2026-12-22).

About 1 minute on the NUC as it stands; ``--count 8 --imgsz 320`` is the longer version (3 minutes).

    PYTHONPATH=src .venv/bin/python scripts/diagnostics/fortify_size_parity.py \\
        --old ~/YOLO-Bad-Triangle --photos coco/person_train --weights yolo26n.pt
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = [
    *["--epochs", "1", "--batch", "2", "--nbs", "2", "--device", "cpu"],
    *["--workers", "0", "--amp", "0", "--close-mosaic", "0", "--warmup-epochs", "0"],
    *["--loss-schedule", "final", "--log-every", "1", "--pool-noise", "2", "--pool-grey", "1"],
    *["--patch-size", "64", "--patch-frac", "1.0", "--inner-steps", "2"],
    *["--bg-frac", "1.0", "--bg-count", "2"],
]
NEW_KEYS = ("size_rng", "scale_range", "scale_min", "scale_max")


def tiny_set(photos: Path, out: Path, count: int, weights: Path) -> Path:
    from ultralytics import YOLO

    done = 0
    for label in sorted((photos / "labels").glob("*.txt")):
        image = next(iter(sorted((photos / "images").glob(f"{label.stem}.*"))), None)
        if image is None or not any(x.startswith("0 ") for x in label.read_text().splitlines()):
            continue
        for split in ("train", "val"):
            for path in (image, label):
                target = out / path.parent.name / split / path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        done += 1
        if done == count:
            break
    if done < count:
        raise SystemExit(f"only {done} photos with people in {photos}")
    names = YOLO(str(weights)).names
    lines = [f"  {i}: {json.dumps(names[i])}" for i in sorted(names)]
    (out / "data.yaml").write_text(
        "\n".join(["train: images/train", "val: images/val", "names:", *lines]) + "\n"
    )
    return out / "data.yaml"


def same(a: Any, b: Any) -> bool:
    """Equal bit for bit, leaving out what only the new option adds."""
    if isinstance(a, torch.Tensor):
        return isinstance(b, torch.Tensor) and torch.equal(a, b)
    if isinstance(a, np.ndarray):
        return isinstance(b, np.ndarray) and np.array_equal(a, b)
    if isinstance(a, dict) and isinstance(b, dict):
        ka, kb = ({k for k in d if k not in NEW_KEYS} for d in (a, b))
        return ka == kb and all(same(a[k], b[k]) for k in ka)
    if isinstance(a, list | tuple):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def read(run: Path) -> tuple[dict, dict, list[dict]]:
    ckpt = torch.load(run / "weights" / "last.pt", map_location="cpu", weights_only=False)
    state = torch.load(
        run / "weights" / "adversary_last.pt", map_location="cpu", weights_only=False
    )
    rows = [json.loads(x) for x in (run / "fortify_log.jsonl").read_text().splitlines()]
    timed = [{k: v for k, v in row.items() if k != "adv_s_per_step"} for row in rows]
    return (ckpt["model"] or ckpt["ema"]).state_dict(), state, timed


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--old", type=Path, required=True, help="checkout to compare with")
    ap.add_argument("--photos", type=Path, required=True, help="folder with images/ and labels/")
    ap.add_argument("--weights", type=Path, default=ROOT / "yolo26n.pt")
    ap.add_argument("--count", type=int, default=4, help="training photos (batch 2)")
    ap.add_argument("--imgsz", type=int, default=160)
    args = ap.parse_args()
    arms = {
        "old": (args.old.expanduser().resolve(), []),
        "off": (ROOT, []),
        "one": (ROOT, ["--person-scale-range", "0.25", "0.25"]),
        "range": (ROOT, ["--person-scale-range", "0.15", "0.45"]),
    }
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        weights = args.weights.resolve()
        data = {a: tiny_set(args.photos, work / "data" / a, args.count, weights) for a in arms}
        procs = {}
        for arm, (root, extra) in arms.items():
            cmd = [sys.executable, "scripts/training/train_fortify.py", "--data", str(data[arm])]
            cmd += ["--model", str(weights), "--out", str(work / "runs"), "--name", arm]
            cmd += ["--imgsz", str(args.imgsz), *SETTINGS, *extra]
            env = {
                **os.environ,
                "PYTHONPATH": str(root / "src"),
                "OMP_NUM_THREADS": "1",
                "PYTHONHASHSEED": "0",
                "MLFLOW_TRACKING_URI": f"file://{work}/mlruns_{arm}",
                "MLFLOW_ALLOW_FILE_STORE": "true",
                "MLFLOW_DISABLE_TELEMETRY": "true",
            }
            log = (work / f"{arm}.log").open("w")
            procs[arm] = subprocess.Popen(cmd, cwd=root, env=env, stdout=log, stderr=log)
        for arm, proc in procs.items():
            if proc.wait():
                print(f"{arm} FAILED\n{(work / f'{arm}.log').read_text()[-3000:]}")
                return 1
        got = {arm: read(work / "runs" / arm) for arm in arms}
        start = torch.load(weights, map_location="cpu", weights_only=False)["model"].state_dict()
        sizes = [(r["scale_min"], r["scale_max"]) for r in got["range"][2] if "scale_min" in r]
    old = got["old"]
    trained = any(
        not torch.equal(v.float(), start[k].float())
        for k, v in old[0].items()
        if v.is_floating_point()
    )
    steps = sum("step" in r for r in old[2])
    ok = trained and steps > 0
    print(f"old: trained {trained}, {steps} hardening steps")
    for arm, want in (("off", True), ("one", True), ("range", False)):
        w, s, rows = (same(a, b) for a, b in zip(old, got[arm], strict=True))
        good = (w and s and rows) if want else not (w or s)
        ok = ok and good
        print(f"{arm}: weights same {w}, patches and streams same {s}, log same {rows} -> "
              f"{'as expected' if good else 'WRONG'}")  # fmt: skip
    print(f"range: patch sizes drawn per step (min, max) {sizes}")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
