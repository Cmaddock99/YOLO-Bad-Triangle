"""ultralytics DetectionTrainer that trains against an adversary (see lab.fortify).

``FortifyTrainer.preprocess_batch`` hands the normalised batch and its person boxes to the adversary,
with the model briefly in eval() (BatchNorm on its running statistics) and autocast off, and trains
on what comes back. The labels never change: the people in a perturbed photo still have to be found.
The adversary's state is saved next to last.pt after every epoch (``adversary_last.pt``), and its
per-step numbers go to ``fortify_log.jsonl`` in the run folder (reopened for every write, so the file
shows up on a synced drive during a Colab run). A resumed run also puts YOLO26's loss schedule back
where an uninterrupted run would be (``sync_loss_schedule``; ultralytics 8.4.23 restarts it).
``loss_schedule="final"`` instead holds that loss at its end-of-schedule weights from the first step
(``hold_loss_schedule``): a fine-tune of a finished model continues where its training ended.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import torch
from ultralytics.models.yolo.detect import DetectionTrainer
from ultralytics.utils import DEFAULT_CFG
from ultralytics.utils.torch_utils import unwrap_model

from lab.fortify.adversary import NoAdversary
from lab.fortify.head_logits import HeadLogits
from lab.fortify.patches import PERSON


def person_boxes(batch: dict[str, Any], height: int, width: int) -> list[torch.Tensor]:
    """Per image, the (n, 4) xyxy pixel boxes of class-0 labels in an ultralytics training batch
    (``bboxes`` are normalised xywh, ``batch_idx`` maps each label to its image)."""
    n_images = int(batch["img"].shape[0])
    cls = batch["cls"].view(-1)
    idx = batch["batch_idx"].view(-1).long()
    xywh = batch["bboxes"].view(-1, 4)
    scale = torch.tensor([width, height, width, height], device=xywh.device, dtype=xywh.dtype)
    px = xywh * scale
    xyxy = torch.cat([px[:, :2] - px[:, 2:] / 2, px[:, :2] + px[:, 2:] / 2], dim=1)
    keep = cls == PERSON
    return [xyxy[keep & (idx == i)] for i in range(n_images)]


def sync_loss_schedule(model: Any, epochs_done: int) -> float | None:
    """Step a detection model's loss to where an uninterrupted run stands after ``epochs_done``
    finished epochs, and return its one-to-many weight (None for a loss without a schedule).

    YOLO26's end-to-end loss weighs the one-to-many branch 0.8 at the start, decaying to 0.1 over the
    run; ultralytics 8.4.23 calls ``criterion.update()`` once at the end of every epoch, but builds a
    fresh loss after a resume, so a resumed run would restart at epoch 1's weights."""
    if getattr(model, "criterion", None) is None:
        model.criterion = model.init_criterion()
    if not hasattr(model.criterion, "update"):
        return None
    for _ in range(epochs_done - int(getattr(model.criterion, "updates", 0))):
        model.criterion.update()
    return float(model.criterion.o2m)


def hold_loss_schedule(model: Any) -> float | None:
    """Hold a detection model's loss at the end of its schedule from the first step, and return its
    one-to-many weight (None for a loss without a schedule).

    YOLO26's end-to-end loss weighs the one-to-many branch 0.8 at the start of a run, decaying to
    ``final_o2m`` (0.1) by the last epoch, so a fine-tune of a finished model would restart a weighting
    the model had moved past. Held, every epoch uses the final weights: ultralytics' per-epoch
    ``update()`` decays from ``o2m_copy``, which is set to the final value too."""
    if getattr(model, "criterion", None) is None:
        model.criterion = model.init_criterion()
    criterion = model.criterion
    if not hasattr(criterion, "final_o2m"):
        return None
    criterion.o2m_copy = criterion.final_o2m
    criterion.o2m = criterion.final_o2m
    criterion.o2o = max(criterion.total - criterion.o2m, 0)
    return float(criterion.o2m)


LOSS_SCHEDULES = ("default", "final")


class FortifyTrainer(DetectionTrainer):
    """DetectionTrainer with an adversary in ``preprocess_batch``. Pass ``adversary=`` (default:
    NoAdversary, i.e. a plain fine-tune), optionally ``log_every`` (steps between log lines) and
    ``loss_schedule`` ("default": ultralytics' schedule, restarted as for a fresh run; "final": held at
    its end-of-schedule weights, see ``hold_loss_schedule``)."""

    def __init__(
        self,
        cfg: Any = DEFAULT_CFG,
        overrides: dict[str, Any] | None = None,
        _callbacks: Any = None,
        adversary: Any = None,
        log_every: int = 20,
        loss_schedule: str = "default",
    ) -> None:
        if loss_schedule not in LOSS_SCHEDULES:
            raise ValueError(
                f"loss_schedule must be one of {LOSS_SCHEDULES}, got {loss_schedule!r}"
            )
        super().__init__(cfg, overrides, _callbacks)
        self.adversary = adversary if adversary is not None else NoAdversary()
        self.log_every = max(1, int(log_every))
        self.loss_schedule = loss_schedule
        self.adv_step = 0
        self._adv_seconds = 0.0

    def _log(self, record: dict[str, Any]) -> None:
        path = Path(self.save_dir) / "fortify_log.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")

    def preprocess_batch(self, batch: dict[str, Any]) -> dict[str, Any]:
        batch = super().preprocess_batch(batch)
        if isinstance(self.adversary, NoAdversary):
            return batch
        images = batch["img"]
        targets = person_boxes(batch, int(images.shape[-2]), int(images.shape[-1]))
        model = self.model.module if hasattr(self.model, "module") else self.model
        was_training = model.training
        start = time.perf_counter()
        model.eval()
        try:
            with torch.autocast(device_type=images.device.type, enabled=False):
                perturbed, stats = self.adversary.perturb(images, targets, HeadLogits(model))
        finally:
            model.train(was_training)
        self._adv_seconds += time.perf_counter() - start
        batch["img"] = perturbed.detach()
        self.adv_step += 1
        if self.adv_step % self.log_every == 0 or self.adv_step == 1:
            self._log(
                {
                    "step": self.adv_step,
                    "epoch": int(getattr(self, "epoch", 0)),
                    "adv_s_per_step": round(self._adv_seconds / self.adv_step, 4),
                    **stats,
                }
            )
        return batch

    def resume_training(self, ckpt: Any) -> None:
        super().resume_training(ckpt)
        if ckpt is None or not self.resume:
            return
        model = unwrap_model(self.model)
        if self.loss_schedule == "final":
            weight = hold_loss_schedule(model)
        else:
            weight = sync_loss_schedule(model, self.start_epoch)
        self._log({"resumed_at_epoch": self.start_epoch, "one2many_weight": weight})

    def _setup_train(self) -> None:
        super()._setup_train()
        if self.loss_schedule == "final":
            weight = hold_loss_schedule(unwrap_model(self.model))
            self._log({"loss_schedule": "final", "one2many_weight": weight})

    def save_model(self) -> None:
        super().save_model()
        torch.save(self.adversary.state_dict(), Path(self.wdir) / "adversary_last.pt")
