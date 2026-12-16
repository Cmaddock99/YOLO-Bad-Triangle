from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from lab.defenses import patch_finder
from lab.defenses.base_defense import BaseDefense
from lab.defenses.framework_registry import register_defense_plugin
from lab.eval.prediction_schema import PredictionRecord
from lab.eval.prediction_utils import adapter_stage_metadata

_INPAINT_METHODS = {
    "telea": cv2.INPAINT_TELEA,
    "ns": cv2.INPAINT_NS,
}


@dataclass
@register_defense_plugin("learned_patch_recover")
class LearnedPatchRecoverDefenseAdapter(BaseDefense):
    """Learned patch finder (SAC-style segmenter) + inpainting of every region it finds.

    Blind: it never reads the attack's metadata (compare oracle_patch_recover, which does).
    Erasing uses the same dilate + cv2.inpaint step as blind/oracle_patch_recover, so differences
    between the three come only from how the patches are found."""

    checkpoint_path: str = ""
    arch: str = "sac_unet"
    sac_root: str = ""  # SegmentAndComplete clone; empty = $SAC_ROOT
    base_filter: int = 16
    input_scale: float = 1.0
    threshold: float = 0.5
    min_area_px: int = 16
    max_area_frac: float = 0.25
    complete: str = "bbox"  # bbox | none | square: see patch_finder.regions_from_probability
    close_px: int = 2
    dilate_px: int = 8
    inpaint_radius: float = 7.0
    inpaint_method: str = "telea"
    device: str = "cpu"
    name: str = "learned_patch_recover"
    _stage_name: str = field(default="learned_patch_recover", init=False, repr=False)
    _net: Any = field(default=None, init=False, repr=False)
    _checkpoint_sha256: str | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.checkpoint_path = str(self.checkpoint_path or "").strip()
        self.arch = str(self.arch or "sac_unet").strip().lower()
        self.sac_root = str(self.sac_root or os.environ.get("SAC_ROOT", "")).strip()
        self.base_filter = int(self.base_filter)
        self.input_scale = float(self.input_scale)
        self.threshold = float(self.threshold)
        self.min_area_px = int(self.min_area_px)
        self.max_area_frac = float(self.max_area_frac)
        self.complete = str(self.complete or "bbox").strip().lower()
        self.close_px = int(self.close_px)
        self.dilate_px = int(self.dilate_px)
        self.inpaint_radius = float(self.inpaint_radius)
        self.inpaint_method = str(self.inpaint_method or "telea").strip().lower()
        self.device = str(self.device or "cpu")

        if not self.checkpoint_path:
            raise ValueError("learned_patch_recover needs checkpoint_path (patch-finder weights).")
        if self.arch not in patch_finder.ARCHES:
            raise ValueError(f"arch must be one of {list(patch_finder.ARCHES)}, got {self.arch}")
        if self.base_filter < 1:
            raise ValueError("base_filter must be >= 1.")
        if not (0.0 < self.input_scale <= 2.0):
            raise ValueError("input_scale must be in (0, 2].")
        if not (0.0 < self.threshold < 1.0):
            raise ValueError("threshold must be in (0, 1).")
        if self.min_area_px < 1:
            raise ValueError("min_area_px must be >= 1.")
        if not (0.0 < self.max_area_frac <= 1.0):
            raise ValueError("max_area_frac must be in (0, 1].")
        if self.complete not in patch_finder.COMPLETE_MODES:
            raise ValueError(
                f"complete must be one of {list(patch_finder.COMPLETE_MODES)}, got {self.complete}"
            )
        if self.close_px < 0 or self.dilate_px < 0:
            raise ValueError("close_px and dilate_px must be >= 0.")
        if self.inpaint_radius <= 0:
            raise ValueError("inpaint_radius must be > 0.")
        if self.inpaint_method not in _INPAINT_METHODS:
            raise ValueError(
                f"inpaint_method must be one of {sorted(_INPAINT_METHODS)}, got {self.inpaint_method}"
            )

    def _checkpoint(self) -> Path:
        return Path(self.checkpoint_path).expanduser().resolve()

    def _ensure_loaded(self) -> Any:
        if self._net is None:
            checkpoint = self._checkpoint()
            self._net = patch_finder.load_patch_finder(
                self.arch,
                checkpoint,
                sac_root=Path(self.sac_root) if self.sac_root else None,
                base_filter=self.base_filter,
                device=self.device,
            )
            self._checkpoint_sha256 = patch_finder.sha256_file(checkpoint)
        return self._net

    def checkpoint_provenance(self) -> list[dict[str, str]]:
        checkpoint = self._checkpoint()
        if not checkpoint.is_file():
            return []
        digest = self._checkpoint_sha256 or patch_finder.sha256_file(checkpoint)
        return [{"path": str(checkpoint), "sha256": digest}]

    def _settings(self) -> dict[str, Any]:
        return {
            "arch": self.arch,
            "checkpoint_path": str(self._checkpoint()),
            "threshold": self.threshold,
            "min_area_px": self.min_area_px,
            "max_area_frac": self.max_area_frac,
            "complete": self.complete,
            "dilate_px": self.dilate_px,
            "inpaint_radius": self.inpaint_radius,
            "inpaint_method": self.inpaint_method,
        }

    def preprocess(self, image: np.ndarray, **kwargs: Any) -> tuple[np.ndarray, dict[str, Any]]:
        del kwargs  # blind defense: attack metadata is never read
        net = self._ensure_loaded()
        prob = patch_finder.patch_probability(
            net, image, input_scale=self.input_scale, device=self.device
        )
        mask, boxes = patch_finder.regions_from_probability(
            prob,
            threshold=self.threshold,
            min_area_px=self.min_area_px,
            max_area_frac=self.max_area_frac,
            complete=self.complete,
            close_px=self.close_px,
        )
        max_probability = round(float(prob.max()), 4)
        if not boxes:
            return image.copy(), adapter_stage_metadata(
                self._stage_name,
                "preprocess",
                applied=False,
                regions_found=0,
                max_probability=max_probability,
                note="no_patch_found",
                **self._settings(),
            )
        if self.dilate_px > 0:
            size = self.dilate_px * 2 + 1
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
            mask = cv2.dilate(mask, kernel, iterations=1)  # type: ignore[assignment]
        output = cv2.inpaint(
            image, mask, self.inpaint_radius, _INPAINT_METHODS[self.inpaint_method]
        )
        return output, adapter_stage_metadata(
            self._stage_name,
            "preprocess",
            applied=True,
            regions_found=len(boxes),
            region_boxes_xywh=boxes[:32],
            mask_area_frac=round(float(np.count_nonzero(mask)) / float(mask.size), 5),
            max_probability=max_probability,
            note="learned_localize_and_inpaint",
            **self._settings(),
        )

    def postprocess(
        self,
        predictions: list[PredictionRecord],
        **kwargs: Any,
    ) -> tuple[list[PredictionRecord], dict[str, Any]]:
        del kwargs
        return predictions, adapter_stage_metadata(
            self._stage_name,
            "postprocess",
            note="identity_postprocess",
        )
