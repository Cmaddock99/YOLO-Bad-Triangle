#!/usr/bin/env python3
"""Does ``BaseModel.scores`` give the patch trainer's own logits and gradients? (audit fix 6)

Compares it with Adversarial_Patch's ``universal_patch.Handle`` on practice photos (never test or exam
sets), letterboxed by the trainer. Per photo: the logits, the anchor centres, the input gradient of the
trainer's ``boxmax`` loss on the labelled people, and the input gradient of a random weighting of
every logit. Reports the largest differences; exits 1 if any is above ``--tol`` (default 0 =
bit-identical).

    PYTHONPATH=src .venv/bin/python scripts/diagnostics/gradient_interface_parity.py compare \
        --weights yolo26n.pt --per-set 8

Patches are trained under the other repo's newer torch / ultralytics. ``reference``, run with THAT
repo's python, saves the Handle's numbers there, and ``compare --reference FILE --tol T`` checks against
them (gradient differences are relative to the photo's largest gradient).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import torch
import ultralytics

ROOT = Path(__file__).resolve().parents[2]
SETS = ("inria/val100", "coco/person_val150")
KEYS = ("logits", "centers", "grad_boxmax", "grad_all")


def load_trainer(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("_ap_universal_patch", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def photos(ap: Any, per_set: int) -> Iterator[tuple[str, torch.Tensor, np.ndarray]]:
    """``per_set`` photos spread evenly over each practice set: (name, batch of one, person boxes)."""
    for name in SETS:
        items = ap.load_dataset(ROOT / name / "images", ROOT / name / "labels")
        for i in np.linspace(0, len(items) - 1, min(per_set, len(items))).round().astype(int):
            yield (
                f"{name}/{items[i]['name']}",
                ap.to_tensor(items[i]["img"], "cpu")[None],
                items[i]["boxes"],
            )


def measure(ap: Any, forward: Any, x: torch.Tensor, boxes: np.ndarray) -> dict[str, np.ndarray]:
    x = x.clone().requires_grad_(True)
    logits, centers = forward(x)
    boxmax = ap.boxmax_loss(ap.person_logits(logits), centers, [boxes])
    weights = np.random.default_rng(0).standard_normal(tuple(logits.shape), dtype=np.float32)
    every = (logits * torch.from_numpy(weights)).sum()
    grad_boxmax = torch.autograd.grad(boxmax, x, retain_graph=True)[0]
    grad_all = torch.autograd.grad(every, x)[0]
    values = (logits.detach(), centers, grad_boxmax, grad_all)
    return {k: v.numpy() for k, v in zip(KEYS, values, strict=True)}


def difference(key: str, a: np.ndarray, b: np.ndarray) -> float:
    if a.shape != b.shape:
        return float("inf")
    gap = float(np.abs(a - b).max())
    return gap / max(float(np.abs(b).max()), 1e-30) if key.startswith("grad") else gap


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("mode", choices=["compare", "reference"])
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--per-set", type=int, default=8)
    parser.add_argument(
        "--trainer", type=Path, default=Path("~/Adversarial_Patch/experiments/universal_patch.py")
    )
    parser.add_argument(
        "--reference", type=Path, help="compare with this saved file, not a live Handle"
    )
    parser.add_argument("--tol", type=float, default=0.0)
    parser.add_argument(
        "--out", type=Path, help="reference: the .npz to write; compare: a .json report"
    )
    args = parser.parse_args()
    ap = load_trainer(args.trainer.expanduser())
    weights = str(args.weights.expanduser().resolve())
    versions = {"torch": torch.__version__, "ultralytics": ultralytics.__version__}

    def old(x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        return handle(x), handle.centers()

    if args.mode == "reference":
        if args.out is None:
            parser.error("reference needs --out")
        handle = ap.Handle(weights, "cpu")
        saved = {
            f"{n}|{k}": v
            for n, x, b in photos(ap, args.per_set)
            for k, v in measure(ap, old, x, b).items()
        }
        np.savez(args.out, versions=json.dumps(versions), **saved)
        print(f"wrote {args.out}: {len(saved) // len(KEYS)} photos, {versions}")
        return 0

    from lab.plugins.core.models.yolo_adapter import YOLOModelAdapter

    adapter = YOLOModelAdapter(model=weights)

    def new(x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        scores = adapter.scores(x)
        return scores.logits, scores.centers

    stored = np.load(args.reference) if args.reference else None
    if stored is None:
        handle = ap.Handle(weights, "cpu")
    worst = dict.fromkeys(KEYS, 0.0)
    names, dead = [], []
    for name, x, boxes in photos(ap, args.per_set):
        ours = measure(ap, new, x, boxes)
        theirs = {k: stored[f"{name}|{k}"] for k in KEYS} if stored else measure(ap, old, x, boxes)
        worst = {k: max(worst[k], difference(k, ours[k], theirs[k])) for k in KEYS}
        names.append(name)
        if not np.abs(theirs["grad_boxmax"]).max() > 0:
            dead.append(name)  # nobody above the hinge: that gradient proves nothing for this photo
    ok = bool(names) and len(dead) < len(names) and all(v <= args.tol for v in worst.values())
    report = {
        "ok": ok,
        "photos": len(names),
        "photos_with_zero_boxmax_gradient": dead,
        "largest_difference": worst,
        "tol": args.tol,
        "weights": weights,
        "weights_sha256": hashlib.sha256(Path(weights).read_bytes()).hexdigest(),
        "versions": versions,
        "reference_versions": json.loads(str(stored["versions"])) if stored else versions,
    }
    print(json.dumps(report, indent=1))
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
