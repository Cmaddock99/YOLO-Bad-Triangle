"""Clean-teacher distillation for fortify runs (UDFA / KDAT style; off unless a weight is set).

A frozen copy of a detector (the *teacher*, normally the stock model the run starts from) sees the CLEAN
version of every training batch, before the adversary perturbs it. The student (the model being trained)
sees the batch as trained on (patched or not), and two extra loss terms pull it toward the teacher:

* ``feat``: mean squared difference between the student's and the teacher's Detect-head inputs (the
  neck's P3/P4/P5 maps), averaged within each level and summed over levels. On a clean photo this keeps
  the student's features where the teacher had them (UDFA's L_fea3); on a patched photo it asks the
  student to see what the teacher saw without the patch (UDFA's L_fea1, KDAT's L_FM without its mask).
* ``logit``: mean squared difference between the student's and the teacher's class probabilities from
  the branch stock inference reports (YOLO26: one2one), re-run on the student's live head inputs so
  the gradient reaches the backbone (in training mode ultralytics feeds the one2one branch detached
  features). Same anchor grid for both models, so no matching is needed.

BatchNorm: the student trains in train mode, so its layers normalise with the current batch's statistics.
A teacher on its running statistics would differ from an identical student by that alone (probe K1,
2026-12-16: 0.33 on 32 training photos, more than the 0.12-0.18 a whole hardening run drifts), and the loss
would mostly chase the train/eval gap. So by default (``bn="batch"``) the teacher also normalises with
its (clean) batch's statistics, with BatchNorm momentum 0 so its running statistics never change;
``bn="running"`` keeps the teacher in eval mode.

``Distiller.extra_loss`` returns ``weight_feat * feat + weight_logit * logit`` (fp32) plus its parts;
the trainer adds it to the detection loss, scaled by the batch size like ultralytics' own loss items.
The teacher is never trained and never saved; the student's checkpoints stay plain ultralytics files.
"""

from __future__ import annotations

from typing import Any

import torch
import torch.nn as nn

from lab.fortify.head_logits import detect_head


def load_teacher(weights: str, device: torch.device | str) -> nn.Module:
    """A frozen fp32 copy of the detector in ``weights`` (eval mode, no gradients)."""
    from ultralytics.nn.tasks import load_checkpoint

    model, _ = load_checkpoint(weights, device="cpu")
    model = model.float().to(device).eval()
    for p in model.parameters():
        p.requires_grad_(False)
    return model


def head_inputs(model: nn.Module, x: torch.Tensor) -> list[torch.Tensor]:
    """Run ``model`` on ``x`` and return the Detect head's input maps (P3..P5)."""
    grabbed: dict[str, list[torch.Tensor]] = {}
    head = detect_head(model)

    def grab(module: Any, inputs: tuple) -> None:
        grabbed["feats"] = list(inputs[0])

    handle = head.register_forward_pre_hook(grab)
    try:
        model(x)
    finally:
        handle.remove()
    return grabbed["feats"]


def stock_branch(head: nn.Module) -> dict[str, Any]:
    return head.one2one if getattr(head, "end2end", False) else head.one2many


def class_probs(head: nn.Module, feats: list[torch.Tensor]) -> torch.Tensor:
    """(B, nc, A) class probabilities of the branch stock inference reports, from head inputs."""
    return head.forward_head(feats, **stock_branch(head))["scores"].float().sigmoid()


def feature_loss(student: list[torch.Tensor], teacher: list[torch.Tensor]) -> torch.Tensor:
    """Sum over levels of the mean squared difference (fp32)."""
    if len(student) != len(teacher):
        raise ValueError(f"{len(student)} student levels vs {len(teacher)} teacher levels")
    total = torch.zeros((), device=student[0].device)
    for s, t in zip(student, teacher, strict=True):
        if s.shape != t.shape:
            raise ValueError(f"level shapes differ: {tuple(s.shape)} vs {tuple(t.shape)}")
        total = total + (s.float() - t.float()).pow(2).mean()
    return total


def logit_loss(student_probs: torch.Tensor, teacher_probs: torch.Tensor) -> torch.Tensor:
    if student_probs.shape != teacher_probs.shape:
        raise ValueError(f"{tuple(student_probs.shape)} vs {tuple(teacher_probs.shape)}")
    return (student_probs.float() - teacher_probs.float()).pow(2).mean()


BN_MODES = ("batch", "running")


class Distiller:
    """Holds the frozen teacher and the clean-batch targets of the current step.

    ``set_clean(images)`` runs the teacher on the clean batch (no gradients); ``extra_loss(feats,
    head)`` compares the student's live head inputs with those targets."""

    def __init__(
        self,
        teacher: nn.Module,
        weight_feat: float = 0.0,
        weight_logit: float = 0.0,
        bn: str = "batch",
    ):
        if bn not in BN_MODES:
            raise ValueError(f"bn must be one of {BN_MODES}, got {bn!r}")
        if weight_feat < 0 or weight_logit < 0:
            raise ValueError("distillation weights must be >= 0")
        if weight_feat == 0 and weight_logit == 0:
            raise ValueError("a Distiller needs a positive weight (leave it out to switch it off)")
        self.teacher = teacher
        self.bn = bn
        if bn == "batch":
            for module in teacher.modules():
                if isinstance(module, nn.modules.batchnorm._BatchNorm):
                    module.momentum = 0.0  # batch statistics in the forward, running ones untouched
            teacher.train()
        else:
            teacher.eval()
        self.weight_feat = float(weight_feat)
        self.weight_logit = float(weight_logit)
        self._feats: list[torch.Tensor] | None = None
        self._probs: torch.Tensor | None = None

    @torch.no_grad()
    def set_clean(self, images: torch.Tensor) -> None:
        with torch.autocast(device_type=images.device.type, enabled=False):
            feats = head_inputs(self.teacher, images.float())
            self._feats = [f.detach() for f in feats]
            self._probs = (
                class_probs(detect_head(self.teacher), self._feats)
                if self.weight_logit > 0
                else None
            )

    def extra_loss(
        self, student_feats: list[torch.Tensor], student_head: nn.Module
    ) -> tuple[torch.Tensor, dict[str, float]]:
        if self._feats is None:
            raise RuntimeError("set_clean() must run on this step's clean batch first")
        feat = feature_loss(student_feats, self._feats)
        total = self.weight_feat * feat
        stats = {"kd_feat": round(float(feat.detach()), 6)}
        if self.weight_logit > 0:
            assert self._probs is not None
            with torch.autocast(device_type=student_feats[0].device.type, enabled=False):
                probs = class_probs(student_head, [f.float() for f in student_feats])
            logit = logit_loss(probs, self._probs)
            total = total + self.weight_logit * logit
            stats["kd_logit"] = round(float(logit.detach()), 8)
        self._feats, self._probs = None, None  # one use per batch
        return total, stats
