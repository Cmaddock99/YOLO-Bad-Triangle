#!/usr/bin/env python3
"""Does the fast bootstrap repeat the lab's saved intervals? Re-reads each ``bootstrap.json`` with its
``cache/*.npz`` (nothing is scored) and compares every run's and difference's 95% interval.

    PYTHONPATH=src .venv/bin/python scripts/diagnostics/fast_bootstrap_parity.py DIR [DIR ...]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

import numpy as np

from lab.eval.fast_bootstrap import PackedRun, paired_draws

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("dirs", nargs="+", type=Path)
    parser.add_argument("--tol", type=float, default=1e-6)
    parser.add_argument("--tie-tol", type=float, default=1e-4)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location("_bap", ROOT / "scripts/analysis/bootstrap_ap.py")
    assert spec and spec.loader
    bap = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bap
    spec.loader.exec_module(bap)
    ok = True
    for folder in args.dirs:
        saved = json.loads((folder / "bootstrap.json").read_text())
        stats = {}
        for name in saved["runs"]:
            with np.load(folder / "cache" / f"{name}.npz", allow_pickle=False) as data:
                stats[name] = bap.unpack(data)[0]
        start = time.time()
        packed = {k: PackedRun(v) for k, v in bap.align(stats).items()}
        draws = paired_draws(packed, saved["n"], saved["seed"])
        # a hit and a miss with one confidence have no fixed order, so those runs get --tie-tol
        ties = {k for k, run in packed.items() if run.mixed_ties()}
        gaps: dict[bool, list[float]] = {False: [0.0], True: [0.0]}
        for name, run in saved["runs"].items():
            gaps[name in ties] += [
                abs(packed[name].ap50() - run["recomputed_mAP50"]),
                *np.abs(np.subtract(bap.interval(draws[name]), run["ci95"])).tolist(),
            ]
        for d in saved["diffs"]:
            values = draws[d["a"]] - draws[d["b"]] - d["offset"]
            gaps[bool(ties & {d["a"], d["b"]})] += np.abs(
                np.subtract(bap.interval(values), d["ci95"])
            ).tolist()
        plain, tied = max(gaps[False]), max(gaps[True])
        ok &= plain <= args.tol and tied <= args.tie_tol
        print(
            f"{folder}: {len(packed)} runs ({len(ties)} with a tie), {len(saved['diffs'])} diffs, "
            f"{time.time() - start:.0f}s, largest gap {plain:.1e}, with a tie {tied:.1e}",
            flush=True,
        )
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
