"""How much AP50 a patch takes away, on practice photos patched exactly as the lab scores them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
import yaml

from lab.patch_training.data import photos_in
from lab.placement import BasePlacement, label_file, read_people, tall_enough

Spot = tuple[int, int, int]
VAL_PIPELINE_FORMAT = "ybt-pipeline-val/1"


@dataclass
class ValSet:
    """Photos with fixed patch squares. ``source`` has images/ and labels/."""

    name: str
    photos: list[tuple[Path, Path, str, list[Spot]]]  # photo, labels, saved name, squares
    params: dict[str, Any]
    fallback_px: int | None = None  # the centre fallback pastes the patch at its stored size
    people: int = 0
    patched: int = 0


def patch_to_bgr(patch: torch.Tensor) -> np.ndarray:
    """The uint8 BGR photo of a (3, P, P) patch in [0, 1], as its PNG reads back."""
    rgb = patch.detach().clamp(0, 1).permute(1, 2, 0).double().cpu().numpy() * 255
    return np.ascontiguousarray(rgb.round().astype(np.uint8)[:, :, ::-1])


def paste_as_scored(bgr: np.ndarray, patch_bgr: np.ndarray, spots: Sequence[Spot]) -> np.ndarray:
    """What the ``pretrained_patch`` attack does with these squares."""
    out = bgr.copy()
    for top, left, side in spots:
        interp = cv2.INTER_AREA if side < patch_bgr.shape[0] else cv2.INTER_LINEAR
        small = cv2.resize(patch_bgr, (side, side), interpolation=interp)
        out[top : top + side, left : left + side] = small
    return out


def label_sets(
    folder: Path, placements: Sequence[tuple[float, BasePlacement]], min_person_px: float
) -> list[ValSet]:
    """One set per patch size: patches on the labelled people (protocol v2)."""
    out = []
    for scale, rule in placements:
        s = ValSet(f"{folder.name}@{scale:g}", [], {"classes": [0]})
        for i, path in enumerate(photos_in(folder)):
            bgr = cv2.imread(str(path))
            if bgr is None:
                raise ValueError(f"cannot read {path}")
            h, w = bgr.shape[:2]
            everyone = read_people(label_file(path), h, w)
            people = everyone[tall_enough(everyone, h, w, min_person_px)]
            squares = rule.squares(people, h, w, np.random.default_rng(i))
            spots = [q.spot() for q in squares]
            s.photos.append((path, label_file(path), f"{path.stem}.png", spots))
            s.people, s.patched = s.people + len(everyone), s.patched + len(people)
        out.append(s)
    return out


def exported_sets(spec_path: Path, root: Path, only: Sequence[str] | None = None) -> list[ValSet]:
    """The old era's squares, from a file made by Adversarial_Patch ``val_pipeline.py export``."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("format") != VAL_PIPELINE_FORMAT:
        raise ValueError(f"{spec_path}: not a {VAL_PIPELINE_FORMAT} file")
    out = []
    for name, raw in spec["sets"].items():
        if only is not None and name not in only:
            continue
        s = ValSet(name, [], dict(spec["val_params"]))
        if any(rec.get("fallback") for rec in raw["images"]):
            s.fallback_px = int(spec["patch_px"][0])
        for rec in raw["images"]:
            photo = root / raw["source_dir"] / rec["file"]
            if hashlib.sha256(photo.read_bytes()).hexdigest() != rec["sha256"]:
                raise ValueError(f"{photo}: not the photo the export saw")
            labels = root / raw["labels_dir"] / f"{photo.stem}.txt"
            spots = [(int(t), int(lf), int(sd)) for t, lf, sd in rec["spots"]]
            s.photos.append((photo, labels, rec["saved_as"], spots))
        out.append(s)
    if not out:
        raise ValueError(f"{spec_path}: none of the sets {only}")
    return out


class DamageVal:
    """AP50 lost to a patch: clean minus patched, per set."""

    def __init__(self, weights: str, sets: Sequence[ValSet], workdir: Path, device: str) -> None:
        if not sets or len({s.name for s in sets}) != len(sets):
            raise ValueError("validation needs at least one set, each with its own name")
        self.weights, self.sets, self.workdir, self.device = weights, list(sets), workdir, device
        for s in self.sets:
            folder = workdir / s.name
            (folder / "images").mkdir(parents=True, exist_ok=False)
            (folder / "labels").mkdir()
            for _, labels, saved_as, _ in s.photos:
                target = folder / "labels" / f"{Path(saved_as).stem}.txt"
                target.write_bytes(labels.read_bytes())
        self.clean = self.ap50(None)

    def _score(self, folder: Path, params: dict[str, Any]) -> float:
        from ultralytics import YOLO

        model = YOLO(self.weights)
        data = folder / "data.yaml"
        names = {int(k): str(v) for k, v in model.names.items()}
        data.write_text(
            yaml.safe_dump(
                {"path": str(folder.resolve()), "train": "images", "val": "images", "names": names}
            )
        )
        result = model.val(
            data=str(data),
            plots=False,
            verbose=False,
            project=str(self.workdir / "_val"),
            name=folder.name,
            exist_ok=True,
            device=self.device,
            **params,
        )
        return float(result.box.map50)

    def ap50(self, patch: torch.Tensor | Mapping[str, np.ndarray] | None) -> dict[str, float]:
        """``patch``: one for all photos, one uint8 BGR patch per saved name, or None (clean)."""
        own = patch if isinstance(patch, Mapping) else None
        patch_bgr = patch_to_bgr(patch) if isinstance(patch, torch.Tensor) else None
        out = {}
        for s in self.sets:
            if patch_bgr is not None and s.fallback_px not in (None, patch_bgr.shape[0]):
                raise ValueError(f"{s.name}: its centre fallback needs a {s.fallback_px} px patch")
            for photo, _, saved_as, spots in s.photos:
                image = cv2.imread(str(photo))
                if own is not None:
                    patch_bgr = own[saved_as]
                if patch_bgr is not None:
                    image = paste_as_scored(image, patch_bgr, spots)
                if not cv2.imwrite(str(self.workdir / s.name / "images" / saved_as), image):
                    raise RuntimeError(f"could not write {saved_as}")
            out[s.name] = self._score(self.workdir / s.name, s.params)
        return out

    def __call__(self, patch: torch.Tensor) -> dict[str, Any]:
        ap50 = self.ap50(patch)
        damage = {k: self.clean[k] - v for k, v in ap50.items()}
        return {
            "ap50": ap50,
            "damage": damage,
            "damage_mean": float(np.mean(list(damage.values()))),
        }
