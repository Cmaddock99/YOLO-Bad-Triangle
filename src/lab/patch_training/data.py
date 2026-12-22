"""Training photos: resized to 640 with grey bars, people from the labels plus clear detections."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from lab.placement import label_file, read_people

IMGSZ = 640
EXTS = {".jpg", ".jpeg", ".png", ".bmp"}
Detector = Callable[[np.ndarray], np.ndarray]  # BGR photo -> (n, 4) person boxes


@dataclass(frozen=True)
class TrainPhoto:
    name: str
    rgb: np.ndarray  # (640, 640, 3) uint8
    people: np.ndarray  # (n, 4) float32 xyxy on ``rgb``


def photos_in(folder: Path) -> list[Path]:
    found = sorted(p for p in (folder / "images").iterdir() if p.suffix.lower() in EXTS)
    if not found:
        raise FileNotFoundError(f"no photos in {folder / 'images'}")
    return found


def letterbox(rgb: np.ndarray, size: int = IMGSZ) -> tuple[np.ndarray, float, int, int]:
    """Long side to ``size``, grey bars around it. Returns (photo, ratio, top, left)."""
    h, w = rgb.shape[:2]
    r = size / max(h, w)
    nh, nw = round(h * r), round(w * r)
    out = np.full((size, size, 3), 114, dtype=np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    small = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_LINEAR)
    out[top : top + nh, left : left + nw] = small
    return out, r, top, left


def _iou(box: np.ndarray, others: np.ndarray) -> np.ndarray:
    low, high = np.maximum(box[:2], others[:, :2]), np.minimum(box[2:], others[:, 2:])
    inter = np.prod(np.clip(high - low, 0, None), axis=1)
    areas = np.prod(others[:, 2:] - others[:, :2], axis=1)
    return inter / np.maximum(np.prod(box[2:] - box[:2]) + areas - inter, 1e-9)


def add_unlabelled(labelled: np.ndarray, detected: np.ndarray, thr: float = 0.5) -> np.ndarray:
    """Labelled people plus detections that match nobody yet. An unlabelled person without a patch
    keeps a high score and swamps the loss (INRIA's training labels miss many)."""
    out = list(labelled.reshape(-1, 4))
    for box in detected.reshape(-1, 4):
        if not out or _iou(box, np.asarray(out)).max() < thr:
            out.append(box)
    return np.asarray(out, dtype=np.float32).reshape(-1, 4)


def load_photos(folder: Path, detect: Detector | None) -> tuple[list[TrainPhoto], int]:
    """Photos of ``<folder>/images`` with at least one labelled person, and how many had none.
    ``detect`` (None = labels only) adds unlabelled people."""
    photos, empty = [], 0
    for path in photos_in(folder):
        bgr = cv2.imread(str(path))
        if bgr is None:
            raise ValueError(f"cannot read {path}")
        native = read_people(label_file(path), *bgr.shape[:2])
        if not len(native):
            empty += 1
            continue
        rgb, r, top, left = letterbox(bgr[:, :, ::-1])
        people = (native * r + np.array([left, top, left, top])).astype(np.float32)
        if detect is not None:
            people = add_unlabelled(people, detect(rgb[:, :, ::-1].copy()))
        photos.append(TrainPhoto(path.name, rgb, people))
    return photos, empty
