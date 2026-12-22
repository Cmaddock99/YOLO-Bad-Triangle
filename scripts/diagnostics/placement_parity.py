#!/usr/bin/env python3
"""Do the placement plugins repeat the lab's old patch positions? Reads finished runs, scores nothing.

``--run DIR`` (a finished ``pretrained_patch`` all_persons_torso run with its photos): re-applies the
patch through ``placement=torso_lab`` and compares every position and every saved pixel. Photos where
the old mode used its centre fallback must come out clean. ``--trainer FILE`` (Adversarial_Patch
``experiments/universal_patch.py``): compares ``torso_trainer`` with its ``placements`` on random
people, with and without random size and position.

    PYTHONPATH=src .venv/bin/python scripts/diagnostics/placement_parity.py --run DIR --trainer FILE
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import yaml

from lab.models.framework_registry import build_model
from lab.placement import TorsoTrainer
from lab.plugins.extra.attacks.pretrained_patch_adapter import PretrainedPatchAttackAdapter


def check_run(run: Path, limit: int | None) -> bool:
    config = yaml.safe_load((run / "resolved_config.yaml").read_text())
    params = dict(config["attack"]["params"])
    if params.pop("placement_mode") != "all_persons_torso":
        raise SystemExit(f"{run}: not an all_persons_torso run")
    if not config["runner"].get("lossless_images") or config["defense"]["name"] != "none":
        raise SystemExit(f"{run}: needs saved PNG photos and no defense")
    model = build_model(config["model"]["name"], **config["model"]["params"])
    model.load()
    attack = PretrainedPatchAttackAdapter(placement="torso_lab", min_person_px=0, **params)
    source = {p.stem: p for p in Path(config["data"]["source_dir"]).iterdir()}
    lines = (run / "predictions.jsonl").read_text().splitlines()[:limit]
    same, clean, bad, patches = 0, 0, [], 0
    for record in map(json.loads, lines):
        name, old = record["image_id"], record["metadata"]["attack"]
        image = cv2.imread(str(source[Path(name).stem]))
        ours, meta = attack.apply(image, model)
        spots = meta["prediction_metadata"]["placements"]
        for spot in spots:
            spot.pop("person")
        if old["fallback_used"]:
            clean += int(not spots and np.array_equal(ours, image))
            bad += [] if not spots else [name]
        elif spots == old["placements"] and np.array_equal(
            ours, cv2.imread(str(run / "images" / name))
        ):
            same, patches = same + 1, patches + len(spots)
        else:
            bad.append(name)
    print(
        f"{run}: {len(lines)} photos, {same} identical in position and pixels ({patches} patches), "
        f"{clean} old centre fallbacks now left clean, {len(bad)} different {bad[:5]}"
    )
    return not bad and same + clean == len(lines)


def check_trainer(path: Path, cases: int = 3000) -> bool:
    spec = importlib.util.spec_from_file_location("_universal_patch", path)
    assert spec and spec.loader
    trainer = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = trainer
    spec.loader.exec_module(trainer)
    rng, bad, squares = np.random.default_rng(0), 0, 0
    for case in range(cases):
        h, w = (640, 640) if case % 2 else tuple(int(v) for v in rng.integers(100, 1500, 2))
        x, y = np.sort(rng.uniform(0, w, (5, 2))), np.sort(rng.uniform(0, h, (5, 2)))
        boxes = np.stack([x[:, 0], y[:, 0], x[:, 1], y[:, 1]], 1).astype(np.float32)
        jitter = (0.15, 0.05) if case % 3 else (0.0, 0.0)
        scale = float(rng.uniform(0.1, 0.5))
        rule = TorsoTrainer(
            scale=scale, min_person_px=40, scale_jitter=jitter[0], pos_jitter=jitter[1]
        )
        ours = [s.spot() for s in rule.squares(boxes, h, w, np.random.default_rng(case))]
        theirs = trainer.placements(
            boxes,
            scale,
            size=(h, w),
            scale_jitter=jitter[0],
            pos_jitter=jitter[1],
            rng=np.random.default_rng(case),
        )
        squares += len(theirs)
        bad += ours != theirs
    print(f"{path.name}: {cases} random photos, {squares} patches, {bad} different")
    return bad == 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--run", type=Path, action="append", default=[])
    parser.add_argument("--trainer", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if not args.run and args.trainer is None:
        parser.error("nothing to compare: give --run and/or --trainer")
    ok = [check_run(run, args.limit) for run in args.run]
    if args.trainer is not None:
        ok.append(check_trainer(args.trainer))
    print("PASS" if all(ok) else "FAIL")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
