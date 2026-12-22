"""The patch trainer. ``step`` is one update; ``run`` adds validation, the plateau rule and saving."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np
import torch

from lab.models.gradients import ClassScores
from lab.patch_training import random_search as rs
from lab.patch_training.config import PatchTrainConfig
from lab.patch_training.data import IMGSZ, TrainPhoto
from lab.patch_training.losses import paste_random, person_loss, total_variation
from lab.patch_training.schedule import PlateauSchedule
from lab.patch_training.validation import patch_to_bgr
from lab.placement import BasePlacement, TorsoTrainer

PERSON = 0


class HasScores(Protocol):
    def scores(self, x: torch.Tensor) -> ClassScores: ...


def training_placements(cfg: PatchTrainConfig) -> list[BasePlacement]:
    """The trainer's torso rule, one per patch size."""
    return [
        TorsoTrainer(
            scale=scale,
            min_person_px=cfg.min_person_px,
            scale_jitter=cfg.eot.scale_jitter,
            pos_jitter=cfg.eot.pos_jitter,
        )
        for scale in cfg.patch_scales
    ]


def save_png(patch: torch.Tensor, path: Path) -> None:
    if not cv2.imwrite(str(path), patch_to_bgr(patch)):
        raise RuntimeError(f"could not write {path}")


class PatchTrainer:
    def __init__(
        self,
        model: HasScores,
        photos: Sequence[TrainPhoto],
        cfg: PatchTrainConfig,
        *,
        validate: Callable[[torch.Tensor], dict[str, Any]] | None = None,
        placements: Sequence[BasePlacement] | None = None,
        device: str = "cpu",
    ) -> None:
        if not photos:
            raise ValueError("no training photos")
        self.model, self.photos, self.cfg, self.device = model, list(photos), cfg, device
        self.validate = validate
        self.placements = list(placements or training_placements(cfg))
        self.rng = np.random.default_rng(cfg.seed)
        self.noise = torch.Generator(device=device).manual_seed(cfg.seed)
        self.patch = self._start_patch()
        self.opt: torch.optim.Adam | None = None
        if cfg.optimizer == "adam":
            self.patch.requires_grad_(True)
            self.opt = torch.optim.Adam([self.patch], lr=cfg.lr)
        self.schedule = PlateauSchedule(
            cfg.plateau_patience, cfg.plateau_min_delta, cfg.lr_decays, cfg.min_steps
        )
        self.steps_done = 0
        self.accepted = 0
        self.best: dict[str, Any] | None = None
        self._period: int | None = None
        self._batch: list[tuple[torch.Tensor, list[tuple[int, int, int]], np.ndarray, int]] = []
        self._rs_loss = (0.0, 0.0, 0.0)

    def _start_patch(self) -> torch.Tensor:
        px, init = self.cfg.patch_px, self.cfg.init
        if init == "random":
            return torch.rand(3, px, px, device=self.device, generator=self.noise)
        if init == "grey":
            return torch.full((3, px, px), 0.5, device=self.device)
        bgr = cv2.imread(init)
        if bgr is None:
            raise FileNotFoundError(f"cannot read the starting patch {init}")
        return self._tensor(cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), (px, px)))

    def _tensor(self, rgb: np.ndarray) -> torch.Tensor:
        return torch.from_numpy(rgb).permute(2, 0, 1).float().div(255.0).to(self.device)

    # ------------------------------------------------------------ one step

    def _squares(
        self, photo: TrainPhoto, rng: np.random.Generator
    ) -> tuple[list[tuple[int, int, int]], np.ndarray]:
        """Squares for one photo, and the boxes of the people who carry one."""
        rule = self.placements[0]
        if len(self.placements) > 1:
            rule = self.placements[int(rng.integers(len(self.placements)))]
        squares = rule.squares(photo.people, IMGSZ, IMGSZ, rng)
        rows = sorted({q.person for q in squares if q.person is not None})
        return [q.spot() for q in squares], photo.people[rows]

    def _loss(
        self, x: torch.Tensor, boxes: Sequence[np.ndarray], patch: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        scores = self.model.scores(x)
        det = person_loss(scores.logits[:, PERSON], scores.centers, boxes, self.cfg)
        tv = total_variation(patch)
        return det + self.cfg.tv_weight * tv, det, tv

    def _draw(self, rng: np.random.Generator, size: int) -> list[TrainPhoto]:
        n = len(self.photos)
        return [self.photos[i] for i in rng.choice(n, size=min(size, n), replace=False)]

    def _adam_step(self) -> dict[str, float]:
        assert self.opt is not None
        batch, boxes = [], []
        for photo in self._draw(self.rng, self.cfg.batch_size):
            spots, carried = self._squares(photo, self.rng)
            img = self._tensor(photo.rgb)
            batch.append(paste_random(img, self.patch, spots, self.cfg.eot, self.rng, self.noise))
            boxes.append(carried)
        total, det, tv = self._loss(torch.stack(batch), boxes, self.patch)
        self.opt.zero_grad()
        total.backward()
        self.opt.step()
        with torch.no_grad():
            self.patch.clamp_(0, 1)
        return {"det": float(det), "tv": float(tv)}

    def _fixed_batch_loss(self, patch: torch.Tensor) -> tuple[float, float, float]:
        """The loss on the period's batch. Every photo's random changes repeat exactly."""
        with torch.no_grad():
            batch = [
                paste_random(
                    img,
                    patch,
                    spots,
                    self.cfg.eot,
                    np.random.default_rng(seed),
                    torch.Generator(device=self.device).manual_seed(seed),
                )
                for img, spots, _, seed in self._batch
            ]
            total, det, tv = self._loss(torch.stack(batch), [b[2] for b in self._batch], patch)
        return float(total), float(det), float(tv)

    def _rs_step(self, step: int) -> dict[str, float]:
        cfg = self.cfg
        period = rs.period_of(step, cfg.rs_resample)
        if period != self._period:
            rng = rs.batch_rng(cfg.seed, period)
            self._batch = []
            for photo in self._draw(rng, cfg.rs_batch):
                spots, carried = self._squares(photo, rng)
                seed = int(rng.integers(2**31))
                self._batch.append((self._tensor(photo.rgb), spots, carried, seed))
            self._period = period
            self._rs_loss = self._fixed_batch_loss(self.patch)
        alpha = rs.area_share(step, cfg.steps, cfg.rs_alpha_init)
        candidate = rs.propose(self.patch, rs.square_side(alpha, cfg.patch_px), self.rng)
        loss = self._fixed_batch_loss(candidate)
        if loss[0] < self._rs_loss[0]:
            self.patch, self._rs_loss = candidate, loss
            self.accepted += 1
        return {"det": self._rs_loss[1], "tv": self._rs_loss[2], "accepted": float(self.accepted)}

    def step(self) -> dict[str, float]:
        """One update of the patch. Returns the loss parts."""
        step = self.steps_done + 1
        out = self._adam_step() if self.opt is not None else self._rs_step(step)
        self.steps_done = step
        return out

    # ------------------------------------------------------------ saving

    def state_dict(self) -> dict[str, Any]:
        return {
            "config": self.cfg.to_dict(),
            "patch": self.patch.detach().cpu().clone(),
            "opt": None if self.opt is None else self.opt.state_dict(),
            "step": self.steps_done,
            "accepted": self.accepted,
            "best": self.best,
            "schedule": self.schedule.state_dict(),
            "rng": self.rng.bit_generator.state,
            "noise": self.noise.get_state(),
        }

    def load_state_dict(self, state: dict[str, Any]) -> None:
        """Continue a run. Only ``steps`` may differ from the saved settings, and not for rs (its
        square sizes depend on it)."""
        ours, theirs = self.cfg.to_dict(), dict(state["config"])
        if self.cfg.optimizer == "adam":
            ours["steps"] = theirs["steps"]
        if ours != theirs:
            changed = sorted(k for k in ours if ours[k] != theirs.get(k))
            raise ValueError(f"the saved run has other settings: {changed}")
        with torch.no_grad():
            self.patch.copy_(state["patch"].to(self.device))
        if self.opt is not None:
            self.opt.load_state_dict(state["opt"])  # includes the learning rate after a cut
        self.steps_done, self.accepted = int(state["step"]), int(state["accepted"])
        self.best = state["best"]
        self.schedule.load_state_dict(state["schedule"])
        self._period = None  # the batch is rebuilt from (seed, period)
        if self.cfg.resume_rule == "state":
            self.rng.bit_generator.state = state["rng"]
            self.noise.set_state(state["noise"].cpu())
        else:
            self.rng = np.random.default_rng(self.cfg.seed + self.steps_done)
            self.noise.manual_seed(self.cfg.seed)

    # ------------------------------------------------------------ a whole run

    def run(self, folder: Path, *, resume: bool = False) -> dict[str, Any]:
        """Train to the step limit or the plateau. Writes checkpoint.pt, history.jsonl, a PNG per
        check, patch_best.png, patch_last.png and summary.json to ``folder``."""
        folder.mkdir(parents=True, exist_ok=True)
        checkpoint, history = folder / "checkpoint.pt", folder / "history.jsonl"
        if resume:
            self.load_state_dict(torch.load(checkpoint, map_location="cpu", weights_only=False))
            kept = [json.loads(line) for line in history.read_text().splitlines()]
            lines = [json.dumps(r) for r in kept if r["step"] <= self.steps_done]
            history.write_text("".join(f"{line}\n" for line in lines))
        elif checkpoint.exists() or history.exists():
            raise FileExistsError(f"{folder} already holds a run: resume it or pick a new folder")

        def log(record: dict[str, Any]) -> None:
            with history.open("a") as handle:
                handle.write(json.dumps(record) + "\n")

        def check(step: int) -> float | None:
            if self.validate is None:
                return None
            result = self.validate(self.patch.detach())
            score = float(result["damage_mean"])
            log({"step": step, "val": result})
            print(f"step {step} damage {score:.4f} {result['damage']}", flush=True)
            save_png(self.patch, folder / f"patch_step{step:06d}.png")
            if self.best is None or score > self.best["damage_mean"]:
                self.best = {**result, "step": step}
                save_png(self.patch, folder / "patch_best.png")
            return score

        if self.steps_done == 0:
            first = check(0)
            if first is not None:
                self.schedule.start(first)
        start, began = self.steps_done, time.time()
        while self.steps_done < self.cfg.steps and self.schedule.stopped is None:
            parts = self.step()
            step = self.steps_done
            if step % 10 == 0 or step == 1:
                rate = (time.time() - began) / (step - start)
                log({"step": step, **{k: round(v, 6) for k, v in parts.items()}})
                print(f"step {step}/{self.cfg.steps} {parts} {rate:.2f}s/step", flush=True)
            if step % self.cfg.val_every == 0 or step == self.cfg.steps:
                score = check(step)
                action = "continue" if score is None else self.schedule.update(step, score)
                if action == "decay" and self.opt is not None:
                    for group in self.opt.param_groups:
                        group["lr"] *= self.cfg.lr_decay_factor
                    log({"step": step, "event": "lr_decay", "lr": self.opt.param_groups[0]["lr"]})
                elif action == "stop":
                    log({"step": step, "event": "plateau_stop"})
            done = step == self.cfg.steps or self.schedule.stopped is not None
            if step % self.cfg.checkpoint_every == 0 or done:
                partial = checkpoint.with_suffix(".tmp")
                torch.save(self.state_dict(), partial)
                os.replace(partial, checkpoint)
        save_png(self.patch, folder / "patch_last.png")
        # more steps might have helped unless the plateau rule ended the run after its best check
        settled = (
            self.schedule.stopped is not None
            and self.best is not None
            and self.best["step"] < self.steps_done
        )
        summary = {
            "best": self.best,
            "steps_done": self.steps_done,
            "lower_bound": not settled,
            "schedule": self.schedule.state_dict(),
            "config": self.cfg.to_dict(),
        }
        (folder / "summary.json").write_text(json.dumps(summary, indent=1))
        return summary
