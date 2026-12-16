"""How well does a learned patch finder find patches? A practice-set tool for choosing a finder
(checkpoint, threshold) BEFORE any test-set scoring.

For every image in each --set folder and every --patch artifact, the patch is pasted exactly as the
lab's attack does it (pretrained_patch, all_persons_torso, person_scale 0.25, people found by
--model at conf 0.25). Each --finder then runs on the patched image and on the clean image, with the
same post-processing as the learned_patch_recover defense (threshold, min area, bbox completion;
dilation is left out so it can't inflate coverage). Reported per set x patch x finder:
  found       share of placed patches with >= 50% of their visible pixels inside the erase mask
  coverage    mean share of each patch's visible pixels inside the mask
  by size     found rate for patch sides < 32 px, 32-95 px, >= 96 px
  extra area  mask area outside every patch, as a share of the image (mean over images)
  clean       share of clean images where the finder marks anything, and the mean marked area

With --export-dir DIR it also saves every clean and patched image (PNG) plus the true patch
placements (DIR/index.json): the practice pack that scripts/training/train_patch_finder.py
evaluates checkpoints on. --finder is optional then (export only).

    PYTHONPATH=src .venv/bin/python scripts/analysis/patch_finder_eval.py \\
        --finder sac_coco=~/third_party/SegmentAndComplete/ckpts/coco_at.pth \\
        --finder sac_apde=~/third_party/apde_weights/SAC_retrained.pth \\
        --patch r3_20k=outputs/defense_research/universal_v26n/r3_20k/patches/patch_best.png \\
        --set inria/val100 --set coco/person_val150 \\
        --out outputs/defense_research/patch_finder_eval
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch

from lab.defenses import patch_finder
from lab.defenses.patch_finder import (
    FOUND_AT,
    SIZE_BINS,
    new_clean_tally,
    new_patched_tally,
    owner_map,
    patch_rows,
    summarize_clean,
    summarize_patched,
    tally_mask,
)
from lab.plugins.extra.attacks.pretrained_patch_adapter import PretrainedPatchAttackAdapter

__all__ = [
    "FOUND_AT",
    "SIZE_BINS",
    "owner_map",
    "patch_rows",
    "summarize_clean",
    "summarize_patched",
]

YBT = Path(__file__).resolve().parents[2]
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp"}
TEST_SET_MARKERS = ("test288", "person282")


def kv(text: str) -> tuple[str, str]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"expected NAME=PATH, got {text!r}")
    name, value = text.split("=", 1)
    return name, value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Patch-finder localization (see module docstring).")
    ap.add_argument("--finder", action="append", type=kv, default=[], metavar="NAME=CKPT")
    ap.add_argument("--patch", action="append", type=kv, required=True, metavar="NAME=PNG")
    ap.add_argument("--set", dest="sets", action="append", required=True, help="dir with images/")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="also save every clean/patched image + its true placements here (index.json), as a "
        "practice pack for scripts/training/train_patch_finder.py; --finder becomes optional",
    )
    ap.add_argument("--model", default="yolo26n.pt", help="person finder used to place patches")
    ap.add_argument(
        "--sac-root", default=os.environ.get("SAC_ROOT", "~/third_party/SegmentAndComplete")
    )
    ap.add_argument("--base-filter", type=int, default=16)
    ap.add_argument("--thresholds", type=float, nargs="+", default=[0.2, 0.35, 0.5, 0.65, 0.8])
    ap.add_argument("--report-threshold", type=float, default=0.5)
    ap.add_argument("--min-area-px", type=int, default=16)
    ap.add_argument("--max-area-frac", type=float, default=0.25)
    ap.add_argument("--close-px", type=int, default=2)
    ap.add_argument("--complete", default="bbox", choices=list(patch_finder.COMPLETE_MODES))
    ap.add_argument("--max-images", type=int, default=0, help="per set; 0 = all (4 = smoke run)")
    ap.add_argument("--save-examples", type=int, default=4, help="side-by-sides for first N/set")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument(
        "--allow-test-sets",
        action="store_true",
        help="finders are chosen on practice sets; test sets are refused unless this is passed",
    )
    args = ap.parse_args(argv)
    if not args.finder and args.export_dir is None:
        ap.error("give at least one --finder (or --export-dir to only export a practice pack)")
    if args.report_threshold not in args.thresholds:
        args.thresholds.append(args.report_threshold)
    for set_dir in args.sets:
        if any(marker in set_dir for marker in TEST_SET_MARKERS) and not args.allow_test_sets:
            ap.error(f"{set_dir} looks like a test set; choose finders on the practice sets")
    return args


class _ModelHandle:
    """What pretrained_patch expects from the model: an object whose ``_model`` has predict()."""

    def __init__(self, weights: str) -> None:
        from ultralytics import YOLO

        self._model = YOLO(weights)


def _git(root: Path, *cmd: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *cmd], capture_output=True, text=True)
    return result.stdout.strip()


def versions(sac_root: Path) -> dict[str, Any]:
    import ultralytics

    return {
        "python": platform.python_version(),
        "torch": torch.__version__,
        "ultralytics": ultralytics.__version__,
        "numpy": np.__version__,
        "opencv": cv2.__version__,
        "ybt_commit": _git(YBT, "rev-parse", "--short", "HEAD"),
        "ybt_dirty": bool(_git(YBT, "status", "--porcelain", "--untracked-files=no")),
        "sac_commit": _git(sac_root, "rev-parse", "--short", "HEAD"),
    }


def save_example(
    path: Path,
    image: np.ndarray,
    prob: np.ndarray,
    mask: np.ndarray,
    placements: list[dict[str, Any]],
) -> None:
    """patched image with true patch boxes (green) | probability map | erase mask (red)."""
    truth = image.copy()
    for placement in placements:
        top, left = int(placement["top"]), int(placement["left"])
        height, width = int(placement["size"][0]), int(placement["size"][1])
        cv2.rectangle(truth, (left, top), (left + width - 1, top + height - 1), (0, 255, 0), 2)
    heat = cv2.applyColorMap((np.clip(prob, 0, 1) * 255).astype(np.uint8), cv2.COLORMAP_JET)
    overlay = image.copy()
    sel = mask > 0
    overlay[sel] = (0.45 * overlay[sel] + 0.55 * np.array([0, 0, 255])).astype(np.uint8)
    row = np.concatenate([truth, heat, overlay], axis=1)
    scale = min(1.0, 1800 / row.shape[1])
    if scale < 1.0:
        row = cv2.resize(row, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), row, [cv2.IMWRITE_JPEG_QUALITY, 85])


def write_report(out: Path, res: dict[str, Any]) -> None:
    thr = res["settings"]["report_threshold"]
    first_patch = next(iter(res["patches"]))
    lines = [
        "# Patch-finder localization (practice sets)",
        "",
        f"Found = at least {int(FOUND_AT * 100)}% of a patch's visible pixels inside the finder's "
        f"erase mask (threshold {thr}, min area {res['settings']['min_area_px']} px, "
        f"{res['settings']['complete']} completion, no dilation). Extra area = marked share of "
        "the image outside every patch.",
        "",
    ]
    for set_name in res["settings"]["sets"]:
        lines += [
            f"## {set_name}",
            "",
            "| Finder | Patch | patches | found | coverage | found <32 px | 32-95 px | >=96 px "
            "| extra area |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for row in res["patched"]:
            if row["set"] != set_name or row["threshold"] != thr:
                continue
            bins = row["by_size"]
            cells = [
                f"{bins[label]['found']} (n={bins[label]['patches']})" for label, _, _ in SIZE_BINS
            ]
            lines.append(
                f"| {row['finder']} | {row['patch']} | {row['patches']} | {row['found']} | "
                f"{row['coverage']} | {' | '.join(cells)} | {row['extra_area']} |"
            )
        lines += ["", "| Finder | clean images | any region marked | mean marked area |"]
        lines.append("|---|---|---|---|")
        for row in res["clean"]:
            if row["set"] == set_name and row["threshold"] == thr:
                lines.append(
                    f"| {row['finder']} | {row['images']} | {row['any_marked']} | "
                    f"{row['marked_area']} |"
                )
        lines.append("")
    lines += [
        f"## Threshold sweep ({first_patch} found vs clean images marked)",
        "",
        "| Finder | Set | threshold | found | clean any marked |",
        "|---|---|---|---|---|",
    ]
    clean = {(r["finder"], r["set"], r["threshold"]): r for r in res["clean"]}
    for row in res["patched"]:
        if row["patch"] != first_patch:
            continue
        c = clean.get((row["finder"], row["set"], row["threshold"]), {})
        lines.append(
            f"| {row['finder']} | {row['set']} | {row['threshold']} | {row['found']} | "
            f"{c.get('any_marked')} |"
        )
    (out / "results.md").write_text("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    torch.set_num_threads(args.threads)
    sac_root = Path(args.sac_root).expanduser()
    run_versions = versions(sac_root)  # before any work, so the record matches the code that ran
    finders = {
        name: patch_finder.load_patch_finder(
            "sac_unet", Path(ckpt).expanduser(), sac_root=sac_root, base_filter=args.base_filter
        )
        for name, ckpt in args.finder
    }
    attacks = {
        name: PretrainedPatchAttackAdapter(
            artifact_path=str(Path(png).expanduser()),
            clean_detect_conf=0.25,
            clean_detect_iou=0.7,
            placement_mode="all_persons_torso",
            person_scale=0.25,
        )
        for name, png in args.patch
    }
    handle = _ModelHandle(args.model)
    args.out.mkdir(parents=True, exist_ok=True)
    patched: dict[tuple, dict[str, Any]] = defaultdict(new_patched_tally)
    clean: dict[tuple, dict[str, list]] = defaultdict(new_clean_tally)
    exported: list[dict[str, Any]] = []
    kw = {
        "min_area_px": args.min_area_px,
        "max_area_frac": args.max_area_frac,
        "complete": args.complete,
        "close_px": args.close_px,
    }
    started = time.time()
    for set_dir in args.sets:
        set_name = set_dir.rstrip("/")
        set_path = Path(set_dir) if Path(set_dir).is_absolute() else YBT / set_dir
        images = sorted(
            p for p in (set_path / "images").iterdir() if p.suffix.lower() in IMAGE_SUFFIXES
        )
        if args.max_images:
            images = images[: args.max_images]
        for index, image_path in enumerate(images):
            image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
            if image is None:
                continue
            variants: list[tuple[str, np.ndarray, list[dict[str, Any]]]] = [("clean", image, [])]
            for patch_name, attack in attacks.items():
                attacked, meta = attack.apply(image, model=handle)
                placements = meta["prediction_metadata"].get("placements") or []
                variants.append((patch_name, attacked, placements))
            if args.export_dir is not None:
                for variant, img, placements in variants:
                    rel = (
                        Path("images")
                        / set_name.replace("/", "_")
                        / variant
                        / f"{image_path.stem}.png"
                    )
                    (args.export_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                    cv2.imwrite(str(args.export_dir / rel), img)  # PNG: lossless
                    exported.append(
                        {
                            "set": set_name,
                            "image": image_path.name,
                            "variant": variant,
                            "file": rel.as_posix(),
                            "placements": placements,
                        }
                    )
            for finder_name, net in finders.items():
                for variant, img, placements in variants:
                    prob = patch_finder.patch_probability(net, img)
                    for thr in args.thresholds:
                        mask, _boxes = patch_finder.regions_from_probability(
                            prob, threshold=thr, **kw
                        )
                        marked = mask > 0
                        if variant == "clean":
                            tally_mask(clean[(finder_name, thr, set_name)], marked, [], clean=True)
                        else:
                            key = (finder_name, thr, set_name, variant)
                            tally_mask(patched[key], marked, placements, clean=False)
                        if index < args.save_examples and thr == args.report_threshold:
                            example = (
                                args.out
                                / "examples"
                                / set_name.replace("/", "_")
                                / f"{image_path.stem}__{variant}__{finder_name}.jpg"
                            )
                            save_example(example, img, prob, mask, placements)
            if (index + 1) % 25 == 0 or index + 1 == len(images):
                print(
                    f"{set_name}: {index + 1}/{len(images)} images, "
                    f"{time.time() - started:.0f}s elapsed",
                    flush=True,
                )
    settings = {
        "sets": [s.rstrip("/") for s in args.sets],
        "model": args.model,
        "thresholds": args.thresholds,
        "report_threshold": args.report_threshold,
        "found_at": FOUND_AT,
        "max_images": args.max_images,
        "placement": "pretrained_patch all_persons_torso, person_scale 0.25, conf 0.25",
        **kw,
    }
    patch_info = {
        name: {
            "path": str(Path(png).expanduser().resolve()),
            "sha256": patch_finder.sha256_file(Path(png).expanduser()),
        }
        for name, png in args.patch
    }
    if args.export_dir is not None:
        index = {
            "settings": {k: settings[k] for k in ("sets", "model", "max_images", "placement")},
            "versions": run_versions,
            "patches": patch_info,
            "variants": ["clean", *attacks],
            "entries": exported,
        }
        (args.export_dir / "index.json").write_text(json.dumps(index, indent=1))
        print(f"EXPORTED {len(exported)} images to {args.export_dir}", flush=True)
    if not finders:
        print("DONE", flush=True)
        return
    res: dict[str, Any] = {
        "settings": settings,
        "versions": run_versions,
        "finders": {
            name: {
                "path": str(Path(ckpt).expanduser().resolve()),
                "sha256": patch_finder.sha256_file(Path(ckpt).expanduser()),
            }
            for name, ckpt in args.finder
        },
        "patches": {name: info["path"] for name, info in patch_info.items()},
        "patched": [
            {"finder": f, "threshold": t, "set": s, "patch": p, **summarize_patched(a)}
            for (f, t, s, p), a in sorted(
                patched.items(), key=lambda kv: (kv[0][2], kv[0][0], kv[0][3], kv[0][1])
            )
        ],
        "clean": [
            {"finder": f, "threshold": t, "set": s, **summarize_clean(c)}
            for (f, t, s), c in sorted(clean.items(), key=lambda kv: (kv[0][2], kv[0][0], kv[0][1]))
        ],
        "seconds": round(time.time() - started, 1),
    }
    (args.out / "results.json").write_text(json.dumps(res, indent=1))
    write_report(args.out, res)
    print((args.out / "results.md").read_text(), flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
