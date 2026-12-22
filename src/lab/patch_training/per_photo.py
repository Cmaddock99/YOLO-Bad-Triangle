"""One patch per photo, shared by the people in it: the strongest version of the patch attack.

A universal patch has to work on every photo, so a model that survives it may only be surviving a weak
attacker. Here every photo gets its own patch, trained with gradients (``adam``) or without them
(``rs``, random search: the check for gradient masking).

A small patch only works where the detector's 32 px grid falls as it did in training, so the attack has
to see the very picture that is scored: pasted at the photo's own size, long side resized to 640, then
padded to 640 x 640 (``SCORE_PARAMS``: ultralytics' ``rect=False``). With the default ``rect=True`` the
padding depends on the other photos in the batch and these patches lose most of their effect. No random
changes: this is a digital attack on one known photo, not a claim about printed patches."""

from __future__ import annotations

import dataclasses
import math
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
import torch
import torch.nn.functional as F

from lab.fortify.patches import boxmax_loss, resize_patch
from lab.patch_training import random_search as rs
from lab.patch_training.data import IMGSZ
from lab.patch_training.losses import total_variation
from lab.patch_training.trainer import PERSON, HasScores
from lab.patch_training.validation import Spot, paste_as_scored, patch_to_bgr
from lab.placement import BasePlacement, tall_enough

GREY = 114
SCORE_PARAMS = {"rect": False}  # validation must pad like ``as_scored``
BUILT_IN_STARTS = ("random", "grey")


@dataclass(frozen=True)
class PhotoPatchConfig:
    """What changes a result's meaning has no default."""

    rungs: tuple[int, ...]  # step counts to report, each at least double the one before
    seed: int
    starts: tuple[str, ...]  # random | grey | a PNG path; each is one full run, the best counts
    optimizer: str  # adam | rs
    hinge_margin: float  # stop pushing a person's score below this logit
    defense: str  # only "none" until defenses have a gradient path (audit fix 7)
    patch_px: int = 100
    lr: float = 0.03
    tv_weight: float = 0.0
    check_every: int = 10  # adam: how often a patch is judged as it would be scored
    rs_alpha_init: float = 0.3

    def __post_init__(self) -> None:
        object.__setattr__(self, "rungs", tuple(int(r) for r in self.rungs))
        object.__setattr__(self, "starts", tuple(str(s) for s in self.starts))
        if self.optimizer not in ("adam", "rs"):
            raise ValueError(f"optimizer must be adam or rs, got {self.optimizer!r}")
        if self.defense != "none":
            raise ValueError(
                f"defense {self.defense!r}: attacking through a defense is not built yet, so this "
                "would attack the undefended model. Say defense: none if that is what you want"
            )
        if not self.rungs or self.rungs[0] < 1:
            raise ValueError(f"rungs must be positive step counts, got {self.rungs}")
        if any(b < 2 * a for a, b in zip(self.rungs, self.rungs[1:], strict=False)):
            raise ValueError(f"each rung must at least double the one before, got {self.rungs}")
        if not self.starts:
            raise ValueError("at least one start is needed")
        if self.patch_px < 1 or self.check_every < 1:
            raise ValueError("patch_px and check_every must be at least 1")
        if not 0 < self.rs_alpha_init <= 1:
            raise ValueError("rs_alpha_init must be in (0, 1]")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PhotoPatchConfig:
        fields = dataclasses.fields(cls)
        if unknown := sorted(set(raw) - {f.name for f in fields}):
            raise ValueError(f"unknown settings: {unknown}")
        required = {f.name for f in fields if f.default is dataclasses.MISSING}
        if missing := sorted(required - set(raw)):
            raise ValueError(f"these settings must be spelled out: {missing}")
        return cls(**raw)

    def to_dict(self) -> dict[str, Any]:
        out = dataclasses.asdict(self)
        return {**out, "rungs": list(self.rungs), "starts": list(self.starts)}


@dataclass(frozen=True)
class PhotoJob:
    """One photo and where its patch goes, in the photo's own pixels."""

    name: str
    bgr: np.ndarray
    spots: tuple[Spot, ...]
    boxes: np.ndarray  # (n, 4) xyxy of the people who carry the patch

    @property
    def small(self) -> tuple[int, int]:
        """(height, width) once the long side is 640, rounded up as ultralytics does."""
        h, w = self.bgr.shape[:2]
        r = IMGSZ / max(h, w)
        return min(math.ceil(h * r), IMGSZ), min(math.ceil(w * r), IMGSZ)

    @property
    def corner(self) -> tuple[int, int]:
        """(top, left) of the resized photo in the 640 x 640 picture."""
        top, left = (round((IMGSZ - side) / 2 - 0.1) for side in self.small)
        return top, left


@dataclass(frozen=True)
class PhotoResult:
    """``patches[r]`` is the best patch after ``rungs[r]`` steps over all starts, uint8 BGR."""

    name: str
    patches: np.ndarray  # (rungs, P, P, 3)
    starts: np.ndarray  # (starts, P, P, 3): what each run began with
    losses: np.ndarray  # (starts, 1 + rungs): as scored; column 0 = the start itself
    picked: np.ndarray  # (rungs,): the start each patch came from


def make_job(
    name: str,
    bgr: np.ndarray,
    people_xyxy: np.ndarray,
    placement: BasePlacement,
    min_person_px: float,
    rng: np.random.Generator | None = None,
) -> PhotoJob | None:
    """None when nobody in the photo is tall enough to carry a patch."""
    h, w = bgr.shape[:2]
    people = np.asarray(people_xyxy, float).reshape(-1, 4)
    people = people[tall_enough(people, h, w, min_person_px)]
    squares = placement.squares(people, h, w, rng)
    if not squares:
        return None
    rows = sorted({q.person for q in squares if q.person is not None})
    return PhotoJob(name, bgr, tuple(q.spot() for q in squares), people[rows])


def as_scored(job: PhotoJob, patch_bgr: np.ndarray) -> np.ndarray:
    """The 640 x 640 BGR picture the detector gets for this patch."""
    photo = paste_as_scored(job.bgr, patch_bgr, job.spots)
    (h, w), (top, left) = job.small, job.corner
    if photo.shape[:2] != (h, w):
        photo = cv2.resize(photo, (w, h), interpolation=cv2.INTER_LINEAR)
    out = np.full((IMGSZ, IMGSZ, 3), GREY, np.uint8)
    out[top : top + h, left : left + w] = photo
    return out


class PhotoAttack:
    def __init__(self, model: HasScores, cfg: PhotoPatchConfig, device: str = "cpu") -> None:
        self.model, self.cfg, self.device = model, cfg, device
        self._start_png = {s: self._read(s) for s in cfg.starts if s not in BUILT_IN_STARTS}

    def _read(self, path: str) -> np.ndarray:
        bgr = cv2.imread(path)
        if bgr is None:
            raise FileNotFoundError(f"cannot read the starting patch {path}")
        px = self.cfg.patch_px
        return bgr if bgr.shape[:2] == (px, px) else cv2.resize(bgr, (px, px))

    def _start(self, start: str, rng: np.random.Generator) -> np.ndarray:
        px = self.cfg.patch_px
        if start == "random":
            return rng.integers(0, 256, (px, px, 3), dtype=np.uint8)
        if start == "grey":
            return np.full((px, px, 3), 128, np.uint8)
        return self._start_png[start]

    def _tensor(self, bgr: np.ndarray) -> torch.Tensor:
        rgb = np.ascontiguousarray(bgr[:, :, ::-1])
        return torch.from_numpy(rgb).permute(2, 0, 1).float().div(255.0).to(self.device)

    # ------------------------------------------------------------ the loss

    def _losses(self, x: torch.Tensor, jobs: Sequence[PhotoJob]) -> torch.Tensor:
        """One loss per photo: the top score inside each patched person's box, over the margin."""
        out = self.model.scores(x)
        losses = []
        for row, job in enumerate(jobs):
            (h, w), (top, left) = job.small, job.corner
            ry, rx = h / job.bgr.shape[0], w / job.bgr.shape[1]
            boxes = job.boxes * [rx, ry, rx, ry] + [left, top, left, top]
            logits = out.logits[row : row + 1, PERSON]
            losses.append(boxmax_loss(logits, out.centers, [boxes], self.cfg.hinge_margin))
        return torch.stack(losses)

    def judge(self, jobs: Sequence[PhotoJob], patches: Sequence[np.ndarray]) -> np.ndarray:
        """Loss of each photo with its uint8 patch, on the picture that is scored."""
        with torch.no_grad():
            pictures = [self._tensor(as_scored(j, p)) for j, p in zip(jobs, patches, strict=True)]
            return self._losses(torch.stack(pictures), jobs).double().cpu().numpy()

    def render(self, job: PhotoJob, patch: torch.Tensor) -> torch.Tensor:
        """``as_scored`` with a gradient to ``patch`` (3, P, P) in [0, 1]."""
        photo = self._tensor(job.bgr)
        for top, left, side in job.spots:
            photo[:, top : top + side, left : left + side] = resize_patch(patch, side)
        (h, w), (top, left) = job.small, job.corner
        if photo.shape[1:] != (h, w):
            photo = F.interpolate(photo[None], size=(h, w), mode="bilinear", align_corners=False)[0]
        pad = (left, IMGSZ - w - left, top, IMGSZ - h - top)
        return F.pad(photo, pad, value=GREY / 255)

    # ------------------------------------------------------------ one start

    def _adam(
        self, jobs: Sequence[PhotoJob], first: list[np.ndarray], _: list[np.random.Generator]
    ) -> tuple[np.ndarray, np.ndarray]:
        cfg = self.cfg
        x = torch.stack([self._tensor(p) for p in first]).requires_grad_(True)
        opt = torch.optim.Adam([x], lr=cfg.lr)
        best, best_loss = list(first), self.judge(jobs, first)
        patches, losses = [], [best_loss.copy()]
        for step in range(1, cfg.rungs[-1] + 1):
            if best_loss.any():  # otherwise every photo is at the margin: nothing left to gain
                shown = [self.render(j, p) for j, p in zip(jobs, x, strict=True)]
                loss = self._losses(torch.stack(shown), jobs).sum()
                loss = loss + cfg.tv_weight * torch.stack([total_variation(p) for p in x]).sum()
                (x.grad,) = torch.autograd.grad(loss, x)
                opt.step()
                with torch.no_grad():
                    x.clamp_(0, 1)
                if step % cfg.check_every == 0 or step in cfg.rungs:
                    now = [patch_to_bgr(p) for p in x]
                    for i, value in enumerate(self.judge(jobs, now)):
                        if value < best_loss[i]:
                            best[i], best_loss[i] = now[i], value
            if step in cfg.rungs:
                patches.append(np.stack(best))
                losses.append(best_loss.copy())
        return np.stack(patches, 1), np.stack(losses, 1)

    def _random_search(
        self, jobs: Sequence[PhotoJob], first: list[np.ndarray], rngs: list[np.random.Generator]
    ) -> tuple[np.ndarray, np.ndarray]:
        """Every rung runs the whole large-to-small size schedule over its own steps, so a longer run
        is a real second try and not just the small-square tail of one schedule."""
        cfg = self.cfg
        best, best_loss = list(first), self.judge(jobs, first)
        patches, losses, done = [], [best_loss.copy()], 0
        for rung in cfg.rungs:
            for step in range(1, rung - done + 1):
                left = np.flatnonzero(best_loss).tolist()
                if not left:
                    break
                share = rs.area_share(step, rung - done, cfg.rs_alpha_init)
                side = rs.square_side(share, cfg.patch_px)
                tries = []
                for i in left:
                    old = torch.from_numpy(best[i]).permute(2, 0, 1).float() / 255
                    tries.append(patch_to_bgr(rs.propose(old, side, rngs[i]).flip(0)))
                for i, new, value in zip(
                    left, tries, self.judge([jobs[i] for i in left], tries), strict=True
                ):
                    if value < best_loss[i]:
                        best[i], best_loss[i] = new, value
            done = rung
            patches.append(np.stack(best))
            losses.append(best_loss.copy())
        return np.stack(patches, 1), np.stack(losses, 1)

    # ------------------------------------------------------------ all starts

    def run(self, jobs: Sequence[PhotoJob]) -> list[PhotoResult]:
        """Attack several photos at once. A photo's result doesn't depend on the others (apart from
        rounding in the model): each has its own patch and its own random numbers."""
        climb = self._adam if self.cfg.optimizer == "adam" else self._random_search
        begun, patches, losses = [], [], []
        for number, start in enumerate(self.cfg.starts):
            rngs = [
                np.random.default_rng([self.cfg.seed, number, zlib.crc32(j.name.encode())])
                for j in jobs
            ]
            first = [self._start(start, g) for g in rngs]
            got = climb(jobs, first, rngs)
            begun.append(np.stack(first))
            patches.append(got[0])
            losses.append(got[1])
        every, loss, first_all = np.stack(patches), np.stack(losses), np.stack(begun)
        out = []
        for i, job in enumerate(jobs):
            picked = loss[:, i, 1:].argmin(0)
            best = every[picked, i, np.arange(len(self.cfg.rungs))]
            out.append(PhotoResult(job.name, best, first_all[:, i], loss[:, i], picked))
        return out
