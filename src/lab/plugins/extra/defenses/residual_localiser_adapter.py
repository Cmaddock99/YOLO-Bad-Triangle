from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from lab.defenses import residual_localiser as rl
from lab.defenses.base_defense import BaseDefense
from lab.defenses.framework_registry import register_defense_plugin
from lab.eval.prediction_schema import PredictionRecord
from lab.eval.prediction_utils import adapter_stage_metadata


def _parse_sides(value: Any) -> tuple[int, ...]:
    if isinstance(value, str):
        text = value.strip().strip("[]()")
        parts = [p for p in text.replace(" ", ",").split(",") if p]
        return tuple(int(p) for p in parts)
    return tuple(int(v) for v in value)


@dataclass
@register_defense_plugin("residual_localiser")
class ResidualLocaliserDefenseAdapter(BaseDefense):
    """Varela 2026 Part III's training-free patch localiser (lab.defenses.residual_localiser).

    A denoiser trained only on clean photographs gives a residual map; the best square window per
    side is flagged against a per-side clean null, and each flagged window is painted grey (or
    inpainted) on the full-size photo. ``max_windows=1`` with the default sides and null is the
    paper's localiser. Blind: it never reads the attack's metadata."""

    weights_path: str = ""  # his denoiser, e.g. weights/denoiser/run_seed42_v2/best/ema.pt; empty = $VARELA_DENOISER_PATH
    sides: Any = rl.PAPER_SIDES
    null_path: str = (
        ""  # JSON with null_per_side; empty = the paper's tuning-split null (sides 128/157/202)
    )
    max_windows: int = 1
    stride: int = rl.STRIDE
    seed: int = 0
    fill: str = "grey"  # grey | telea
    inpaint_radius: float = 3.0
    cache_dir: str = ""  # optional map cache shared between rows; empty = $VARELA_MAP_CACHE or none
    device: str = "cpu"
    name: str = "residual_localiser"
    _stage_name: str = field(default="residual_localiser", init=False, repr=False)
    _null: dict[str, dict[str, float]] = field(default_factory=dict, init=False, repr=False)
    _mapper: rl.ResidualMapper | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.weights_path = str(
            self.weights_path or os.environ.get("VARELA_DENOISER_PATH", "")
        ).strip()
        self.sides = _parse_sides(self.sides if self.sides not in (None, "") else rl.PAPER_SIDES)
        self.null_path = str(self.null_path or "").strip()
        self.max_windows = int(self.max_windows)
        self.stride = int(self.stride)
        self.seed = int(self.seed)
        self.fill = str(self.fill or "grey").strip().lower()
        self.inpaint_radius = float(self.inpaint_radius)
        self.cache_dir = str(self.cache_dir or os.environ.get("VARELA_MAP_CACHE", "")).strip()
        self.device = str(self.device or "cpu")

        if not self.weights_path:
            raise ValueError("residual_localiser needs weights_path (or $VARELA_DENOISER_PATH).")
        if not self.sides or any(s < 1 or s > rl.IMGSZ for s in self.sides):
            raise ValueError(f"sides must be window sides in 1..{rl.IMGSZ}, got {self.sides}")
        if self.max_windows < 1:
            raise ValueError("max_windows must be >= 1.")
        if self.stride < 1:
            raise ValueError("stride must be >= 1.")
        if self.fill not in rl.FILLS:
            raise ValueError(f"fill must be one of {list(rl.FILLS)}, got {self.fill}")
        if self.inpaint_radius <= 0:
            raise ValueError("inpaint_radius must be > 0.")
        self._null = rl.load_null(self.null_path) if self.null_path else dict(rl.PAPER_NULL)
        rl.check_null(self._null, self.sides)

    def _ensure_mapper(self) -> rl.ResidualMapper:
        if self._mapper is None:
            self._mapper = rl.ResidualMapper(
                self.weights_path,
                device=self.device,
                seed=self.seed,
                cache_dir=self.cache_dir or None,
            )
        return self._mapper

    def checkpoint_provenance(self) -> list[dict[str, str]]:
        path = Path(self.weights_path).expanduser().resolve()
        if not path.is_file():
            return []
        digest = self._mapper.weights_sha256 if self._mapper else rl.sha256_file(path)
        return [{"path": str(path), "sha256": digest}]

    def _settings(self) -> dict[str, Any]:
        return {
            "weights_path": str(Path(self.weights_path).expanduser().resolve()),
            "sides": list(self.sides),
            "null_path": self.null_path or "paper_t18",
            "max_windows": self.max_windows,
            "stride": self.stride,
            "seed": self.seed,
            "fill": self.fill,
            "inpaint_radius": self.inpaint_radius,
        }

    def preprocess(self, image: np.ndarray, **kwargs: Any) -> tuple[np.ndarray, dict[str, Any]]:
        del kwargs  # blind defense: attack metadata is never read
        if image.ndim != 3 or image.shape[2] != 3:
            raise ValueError("residual_localiser expects an H x W x 3 BGR image")
        mapper = self._ensure_mapper()
        img640, lb = rl.letterbox(image)
        R, info = mapper.map(img640)
        windows, first = rl.localise(R, self.sides, self._null, self.max_windows, self.stride)
        boxes = [rl.window_box_native(w, lb) for w in windows]
        output = rl.mask_boxes(image, boxes, self.fill, self.inpaint_radius)
        area = sum(max(0, x1 - x0) * max(0, y1 - y0) for x0, y0, x1, y1 in boxes)
        return output, adapter_stage_metadata(
            self._stage_name,
            "preprocess",
            applied=bool(windows),
            windows_found=len(windows),
            windows_640=[
                [w.top, w.left, w.side, round(w.score, 6), round(w.z, 4)] for w in windows
            ],
            boxes_xyxy=[list(b) for b in boxes],
            first_scores={str(s): round(sc[2], 6) for s, sc in first.items()},
            boxes_area_frac=round(area / float(image.shape[0] * image.shape[1]), 6),
            map_cache_hit=bool(info["cache_hit"]),
            map_ms=round(float(info["map_ms"]), 1),
            note="residual_window_mask" if windows else "not_flagged",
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
