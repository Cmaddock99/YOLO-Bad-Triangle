"""Fortify: train a detector against an adversary (the third leg of attack -> defend -> fortify).

``lab.fortify.trainer.FortifyTrainer`` fine-tunes an ultralytics YOLO detector while an adversary
perturbs part of every training batch. The people in a perturbed image keep their labels, so the
model learns to find them anyway. Adversaries are plugins (``lab.fortify.adversary``): any object
with ``perturb(images, targets, logits_fn) -> (images, stats)``, ``state_dict()`` and
``load_state_dict()``. The first is ``PatchPoolAdversary`` (Meta Adversarial Training, Metzen et al.
2021): a pool of universal patches that keeps training against the model, pasted on every person's
torso the way the lab's ``pretrained_patch`` attack (``all_persons_torso``) pastes them; optional
background patches (``bg_frac``) put the same patches where nobody is, with no label, and an optional
size range (``scale_range``) gives every patched photo its own patch size.
``NoAdversary`` is the plain fine-tune (the control).
"""

from lab.fortify.adversary import NoAdversary, PatchPoolAdversary, PatchPoolConfig
from lab.fortify.head_logits import HeadLogits, anchor_centers
from lab.fortify.patches import background_squares, boxmax_loss, paste, torso_squares

__all__ = [
    "HeadLogits",
    "NoAdversary",
    "PatchPoolAdversary",
    "PatchPoolConfig",
    "anchor_centers",
    "background_squares",
    "boxmax_loss",
    "paste",
    "torso_squares",
]
