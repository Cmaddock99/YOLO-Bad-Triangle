#!/usr/bin/env python3
"""Fine-tune a YOLO detector against an adversary (lab.fortify; attack -> defend -> FORTIFY).

  PYTHONPATH=src .venv/bin/python scripts/training/train_fortify.py --data DATA.yaml \
      --model yolo26n.pt --out RUNS --name fortify_pilot --epochs 15 --batch 16 \
      --adversary patch_pool --pool-dir outputs/defense_research/patch_finder_ft/patch_pool_v1 \
      --pool-noise 7 --pool-grey 7 --patch-frac 0.5 --inner-steps 5 --step-min 0.004 --step-max 0.016

``--adversary none`` is the plain fine-tune (the control arm), same data and settings.
``--bg-frac F`` (off by default) also pastes background patches on a share F of the photos: patches with
nobody under them and no label, so the model can't learn that a patch alone means a person.
``--person-scale-range LO HI`` (off by default) hardens over a range of patch sizes: each patched photo
draws its own size, log-uniform between LO and HI x person height, instead of ``--person-scale``.
``--loss-schedule final`` holds YOLO26's end-to-end loss at its end-of-schedule weights from the first
step instead of restarting ultralytics' schedule (with ``--warmup-epochs 0``: a fine-tune that
continues where the finished model's training ended).
``--distill-feat W`` / ``--distill-logit W`` (both 0 = off, the default) add clean-teacher distillation
(lab.fortify.distill): a frozen copy of ``--distill-teacher`` (default: ``--model``) sees each batch
before the adversary does, and the student is pulled toward its neck features / class probabilities.
The run folder gets ultralytics' usual files (weights/last.pt, results.csv, args.yaml), plus
``fortify_args.json`` (every setting of this script, the versions, the git commit),
``fortify_log.jsonl`` (the adversary's numbers) and weights/adversary_last.pt. ``--resume`` continues
an interrupted run from weights/last.pt and weights/adversary_last.pt, and refuses if any setting
differs. Validation runs only on the final epoch (ultralytics always validates the last one), on the
``val`` set of the data yaml.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import torch

from lab.fortify.adversary import NoAdversary, PatchPoolAdversary, PatchPoolConfig
from lab.fortify.trainer import FortifyTrainer


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--model", default="yolo26n.pt")
    p.add_argument("--out", required=True, type=Path, help="ultralytics project folder")
    p.add_argument("--name", required=True)
    p.add_argument("--epochs", type=int, default=15)
    p.add_argument("--batch", type=int, default=16)
    p.add_argument("--imgsz", type=int, default=640)
    p.add_argument("--optimizer", default="SGD")
    p.add_argument("--lr0", type=float, default=0.002)
    p.add_argument("--lrf", type=float, default=0.1)
    p.add_argument("--warmup-epochs", type=float, default=1.0)
    p.add_argument("--close-mosaic", type=int, default=3)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--device", default="")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument(
        "--amp",
        type=int,
        default=1,
        help="1 = mixed precision for the training step (inner steps run in fp32)",
    )
    p.add_argument("--adversary", choices=["none", "patch_pool"], default="patch_pool")
    p.add_argument("--pool-dir", type=Path, default=None)
    p.add_argument("--pool-noise", type=int, default=7)
    p.add_argument("--pool-grey", type=int, default=7)
    p.add_argument("--patch-frac", type=float, default=0.5)
    p.add_argument("--inner-steps", type=int, default=5)
    p.add_argument("--step-min", type=float, default=0.004)
    p.add_argument("--step-max", type=float, default=0.016)
    p.add_argument("--beta", type=float, default=0.25)
    p.add_argument("--person-scale", type=float, default=0.25)
    p.add_argument(
        "--person-scale-range",
        type=float,
        nargs=2,
        metavar=("LO", "HI"),
        default=None,
        help="each patched photo draws its own patch size, log-uniform in [LO, HI] x person height; "
        "replaces --person-scale (default: off, one size)",
    )
    p.add_argument("--min-patch-px", type=int, default=16)
    p.add_argument("--margin", type=float, default=-1.5)
    p.add_argument("--patch-size", type=int, default=300)
    p.add_argument(
        "--bg-frac",
        type=float,
        default=0.0,
        help="share of photos that also get background patches (nobody under them, no label); 0 = off",
    )
    p.add_argument("--bg-count", type=int, default=2, help="background patches per such photo")
    p.add_argument("--bg-min-px", type=int, default=16)
    p.add_argument(
        "--bg-max-frac", type=float, default=0.25, help="largest background patch side / min(H, W)"
    )
    p.add_argument(
        "--loss-schedule",
        choices=["default", "final"],
        default="default",
        help="final = hold YOLO26's end-to-end loss at its end-of-schedule weights (a fine-tune of a "
        "finished model); default = ultralytics' schedule, restarted as for a fresh run",
    )
    p.add_argument(
        "--nbs",
        type=int,
        default=64,
        help="ultralytics nominal batch size (optimizer step every nbs/batch batches)",
    )
    p.add_argument(
        "--distill-feat",
        type=float,
        default=0.0,
        help="weight of the clean-teacher feature loss (Detect-head inputs); 0 = off",
    )
    p.add_argument(
        "--distill-logit",
        type=float,
        default=0.0,
        help="weight of the clean-teacher class-probability loss (stock branch); 0 = off",
    )
    p.add_argument(
        "--distill-teacher", default=None, help="teacher weights (default: --model); never trained"
    )
    p.add_argument(
        "--distill-bn",
        choices=["batch", "running"],
        default="batch",
        help="teacher BatchNorm: batch = its clean batch's statistics like the training student "
        "(running statistics untouched); running = eval mode",
    )
    p.add_argument("--log-every", type=int, default=20)
    p.add_argument("--resume", action="store_true")
    args = p.parse_args(argv)
    if args.person_scale_range is not None and args.person_scale != p.get_default("person_scale"):
        p.error("give --person-scale or --person-scale-range, not both")
    return args


NEWER_SETTINGS = (
    "distill_feat",
    "distill_logit",
    "distill_teacher",
    "distill_bn",
    "person_scale_range",
)


def with_newer_defaults(saved: dict) -> dict:
    """A run's recorded settings, with settings added since it was recorded at their (off) defaults,
    so ``--resume`` still matches a run recorded by an older version of this script."""
    defaults = settings(parse_args(["--data", "x", "--out", "x", "--name", "x"]))
    return {**{k: defaults[k] for k in NEWER_SETTINGS}, **saved}


def build_adversary(args: argparse.Namespace):
    if args.adversary == "none":
        return NoAdversary()
    cfg = PatchPoolConfig(
        patch_frac=args.patch_frac,
        inner_steps=args.inner_steps,
        step_min=args.step_min,
        step_max=args.step_max,
        beta=args.beta,
        scale=args.person_scale,
        scale_range=tuple(args.person_scale_range) if args.person_scale_range else None,
        min_px=args.min_patch_px,
        margin=args.margin,
        size=args.patch_size,
        seed=args.seed,
        bg_frac=args.bg_frac,
        bg_count=args.bg_count,
        bg_min_px=args.bg_min_px,
        bg_max_frac=args.bg_max_frac,
    )
    return PatchPoolAdversary.from_sources(args.pool_dir, args.pool_noise, args.pool_grey, cfg)


def ultralytics_overrides(args: argparse.Namespace) -> dict:
    """The ultralytics training settings of a fresh run (the control arm passes these unchanged to a
    stock DetectionTrainer; tests check the two train identically)."""
    overrides = {
        "model": args.model,
        "data": str(args.data.resolve()),
        "epochs": args.epochs,
        "batch": args.batch,
        "nbs": args.nbs,
        "imgsz": args.imgsz,
        "optimizer": args.optimizer,
        "lr0": args.lr0,
        "lrf": args.lrf,
        "warmup_epochs": args.warmup_epochs,
        "close_mosaic": args.close_mosaic,
        "seed": args.seed,
        "deterministic": True,
        "workers": args.workers,
        "amp": bool(args.amp),
        "val": False,
        "plots": False,
        "project": str(args.out.resolve()),
        "name": args.name,
        "exist_ok": True,
        "save_period": -1,
        "verbose": True,
    }
    if args.device:
        overrides["device"] = args.device
    return overrides


def git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except Exception:
        return ""


def settings(args: argparse.Namespace) -> dict:
    return {
        k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items() if k != "resume"
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    run = args.out / args.name
    adversary = build_adversary(args)
    record_path = run / "fortify_args.json"
    last = run / "weights" / "last.pt"
    if args.resume:
        if not last.is_file() or not record_path.is_file():
            print(f"nothing to resume in {run}", file=sys.stderr)
            return 2
        saved = with_newer_defaults(json.loads(record_path.read_text())["settings"])
        if saved != settings(args):
            changed = sorted(
                k for k in set(saved) | set(settings(args)) if saved.get(k) != settings(args).get(k)
            )
            print(f"refusing to resume: settings differ ({', '.join(changed)})", file=sys.stderr)
            return 2
        state_path = run / "weights" / "adversary_last.pt"
        if state_path.is_file():
            adversary.load_state_dict(
                torch.load(state_path, map_location="cpu", weights_only=False)
            )
        overrides = {"resume": str(last)}
    else:
        if last.exists():
            print(
                f"{run} already has weights/last.pt: use --resume or a new --name", file=sys.stderr
            )
            return 2
        import ultralytics

        run.mkdir(parents=True, exist_ok=True)
        pool_sources = getattr(adversary, "sources", [])
        record = {
            "settings": settings(args),
            "versions": {
                "torch": torch.__version__,
                "ultralytics": ultralytics.__version__,
                "numpy": np.__version__,
                "python": sys.version.split()[0],
            },
            "git_commit": git_commit(),
            "pool_sources": pool_sources,
            "cuda": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        }
        record_path.write_text(json.dumps(record, indent=1))
        overrides = ultralytics_overrides(args)
    trainer = FortifyTrainer(
        overrides=overrides,
        adversary=adversary,
        log_every=args.log_every,
        loss_schedule=args.loss_schedule,
        distill_teacher=args.distill_teacher or args.model,
        distill_feat=args.distill_feat,
        distill_logit=args.distill_logit,
        distill_bn=args.distill_bn,
    )
    trainer.train()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
