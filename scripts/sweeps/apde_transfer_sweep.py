"""APDE transfer sweep (2026-11-21; --model added 2026-11-22): do published person patches hurt a YOLO
model beyond occlusion? Default victim yolov8n.pt (the original sweep); `--model yolo26n.pt` writes to
outputs/defense_research/apde_transfer_v26n and expects clean baselines in baseline_v26n/.

Step 2 of `docs/research/next_steps_2026-11-21.md` (Adversarial_Patch repo). For each test set
(inria/test288 first, then coco/person282) and each patch, runs YBT run-one with the patch on the
torso of EVERY detected person (placement_mode=all_persons_torso, person_scale 0.25), no defense.
Patches: the 94 APDE released patches (github.com/Gandolfczjh/APDE @310987c, trained on YOLOv2-7,
SSD, CenterNet, RetinaNet, Faster/Mask R-CNN, Deformable DETR; none on YOLOv8), our capstone
YOLOv8n patch, and grey / uniform-noise controls. After each run, size_binned_eval.py writes
size_bins.json. Phase B: per test set, the 10 APDE patches with the lowest AP50 also get their own
pixel-shuffled control (same colours, no structure). Phase C: patch_only_fp.py for every patch.

Resumable: skips any run whose metrics.json (and size_bins.json) exists. Logs each run to MLflow
experiment "apde-transfer-v8n" as it finishes. Writes summary.json at the end of every run.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

HOME = Path.home()
YBT = HOME / "YOLO-Bad-Triangle"
_ap = argparse.ArgumentParser()
_ap.add_argument(
    "--model", default="yolov8n.pt", help="victim model (default keeps the 2026-11-21 v8n sweep)"
)
_ap.add_argument("--out-name", default=None, help="output folder under outputs/defense_research")
_ARGS = _ap.parse_args()
MODEL = _ARGS.model
TAG = {"yolov8n.pt": "v8n", "yolo26n.pt": "v26n", "yolo11n.pt": "v11n"}.get(MODEL, Path(MODEL).stem)
OUT = (
    YBT
    / "outputs/defense_research"
    / (_ARGS.out_name or ("apde_transfer" if TAG == "v8n" else f"apde_transfer_{TAG}"))
)
APDE = HOME / "datasets/APDE/assets/patches"
CTRL = YBT / "outputs/defense_research/occlusion_sweep/control_patches"
CAPSTONE = HOME / "Adversarial_Patch/outputs/yolov8n_patch_v2/patches/patch.png"
SHUF = OUT / "shuffled_patches"
PY = str(YBT / ".venv/bin/python")
ENV = dict(os.environ, PYTHONPATH="src")
DATASETS = {
    "inria288": {
        "source_dir": "inria/test288/images",
        "yaml": "configs/inria_test288.yaml",
        "labels": "inria/test288/labels",
        "max_images": 288,
        "clean": YBT / f"outputs/defense_research/baseline_{TAG}/clean_{TAG}_inria288",
    },
    "person282": {
        "source_dir": "coco/person282/images",
        "yaml": "configs/coco_person282.yaml",
        "labels": "coco/person282/labels",
        "max_images": 282,
        "clean": YBT / f"outputs/defense_research/baseline_{TAG}/clean_{TAG}_person282",
    },
}
SCALE = 0.25
PLACEMENT = "all_persons_torso"


def patch_list() -> dict[str, Path]:
    patches = {
        "ctrl_grey": CTRL / "grey.png",
        "ctrl_noise": CTRL / "noise.png",
        "capstone_v8n": CAPSTONE,
    }
    for p in sorted(APDE.glob("*/*.png")):
        patches[f"apde_{p.parent.name}_{p.stem}"] = p
    return patches


def versions() -> dict[str, str]:
    code = "import torch,ultralytics,numpy;print(torch.__version__,ultralytics.__version__,numpy.__version__)"
    t, u, n = subprocess.run([PY, "-c", code], capture_output=True, text=True).stdout.split()
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=YBT, capture_output=True, text=True
    ).stdout.strip()
    return {"torch": t, "ultralytics": u, "numpy": n, "ybt_commit": commit}


VERS = versions()


def run_condition(ds: str, name: str, patch: Path) -> Path | None:
    cfg = DATASETS[ds]
    run_dir = OUT / ds / name
    if not (run_dir / "metrics.json").exists():
        cmd = [
            PY,
            "scripts/run_unified.py",
            "run-one",
            "--profile",
            "defense_research_v1",
            "--set",
            f"model.params.model={MODEL}",
            "--set",
            "attack.name=pretrained_patch",
            "--set",
            f"attack.params.artifact_path={patch}",
            "--set",
            "attack.params.clean_detect_conf=0.25",
            "--set",
            f"attack.params.person_scale={SCALE}",
            "--set",
            f"attack.params.placement_mode={PLACEMENT}",
            "--set",
            "defense.name=none",
            "--set",
            f"data.source_dir={cfg['source_dir']}",
            "--set",
            f"validation.dataset={cfg['yaml']}",
            "--set",
            f"runner.max_images={cfg['max_images']}",
            "--set",
            f"runner.output_root={OUT / ds}",
            "--set",
            f"runner.run_name={name}",
        ]
        print(f"== {ds}/{name}", flush=True)
        rc = subprocess.run(
            cmd, cwd=YBT, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT
        ).returncode
        if rc != 0 or not (run_dir / "metrics.json").exists():
            print(f"   FAILED rc={rc}", flush=True)
            return None
    bins_path = run_dir / "size_bins.json"
    if not bins_path.exists():
        subprocess.run(
            [
                PY,
                "scripts/size_binned_eval.py",
                "--images",
                str(run_dir / "images"),
                "--labels",
                cfg["labels"],
                "--out",
                str(bins_path),
                "--model",
                MODEL,
            ],
            cwd=YBT,
            env=ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
    return run_dir


def ensure_clean_bins(ds: str) -> None:
    cfg = DATASETS[ds]
    bins_path = cfg["clean"] / "size_bins.json"
    if not bins_path.exists():
        subprocess.run(
            [
                PY,
                "scripts/size_binned_eval.py",
                "--images",
                str(cfg["clean"] / "images"),
                "--labels",
                cfg["labels"],
                "--out",
                str(bins_path),
                "--model",
                MODEL,
            ],
            cwd=YBT,
            env=ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )


def read_row(ds: str, name: str, run_dir: Path, patch: Path) -> dict:
    m = json.loads(Path(run_dir / "metrics.json").read_text())
    v = m["validation"]
    meta = (
        json.loads(Path(run_dir / "run_summary.json").read_text())
        .get("attack", {})
        .get("metadata", {})
    )
    row = {
        "dataset": ds,
        "patch": name,
        "patch_path": str(patch),
        "mAP50": round(v["mAP50"], 4),
        "mAP50_95": round(v["mAP50-95"], 4),
        "recall": round(v.get("recall") or 0, 4),
        "images_with_person_detection": meta.get("images_with_person_detection"),
        "run_dir": str(run_dir),
    }
    bp = run_dir / "size_bins.json"
    if bp.exists():
        row["bins"] = json.loads(Path(bp).read_text())["bins"]
    return row


def log_mlflow(row: dict) -> None:
    try:
        import mlflow

        mlflow.set_tracking_uri("http://127.0.0.1:5000")
        mlflow.set_experiment(f"apde-transfer-{TAG}")
        with mlflow.start_run(run_name=f"{row['dataset']}_{row['patch']}"):
            mlflow.set_tags(
                {
                    "era": "post-audit-2026-11",
                    "study": "apde-transfer",
                    "profile": "defense_research_v1",
                    "placement_mode": PLACEMENT,
                    "source_dir": row["run_dir"],
                    **VERS,
                }
            )
            mlflow.log_params(
                {
                    "model": MODEL,
                    "dataset": row["dataset"],
                    "patch": row["patch"],
                    "person_scale": SCALE,
                    "defense": "none",
                }
            )
            metrics = {"mAP50": row["mAP50"], "mAP50_95": row["mAP50_95"], "recall": row["recall"]}
            for b, vals in row.get("bins", {}).items():
                if vals["AP50"] == vals["AP50"]:  # not NaN
                    metrics[f"AP50_{b}"] = vals["AP50"]
            mlflow.log_metrics(metrics)
    except Exception as exc:  # best-effort
        print("   mlflow failed:", exc, file=sys.stderr, flush=True)


def shuffled(patch: Path, name: str) -> Path:
    SHUF.mkdir(parents=True, exist_ok=True)
    out = SHUF / f"{name}.png"
    if not out.exists():
        arr = np.asarray(Image.open(patch).convert("RGB"))
        flat = arr.reshape(-1, 3).copy()
        np.random.default_rng(0).shuffle(flat)
        Image.fromarray(flat.reshape(arr.shape)).save(out)
    return out


def write_summary(rows: list[dict]) -> None:
    (OUT / "summary.json").write_text(
        json.dumps(
            {
                "versions": VERS,
                "model": MODEL,
                "placement_mode": PLACEMENT,
                "person_scale": SCALE,
                "rows": rows,
            },
            indent=1,
        )
    )


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    patches = patch_list()
    rows: list[dict] = []
    logged = set()
    done_file = OUT / "mlflow_logged.txt"
    if done_file.exists():
        logged = set(done_file.read_text().split())

    def record(ds: str, name: str, patch: Path) -> None:
        run_dir = run_condition(ds, name, patch)
        if run_dir is None:
            return
        row = read_row(ds, name, run_dir, patch)
        rows.append(row)
        key = f"{ds}/{name}"
        if key not in logged:
            log_mlflow(row)
            logged.add(key)
            with open(done_file, "a") as fh:
                fh.write(key + "\n")
        print(f"   {key} AP50={row['mAP50']}", flush=True)
        write_summary(rows)

    # Phase A
    for ds in DATASETS:
        ensure_clean_bins(ds)
        for name, patch in patches.items():
            record(ds, name, patch)
    # Phase B: shuffled controls for the 10 strongest APDE patches per dataset
    for ds in DATASETS:
        apde_rows = sorted(
            (r for r in rows if r["dataset"] == ds and r["patch"].startswith("apde_")),
            key=lambda r: r["mAP50"],
        )[:10]
        for r in apde_rows:
            name = f"shuf_{r['patch']}"
            record(ds, name, shuffled(Path(r["patch_path"]), name))
    # Phase C: patch-only false person boxes for every patch
    pof = OUT / "patch_only_fp.json"
    if not pof.exists():
        cmd = [PY, "scripts/patch_only_fp.py", "--out", str(pof), "--model", MODEL]
        for p in patches.values():
            cmd += ["--patch", str(p)]
        print("== patch_only_fp", flush=True)
        subprocess.run(cmd, cwd=YBT, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
