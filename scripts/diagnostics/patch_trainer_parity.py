#!/usr/bin/env python3
"""Does the patch trainer repeat Adversarial_Patch's? Trains a few CPU steps with both, compares bits.

Arms: ``adam`` (N steps in one go), ``resume`` (stopped halfway, then continued under the old reseed
rule), ``rs`` (random search), ``val`` (AP50 of a saved patch against recorded numbers). Both sides
run in this environment with the same number of threads; a few photos are enough.

    PYTHONPATH=src .venv/bin/python scripts/diagnostics/patch_trainer_parity.py adam \\
        --trainer ~/Adversarial_Patch/experiments/universal_patch.py --set inria/train514 \\
        --weights yolo26n.pt --init patch.png
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

import torch

from lab.models.framework_registry import build_model
from lab.patch_training import PatchTrainConfig, PatchTrainer
from lab.patch_training.data import IMGSZ, load_photos, photos_in
from lab.patch_training.validation import DamageVal, exported_sets, patch_to_bgr


def small_set(source: Path, target: Path, first: int, count: int) -> Path:
    for sub in ("images", "labels"):
        (target / sub).mkdir(parents=True)
    for photo in photos_in(source)[first : first + count]:
        label = source / "labels" / f"{photo.stem}.txt"
        for path in (photo, label):
            (target / path.parent.name / path.name).symlink_to(path.resolve())
    return target


def old_patch(args: argparse.Namespace, work: Path, train: Path, val: Path) -> dict:
    half = args.steps // 2
    options = {
        "--train-set": train,
        "--val-set": val,
        "--weights": args.weights.resolve(),
        "--init": args.init.resolve(),
        "--batch-size": 4,
        "--val-every": args.steps,
        "--checkpoint-every": half,
        "--threads": args.threads,
        "--device": "cpu",
        "--seed": 3,
        "--output-dir": work,
        "--run-name": "old",
    }
    if args.arm == "rs":
        options |= {"--optimizer": "rs", "--lr-decays": 0, "--rs-batch": 4, "--rs-resample": half}
    base = [str(v) for pair in options.items() for v in pair]
    runs = [["--steps", str(args.steps)]]
    if args.arm == "resume":
        runs = [["--steps", str(half)], ["--steps", str(args.steps), "--resume"]]
    for extra in runs:
        command = [sys.executable, "-B", str(args.trainer.resolve()), *base, *extra]
        done = subprocess.run(command, cwd=work, capture_output=True, text=True, check=False)
        if done.returncode:
            raise SystemExit(done.stdout[-2000:] + done.stderr[-2000:])
    return torch.load(work / "old" / "checkpoint.pt", weights_only=False)


def new_patch(args: argparse.Namespace, train: Path) -> PatchTrainer:
    model = build_model("yolo", model=str(args.weights))
    model.load()

    def detect(bgr):  # type: ignore[no-untyped-def]
        found = model._model.predict(
            source=bgr, conf=0.4, classes=[0], imgsz=IMGSZ, device="cpu", verbose=False
        )
        return found[0].boxes.xyxy.cpu().numpy().reshape(-1, 4)

    half = args.steps // 2
    raw = {
        "steps": args.steps,
        "seed": 3,
        "patch_scales": [0.25],
        "min_person_px": 40,
        "loss": "boxmax",
        "optimizer": "rs" if args.arm == "rs" else "adam",
        "init": str(args.init),
        "defense": "none",
        "batch_size": 4,
        "resume_rule": "reseed",
    }
    if args.arm == "rs":
        raw |= {"lr_decays": 0, "rs_batch": 4, "rs_resample": half}
    cfg = PatchTrainConfig.from_dict(raw)
    photos, _ = load_photos(train, detect)
    trainer = PatchTrainer(model, photos, cfg)
    for step in range(1, args.steps + 1):
        trainer.step()
        if args.arm == "resume" and step == half:
            state = trainer.state_dict()
            trainer = PatchTrainer(model, photos, cfg)
            trainer.load_state_dict(state)
    return trainer


def check_training(args: argparse.Namespace) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        train = small_set(args.set, work / "train", 0, args.photos)
        val = small_set(args.set, work / "val", args.photos, 1)
        saved = old_patch(args, work, train, val)
        trainer = new_patch(args, train)
        old, new = saved["patch"], trainer.patch.detach().cpu()
        start = PatchTrainer(trainer.model, trainer.photos, trainer.cfg).patch.detach()
        same = torch.equal(old, new)
        moved = float((new - start).abs().max())
        extra = ""
        if args.arm == "rs":
            extra = f", {trainer.accepted} accepted (old {saved['rs']['accepted']})"
            same &= trainer.accepted == saved["rs"]["accepted"]
        print(
            f"{args.arm}: {args.steps} steps, {len(trainer.photos)} photos, bit-identical {same}, "
            f"largest difference {float((old - new).abs().max()):.2e}, moved from the start by up to "
            f"{moved:.3f}{extra}"
        )
        return same and moved > 0


def check_validation(args: argparse.Namespace) -> bool:
    import cv2
    import numpy as np

    name, clean, patched = args.expect[0], float(args.expect[1]), float(args.expect[2])
    with tempfile.TemporaryDirectory() as tmp:
        sets = exported_sets(args.exported, args.root, only=[name])
        val = DamageVal(str(args.weights), sets, Path(tmp) / "val", "cpu")
        bgr = cv2.imread(str(args.init))
        rgb = np.ascontiguousarray(bgr[:, :, ::-1])
        patch = torch.from_numpy(rgb).permute(2, 0, 1).float() / 255
        assert np.array_equal(patch_to_bgr(patch), bgr)
        got = val(patch)["ap50"][name]
    gaps = abs(val.clean[name] - clean), abs(got - patched)
    print(f"val {name}: clean {val.clean[name]:.6f}, patched {got:.6f}, gaps {gaps}")
    return max(gaps) < 1e-9


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("arm", choices=["adam", "resume", "rs", "val"])
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--init", type=Path, required=True, help="starting (or scored) patch PNG")
    parser.add_argument("--trainer", type=Path)
    parser.add_argument("--set", type=Path)
    parser.add_argument("--steps", type=int, default=20)
    parser.add_argument("--photos", type=int, default=10)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--exported", type=Path)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--expect", nargs=3, metavar=("SET", "CLEAN", "PATCHED"))
    args = parser.parse_args()
    torch.set_num_threads(args.threads)
    ok = check_validation(args) if args.arm == "val" else check_training(args)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
