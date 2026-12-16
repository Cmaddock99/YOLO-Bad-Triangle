#!/usr/bin/env python3
"""Blend two ultralytics checkpoints of the same architecture, weight by weight (WiSE-FT style).

Writes ``(1 - alpha) * A + alpha * B`` for every floating-point entry of the two models' state
dicts: conv and linear weights, BatchNorm's learned scale and shift, and BatchNorm's running
statistics (``running_mean`` / ``running_var``). Non-float entries (``num_batches_tracked``) are
taken from A. ``alpha`` 0 returns A's tensors and 1 returns B's, exactly. The blend is computed in
float64 and saved in half precision, as ultralytics saves its checkpoints; the checkpoint around
the model (training arguments and so on) is B's. Use ``bn_recalibrate.py --images`` afterwards
to re-measure the blend's running statistics instead of keeping the blended ones.

Wortsman et al. 2022 (WiSE-FT, arXiv 2109.01903) blend a fine-tuned model with the model it was
fine-tuned from; the two must share an architecture, and B should be fine-tuned from A.

Usage::

    python scripts/analysis/blend_weights.py --a A.pt --b B.pt --alpha 0.5 --out OUT.pt

Also writes ``OUT.json``: the inputs with their sha256, alpha, how many entries were blended, how
far the blend sits from A and from B (relative L2 over the blended entries), versions and timing.
Refuses to overwrite OUT, and refuses inputs whose state dicts differ in names, shapes or dtypes.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import torch
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bn_recalibrate import load_checkpoint, save_checkpoint, sha256

DESCRIPTION = "Blend two checkpoints of the same architecture weight by weight (WiSE-FT)."


def blend_state(a: nn.Module, b: nn.Module, alpha: float) -> dict[str, Any]:
    """Return the blended state dict of ``a`` and ``b`` (``a``'s entries, blended in place of float ones)."""
    if not 0.0 <= alpha <= 1.0:
        raise ValueError(f"alpha must be in [0, 1], got {alpha}")
    sa, sb = a.state_dict(), b.state_dict()
    if set(sa) != set(sb):
        raise ValueError(f"state dicts differ: {sorted(set(sa) ^ set(sb))[:5]}")
    out: dict[str, Any] = {}
    for k, ta in sa.items():
        tb = sb[k]
        if ta.shape != tb.shape or ta.dtype != tb.dtype:
            raise ValueError(f"{k}: {tuple(ta.shape)} {ta.dtype} vs {tuple(tb.shape)} {tb.dtype}")
        if ta.is_floating_point():
            if alpha == 0.0:
                out[k] = ta.clone()
            elif alpha == 1.0:
                out[k] = tb.clone()
            else:
                out[k] = ((1.0 - alpha) * ta.double() + alpha * tb.double()).to(ta.dtype)
        else:
            out[k] = ta.clone()
    return out


def distance(sd: dict[str, torch.Tensor], ref: dict[str, torch.Tensor]) -> float:
    """Relative L2 distance over every floating-point entry: ||sd - ref|| / ||ref||."""
    num = den = 0.0
    for k, t in sd.items():
        if t.is_floating_point():
            num += float((t.double() - ref[k].double()).pow(2).sum())
            den += float(ref[k].double().pow(2).sum())
    return (num / max(den, 1e-24)) ** 0.5


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=DESCRIPTION)
    ap.add_argument(
        "--a", type=Path, required=True, help="checkpoint A (alpha 0), e.g. the stock model"
    )
    ap.add_argument(
        "--b", type=Path, required=True, help="checkpoint B (alpha 1), e.g. its fine-tune"
    )
    ap.add_argument("--alpha", type=float, required=True, help="weight of B, in [0, 1]")
    ap.add_argument("--out", type=Path, required=True, help="output checkpoint (must not exist)")
    args = ap.parse_args(argv)
    if args.out.exists():
        raise SystemExit(f"{args.out} exists: refusing to overwrite")
    t0 = time.time()
    _, _, ma = load_checkpoint(args.a)
    ck_b, key_b, mb = load_checkpoint(args.b)
    sa = {k: v.clone() for k, v in ma.state_dict().items()}
    sb = {k: v.clone() for k, v in mb.state_dict().items()}
    blended = blend_state(ma, mb, args.alpha)
    mb.load_state_dict(blended)
    n_float = sum(1 for t in blended.values() if t.is_floating_point())
    record: dict[str, Any] = {
        "a": str(args.a),
        "a_sha256": sha256(args.a),
        "b": str(args.b),
        "b_sha256": sha256(args.b),
        "alpha": args.alpha,
        "checkpoint_key": key_b,
        "entries": len(blended),
        "float_entries_blended": n_float,
        "distance_from_a": distance(blended, sa),
        "distance_from_b": distance(blended, sb),
    }
    save_checkpoint(ck_b, key_b, mb, args.out)
    import numpy as np
    import ultralytics

    record.update(
        out=str(args.out),
        out_sha256=sha256(args.out),
        seconds=round(time.time() - t0, 1),
        versions={
            "python": sys.version.split()[0],
            "torch": torch.__version__,
            "ultralytics": ultralytics.__version__,
            "numpy": np.__version__,
        },
    )
    args.out.with_suffix(".json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: record[k] for k in ("alpha", "out_sha256", "seconds")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
