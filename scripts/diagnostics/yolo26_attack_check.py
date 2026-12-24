"""Do the lab's per-image attacks work on YOLO26? (design step 6, 2026-12-22)

Each attack runs on a few practice photos on an end-to-end model (YOLO26n) and on YOLOv8n, where the
old loss is known to work. For every photo it compares the top person score (what the stock detector
reports) before the attack, after random noise of the same size, and after the attack. An attack that
doesn't beat the noise is not attacking this model. It measures; it gives no verdict on robustness.

    PYTHONPATH=src python scripts/diagnostics/yolo26_attack_check.py --photos coco/person_val150/images

The slow attacks run with short settings (see ATTACKS) and on half the photos. About 1 minute on the
NUC, four processes at once. A few small photos are enough to see an attack that does nothing, not to
rank two that work: for FGSM use ``--only fgsm --side 640 --count 24`` (one step moves little).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[2]
MODELS = ("yolo26n.pt", "yolov8n.pt")
# name -> (plugin, settings, largest change per pixel for the noise control, slow)
ATTACKS: dict[str, tuple[str, dict, float, bool]] = {
    "fgsm legacy": ("fgsm", {}, 0.01, False),
    "fgsm scores": ("fgsm", {"gradient_path": "scores"}, 0.01, False),
    "pgd legacy": ("pgd", {}, 0.016, False),
    "pgd scores": ("pgd", {"gradient_path": "scores"}, 0.016, False),
    "eot legacy": ("eot_pgd", {"steps": 10, "eot_samples": 2}, 0.016, True),
    "eot scores": (
        "eot_pgd",
        {"steps": 10, "eot_samples": 2, "gradient_path": "scores"},
        0.016,
        True,
    ),
    "deepfool": ("deepfool", {"steps": 15}, 0.05, True),
    "cw": ("cw", {"max_iter": 25}, 0.0, True),
    "square": ("square", {"n_queries": 150}, 0.05, True),
}


def photo(path: Path, side: int) -> np.ndarray:
    image = cv2.imread(str(path))
    assert image is not None, path
    scale = side / max(image.shape[:2])
    h, w = (max(32, round(n * scale / 32) * 32) for n in image.shape[:2])
    return cv2.resize(image, (w, h), interpolation=cv2.INTER_AREA)


def top_person(model, image: np.ndarray) -> float:
    x = torch.from_numpy(image[:, :, ::-1].copy()).permute(2, 0, 1)[None].float() / 255
    with torch.no_grad():
        return float(torch.sigmoid(model.scores(x).logits[:, 0]).max())


def measure(args: argparse.Namespace) -> list[dict]:
    from lab.attacks.framework_registry import build_attack_plugin
    from lab.plugins.core.models.yolo_adapter import YOLOModelAdapter

    torch.set_num_threads(1)
    model = YOLOModelAdapter(model=str(ROOT / args.model))
    model.load()
    names = sorted(p for p in args.photos.iterdir() if p.suffix.lower() in {".jpg", ".png"})
    # photos where the model is sure of a person: a score near 0 has nowhere to fall
    images = []
    for path in names:
        image = photo(path, args.side)
        if top_person(model, image) >= 0.5:
            images.append(image)
        if len(images) == args.count:
            break
    rows = []
    for name, (plugin, settings, eps, slow) in ATTACKS.items():
        if slow != args.slow or not name.startswith(args.only or ""):
            continue
        use = images[: max(1, len(images) // 2)] if slow else images
        attack = build_attack_plugin(plugin, **settings)
        rng = np.random.default_rng(0)
        clean, noise, after, moved = [], [], [], []
        for i, image in enumerate(use):
            hit, _ = attack.apply(image, model=model, seed=i)
            change = hit.astype(float) - image.astype(float)
            # no size limit (CW): the noise gets the attack's own mean square change
            size = eps * 255 if eps else float(np.sqrt((change**2).mean()))
            signs = rng.choice([-1.0, 1.0], image.shape)
            noisy = np.rint(image + size * signs).clip(0, 255).astype(np.uint8)
            clean.append(top_person(model, image))
            noise.append(top_person(model, noisy))
            after.append(top_person(model, hit))
            moved.append(float(np.abs(change).max()))
        rows.append(
            {
                "model": args.model,
                "attack": name,
                "settings": settings,
                "photos": len(use),
                "clean": float(np.mean(clean)),
                "noise": float(np.mean(noise)),
                "attacked": float(np.mean(after)),
                "lower_than_noise": int(np.sum(np.array(after) < np.array(noise))),
                "max_change": max(moved),
            }
        )
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--photos", type=Path, required=True, help="folder of practice photos")
    ap.add_argument("--count", type=int, default=4)
    ap.add_argument("--side", type=int, default=320, help="longest side; 640 is the lab's size")
    ap.add_argument("--only", help="only the attacks whose name starts with this, e.g. fgsm")
    ap.add_argument("--json", type=Path, help="also write the rows here")
    ap.add_argument("--model", help=argparse.SUPPRESS)  # set for the child processes
    ap.add_argument("--slow", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.model:
        print("ROWS " + json.dumps(measure(args)))
        return 0
    base = [sys.executable, __file__, "--photos", str(args.photos)]
    base += ["--count", str(args.count), "--side", str(args.side), "--only", args.only or ""]
    env = {**os.environ, "OMP_NUM_THREADS": "1"}
    kids = [
        subprocess.Popen([*base, "--model", m, *slow], env=env, stdout=subprocess.PIPE, text=True)
        for m in MODELS
        for slow in ([], ["--slow"])
    ]
    rows = []
    for kid in kids:
        out = kid.communicate()[0]
        if kid.returncode:
            raise SystemExit(f"a child process failed ({kid.returncode})")
        rows += json.loads(next(x for x in out.splitlines() if x.startswith("ROWS "))[5:])
    print(f"top person score, mean over the photos ({args.photos}, longest side {args.side})")
    print(
        f"{'model':11} {'attack':12} {'clean':>6} {'noise':>6} {'attacked':>8}  below noise  max change/255"
    )
    for r in rows:
        print(
            f"{r['model'][:-3]:11} {r['attack']:12} {r['clean']:6.3f} {r['noise']:6.3f} "
            f"{r['attacked']:8.3f}  {r['lower_than_noise']}/{r['photos']} photos   {r['max_change']:.0f}"
        )
    if args.json:
        args.json.write_text(json.dumps(rows, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
