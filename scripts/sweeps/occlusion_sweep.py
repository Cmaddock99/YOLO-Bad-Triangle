"""Record of the 2026-11-21 occlusion control + patch-size sweep (YOLOv8n, coco/person282).

Kept for reproducibility of Results Tables section E; paths are hard-coded to that run.
For new patches use scripts/analysis/score_universal_patch.py.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

HOME = Path.home()
YBT = HOME / "YOLO-Bad-Triangle"
OUT = YBT / "outputs/defense_research/occlusion_sweep"
CTRL = OUT / "control_patches"
REAL = HOME / "Adversarial_Patch/outputs/yolov8n_patch_v2/patches/patch.png"
CTRL.mkdir(parents=True, exist_ok=True)

real = np.asarray(Image.open(REAL).convert("RGB"))
rng = np.random.default_rng(0)
patches = {
    "real": REAL,
    "grey": CTRL / "grey.png",
    "noise": CTRL / "noise.png",
    "shuffled": CTRL / "shuffled.png",
}
Image.fromarray(np.full_like(real, 127)).save(patches["grey"])
Image.fromarray(rng.integers(0, 256, real.shape, dtype=np.uint8)).save(patches["noise"])
flat = real.reshape(-1, 3).copy()
rng.shuffle(flat)
Image.fromarray(flat.reshape(real.shape)).save(patches["shuffled"])

sizes = [None, 0.10, 0.25, 0.40, 0.60]
env = dict(os.environ, PYTHONPATH="src")
results = []
for size in sizes:
    for kind, path in patches.items():
        tag = "fixed100" if size is None else f"s{int(size * 100):02d}"
        run_name = f"{kind}_{tag}"
        run_dir = OUT / run_name
        if not (run_dir / "metrics.json").exists():
            cmd = [
                str(YBT / ".venv/bin/python"),
                "scripts/run_unified.py",
                "run-one",
                "--profile",
                "defense_research_v1",
                "--set",
                "attack.name=pretrained_patch",
                "--set",
                f"attack.params.artifact_path={path}",
                "--set",
                "attack.params.clean_detect_conf=0.25",
                "--set",
                "defense.name=none",
                "--set",
                f"runner.output_root={OUT}",
                "--set",
                f"runner.run_name={run_name}",
            ]
            if size is not None:
                cmd += ["--set", f"attack.params.person_scale={size}"]
            print("==", run_name, flush=True)
            rc = subprocess.run(
                cmd, cwd=YBT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT
            ).returncode
            print("   exit", rc, flush=True)
            if rc != 0:
                continue
        m = json.loads(Path(run_dir / "metrics.json").read_text())["validation"]
        results.append(
            {
                "patch": kind,
                "size": tag,
                "mAP50": round(m["mAP50"], 4),
                "recall": round(m.get("recall") or 0, 4),
                "run_dir": str(run_dir),
            }
        )
        print("  ", run_name, results[-1]["mAP50"], flush=True)

(OUT / "summary.json").write_text(json.dumps(results, indent=1))

try:
    import mlflow

    mlflow.set_tracking_uri("http://127.0.0.1:5000")
    mlflow.set_experiment("defense-research-v8n-person282")
    for r in results:
        with mlflow.start_run(run_name=f"occlusion_{r['patch']}_{r['size']}"):
            mlflow.set_tags(
                {
                    "era": "post-audit-2026-11",
                    "study": "occlusion-control-size-sweep",
                    "profile": "defense_research_v1",
                    "source_dir": r["run_dir"],
                }
            )
            mlflow.log_params(
                {"model": "yolov8n.pt", "patch": r["patch"], "size": r["size"], "defense": "none"}
            )
            mlflow.log_metrics({"mAP50": r["mAP50"], "recall": r["recall"]})
    print("mlflow ok")
except Exception as exc:  # logging is best-effort
    print("mlflow failed:", exc, file=sys.stderr)
print("DONE")
