#!/usr/bin/env python3
"""Re-measure or copy a detector's BatchNorm running statistics, without any training.

Writes a copy of an ultralytics checkpoint that differs from the input only in each BatchNorm
layer's ``running_mean``, ``running_var`` and ``num_batches_tracked``. The weights, BatchNorm's
learned scale and shift, and every other checkpoint entry stay as they were. Two modes:

- ``--images DIR`` re-measures the statistics (PreciseBN, Wu & Johnson 2021): every image in DIR
  goes through the model once, in batches of ``--batch``, with only the BatchNorm layers in train
  mode. The images are taken in an order shuffled with ``--seed`` (from the sorted file names), so
  every batch mixes the folder's photos as training batches do; ``--seed -1`` keeps name order.
  Each layer's new statistics are the mean and variance of its inputs over every position of every
  image, so every image counts equally (batch results are combined exactly; the variance is stored
  with the n/(n-1) factor PyTorch uses). Images are prepared like ultralytics' loader without
  augmentation: the long side resized to ``--imgsz``, then letterboxed to a ``--imgsz`` square
  with grey (114) borders.
- ``--stats-from CKPT`` copies the statistics of another checkpoint with the same BatchNorm layers.

Usage::

    python scripts/analysis/bn_recalibrate.py --weights IN.pt --out OUT.pt \\
        (--images DIR | --stats-from REF.pt) [--imgsz 640] [--batch 64] [--seed 0] [--limit N] \\
        [--threads N]

Also writes ``OUT.json``: the mode, the inputs with their sha256, the images and batches used,
how far the statistics moved, versions and timing. Refuses to overwrite OUT.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import nn

DESCRIPTION = "Re-measure or copy a detector's BatchNorm running statistics (no training)."
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff")
STATS = ("running_mean", "running_var", "num_batches_tracked")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def checkpoint_key(ck: dict[str, Any]) -> str:
    """The entry ultralytics loads the model from: ``ema`` when present, else ``model``."""
    return "ema" if ck.get("ema") is not None else "model"


def load_checkpoint(path: Path) -> tuple[dict[str, Any], str, nn.Module]:
    ck = torch.load(path, map_location="cpu", weights_only=False)
    if not isinstance(ck, dict) or not isinstance(ck.get(checkpoint_key(ck)), nn.Module):
        raise ValueError(f"{path}: not an ultralytics checkpoint with a model inside")
    key = checkpoint_key(ck)
    return ck, key, ck[key].float().eval()


def bn_layers(model: nn.Module) -> list[tuple[str, nn.modules.batchnorm._BatchNorm]]:
    """Every BatchNorm layer that keeps running statistics, by module name."""
    return [
        (name, m)
        for name, m in model.named_modules()
        if isinstance(m, nn.modules.batchnorm._BatchNorm) and m.track_running_stats
    ]


def copy_stats(model: nn.Module, ref: nn.Module) -> int:
    """Copy ``running_mean`` / ``running_var`` from ``ref`` into ``model`` (same layers)."""
    ours, theirs = dict(bn_layers(model)), dict(bn_layers(ref))
    if not ours:
        raise ValueError("the model has no BatchNorm layers with running statistics")
    if set(ours) != set(theirs):
        raise ValueError(f"BatchNorm layers differ: {sorted(set(ours) ^ set(theirs))[:5]}")
    for name, m in ours.items():
        r = theirs[name]
        assert m.running_mean is not None and m.running_var is not None
        assert r.running_mean is not None and r.running_var is not None
        if m.running_mean.shape != r.running_mean.shape:
            shapes = f"{tuple(m.running_mean.shape)} vs {tuple(r.running_mean.shape)}"
            raise ValueError(f"{name}: {shapes}")
        m.running_mean.copy_(r.running_mean)
        m.running_var.copy_(r.running_var)
    return len(ours)


def list_images(folder: Path, limit: int = 0) -> list[Path]:
    """The images in ``folder``, sorted by name (the first ``limit`` when ``limit`` > 0)."""
    suffixes = IMAGE_SUFFIXES
    paths = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in suffixes)
    if not paths:
        raise ValueError(f"no images in {folder}")
    return paths[:limit] if limit > 0 else paths


def shuffled(paths: Sequence[Path], seed: int) -> list[Path]:
    """``paths`` in an order shuffled with ``seed`` (``seed`` < 0 keeps the order)."""
    out = list(paths)
    if seed >= 0:
        random.Random(seed).shuffle(out)
    return out


def prepare(path: Path, imgsz: int) -> np.ndarray:
    """One image as a CHW RGB uint8 array: the long side resized to ``imgsz`` (as ultralytics'
    ``load_image`` does), then letterboxed to an ``imgsz`` square by ultralytics' ``LetterBox``."""
    import cv2
    from ultralytics.data.augment import LetterBox
    from ultralytics.utils.patches import imread

    im = imread(str(path))
    if im is None:
        raise ValueError(f"cannot read {path}")
    if im.ndim == 2:
        im = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR)
    h0, w0 = im.shape[:2]
    r = imgsz / max(h0, w0)
    if r != 1:
        w, h = min(math.ceil(w0 * r), imgsz), min(math.ceil(h0 * r), imgsz)
        im = cv2.resize(im, (w, h), interpolation=cv2.INTER_LINEAR)
    im = LetterBox(new_shape=(imgsz, imgsz), auto=False, scaleup=False, center=True)(image=im)
    return np.ascontiguousarray(im[..., ::-1].transpose(2, 0, 1))


def batches(paths: Sequence[Path], imgsz: int, batch: int) -> Iterator[torch.Tensor]:
    for i in range(0, len(paths), batch):
        arr = np.stack([prepare(p, imgsz) for p in paths[i : i + batch]])
        yield torch.from_numpy(arr).float() / 255.0


class Pooled:
    """Per-channel mean and sum of squared deviations over every position of every batch seen,
    combined exactly batch by batch (Chan et al.), in float64."""

    def __init__(self) -> None:
        self.n = 0
        self.mean: torch.Tensor | None = None
        self.m2: torch.Tensor | None = None

    def add(self, x: torch.Tensor) -> None:
        dims = [d for d in range(x.ndim) if d != 1]
        nb = x.numel() // x.shape[1]
        mb = x.mean(dim=dims)
        centred = x - mb.view(1, -1, *[1] * (x.ndim - 2))
        m2b = (centred * centred).sum(dim=dims).double()
        mb = mb.double()
        if self.mean is None or self.m2 is None:
            self.n, self.mean, self.m2 = nb, mb, m2b
            return
        n = self.n + nb
        delta = mb - self.mean
        self.mean = self.mean + delta * (nb / n)
        self.m2 = self.m2 + m2b + delta * delta * (self.n * nb / n)
        self.n = n


def remeasure(model: nn.Module, data: Iterator[torch.Tensor]) -> dict[str, Any]:
    """Set every BatchNorm layer's running statistics to the pooled mean / variance of its inputs
    over ``data``. The rest of the model stays in eval mode. While the pass runs, the BatchNorm
    layers normalize each batch with its own statistics (as in training and in PreciseBN) and leave
    their running statistics alone; they get the new ones at the end."""
    layers = bn_layers(model)
    if not layers:
        raise ValueError("the model has no BatchNorm layers with running statistics")
    pooled = {name: Pooled() for name, _ in layers}
    momentum = {name: m.momentum for name, m in layers}

    def hook_for(name: str) -> Any:
        def hook(module: nn.Module, inputs: tuple[torch.Tensor, ...]) -> None:
            pooled[name].add(inputs[0].detach())

        return hook

    hooks = [m.register_forward_pre_hook(hook_for(name)) for name, m in layers]
    model.eval()
    for _, m in layers:
        m.train()
        m.momentum = 0.0  # running statistics stay put while the pass runs
    n_batches = n_images = 0
    try:
        with torch.no_grad():
            for x in data:
                model(x)
                n_batches += 1
                n_images += int(x.shape[0])
    finally:
        for h in hooks:
            h.remove()
        for name, m in layers:
            m.momentum = momentum[name]
            m.eval()
    unseen = [name for name, _ in layers if pooled[name].n == 0]
    if unseen:
        raise RuntimeError(f"{len(unseen)} BatchNorm layers got no input: {unseen[:5]}")
    if n_images < 2:
        raise ValueError("need at least 2 images")
    for name, m in layers:
        p = pooled[name]
        assert p.mean is not None and p.m2 is not None
        assert m.running_mean is not None and m.running_var is not None
        var = (p.m2 / (p.n - 1)).clamp_min(0)
        if not (torch.isfinite(p.mean).all() and torch.isfinite(var).all()):
            raise RuntimeError(f"{name}: non-finite statistics")
        m.running_mean.copy_(p.mean.to(m.running_mean.dtype))
        m.running_var.copy_(var.to(m.running_var.dtype))
        if m.num_batches_tracked is not None:
            m.num_batches_tracked.fill_(n_batches)
    return {"batches": n_batches, "images": n_images, "layers": len(layers)}


def stats_change(before: dict[str, torch.Tensor], model: nn.Module) -> dict[str, Any]:
    """Mean and max over layers of the relative L2 change of running_mean and running_var."""

    def rel(a: torch.Tensor, b: torch.Tensor) -> float:
        return float((a.double() - b.double()).norm() / b.double().norm().clamp_min(1e-12))

    out: dict[str, Any] = {}
    sd = model.state_dict()
    names = [n for n, _ in bn_layers(model)]
    for stat in ("running_mean", "running_var"):
        vals = [rel(sd[f"{n}.{stat}"], before[f"{n}.{stat}"]) for n in names]
        out[stat] = {
            "mean_relative_change": sum(vals) / len(vals),
            "max_relative_change": max(vals),
        }
    return out


def save_checkpoint(ck: dict[str, Any], key: str, model: nn.Module, out: Path) -> None:
    """Write ``ck`` with ``ck[key]`` replaced by ``model`` in half precision (as ultralytics
    saves its checkpoints), via a temporary file."""
    ck = dict(ck)
    ck[key] = model.half()
    tmp = out.with_name(out.name + ".tmp")
    torch.save(ck, tmp)
    os.replace(tmp, out)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=DESCRIPTION)
    ap.add_argument("--weights", type=Path, required=True, help="input checkpoint")
    ap.add_argument("--out", type=Path, required=True, help="output checkpoint (must not exist)")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--images", type=Path, help="re-measure on every image in this folder")
    mode.add_argument("--stats-from", type=Path, help="copy the statistics of this checkpoint")
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--seed", type=int, default=0, help="photo order seed (-1 = name order)")
    ap.add_argument("--limit", type=int, default=0, help="only the first N images (smoke runs)")
    ap.add_argument("--threads", type=int, default=0, help="torch CPU threads (0 = default)")
    args = ap.parse_args(argv)
    if args.out.exists():
        raise SystemExit(f"{args.out} exists: refusing to overwrite")
    if args.threads > 0:
        torch.set_num_threads(args.threads)
    t0 = time.time()
    ck, key, model = load_checkpoint(args.weights)
    before = {k: v.clone() for k, v in model.state_dict().items()}
    record: dict[str, Any] = {
        "weights": str(args.weights),
        "weights_sha256": sha256(args.weights),
        "checkpoint_key": key,
    }
    if args.stats_from is not None:
        _, _, ref = load_checkpoint(args.stats_from)
        record.update(
            mode="copy",
            stats_from=str(args.stats_from),
            stats_from_sha256=sha256(args.stats_from),
            layers=copy_stats(model, ref),
        )
    else:
        paths = list_images(args.images, args.limit)
        listing = "\n".join(f"{p.name} {sha256(p)}" for p in paths)
        record.update(
            mode="remeasure",
            images_dir=str(args.images),
            imgsz=args.imgsz,
            batch=args.batch,
            seed=args.seed,
            limit=args.limit,
            images_list_sha256=hashlib.sha256(listing.encode()).hexdigest(),
            first_image=paths[0].name,
            last_image=paths[-1].name,
        )
        order = shuffled(paths, args.seed)
        record["order_first_images"] = [p.name for p in order[:3]]
        record.update(remeasure(model, batches(order, args.imgsz, args.batch)))
    after = model.state_dict()
    changed = {k for k in before if not torch.equal(before[k], after[k])}
    allowed = {f"{n}.{s}" for n, _ in bn_layers(model) for s in STATS}
    if changed - allowed:
        others = sorted(changed - allowed)[:5]
        raise RuntimeError(f"entries besides BatchNorm statistics changed: {others}")
    record["stats_change"] = stats_change(before, model)
    save_checkpoint(ck, key, model, args.out)
    import ultralytics

    record.update(
        out=str(args.out),
        out_sha256=sha256(args.out),
        seconds=round(time.time() - t0, 1),
        threads=torch.get_num_threads(),
        versions={
            "python": sys.version.split()[0],
            "torch": torch.__version__,
            "ultralytics": ultralytics.__version__,
            "numpy": np.__version__,
        },
    )
    text = json.dumps(record, indent=1) + "\n"
    args.out.with_suffix(".json").write_text(text, encoding="utf-8")
    print(json.dumps({k: record[k] for k in ("mode", "out_sha256", "seconds")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
