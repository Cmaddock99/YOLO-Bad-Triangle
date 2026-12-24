"""Repeat one published number from scratch, and say whether it comes out the same.

The number: the hardened model w30_b80 has 46% protection left on 150 COCO photos, against the
strongest of 12 patches. It rests on four scores (stock and hardened model, each on normal photos
and with its patch). This script downloads the two models, the two patches and the photos, checks
every file against the published checksum, runs the four scores with the lab's own runner, and
compares them with the published ones.

    pip install -r requirements.txt
    python scripts/reproduce_number.py

Linux, macOS or Google Colab. A GPU is used if there is one; without one it takes about 15 minutes.
Finished scores are kept in --work, so a run that was cut off carries on; delete that folder to
start over. The photos are COCO's: each has its own Flickr license, so they are downloaded from there
and not included here.

Exit code 0: same number. 1: not the same number (please report that too).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "configs/reproduce/w30_b80_coco150.json"


def load_check(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_url(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as answer:
        return answer.read()


def fetch(item: dict, dest: Path, local: Path | None = None, tries: int = 4) -> None:
    """Put one published file at ``dest``, from ``local`` or its address, only if the checksum fits.

    The model files are Python pickles, so nothing is opened before this check.
    """

    def fits(data: bytes) -> bool:
        return hashlib.sha256(data).hexdigest() == item["sha256"]

    if dest.is_file() and fits(dest.read_bytes()):
        return
    if local is not None:
        source, data = str(local / item["name"]), (local / item["name"]).read_bytes()
    else:
        source, data = item["url"], b""
        for n in range(1, tries + 1):
            try:
                data = read_url(source, timeout=60)
                break
            except OSError as e:
                if n == tries:
                    raise SystemExit(f"Could not download {source}: {e}") from e
                time.sleep(2 * n)
    if not fits(data):
        raise SystemExit(f"{source} is not the published file (its checksum differs). Stopped.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def build_photo_set(check: dict, work: Path, local: Path | None) -> Path:
    """Photos, person boxes and the dataset file under ``work``. Returns the dataset file."""
    root = work / "photos"
    todo = [
        {"name": p["file"], "url": check["photos_url"] + p["file"], "sha256": p["sha256"]}
        for p in check["photos"]
    ]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: fetch(i, root / "images" / i["name"], local), todo))
    (root / "labels").mkdir(parents=True, exist_ok=True)
    for p in check["photos"]:
        name = Path(p["file"]).stem + ".txt"
        (root / "labels" / name).write_text("".join(f"{row}\n" for row in p["people"]))
    data = yaml.safe_load((ROOT / check["dataset_config"]).read_text(encoding="utf-8"))
    data["path"] = str(root)
    (work / "photos.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return work / "photos.yaml"


def score(check: dict, run: dict, work: Path, dataset: Path) -> float:
    """One score with the lab's runner. A finished one is read back; a wrong one is refused."""
    out = work / "runs" / run["key"]
    metrics, summary = out / "metrics.json", out / "run_summary.json"
    n = len(check["photos"])
    if not (metrics.is_file() and summary.is_file()):
        attack = {"attack.name": "none"}
        if run["patch"]:
            attack = {
                "attack.name": "pretrained_patch",
                "attack.params.artifact_path": work / "files" / run["patch"],
                **{f"attack.params.{k}": v for k, v in check["attack_params"].items()},
            }
        sets = {
            "model.params.model": work / "files" / run["model"],
            **attack,
            "defense.name": "none",
            "data.source_dir": work / "photos/images",
            "validation.dataset": dataset,
            "runner.max_images": n,
            "runner.output_root": work / "runs",
            "runner.run_name": run["key"],
        }
        cmd = [sys.executable, "scripts/run_unified.py", "run-one"]
        cmd += ["--profile", "defense_research_v1"]
        for k, v in sets.items():
            cmd += ["--set", f"{k}={v}"]
        log = work / f"{run['key']}.log"
        env = dict(os.environ, PYTHONPATH="src", YOLO_AUTOINSTALL="false")
        with log.open("w") as f:
            subprocess.run(cmd, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT)
        if not (metrics.is_file() and summary.is_file()):
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-15:])
            raise SystemExit(f"{tail}\n\nThe score {run['key']} left no result. Full log: {log}")
    validation = json.loads(metrics.read_text())["validation"]
    done = json.loads(summary.read_text())
    if validation.get("status") != "complete":
        raise SystemExit(f"The score {run['key']} did not finish: {validation.get('error')}")
    if done["processed_image_count"] != n:
        raise SystemExit(f"{run['key']} scored {done['processed_image_count']} of {n} photos.")
    if run["patch"]:
        meta = done["attack"]["metadata"]
        got = meta.get("people_patched"), meta.get("people_total")
        if got != (check["people_patched"], check["people_total"]):
            raise SystemExit(f"{run['key']} put a patch on {got[0]} of {got[1]} people.")
    return float(validation["mAP50"])


def protection_left(ap: dict[str, float]) -> float:
    """Share of the original patch's damage to the stock model that is still blocked."""
    reference = ap["stock_clean"] - ap["stock_patch"]
    return 1 - (ap["hard_clean"] - ap["hard_patch"]) / reference


def compare(check: dict, ap: dict[str, float]) -> dict:
    limit = check["tolerance"]
    runs = []
    for r in check["runs"]:
        gap = ap[r["key"]] - r["published_ap50"]
        runs.append(
            {
                "key": r["key"],
                "text": r["text"],
                "published": r["published_ap50"],
                "yours": ap[r["key"]],
                "difference": gap,
                "ok": abs(gap) <= limit["ap50"],
            }
        )
    left = protection_left(ap)
    left_ok = abs(left - check["published_left"]) <= limit["left"]
    return {
        "runs": runs,
        "left_published": check["published_left"],
        "left_yours": left,
        "left_ok": left_ok,
        "same": left_ok and all(r["ok"] for r in runs),
    }


def versions() -> dict[str, str]:
    import cv2
    import numpy
    import torch
    import ultralytics

    gpu = torch.cuda.is_available()
    return {
        "python": platform.python_version(),
        "torch": str(torch.__version__),
        "ultralytics": str(ultralytics.__version__),
        "numpy": numpy.__version__,
        "opencv": cv2.__version__,
        "device": torch.cuda.get_device_name(0) if gpu else "cpu",
    }


def report(check: dict, result: dict, used: dict[str, str]) -> str:
    lines = [check["claim"], "", f"{'':36}{'published':>10}{'yours':>10}{'gap':>8}"]
    for r in result["runs"]:
        lines.append(
            f"{r['text']:36}{100 * r['published']:10.2f}{100 * r['yours']:10.2f}"
            f"{100 * r['difference']:+8.2f}"
        )
    a, b = result["left_published"], result["left_yours"]
    lines += [
        f"{'Protection left':36}{100 * a:9.1f}%{100 * b:9.1f}%{100 * (b - a):+8.1f}",
        "",
        "SAME NUMBER" if result["same"] else "NOT THE SAME NUMBER",
        f"(same = every score within {100 * check['tolerance']['ap50']:.1f} points and protection "
        f"left within {100 * check['tolerance']['left']:.0f} point)",
        "",
        f"Check {check['name']}; " + ", ".join(f"{k} {v}" for k, v in used.items()),
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--check", type=Path, default=CHECK, help="the published number to repeat")
    ap.add_argument("--work", type=Path, default=ROOT / "outputs/reproduce/w30_b80_coco150")
    ap.add_argument("--files", type=Path, help="folder with the models and patches (no download)")
    ap.add_argument("--photos", type=Path, help="folder with the COCO photos (no download)")
    args = ap.parse_args(argv)
    check, work = load_check(args.check), args.work.resolve()
    print("Downloading and checking the models, the patches and the photos ...", flush=True)
    for item in check["files"]:
        fetch(item, work / "files" / item["name"], args.files)
    dataset = build_photo_set(check, work, args.photos)
    scores = {}
    for i, run in enumerate(check["runs"], 1):
        print(f"Score {i} of {len(check['runs'])}: {run['text']} ...", flush=True)
        scores[run["key"]] = score(check, run, work, dataset)
    result, used = compare(check, scores), versions()
    text = report(check, result, used)
    saved = {"check": check["name"], **result, "versions": used}
    (work / "result.json").write_text(json.dumps(saved, indent=1) + "\n")
    print("\n" + text)
    return 0 if result["same"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
