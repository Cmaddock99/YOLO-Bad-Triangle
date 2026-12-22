#!/usr/bin/env python3
"""Attack a photo set with one patch per photo, then measure the AP50 it costs.

    PYTHONPATH=src .venv/bin/python scripts/training/attack_photos.py attack run.yaml --out DIR [--shard 0/4]
    PYTHONPATH=src .venv/bin/python scripts/training/attack_photos.py score run.yaml --out DIR
    PYTHONPATH=src .venv/bin/python scripts/training/attack_photos.py gate STOCK/result.json TARGET/result.json

run.yaml::

    model: {name: yolo, params: {model: yolo26n.pt}}
    set: coco/person_val150      # images/ and labels/; never a test or exam set
    photos: all                  # or the first N photos that have someone to patch
    placement: torso_lab         # patches go on labelled people
    patch_scale: 0.25
    min_person_px: 40
    attack: {rungs: [50, 100, 200, 400], seed: 0, starts: [random, best.png], optimizer: adam,
             hinge_margin: -7, defense: none}

``attack`` saves one file per photo and skips finished ones, so it can stop and go on, or be split in
shards. ``score`` can run on another machine. ``gate`` is the gradient masking check: both runs must be
random search from noise, one on the stock model and one on the model in question.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
import yaml

from lab.models.framework_registry import build_model
from lab.patch_training import attack_checks as checks
from lab.patch_training.data import photos_in
from lab.patch_training.per_photo import (
    BUILT_IN_STARTS,
    SCORE_PARAMS,
    PhotoAttack,
    PhotoJob,
    PhotoPatchConfig,
    make_job,
)
from lab.patch_training.validation import DamageVal, ValSet
from lab.placement import build_placement, label_file, read_people

HELD_OUT = ("test288", "person282", "exam")  # sets that may never steer an attack
KEYS = {"model", "set", "photos", "placement", "patch_scale", "min_person_px", "attack"}
SAME = (
    "photo_names",
    "photos_sha256",
    "placement",
    "patch_scale",
    "min_person_px",
    "settings",
    "score_params",
)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_config(path: Path) -> tuple[dict[str, Any], PhotoPatchConfig]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if set(raw) != KEYS:
        raise SystemExit(f"{path}: want exactly the keys {sorted(KEYS)}, got {sorted(raw)}")
    # resolved too, so that a link can't bring a held-out set in under another name
    for folder in (Path(raw["set"]), Path(raw["set"]).resolve()):
        if any(word in part for part in folder.parts for word in HELD_OUT):
            raise SystemExit(
                f"{raw['set']} is a test or exam set: attacks are built on practice sets"
            )
    if raw["photos"] != "all" and (type(raw["photos"]) is not int or raw["photos"] < 1):
        raise SystemExit("photos must be all or a count")
    return raw, PhotoPatchConfig.from_dict(raw["attack"])


def load_jobs(raw: dict[str, Any]) -> tuple[list[tuple[Path, PhotoJob]], dict[str, int]]:
    rule = build_placement(raw["placement"], scale=float(raw["patch_scale"]))
    jobs, count = [], {"photos": 0, "photos_without_a_patch": 0, "people": 0, "patched": 0}
    for i, path in enumerate(photos_in(Path(raw["set"]))):
        if raw["photos"] != "all" and len(jobs) == raw["photos"]:
            break
        bgr = cv2.imread(str(path))
        if bgr is None:
            raise SystemExit(f"cannot read {path}")
        people = read_people(label_file(path), *bgr.shape[:2])
        rng = np.random.default_rng(i)
        job = make_job(path.stem, bgr, people, rule, float(raw["min_person_px"]), rng)
        if job is None:
            count["photos_without_a_patch"] += 1
            continue
        jobs.append((path, job))
        count["photos"] += 1
        count["people"] += len(people)
        count["patched"] += len(job.boxes)
    if not jobs or len({job.name for _, job in jobs}) != len(jobs):
        raise SystemExit("no photo has anyone to patch, or two photos share a name")
    return jobs, count


def record_of(raw: dict[str, Any], cfg: PhotoPatchConfig, jobs: list, count: dict) -> dict:
    """Everything the patches depend on."""
    seen = hashlib.sha256()
    for path, _ in jobs:
        seen.update(path.read_bytes() + label_file(path).read_bytes())
    return {
        **{k: raw[k] for k in ("model", "set", "photos", "placement", "patch_scale")},
        "min_person_px": raw["min_person_px"],
        "settings": cfg.to_dict(),
        "score_params": SCORE_PARAMS,
        "weights_sha256": sha(Path(raw["model"]["params"]["model"])),
        "starts_sha256": {s: sha(Path(s)) for s in cfg.starts if s not in BUILT_IN_STARTS},
        "photo_names": [job.name for _, job in jobs],
        "photos_sha256": seen.hexdigest(),
        "count": count,
    }


def check_record(out: Path, record: dict[str, Any]) -> None:
    note = out / "run.json"
    if not note.exists():
        out.mkdir(parents=True, exist_ok=True)
        partial = note.with_suffix(f".{os.getpid()}")  # shards may start at the same moment
        partial.write_text(json.dumps(record, indent=1))
        os.replace(partial, note)
    saved = json.loads(note.read_text())
    if changed := sorted(k for k in record if saved.get(k) != record[k]):
        raise SystemExit(f"{out} holds a run with other settings or files: {changed}")


def attack(args: argparse.Namespace) -> int:
    raw, cfg = read_config(args.config)
    jobs, count = load_jobs(raw)
    check_record(args.out, record_of(raw, cfg, jobs, count))
    part, parts = (int(v) for v in args.shard.split("/"))
    if not 0 <= part < parts:
        raise SystemExit("--shard is I/N with I from 0 to N-1")
    folder = args.out / "patches"
    folder.mkdir(exist_ok=True)
    todo = [j for _, j in jobs[part::parts] if not (folder / f"{j.name}.npz").exists()]
    model = build_model(raw["model"]["name"], **raw["model"]["params"])
    model.load()
    if args.device != "cpu":
        model._model.to(args.device)
    attacker = PhotoAttack(model, cfg, args.device)
    for at in range(0, len(todo), args.batch):
        for r in attacker.run(todo[at : at + args.batch]):
            partial = folder / f"{r.name}.tmp"
            with partial.open("wb") as handle:
                np.savez_compressed(
                    handle, patches=r.patches, starts=r.starts, losses=r.losses, picked=r.picked
                )
            os.replace(partial, folder / f"{r.name}.npz")
            print(f"{r.name} loss by start {r.losses.round(2).tolist()}", flush=True)
    return 0


def judge(damage: dict[str, Any], cfg: PhotoPatchConfig) -> dict[str, Any]:
    """The checks that need only this run. ``order_ok`` is None without a trained start patch."""
    trained = [
        d for s, d in zip(cfg.starts, damage["starts"], strict=True) if s not in BUILT_IN_STARTS
    ]
    end = damage["rungs"][-1]
    return {
        "settled": checks.settled(damage["rungs"]),
        "lower_bound": not checks.settled(damage["rungs"]),
        "order_ok": checks.order_check(end, max(trained)) if trained else None,
    }


def score(args: argparse.Namespace) -> int:
    raw, cfg = read_config(args.config)
    jobs, count = load_jobs(raw)
    record = record_of(raw, cfg, jobs, count)
    check_record(args.out, record)
    found = {}
    for _, job in jobs:
        path = args.out / "patches" / f"{job.name}.npz"
        if not path.exists():
            raise SystemExit(f"{job.name} has no patch yet: finish the attack first")
        with np.load(path) as saved:
            found[job.name] = {k: saved[k] for k in saved.files}
    rows = [(p, label_file(p), f"{j.name}.png", list(j.spots)) for p, j in jobs]
    with tempfile.TemporaryDirectory(prefix="photo_patch_") as tmp:
        sets = [ValSet("photos", rows, {"classes": [0], **SCORE_PARAMS})]
        val = DamageVal(str(raw["model"]["params"]["model"]), sets, Path(tmp) / "v", args.device)

        def damage_of(key: str, i: int) -> float:
            patches = {f"{n}.png": f[key][i] for n, f in found.items()}
            return val.clean["photos"] - val.ap50(patches)["photos"]

        grey = {f"{n}.png": np.full((8, 8, 3), 128, np.uint8) for n in found}
        damage = {
            "grey": val.clean["photos"] - val.ap50(grey)["photos"],
            "starts": [damage_of("starts", i) for i in range(len(cfg.starts))],
            "rungs": [damage_of("patches", i) for i in range(len(cfg.rungs))],
        }
        clean = val.clean["photos"]
    losses = np.stack([f["losses"] for f in found.values()])
    result = {
        **record,
        "clean_ap50": clean,
        "damage": damage,
        "checks": judge(damage, cfg),
        "mean_loss_by_start": losses.mean(0).round(4).tolist(),
        "torch": torch.__version__,
    }
    (args.out / "result.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({k: result[k] for k in ("count", "clean_ap50", "damage", "checks")}, indent=1))
    return 0


def gate(args: argparse.Namespace) -> int:
    stock, target = (json.loads(p.read_text()) for p in (args.stock, args.target))
    if differ := [k for k in SAME if stock[k] != target[k]]:
        raise SystemExit(f"the two runs can't be compared, they differ in {differ}")
    settings = stock["settings"]
    if settings["optimizer"] != "rs" or set(settings["starts"]) != {"random"}:
        raise SystemExit("the gradient-free check needs random search (rs) from random starts only")
    reasons = checks.gradient_free_gate(
        stock_from_noise=stock["damage"]["rungs"][-1],
        stock_grey=stock["damage"]["grey"],
        target_end=target["damage"]["rungs"][-1],
        target_start=max(target["damage"]["starts"]),
    )
    print("gradient-free check passed" if not reasons else f"CHECK FAILED: {'; '.join(reasons)}")
    return 1 if reasons else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(required=True)
    for name, run in (("attack", attack), ("score", score)):
        p = sub.add_parser(name)
        p.add_argument("config", type=Path)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
        p.add_argument("--threads", type=int, default=0)
        p.set_defaults(run=run)
        if name == "attack":
            p.add_argument("--batch", type=int, default=8)
            p.add_argument("--shard", default="0/1")
    p = sub.add_parser("gate")
    p.add_argument("stock", type=Path)
    p.add_argument("target", type=Path)
    p.set_defaults(run=gate, threads=0)
    args = parser.parse_args(argv)
    if args.threads:
        torch.set_num_threads(args.threads)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
