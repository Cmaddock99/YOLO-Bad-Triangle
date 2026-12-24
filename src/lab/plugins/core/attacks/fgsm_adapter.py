from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
import torch
import torch.nn.functional as F

from lab.attacks.base_attack import BaseAttack
from lab.attacks.framework_registry import register_attack_plugin
from lab.attacks.objective import AttackObjective
from lab.config.contracts import (
    ATTACK_OBJECTIVE_CLASS_HIDE,
    ATTACK_OBJECTIVE_TARGET_CLASS,
    ATTACK_OBJECTIVE_UNTARGETED,
    PIXEL_MAX,
)

LOGGER = logging.getLogger(__name__)

GRADIENT_LEGACY = "legacy"
GRADIENT_SCORES = "scores"
GRADIENT_PATHS = (GRADIENT_LEGACY, GRADIENT_SCORES)


class FGSMAttack:
    """Core FGSM gradient-based attack (no legacy base).

    ``gradient_path`` picks where the loss gets its numbers:

    - ``legacy`` (default): the raw output of the ultralytics model. Fine on YOLOv8 and YOLO11. On an
      end-to-end model (YOLO26) the reported detections carry no gradient, so the loss reads the
      model's side outputs instead and can miss them; a warning says so. The two class goals (hide
      a class, turn into a class) have no legacy loss there at all, so they take ``scores``.
    - ``scores``: ``BaseModel.scores``, the confidences the detector reports, with gradients. The
      loss formulas are the same, so on YOLOv8 both paths take the same step.

    ``used_path`` is the path the last loss really took; the run record reports that one.
    """

    def __init__(
        self,
        epsilon: float = 0.01,
        *,
        objective: AttackObjective | None = None,
        gradient_path: str = GRADIENT_LEGACY,
    ):
        self.epsilon = float(epsilon)
        if self.epsilon <= 0.0:
            raise ValueError("epsilon must be > 0.")
        self.objective = objective or AttackObjective()
        if gradient_path not in GRADIENT_PATHS:
            raise ValueError(
                f"gradient_path must be one of {GRADIENT_PATHS}, got {gradient_path!r}"
            )
        self.gradient_path = gradient_path
        self.used_path = gradient_path
        self._warned_end2end = False
        LOGGER.info("FGSM attack initialized (epsilon=%s)", self.epsilon)

    @staticmethod
    def _iter_output_tensors(outputs: Any) -> list[torch.Tensor]:
        if isinstance(outputs, torch.Tensor):
            return [outputs]
        if isinstance(outputs, dict):
            tensors: list[torch.Tensor] = []
            for value in outputs.values():
                tensors.extend(FGSMAttack._iter_output_tensors(value))
            return tensors
        if isinstance(outputs, (list, tuple)):
            tensors = []
            for value in outputs:
                tensors.extend(FGSMAttack._iter_output_tensors(value))
            return tensors
        return []

    @staticmethod
    def _resolve_torch_model(model: Any) -> torch.nn.Module:
        ensure = getattr(model, "_ensure_loaded", None)
        if callable(ensure):
            ensure()
        model_obj = getattr(model, "_model", model)
        torch_model = getattr(model_obj, "model", model_obj)
        if not isinstance(torch_model, torch.nn.Module):
            raise TypeError("FGSMAttack requires a torch.nn.Module-compatible model.")
        return torch_model

    @staticmethod
    def _is_end2end(torch_model: Any) -> bool:
        layers = getattr(torch_model, "model", None)
        head = layers[-1] if isinstance(layers, torch.nn.Sequential) and len(layers) else None
        return bool(getattr(head, "end2end", False))

    def _path_for(self, model: Any, torch_model: Any) -> str:
        """The path this objective takes on this model.

        The legacy loss reads class scores from the first raw output. An end-to-end model puts its
        final detections there (300 rows, no gradient), so a class goal has nothing to follow: it
        takes the scores the detector reports instead."""
        if (
            self.gradient_path != GRADIENT_LEGACY
            or self.objective.mode == ATTACK_OBJECTIVE_UNTARGETED
            or not self._is_end2end(torch_model)
        ):
            return self.gradient_path
        if not callable(getattr(model, "scores", None)):
            raise TypeError(
                "a class goal on an end-to-end model (YOLO26) needs a model plugin with scores(), "
                f"got {type(model).__name__}"
            )
        if not self._warned_end2end:
            self._warned_end2end = True
            LOGGER.warning(
                "%s: this is an end-to-end model (YOLO26), where the legacy loss has no class scores. "
                "The goal '%s' follows the scores the detector reports (gradient_path='scores').",
                type(self).__name__,
                self.objective.mode,
            )
        return GRADIENT_SCORES

    def _warn_if_end2end(self, torch_model: Any) -> None:
        """Say once that the legacy loss can't see this model's detections."""
        if self._warned_end2end or not self._is_end2end(torch_model):
            return
        self._warned_end2end = True
        LOGGER.warning(
            "%s: this is an end-to-end model (YOLO26). The legacy loss gets no gradient from the "
            "detections it reports, only from side outputs, so a weak result here says nothing about "
            "the model. FGSM, PGD and EOT-PGD can use gradient_path='scores'.",
            type(self).__name__,
        )

    def _loss_at(
        self,
        x: torch.Tensor,
        *,
        model: Any,
        torch_model: torch.nn.Module,
        target: torch.Tensor | None = None,
    ) -> torch.Tensor:
        """The loss to climb at ``x``, through the chosen gradient path."""
        self.used_path = (
            self.gradient_path if target is not None else self._path_for(model, torch_model)
        )
        if self.used_path == GRADIENT_LEGACY:
            self._warn_if_end2end(torch_model)
            return self._compute_loss(torch_model(x), image=x, target=target)
        if target is not None:
            raise ValueError(
                "target= compares raw model outputs, so it needs gradient_path='legacy'"
            )
        return self._scores_loss(x, model)

    def _scores_loss(self, x: torch.Tensor, model: Any) -> torch.Tensor:
        scores = getattr(model, "scores", None)
        if not callable(scores):
            raise TypeError(
                f"gradient_path='scores' needs a model plugin with scores(), got {type(model).__name__}"
            )
        return self._confidence_loss(torch.sigmoid(scores(x).logits.float()))

    def _confidence_loss(self, conf: torch.Tensor) -> torch.Tensor:
        """The three objectives of ``_compute_loss``, on class confidences (B, nc, A)."""
        if self.objective.mode == ATTACK_OBJECTIVE_UNTARGETED:
            return -self._topk_mean(conf.amax(dim=1))
        classes = int(conf.shape[1])
        target_class = int(self.objective.target_class or 0)
        if not 0 <= target_class < classes:
            raise ValueError(f"target_class {target_class} out of range for {classes} classes")
        wanted = conf[:, target_class].mean()
        if self.objective.mode == ATTACK_OBJECTIVE_TARGET_CLASS:
            return wanted
        if self.objective.mode == ATTACK_OBJECTIVE_CLASS_HIDE:
            if classes == 1:
                return -wanted
            others = conf[:, [c for c in range(classes) if c != target_class]].mean()
            return -wanted + self.objective.preserve_weight * others
        raise ValueError(f"Unsupported objective mode: {self.objective.mode}")

    def _compute_loss(
        self,
        outputs: Any,
        *,
        image: torch.Tensor,
        target: torch.Tensor | None = None,
    ) -> torch.Tensor:
        tensor_outputs = self._iter_output_tensors(outputs)
        if target is not None and tensor_outputs:
            return F.mse_loss(tensor_outputs[0].float(), target.float())

        if self.objective.mode == ATTACK_OBJECTIVE_UNTARGETED:
            return self._untargeted_loss(tensor_outputs=tensor_outputs, outputs=outputs)

        class_logits = self._extract_class_logits(tensor_outputs)
        if class_logits is None:
            return self._untargeted_loss(tensor_outputs=tensor_outputs, outputs=outputs)

        target_class = int(self.objective.target_class or 0)
        max_classes = int(class_logits.shape[-1])
        if target_class < 0 or target_class >= max_classes:
            raise ValueError(
                f"target_class {target_class} out of range for logits size {max_classes}"
            )
        target_logit = class_logits[..., target_class].mean()

        if self.objective.mode == ATTACK_OBJECTIVE_TARGET_CLASS:
            return target_logit

        if self.objective.mode == ATTACK_OBJECTIVE_CLASS_HIDE:
            if max_classes <= 1:
                return -target_logit
            other_idx = [idx for idx in range(max_classes) if idx != target_class]
            other_logits = class_logits[..., other_idx].mean()
            return -target_logit + (self.objective.preserve_weight * other_logits)

        raise ValueError(f"Unsupported objective mode: {self.objective.mode}")

    @staticmethod
    def _anchor_confidence(tensors: list[torch.Tensor]) -> torch.Tensor | None:
        """Per-anchor detection confidence (B, N) for channels-first YOLO outputs, else None.

        YOLOv8/YOLO11 eval output is (B, 4 + nc, N) with sigmoid class scores in channels 4:.
        There is no objectness column, so ``out[..., 4]`` (the YOLOv5 convention) would index
        anchor #4 instead. Only the first 3-D tensor is inspected (the decoded prediction), and
        only the channels-first layout is recognised; callers keep their legacy path otherwise.
        """
        for out in tensors:
            if out.ndim != 3:
                continue
            channels, anchors = int(out.shape[1]), int(out.shape[2])
            if channels > 6 and channels <= anchors:
                return out[:, 4:, :].float().amax(dim=1)
            return None
        return None

    @staticmethod
    def _topk_mean(conf: torch.Tensor, k: int = 100) -> torch.Tensor:
        k = max(1, min(int(k), int(conf.shape[-1])))
        return conf.topk(k, dim=-1).values.mean()

    def _untargeted_loss(self, *, tensor_outputs: list[torch.Tensor], outputs: Any) -> torch.Tensor:
        anchor_conf = self._anchor_confidence(tensor_outputs)
        if anchor_conf is not None:
            # Suppress the strongest detections: mean of the top-100 per-anchor confidences.
            return -self._topk_mean(anchor_conf)
        if tensor_outputs:
            confidence_terms: list[torch.Tensor] = []
            for out in tensor_outputs:
                if out.ndim >= 3 and out.shape[-1] >= 5:
                    confidence_terms.append(out[..., 4].float().mean())
            if confidence_terms:
                return -torch.stack(confidence_terms).mean()

            LOGGER.debug(
                "FGSM using fallback untargeted loss (no confidence axis found in model output)."
            )
            return -torch.stack([out.float().mean() for out in tensor_outputs]).mean()

        if isinstance(outputs, (list, tuple)) and outputs:
            first = outputs[0]
            logits = getattr(first, "logits", None)
            if isinstance(logits, torch.Tensor):
                return logits.float().mean()
            pred = getattr(first, "pred", None)
            if isinstance(pred, torch.Tensor):
                return pred.float().mean()
            boxes = getattr(first, "boxes", None)
            if boxes is not None:
                box_data = getattr(boxes, "data", None)
                if isinstance(box_data, torch.Tensor):
                    return box_data.float().mean()
            probs = getattr(first, "probs", None)
            if isinstance(probs, torch.Tensor):
                return probs.float().mean()

        raise TypeError(
            "Unable to compute FGSM loss from model outputs (no differentiable tensor found)."
        )

    @staticmethod
    def _extract_class_logits(tensors: list[torch.Tensor]) -> torch.Tensor | None:
        for out in tensors:
            if out.ndim == 3:
                if out.shape[1] > 6:
                    if out.shape[-1] > 6:
                        LOGGER.debug(
                            "_extract_class_logits: ambiguous tensor shape %s — "
                            "treating dim-1 as channel axis (BCHW convention).",
                            list(out.shape),
                        )
                    return out[:, 4:, :].permute(0, 2, 1).float()
                if out.shape[-1] > 6:
                    return out[..., 5:].float()
        return None

    @staticmethod
    def _tensor_to_uint8_rgb(image_tensor: torch.Tensor) -> np.ndarray:
        return (
            np.rint(image_tensor.squeeze(0).permute(1, 2, 0).cpu().numpy() * 255.0)
            .clip(0, 255)
            .astype(np.uint8)
        )

    def _apply_to_tensor(
        self,
        image: torch.Tensor,
        model: Any,
        target: torch.Tensor | None = None,
    ) -> torch.Tensor:
        torch_model = self._resolve_torch_model(model)

        if image.device.type in {"cpu", "mps"}:
            device = image.device
        else:
            try:
                device = next(torch_model.parameters()).device
            except StopIteration:
                device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")

        torch_model = torch_model.to(device)
        image = image.to(device)
        if target is not None:
            target = target.to(device)

        base_image = image.clone().detach()
        _, _, orig_h, orig_w = base_image.shape
        stride = int(getattr(torch_model, "stride", torch.tensor([32])).max().item())
        pad_h = (stride - (orig_h % stride)) % stride
        pad_w = (stride - (orig_w % stride)) % stride
        if pad_h or pad_w:
            base_image = F.pad(base_image, (0, pad_w, 0, pad_h), mode="replicate")
        image = base_image.clone().detach().requires_grad_(True)

        torch_model.zero_grad(set_to_none=True)
        with torch.inference_mode(False), torch.enable_grad():
            loss = self._loss_at(image, model=model, torch_model=torch_model, target=target)
            loss.backward()

        if image.grad is None:
            raise RuntimeError("FGSM failed: image gradients are unavailable.")

        grad = image.grad
        _, _, padded_h, padded_w = grad.shape
        grad_mask = self.objective.gradient_mask(
            height=padded_h,
            width=padded_w,
            device=grad.device,
        )
        if grad_mask is not None:
            grad = grad * grad_mask
        perturbed = image + (self.epsilon * grad.sign())
        perturbed = torch.clamp(perturbed, 0.0, 1.0)
        if pad_h or pad_w:
            perturbed = perturbed[:, :, :orig_h, :orig_w]
        return perturbed.detach()


@dataclass
@register_attack_plugin("fgsm")
class FGSMAttackAdapter(BaseAttack):
    """Framework FGSM plugin."""

    epsilon: float = 0.01
    objective_mode: str = ATTACK_OBJECTIVE_UNTARGETED
    target_class: int | None = None
    preserve_weight: float = 0.25
    attack_roi: tuple[float, float, float, float] | list[float] | str | None = None
    gradient_path: str = GRADIENT_LEGACY
    name: str = "fgsm_adapter"
    _impl: FGSMAttack = field(init=False, repr=False)
    _objective: AttackObjective = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._objective = AttackObjective.from_kwargs(
            mode=self.objective_mode,
            target_class=self.target_class,
            preserve_weight=self.preserve_weight,
            attack_roi=self.attack_roi,
        )
        self._impl = FGSMAttack(
            epsilon=self.epsilon, objective=self._objective, gradient_path=self.gradient_path
        )

    @staticmethod
    def _resolve_model(model: Any | None) -> Any:
        if model is None:
            raise ValueError("FGSM framework plugin requires a model for gradient computation.")
        return model

    @staticmethod
    def _image_to_tensor(image: np.ndarray) -> torch.Tensor:
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        return torch.from_numpy(rgb).float().permute(2, 0, 1).unsqueeze(0) / PIXEL_MAX

    @staticmethod
    def _tensor_to_image(tensor: torch.Tensor) -> np.ndarray:
        rgb = (
            np.rint(tensor.squeeze(0).permute(1, 2, 0).cpu().numpy() * PIXEL_MAX)
            .clip(0, 255)
            .astype(np.uint8)
        )
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

    def apply(
        self,
        image: np.ndarray,
        model: Any | None = None,
        **kwargs: Any,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        resolved_model = self._resolve_model(model)
        target = kwargs.get("target")
        tensor = self._image_to_tensor(image)
        adv_tensor = self._impl._apply_to_tensor(tensor, resolved_model, target=target)
        attacked = self._tensor_to_image(adv_tensor)
        return attacked, {
            "attack": "fgsm",
            "epsilon": self._impl.epsilon,
            "gradient_path": self._impl.used_path,
            **self._objective.to_dict(),
        }
