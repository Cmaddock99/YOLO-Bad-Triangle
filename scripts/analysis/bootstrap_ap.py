"""Paired bootstrap confidence intervals for the person AP50 of finished run-one runs.

For every ``--run NAME=RUN_DIR`` (a finished run directory with ``metrics.json``,
``resolved_config.yaml``, ``val_attacked_dataset.yaml`` and its saved ``images/``), the run's own
validation is repeated: ultralytics ``val`` with the run's model and ``validation.params``, on the
images the run saved, while every image's matches are recorded. The recomputed mAP50 must equal
the run's ``metrics.json`` (``--tolerance``), so the intervals describe the official number. No
attack or defense is re-run: this re-counts an existing result, it does not score anything new.

Images are then resampled with replacement (``--n`` draws, ``--seed``). Every run in one call gets
the same draws, so ``--diff A:B[:OFFSET]`` (AP50 of A minus AP50 of B minus OFFSET) is paired:
same photos and people, different patch or defense. Pass the runs of one dataset per call; images
are matched by file name. The intervals are percentile intervals over the draws.

``--model NAME=WEIGHTS`` scores run NAME's saved images with other weights instead of the run's own
model (e.g. a hardened detector on photos the original model was attacked with), with the run's
validation settings. Such a run has no official number to match, so its recomputed AP50 is
reported; pair it with the same run dir under the original model to compare models on the same
photos.

Writes bootstrap.json and bootstrap.md to ``--out`` and caches each run's per-image matches in
``--out``/cache/NAME.npz (reused while the run's metrics.json, and any override weights, are
unchanged).

    PYTHONPATH=src .venv/bin/python scripts/analysis/bootstrap_ap.py --out OUT \\
        --run new_def=RUNS/adaptive_A/test/inria288/patch__sac_ft_n0 \\
        --run new_none=RUNS/adaptive_A/test/inria288/patch__none \\
        --diff new_def:new_none
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import yaml

KEYS = ("tp", "conf", "pred_cls", "target_cls")
Image = dict[str, np.ndarray]
Score = Callable[[Sequence[Image]], float]


def parse_run(text: str) -> tuple[str, Path]:
    name, sep, path = text.partition("=")
    if not sep or not name or not path:
        raise argparse.ArgumentTypeError(f"expected NAME=RUN_DIR, got {text!r}")
    return name, Path(path)


def parse_model(text: str) -> tuple[str, Path]:
    name, sep, path = text.partition("=")
    if not sep or not name or not path:
        raise argparse.ArgumentTypeError(f"expected NAME=WEIGHTS, got {text!r}")
    return name, Path(path)


def parse_diff(text: str) -> tuple[str, str, float]:
    parts = text.split(":")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise argparse.ArgumentTypeError(f"expected A:B or A:B:OFFSET, got {text!r}")
    try:
        offset = float(parts[2]) if len(parts) == 3 else 0.0
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"OFFSET must be a number, got {parts[2]!r}") from exc
    return parts[0], parts[1], offset


def ap50_recall(images: Sequence[Image]) -> tuple[float, float]:
    """mAP50 and mean recall exactly as ultralytics' DetMetrics reports them (box.map50, box.mr)."""
    from ultralytics.utils.metrics import ap_per_class

    arrays = {k: np.concatenate([im[k] for im in images], 0) for k in KEYS}
    if arrays["target_cls"].size == 0:
        return float("nan"), float("nan")
    out = ap_per_class(arrays["tp"], arrays["conf"], arrays["pred_cls"], arrays["target_cls"])
    recall, ap = out[3], out[5]
    if len(ap) == 0:
        return 0.0, 0.0
    return float(ap[:, 0].mean()), float(recall.mean())


def ap50(images: Sequence[Image]) -> float:
    return ap50_recall(images)[0]


def align(stats: dict[str, dict[str, Image]]) -> dict[str, list[Image]]:
    """Put every run's images in one shared order (by file name); the runs must share images."""
    names = list(stats)
    keys = sorted(stats[names[0]])
    for name in names[1:]:
        if sorted(stats[name]) != keys:
            raise ValueError(f"run {name!r} has different images than run {names[0]!r}")
    return {name: [stats[name][k] for k in keys] for name in names}


def paired_bootstrap(
    runs: dict[str, list[Image]], n: int, seed: int, score: Score = ap50
) -> dict[str, np.ndarray]:
    """Score every run on the same n resamples (with replacement) of the shared images."""
    sizes = {len(images) for images in runs.values()}
    if len(sizes) != 1:
        raise ValueError(f"runs must cover the same images, got sizes {sorted(sizes)}")
    m = sizes.pop()
    rng = np.random.default_rng(seed)
    draws = {name: np.empty(n) for name in runs}
    for b in range(n):
        idx = rng.integers(0, m, size=m)
        for name, images in runs.items():
            draws[name][b] = score([images[i] for i in idx])
    return draws


def interval(values: np.ndarray, level: float = 0.95) -> tuple[float, float]:
    lo, hi = np.percentile(values, [50 * (1 - level), 50 * (1 + level)])
    return float(lo), float(hi)


def pack(path: Path, stats: dict[str, Image], order: Sequence[str], **meta: Any) -> None:
    """Save per-image matches (variable lengths) as flat arrays plus per-image counts."""
    stems = list(order)
    arrays: dict[str, Any] = {"stems": np.array(stems)}
    for k in KEYS:
        parts = [stats[s][k] for s in stems]
        arrays[k] = np.concatenate(parts, 0)
        arrays[f"{k}_n"] = np.array([len(p) for p in parts], dtype=np.int64)
    for key, value in meta.items():
        arrays[key] = np.array(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, **arrays)


def unpack(data: Any) -> tuple[dict[str, Image], list[str]]:
    stems = [str(s) for s in data["stems"]]
    out: dict[str, Image] = {s: {} for s in stems}
    for k in KEYS:
        splits = np.cumsum(data[f"{k}_n"])[:-1]
        for stem, part in zip(stems, np.split(data[k], splits), strict=True):
            out[stem][k] = part
    return out, stems


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_validation(
    run_dir: Path, save_dir: Path, model: Path | None = None
) -> tuple[dict[str, Image], list[str]]:
    """Repeat the run's validation (with ``model`` instead of the run's own weights when given);
    return per-image matches by image stem, in ultralytics' order.

    ultralytics writes its (plot-free) output folder to ``save_dir``.
    """
    from ultralytics import YOLO
    from ultralytics.models.yolo.detect.val import DetectionValidator
    from ultralytics.utils.metrics import DetMetrics

    cfg = yaml.safe_load((run_dir / "resolved_config.yaml").read_text(encoding="utf-8"))
    model_path = str(model) if model is not None else str(cfg["model"]["params"]["model"])
    params = dict((cfg.get("validation") or {}).get("params") or {})
    records: list[Image] = []
    files: list[str] = []
    update_stats = DetMetrics.update_stats
    update_metrics = DetectionValidator.update_metrics

    def recording_update_stats(self: Any, stat: dict[str, Any]) -> None:
        records.append({k: np.array(stat[k], copy=True) for k in KEYS})
        update_stats(self, stat)

    def recording_update_metrics(self: Any, preds: Any, batch: dict[str, Any]) -> None:
        files.extend(str(f) for f in batch["im_file"][: len(preds)])
        update_metrics(self, preds, batch)

    DetMetrics.update_stats = recording_update_stats  # type: ignore[method-assign]
    DetectionValidator.update_metrics = recording_update_metrics  # type: ignore[method-assign]
    try:
        YOLO(model_path).val(
            data=str(run_dir / "val_attacked_dataset.yaml"),
            plots=False,
            verbose=False,
            project=str(save_dir.parent.resolve()),
            name=save_dir.name,
            exist_ok=True,
            **params,
        )
    finally:
        DetMetrics.update_stats = update_stats  # type: ignore[method-assign]
        DetectionValidator.update_metrics = update_metrics  # type: ignore[method-assign]
    if len(records) != len(files):
        raise RuntimeError(f"{run_dir}: {len(records)} image records for {len(files)} files")
    stems = [Path(f).stem for f in files]
    if len(set(stems)) != len(stems):
        raise RuntimeError(f"{run_dir}: duplicate image names")
    return dict(zip(stems, records, strict=True)), stems


def load_or_validate(
    name: str, run_dir: Path, out: Path, model: Path | None = None
) -> tuple[dict[str, Image], list[str], bool]:
    """Per-image matches for one run, from the cache when the run's metrics.json (and the override
    weights, if any) are unchanged."""
    cache = out / "cache" / f"{name}.npz"
    key = sha256(run_dir / "metrics.json")
    model_key = sha256(model) if model is not None else ""
    if cache.is_file():
        with np.load(cache, allow_pickle=False) as data:
            same_run = str(data["run_dir"]) == str(run_dir.resolve())
            cached_model = str(data["model_sha256"]) if "model_sha256" in data.files else ""
            if same_run and cached_model == model_key and str(data["metrics_sha256"]) == key:
                stats, order = unpack(data)
                return stats, order, True
    if model is None:
        stats, order = run_validation(run_dir, out / "val" / name)
    else:
        stats, order = run_validation(run_dir, out / "val" / name, model=model)
    pack(
        cache,
        stats,
        order,
        metrics_sha256=key,
        run_dir=str(run_dir.resolve()),
        model_sha256=model_key,
    )
    return stats, order, False


def versions() -> dict[str, Any]:
    import torch
    import ultralytics

    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=False
        ).stdout.strip()
    except OSError:
        commit = ""
    return {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "torch": torch.__version__,
        "ultralytics": ultralytics.__version__,
        "ybt_commit": commit or None,
    }


def points(x: float) -> str:
    return f"{100 * x:+.1f}"


def write_report(out: Path, result: dict[str, Any]) -> None:
    lines = [
        "# Paired bootstrap of person AP50",
        "",
        f"{result['n']} resamples of the {result['images']} images (seed {result['seed']}), "
        "the same draws for every run. Percentile 95% intervals.",
        "",
        "| Run | AP50 | 95% interval | recall | run dir |",
        "|---|---|---|---|---|",
    ]
    for name, r in result["runs"].items():
        lo, hi = r["ci95"]
        lines.append(
            f"| {name} | {r['mAP50']:.4f} | {lo:.4f} to {hi:.4f} | {r['recall']:.4f} | "
            f"`{r['run_dir']}` |"
        )
    overrides = {n: r for n, r in result["runs"].items() if r.get("model_override")}
    if overrides:
        lines += [
            "",
            "Scored with other weights than the run's own (recomputed AP50, no official number):",
            "",
        ]
        for name, r in overrides.items():
            lines.append(f"- {name}: `{r['model_override']}` (sha256 {r['model_sha256'][:16]})")
    if result["diffs"]:
        lines += [
            "",
            "Differences in points (AP50 x 100): A minus B minus offset.",
            "",
            "| A | B | offset | estimate | 95% interval | share of draws <= 0 |",
            "|---|---|---|---|---|---|",
        ]
        for d in result["diffs"]:
            lo, hi = d["ci95"]
            lines.append(
                f"| {d['a']} | {d['b']} | {100 * d['offset']:.1f} | {points(d['estimate'])} | "
                f"{points(lo)} to {points(hi)} | {d['share_le_0']:.3f} |"
            )
    (out / "bootstrap.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0] if __doc__ else None,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--run", type=parse_run, action="append", required=True, help="NAME=RUN_DIR")
    ap.add_argument("--diff", type=parse_diff, action="append", default=[], help="A:B[:OFFSET]")
    ap.add_argument(
        "--model",
        type=parse_model,
        action="append",
        default=[],
        help="NAME=WEIGHTS: score run NAME's saved images with these weights",
    )
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--n", type=int, default=2000, help="bootstrap resamples")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--tolerance", type=float, default=1e-6, help="max |recomputed - official|")
    ap.add_argument(
        "--fast",
        action="store_true",
        help="same draws and numbers, sorted once per run (lab.eval.fast_bootstrap; needs PYTHONPATH=src)",
    )
    args = ap.parse_args(argv)

    names = [name for name, _ in args.run]
    if len(set(names)) != len(names):
        ap.error("run names must be unique")
    for a, b, _ in args.diff:
        for name in (a, b):
            if name not in names:
                ap.error(f"--diff uses unknown run {name!r}")
    models = dict(args.model)
    if len(models) != len(args.model):
        ap.error("--model names must be unique")
    for name, weights in models.items():
        if name not in names:
            ap.error(f"--model names unknown run {name!r}")
        if not weights.is_file():
            ap.error(f"--model {name}: no such file {weights}")
    args.out.mkdir(parents=True, exist_ok=True)

    stats: dict[str, dict[str, Image]] = {}
    runs: dict[str, dict[str, Any]] = {}
    for name, run_dir in args.run:
        model = models.get(name)
        per_image, order, cached = load_or_validate(name, run_dir, args.out, model)
        full_ap, full_recall = ap50_recall([per_image[s] for s in order])
        if model is None:
            official = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
            official = official["validation"]
            if abs(full_ap - float(official["mAP50"])) > args.tolerance:
                raise SystemExit(
                    f"{name}: recomputed mAP50 {full_ap:.6f} != official "
                    f"{float(official['mAP50']):.6f} ({run_dir}); not bootstrapping a number that "
                    "doesn't reproduce"
                )
            reported_ap, reported_recall = float(official["mAP50"]), float(official["recall"])
        else:
            reported_ap, reported_recall = full_ap, full_recall
        stats[name] = per_image
        runs[name] = {
            "run_dir": str(run_dir),
            "mAP50": reported_ap,
            "recomputed_mAP50": full_ap,
            "recall": reported_recall,
            "recomputed_recall": full_recall,
            "images": len(per_image),
            "from_cache": cached,
            "model_override": str(model) if model is not None else None,
            "model_sha256": sha256(model) if model is not None else None,
        }

    aligned = align(stats)
    if args.fast:
        from lab.eval.fast_bootstrap import PackedRun, paired_draws

        packed = {name: PackedRun(images) for name, images in aligned.items()}
        draws = paired_draws(packed, args.n, args.seed)
    else:
        draws = paired_bootstrap(aligned, args.n, args.seed)
    for name, values in draws.items():
        runs[name]["ci95"] = interval(values)
        runs[name]["se"] = float(values.std(ddof=1))
    diffs = []
    for a, b, offset in args.diff:
        values = draws[a] - draws[b] - offset
        diffs.append(
            {
                "a": a,
                "b": b,
                "offset": offset,
                "estimate": runs[a]["mAP50"] - runs[b]["mAP50"] - offset,
                "ci95": interval(values),
                "se": float(values.std(ddof=1)),
                "share_le_0": float(np.mean(values <= 0)),
            }
        )
    result = {
        "n": args.n,
        "seed": args.seed,
        "images": len(next(iter(aligned.values()))),
        "method": "paired percentile bootstrap over images; AP50 via "
        + ("lab.eval.fast_bootstrap" if args.fast else "ultralytics ap_per_class"),
        "versions": versions(),
        "runs": runs,
        "diffs": diffs,
    }
    (args.out / "bootstrap.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    write_report(args.out, result)
    print((args.out / "bootstrap.md").read_text(encoding="utf-8"), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
