"""Placement rules on people. The lab has two torso rules that differ by a few pixels (scoring and
training); each is kept exactly as its results were made, so they are separate plugins."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from lab.placement.base import BasePlacement, Square, register_placement


def _check(scale: float, min_patch_px: int) -> None:
    if not 0 < scale <= 1 or min_patch_px < 1:
        raise ValueError(
            f"need 0 < scale <= 1 and min_patch_px >= 1, got {scale} and {min_patch_px}"
        )


def _boxes(people_xyxy: np.ndarray) -> list[tuple[float, ...]]:
    return [tuple(float(v) for v in b) for b in np.asarray(people_xyxy, float).reshape(-1, 4)]


def _smallest_first(boxes: list[tuple[float, ...]]) -> list[int]:
    return sorted(
        range(len(boxes)),
        key=lambda i: (boxes[i][2] - boxes[i][0]) * (boxes[i][3] - boxes[i][1]),
    )


@register_placement("torso_lab")
@dataclass
class TorsoLab(BasePlacement):
    """The scoring rule (``pretrained_patch`` all_persons_torso, ``fortify.patches.torso_squares``):
    truncated centre 35% down the box, smallest person first."""

    scale: float
    min_patch_px: int = 16
    name: str = field(default="torso_lab", init=False)

    def __post_init__(self) -> None:
        _check(self.scale, self.min_patch_px)

    def squares(
        self,
        people_xyxy: np.ndarray,
        height: int,
        width: int,
        rng: np.random.Generator | None = None,
    ) -> list[Square]:
        boxes = _boxes(people_xyxy)
        out = []
        for i in _smallest_first(boxes):
            x1, y1, x2, y2 = boxes[i]
            side = int(
                np.clip(round(self.scale * (y2 - y1)), self.min_patch_px, min(height, width))
            )
            cx, cy = int((x1 + x2) / 2), int(y1 + 0.35 * (y2 - y1))
            top = int(np.clip(cy - side // 2, 0, height - side))
            left = int(np.clip(cx - side // 2, 0, width - side))
            out.append(Square(top, left, side, i))
        return out


@register_placement("torso_trainer")
@dataclass
class TorsoTrainer(BasePlacement):
    """The patch trainer's rule (Adversarial_Patch ``universal_patch.placements``): rounded centre,
    label order, people under ``min_person_px`` skipped (the trainer uses 40 on 640 px photos), optional random size and position. The
    random draws come in the trainer's order (size, then x and y), so one seed gives its squares."""

    scale: float
    min_person_px: float = 0.0
    min_patch_px: int = 8
    scale_jitter: float = 0.0
    pos_jitter: float = 0.0
    name: str = field(default="torso_trainer", init=False)

    def __post_init__(self) -> None:
        _check(self.scale, self.min_patch_px)

    def squares(
        self,
        people_xyxy: np.ndarray,
        height: int,
        width: int,
        rng: np.random.Generator | None = None,
    ) -> list[Square]:
        if rng is None and (self.scale_jitter or self.pos_jitter):
            raise ValueError("random size or position needs an rng, so that runs can be repeated")
        out = []
        # not _boxes(): the trainer computes in the boxes' own precision (float32)
        for i, (x1, y1, x2, y2) in enumerate(np.asarray(people_xyxy).reshape(-1, 4)):
            h = float(y2 - y1)
            if h < self.min_person_px:
                continue
            s = self.scale
            if rng is not None and self.scale_jitter:
                s = self.scale * (1 + rng.uniform(-self.scale_jitter, self.scale_jitter))
            side = int(np.clip(round(s * h), self.min_patch_px, min(height, width)))
            dx, dy = 0.0, 0.0
            if rng is not None and self.pos_jitter:
                dx, dy = rng.uniform(-self.pos_jitter, self.pos_jitter, 2) * h
            cx, cy = (x1 + x2) / 2 + dx, y1 + 0.35 * h + dy
            top = int(np.clip(round(cy - side / 2), 0, height - side))
            left = int(np.clip(round(cx - side / 2), 0, width - side))
            out.append(Square(top, left, side, i))
        return out


@register_placement("anywhere_on_person")
@dataclass
class AnywhereOnPerson(BasePlacement):
    """``count`` squares per person at random spots inside the box (centred on an axis where the
    square is wider than the box). Smallest person first."""

    scale: float
    min_patch_px: int = 16
    count: int = 1
    name: str = field(default="anywhere_on_person", init=False)

    def __post_init__(self) -> None:
        _check(self.scale, self.min_patch_px)
        if self.count < 1:
            raise ValueError(f"count must be at least 1, got {self.count}")

    def squares(
        self,
        people_xyxy: np.ndarray,
        height: int,
        width: int,
        rng: np.random.Generator | None = None,
    ) -> list[Square]:
        if rng is None:
            raise ValueError("anywhere_on_person needs an rng, so that runs can be repeated")

        def start(low: float, high: float, side: int, limit: int) -> int:
            room = high - low - side
            at = low + (rng.uniform(0, room) if room > 0 else room / 2)
            return int(np.clip(round(at), 0, limit - side))

        boxes = _boxes(people_xyxy)
        out = []
        for i in _smallest_first(boxes):
            x1, y1, x2, y2 = boxes[i]
            side = int(
                np.clip(round(self.scale * (y2 - y1)), self.min_patch_px, min(height, width))
            )
            for _ in range(self.count):
                top = start(y1, y2, side, height)
                out.append(Square(top, start(x1, x2, side, width), side, i))
        return out
