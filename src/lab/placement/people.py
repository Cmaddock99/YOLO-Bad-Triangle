"""People from a photo's label file, and which of them are big enough to get a patch."""

from __future__ import annotations

from pathlib import Path

import numpy as np

PERSON = 0


def label_file(image_path: Path) -> Path:
    """``<set>/images/<name>.jpg`` -> ``<set>/labels/<name>.txt`` (the YOLO folder layout)."""
    return image_path.parent.parent / "labels" / f"{image_path.stem}.txt"


def read_people(path: Path, height: int, width: int, class_id: int = PERSON) -> np.ndarray:
    """(n, 4) xyxy pixel boxes of ``class_id`` in label order. A missing file is an error (it is not
    the same as a photo without people, which has an empty file)."""
    if not path.is_file():
        raise FileNotFoundError(f"no label file {path}; an empty file means nobody is in the photo")
    boxes = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 5:
            raise ValueError(f"{path}:{number}: want 'class cx cy w h', got {line!r}")
        if int(float(parts[0])) != class_id:
            continue
        cx, cy, w, h = (float(v) for v in parts[1:])
        boxes.append(
            (
                (cx - w / 2) * width,
                (cy - h / 2) * height,
                (cx + w / 2) * width,
                (cy + h / 2) * height,
            )
        )
    return np.asarray(boxes, dtype=float).reshape(-1, 4)


def tall_enough(
    people_xyxy: np.ndarray, height: int, width: int, min_person_px: float, imgsz: int = 640
) -> np.ndarray:
    """True for people at least ``min_person_px`` tall once the photo is resized to ``imgsz`` (long
    side), which is what the detector sees. The patch trainer skips the others too."""
    boxes = np.asarray(people_xyxy, dtype=float).reshape(-1, 4)
    return (boxes[:, 3] - boxes[:, 1]) * imgsz / max(height, width) >= min_person_px
