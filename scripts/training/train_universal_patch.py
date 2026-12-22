#!/usr/bin/env python3
"""Train one patch that hides every person it is put on, against any model with a gradient path.

    PYTHONPATH=src .venv/bin/python scripts/training/train_universal_patch.py run.yaml --out DIR [--resume]

run.yaml::

    model: {name: yolo, params: {model: yolo26n.pt}}
    train_sets: [inria/train514, coco/person_train]   # folders with images/ and labels/
    unlabelled_people: detections                     # or: none (patch labelled people only)
    validation:                                       # AP50 damage on practice photos; never a test set
      sets: [inria/val100, coco/person_val150]        # patches on labelled people, one score per size
      placement: torso_lab
    # or, to compare with old runs: validation: {exported: val_pipeline_practice.json, root: .}
    training: {steps: 20000, seed: 0, patch_scales: [0.25, 0.35], min_person_px: 40, loss: boxmax,
               optimizer: adam, init: random, defense: none}

Every setting that changes what a result means must be written out; the rest are in
``lab.patch_training.config``. Real runs belong on a GPU.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import torch
import yaml

from lab.models.framework_registry import build_model
from lab.patch_training import PatchTrainConfig, PatchTrainer
from lab.patch_training.data import IMGSZ, load_photos
from lab.patch_training.validation import DamageVal, exported_sets, label_sets
from lab.placement import build_placement

HELD_OUT = ("test288", "person282", "exam")  # sets that may never steer a run
KEYS = {"model", "train_sets", "unlabelled_people", "validation", "training"}


def refuse_held_out(paths: list[str]) -> None:
    for path in paths:
        if any(word in part for part in Path(path).parts for word in HELD_OUT):
            raise SystemExit(f"{path} is a test or exam set: it can't train or pick a patch")


def person_detector(model: Any, device: str, conf: float = 0.4) -> Any:
    def detect(bgr: np.ndarray) -> np.ndarray:
        result = model._model.predict(
            source=bgr, conf=conf, classes=[0], imgsz=IMGSZ, device=device, verbose=False
        )[0]
        return result.boxes.xyxy.cpu().numpy().reshape(-1, 4)

    return detect


def validation_sets(raw: dict[str, Any], cfg: PatchTrainConfig) -> list:
    if set(raw) == {"exported", "root"}:
        spec = json.loads(Path(raw["exported"]).read_text(encoding="utf-8"))
        refuse_held_out([s["source_dir"] for s in spec["sets"].values()])
        return exported_sets(Path(raw["exported"]), Path(raw["root"]))
    if set(raw) != {"sets", "placement"} or not raw["sets"]:
        raise SystemExit("validation needs sets and placement, or exported and root")
    refuse_held_out(raw["sets"])
    rules = [(s, build_placement(raw["placement"], scale=s)) for s in cfg.patch_scales]
    sets = [s for f in raw["sets"] for s in label_sets(Path(f), rules, cfg.min_person_px)]
    for s in sets:
        print(f"validation {s.name}: {s.patched} of {s.people} labelled people patched", flush=True)
    return sets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("config", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    parser.add_argument("--threads", type=int, default=0)
    args = parser.parse_args(argv)
    raw = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    if set(raw) != KEYS:
        raise SystemExit(f"{args.config}: want exactly the keys {sorted(KEYS)}, got {sorted(raw)}")
    if raw["unlabelled_people"] not in ("detections", "none"):
        raise SystemExit("unlabelled_people must be detections or none")
    cfg = PatchTrainConfig.from_dict(raw["training"])
    refuse_held_out(raw["train_sets"])
    if args.threads:
        torch.set_num_threads(args.threads)

    model = build_model(raw["model"]["name"], **raw["model"]["params"])
    model.load()
    detect = person_detector(model, args.device) if raw["unlabelled_people"] != "none" else None
    photos = []
    for folder in raw["train_sets"]:
        part, empty = load_photos(Path(folder), detect)
        print(f"train {folder}: {len(part)} photos, {empty} without people left out", flush=True)
        photos += part
    weights = str(raw["model"]["params"]["model"])
    sets = validation_sets(raw["validation"], cfg)
    validate = DamageVal(weights, sets, Path(tempfile.mkdtemp(prefix="patch_val_")), args.device)
    print(f"clean AP50 {validate.clean}", flush=True)
    trainer = PatchTrainer(model, photos, cfg, validate=validate, device=args.device)
    args.out.mkdir(parents=True, exist_ok=True)
    record = {
        **raw,
        "weights_sha256": hashlib.sha256(Path(weights).read_bytes()).hexdigest(),
        "init_sha256": hashlib.sha256(Path(cfg.init).read_bytes()).hexdigest()
        if cfg.init not in ("random", "grey")
        else None,
        "resolved_training": cfg.to_dict(),
        "clean_ap50": validate.clean,
        "people": {s.name: [s.patched, s.people] for s in sets},
        "device": args.device,
        "torch": torch.__version__,
    }
    note = args.out / "run.json"
    if args.resume:
        saved = json.loads(note.read_text())
        for key in (
            "weights_sha256",
            "init_sha256",
            "train_sets",
            "unlabelled_people",
            "validation",
        ):
            if saved[key] != record[key]:
                raise SystemExit(f"{args.out}: {key} changed since the run started")
    elif note.exists():
        raise SystemExit(f"{args.out} already holds a run: use --resume or a new folder")
    note.write_text(json.dumps(record, indent=1))
    summary = trainer.run(args.out, resume=args.resume)
    print(f"DONE best {summary['best']} lower bound {summary['lower_bound']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
