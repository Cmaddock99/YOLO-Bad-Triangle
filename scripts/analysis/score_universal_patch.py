"""Score universal patch(es) with YBT: target model on both test sets, pixel-shuffled controls,
transfer models on INRIA, patch-only fake people, plus previously-run controls for the table.

Generalised from outputs/defense_research/universal_v26n/score_universal.py (round 1, 2026-11-23)
and its round-3 copy. Protocol (same as scripts/sweeps/apde_transfer_sweep.py): pretrained_patch on
every clean-detected person's torso (all_persons_torso, person_scale 0.25, clean_detect_conf 0.25),
no defense, scored against ground truth. Finished runs are skipped, so it is safe to re-run.

    python scripts/analysis/score_universal_patch.py --out outputs/defense_research/universal_v26n/r4 \
        --patch r4_best=path/to/patch_best.png [--patch r4_last=...] [--reuse KEY=RUN_DIR ...]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image

YBT = Path(__file__).resolve().parents[2]
PY = str(YBT / ".venv/bin/python")
ENV = dict(os.environ, PYTHONPATH="src")
GREY = YBT / "outputs/defense_research/occlusion_sweep/control_patches/grey.png"
DATASETS = {
    "inria288": ("inria/test288/images", "configs/inria_test288.yaml", "inria/test288/labels", 288),
    "person282": (
        "coco/person282/images",
        "configs/coco_person282.yaml",
        "coco/person282/labels",
        282,
    ),
}
D = YBT / "outputs/defense_research"
DEFAULT_REUSE = {  # controls already run with identical settings
    "yolo26n/inria288/ctrl_grey": D / "apde_transfer_v26n/inria288/ctrl_grey",
    "yolo26n/inria288/ctrl_noise": D / "apde_transfer_v26n/inria288/ctrl_noise",
    "yolo26n/person282/ctrl_grey": D / "apde_transfer_v26n/person282/ctrl_grey",
    "yolo26n/person282/ctrl_noise": D / "apde_transfer_v26n/person282/ctrl_noise",
    "yolo26n/inria288/clean": D / "baseline_v26n/clean_v26n_inria288",
    "yolo26n/person282/clean": D / "baseline_v26n/clean_v26n_person282",
    "yolo26n/inria288/tcega_yolov5": D / "apde_transfer_v26n/inria288/apde_TCEGA_yolov5",
    "yolo26n/person282/tcega_yolov5": D / "apde_transfer_v26n/person282/apde_TCEGA_yolov5",
    "yolov8n/inria288/ctrl_grey": D / "apde_transfer/inria288/ctrl_grey",
    "yolov8n/inria288/clean": D / "baseline_v8n/clean_v8n_inria288",
    "yolov8n/inria288/tcega_yolov5": D / "apde_transfer/inria288/apde_TCEGA_yolov5",
    "yolo11n/inria288/ctrl_grey": D / "universal_v26n/yolo11n/inria288/ctrl_grey",
}
OUT = YBT / "outputs/defense_research/universal_patch_scores"  # set by main()
EXTRA_SET: list[str] = []  # set by main() from --set


def kv(text: str) -> tuple[str, Path]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"expected NAME=PATH, got {text!r}")
    k, v = text.split("=", 1)
    return k, Path(v).expanduser()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Score universal patches with YBT (see module docstring)."
    )
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument(
        "--patch", action="append", type=kv, required=True, help="NAME=PNG (repeatable)"
    )
    ap.add_argument(
        "--model", default="yolo26n.pt", help="target model (both test sets + shuffled controls)"
    )
    ap.add_argument(
        "--transfer-model",
        action="append",
        default=None,
        help="scored on INRIA only (repeatable; default yolov8n.pt, yolo11n.pt)",
    )
    ap.add_argument(
        "--reuse", action="append", type=kv, default=[], help="extra KEY=RUN_DIR rows for the table"
    )
    ap.add_argument("--no-default-reuse", action="store_true")
    ap.add_argument("--no-shuffled", action="store_true")
    ap.add_argument("--no-fp", action="store_true", help="skip the patch-only fake-person check")
    ap.add_argument(
        "--with-controls",
        action="store_true",
        help="also run grey-square and clean baselines for the target model (use for a new model)",
    )
    ap.add_argument("--no-transfer", action="store_true", help="skip the transfer models")
    ap.add_argument(
        "--set",
        dest="extra_set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra run_unified --set override for every run, e.g. validation.params.batch=4 "
        "(yolo26m needs this on the 15 GB NUC)",
    )
    return ap.parse_args(argv)


def shuffled(src: Path, name: str) -> Path:
    out = OUT / "patches" / f"{name}.png"
    if not out.exists():
        arr = np.asarray(Image.open(src).convert("RGB"))
        flat = arr.reshape(-1, 3).copy()
        np.random.default_rng(0).shuffle(flat)
        Image.fromarray(flat.reshape(arr.shape)).save(out)
    return out


def run(model: str, ds: str, name: str, patch: Path | None) -> dict | None:
    """patch=None runs the clean (no attack) baseline under the same settings."""
    src, yaml, labels, n = DATASETS[ds]
    tag = Path(model).stem
    root = OUT / tag / ds
    run_dir = root / name
    if not (run_dir / "metrics.json").exists():
        print(f"== {tag}/{ds}/{name}", flush=True)
        if patch is None:
            attack = {"attack.name": "none"}
        else:
            attack = {
                "attack.name": "pretrained_patch",
                "attack.params.artifact_path": patch,
                "attack.params.clean_detect_conf": 0.25,
                "attack.params.person_scale": 0.25,
                "attack.params.placement_mode": "all_persons_torso",
            }
        sets = {
            "model.params.model": model,
            **attack,
            "defense.name": "none",
            "data.source_dir": src,
            "validation.dataset": yaml,
            "runner.max_images": n,
            "runner.output_root": root,
            "runner.run_name": name,
        }
        cmd = [PY, "scripts/run_unified.py", "run-one", "--profile", "defense_research_v1"]
        for k, v in sets.items():
            cmd += ["--set", f"{k}={v}"]
        for kv_text in EXTRA_SET:
            cmd += ["--set", kv_text]
        subprocess.run(cmd, cwd=YBT, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        if not (run_dir / "metrics.json").exists():
            print("   FAILED", flush=True)
            return None
    if not (run_dir / "size_bins.json").exists():
        subprocess.run(
            [
                PY,
                "scripts/size_binned_eval.py",
                "--images",
                str(run_dir / "images"),
                "--labels",
                labels,
                "--out",
                str(run_dir / "size_bins.json"),
                "--model",
                model,
            ],
            cwd=YBT,
            env=ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
    return row(run_dir, f"{tag}/{ds}/{name}")


def row(run_dir: Path, key: str) -> dict:
    v = json.loads((run_dir / "metrics.json").read_text())["validation"]
    r = {
        "key": key,
        "mAP50": round(v["mAP50"], 4),
        "recall": round(v.get("recall") or 0, 4),
        "precision": round(v.get("precision") or 0, 4),
    }
    bp = run_dir / "size_bins.json"
    if bp.exists():
        r["bins"] = {k: b.get("AP50") for k, b in json.loads(bp.read_text())["bins"].items()}
    return r


def main(argv: list[str] | None = None) -> None:
    global OUT, EXTRA_SET
    args = parse_args(argv)
    EXTRA_SET = list(args.extra_set)
    OUT = args.out.resolve()
    (OUT / "patches").mkdir(parents=True, exist_ok=True)
    patches = dict(args.patch)
    for name, p in patches.items():
        if not p.exists():
            raise SystemExit(f"--patch {name}: {p} does not exist")
    rows = []
    shuf = (
        {}
        if args.no_shuffled
        else {f"shuf_{k}": shuffled(p, f"shuf_{k}") for k, p in patches.items()}
    )
    for ds in DATASETS:
        for name, p in {**patches, **shuf}.items():
            rows.append(run(args.model, ds, name, p))
    if args.with_controls:
        for ds in DATASETS:
            rows.append(run(args.model, ds, "ctrl_grey", GREY))
            rows.append(run(args.model, ds, "clean", None))
    for tm in [] if args.no_transfer else (args.transfer_model or ["yolov8n.pt", "yolo11n.pt"]):
        for name, p in patches.items():
            rows.append(run(tm, "inria288", name, p))
    reuse = {} if args.no_default_reuse else dict(DEFAULT_REUSE)
    reuse.update(dict(args.reuse))
    for key, rd in reuse.items():
        if (rd / "metrics.json").exists():
            rows.append(row(rd, key))
    pof = OUT / "patch_only_fp.json"
    if not args.no_fp and not pof.exists():
        print("== patch_only_fp", flush=True)
        cmd = [PY, "scripts/patch_only_fp.py", "--out", str(pof), "--model", args.model]
        for p in patches.values():
            cmd += ["--patch", str(p)]
        subprocess.run(cmd, cwd=YBT, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        if not pof.exists():
            print("   FAILED", flush=True)
    (OUT / "results.json").write_text(json.dumps([r for r in rows if r], indent=1))
    for r in rows:
        if r:
            print(r["key"], r["mAP50"], r["recall"], flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
