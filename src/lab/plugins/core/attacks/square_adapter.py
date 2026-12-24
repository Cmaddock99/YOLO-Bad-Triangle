from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
import torch
import torch.nn.functional as F

from lab.attacks.base_attack import BaseAttack
from lab.attacks.framework_registry import register_attack_plugin
from lab.config.contracts import PIXEL_MAX
from lab.patch_training.random_search import area_share
from lab.plugins.core.attacks.fgsm_adapter import FGSMAttack

# Tries at finding a colour that changes the square (1 in 8 draws repeats a solid square's colour).
_REDRAWS = 10

# Below-production-default threshold used to score detections inside the attack loop.
# Intentionally low so weak detections are still counted against the adversary.
_DETECTION_CONF_THRESHOLD = 0.1


LOGGER = logging.getLogger(__name__)


class SquareAttack:
    """The L∞ Square Attack (Andriushchenko et al., ECCV 2020): only looks at scores, no gradients.

    The first query paints vertical stripes one pixel wide at plus or minus ``eps``. Each later query
    repaints one square of the best picture so far, plus or minus ``eps`` from the photo with one sign
    per colour channel, and keeps it if the score drops. ``p_init`` is the share of the photo's AREA
    the first squares cover; it shrinks on the schedule of the authors' code.

    Until 2026-12-22 this was a weaker search (small squares of per-pixel noise, no stripes, ``p_init``
    a share of the side), so older Square numbers don't compare with these.
    """

    def __init__(
        self,
        eps: float = 0.05,
        n_queries: int = 1000,
        p_init: float = 0.05,
    ) -> None:
        self.eps = float(eps)
        self.n_queries = int(n_queries)
        self.p_init = float(p_init)
        LOGGER.info(
            "SquareAttack initialized (eps=%s n_queries=%s p_init=%s)",
            self.eps,
            self.n_queries,
            self.p_init,
        )

    def _score(self, outputs: Any) -> float:
        tensors = FGSMAttack._iter_output_tensors(outputs)
        anchor_conf = FGSMAttack._anchor_confidence(tensors)
        if anchor_conf is not None:
            return float(anchor_conf[anchor_conf > _DETECTION_CONF_THRESHOLD].sum().item())
        for t in tensors:
            if t.ndim >= 2 and t.shape[-1] >= 5:
                # The first such tensor holds the detections, confidence in column 4. What follows
                # is side outputs: YOLO26 returns its feature maps too, and they drown the score.
                conf = t[..., 4]
                return float(conf[conf > _DETECTION_CONF_THRESHOLD].sum().item())
        return 0.0

    def _apply_to_tensor(
        self,
        x_orig: torch.Tensor,
        torch_model: torch.nn.Module,
        *,
        generator: torch.Generator,
    ) -> tuple[torch.Tensor, dict[str, Any]]:
        _, channels, h, w = x_orig.shape
        device = x_orig.device

        stride_val = getattr(torch_model, "stride", torch.tensor([32]))
        stride = (
            int(stride_val.max().item())
            if isinstance(stride_val, torch.Tensor)
            else int(stride_val)
        )
        pad = (0, (stride - (w % stride)) % stride, 0, (stride - (h % stride)) % stride)

        def score_of(picture: torch.Tensor) -> float:
            padded = F.pad(picture, pad, mode="replicate") if any(pad) else picture
            return self._score(torch_model(padded))

        def at_eps(photo: torch.Tensor, *sign_shape: int) -> torch.Tensor:
            """``photo`` moved by plus or minus eps, one random sign per entry of ``sign_shape``."""
            signs = torch.randint(0, 2, (1, channels, *sign_shape), generator=generator)
            return torch.clamp(photo + self.eps * (signs.float() * 2.0 - 1.0).to(device), 0.0, 1.0)

        with torch.no_grad():
            best = x_orig
            best_score = clean_score = score_of(x_orig)
            queries_used = 0
            while queries_used < self.n_queries and best_score > 0.0:
                if queries_used == 0:
                    candidate = at_eps(x_orig, 1, w)
                else:
                    share = area_share(queries_used - 1, self.n_queries, self.p_init)
                    side = min(h, w, max(1, round(math.sqrt(share * h * w))))
                    top = int(torch.randint(0, h - side + 1, (1,), generator=generator).item())
                    left = int(torch.randint(0, w - side + 1, (1,), generator=generator).item())
                    square = (..., slice(top, top + side), slice(left, left + side))
                    candidate = best.clone()
                    for _ in range(_REDRAWS):  # don't spend a query on the picture we already have
                        candidate[square] = at_eps(x_orig[square], 1, 1)
                        if not torch.equal(candidate[square], best[square]):
                            break
                score = score_of(candidate)
                queries_used += 1
                # the search starts from the stripes even if they don't help by themselves
                if queries_used == 1 or score < best_score:
                    best, best_score = candidate, score
            if best_score > clean_score:
                best, best_score = x_orig, clean_score

        return best, {
            "attack": "square",
            "eps": self.eps,
            "n_queries": self.n_queries,
            "queries_used": queries_used,
            "final_score": best_score,
        }


@dataclass
@register_attack_plugin("square", "square_attack")
class SquareAttackAdapter(BaseAttack):
    """Framework Square Attack plugin — query-based, black-box."""

    eps: float = 0.05
    n_queries: int = 1000
    p_init: float = 0.05
    device: str = "cpu"
    name: str = "square"
    _impl: SquareAttack = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._impl = SquareAttack(
            eps=self.eps,
            n_queries=self.n_queries,
            p_init=self.p_init,
        )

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
        if model is None:
            raise ValueError("SquareAttackAdapter requires a model for forward queries.")

        torch_model = FGSMAttack._resolve_torch_model(model)

        seed = kwargs.get("seed")
        generator = torch.Generator(device="cpu")
        if seed is not None:
            generator.manual_seed(int(seed))

        tensor = self._image_to_tensor(image)
        adv_tensor, meta = self._impl._apply_to_tensor(
            tensor,
            torch_model,
            generator=generator,
        )
        attacked = self._tensor_to_image(adv_tensor)
        return attacked, meta
