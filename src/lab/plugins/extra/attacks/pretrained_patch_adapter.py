from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from lab.attacks.base_attack import BaseAttack
from lab.attacks.framework_registry import register_attack_plugin
from lab.placement import BasePlacement, build_placement, tall_enough

_ARTIFACT_PROVENANCE_KEYS = (
    "artifact_sha256",
    "run_name",
    "model",
    "joint_models",
    "joint_weights",
    "patch_size",
    "training_images",
    "detection_suppression_pct",
    "manifest_path",
    "loss_source",
    "placement_regime",
    "block_erase_prob",
    "cutout_prob",
    "cutout_size",
    "self_ensemble_mode",
    "self_ensemble_prob",
    "rot_max",
    "cloth_eot",
    "nps_weight",
    "repo_commit",
    "created_at",
)
PLACEMENT_LARGEST_PERSON_TORSO = "largest_person_torso"
PLACEMENT_OFF_OBJECT_FIXED = "off_object_fixed"
# Opt-in (2026-11-21): one patch on the torso of EVERY detected person, as in the standard
# person-patch evaluations (Thys 2019, APDE). largest_person_torso stays the default.
PLACEMENT_ALL_PERSONS_TORSO = "all_persons_torso"
PLACEMENT_MODES = {
    PLACEMENT_LARGEST_PERSON_TORSO,
    PLACEMENT_OFF_OBJECT_FIXED,
    PLACEMENT_ALL_PERSONS_TORSO,
}


@dataclass
@register_attack_plugin("pretrained_patch", "adv_patch")
class PretrainedPatchAttackAdapter(BaseAttack):
    artifact_path: str = ""
    resize_to: tuple[int, int] | list[int] | None = None
    clean_detect_conf: float = 0.5
    clean_detect_iou: float = 0.7
    placement_mode: str = PLACEMENT_LARGEST_PERSON_TORSO
    # None = legacy fixed pixel size. Otherwise the patch side = person_scale x height of
    # the chosen person box (clamped to [min_patch_px, image size]).
    person_scale: float | None = None
    min_patch_px: int = 16
    # Opt-in (2026-12-21, protocol v2): a lab.placement plugin instead of placement_mode. Photos where
    # nobody gets a patch are left clean and counted; there is no centre fallback.
    placement: str | None = None
    placement_params: dict[str, Any] = field(default_factory=dict)
    # Who can get a patch: "detector" (this model's clean detections) or "labels" (the runner passes
    # people=). min_person_px counts height after the photo is resized to 640.
    person_source: str = "detector"
    min_person_px: float | None = None
    fallback_mode: str = field(default="center", init=False)
    person_class_id: int = field(default=0, init=False)
    name: str = "pretrained_patch"
    _placement: BasePlacement | None = field(init=False, repr=False, default=None)
    _artifact_path: Path = field(init=False, repr=False)
    _artifact_sha256: str = field(init=False, repr=False)
    _artifact_size: tuple[int, int] = field(init=False, repr=False)
    _base_patch_bgr: np.ndarray = field(init=False, repr=False)
    _artifact_provenance: dict[str, Any] | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        artifact_raw = str(self.artifact_path or "").strip()
        if not artifact_raw:
            raise ValueError("artifact_path is required for pretrained_patch.")
        self._artifact_path = Path(artifact_raw).expanduser().resolve()
        if not self._artifact_path.is_file():
            raise FileNotFoundError(f"Patch artifact not found: {self._artifact_path}")

        patch_bytes = self._artifact_path.read_bytes()
        self._artifact_sha256 = hashlib.sha256(patch_bytes).hexdigest()
        with Image.open(self._artifact_path) as handle:
            rgb = np.asarray(handle.convert("RGB"), dtype=np.uint8)
        self._artifact_size = (int(rgb.shape[0]), int(rgb.shape[1]))
        self._base_patch_bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        resize_to = self._normalize_resize_to(self.resize_to)
        if resize_to is not None:
            self._base_patch_bgr = self._resize_patch(self._base_patch_bgr, resize_to)
            self.resize_to = resize_to
        else:
            self.resize_to = None
        self.artifact_path = str(self._artifact_path)
        self.clean_detect_conf = float(self.clean_detect_conf)
        self.clean_detect_iou = float(self.clean_detect_iou)
        self.placement_mode = (
            str(self.placement_mode or PLACEMENT_LARGEST_PERSON_TORSO).strip().lower()
        )
        if self.placement_mode not in PLACEMENT_MODES:
            raise ValueError(
                f"placement_mode must be one of {sorted(PLACEMENT_MODES)}, "
                f"got: {self.placement_mode}"
            )
        if self.person_scale is not None:
            self.person_scale = float(self.person_scale)
            if not 0.0 < self.person_scale <= 1.0:
                raise ValueError(f"person_scale must be in (0, 1], got: {self.person_scale}")
        self.min_patch_px = int(self.min_patch_px)
        self._placement = self._build_placement()
        self._artifact_provenance = self._load_artifact_provenance(self._artifact_path)

    def _build_placement(self) -> BasePlacement | None:
        if self.person_source not in ("detector", "labels"):
            raise ValueError(f"person_source must be detector or labels, got: {self.person_source}")
        if self.placement is None:
            if self.person_source != "detector" or self.min_person_px is not None:
                raise ValueError("person_source=labels and min_person_px need a placement")
            if self.placement_params:
                raise ValueError("placement_params need a placement")
            return None
        if self.placement_mode != PLACEMENT_LARGEST_PERSON_TORSO:
            raise ValueError("set placement or placement_mode, not both")
        if self.person_scale is None or self.min_person_px is None:
            raise ValueError("a placement needs person_scale and min_person_px spelled out")
        self.min_person_px = float(self.min_person_px)
        params = {"min_patch_px": self.min_patch_px, **dict(self.placement_params)}
        if "scale" in params:
            raise ValueError("give the patch size as person_scale, not in placement_params")
        return build_placement(self.placement, scale=self.person_scale, **params)

    @property
    def needs_people(self) -> bool:
        """True when ``apply`` must be given ``people`` (the labelled boxes, xyxy pixels)."""
        return self.person_source == "labels"

    @staticmethod
    def _artifact_sidecar_path(artifact_path: Path) -> Path:
        return artifact_path.with_name("patch_artifact.json")

    @staticmethod
    def _results_sidecar_path(artifact_path: Path) -> Path | None:
        if artifact_path.name != "patch.png":
            return None
        if artifact_path.parent.name != "patches":
            return None
        return artifact_path.parent.parent / "results.json"

    @staticmethod
    def _load_artifact_provenance(artifact_path: Path) -> dict[str, Any] | None:
        artifact_sidecar = PretrainedPatchAttackAdapter._artifact_sidecar_path(artifact_path)
        sidecar_candidates = [artifact_sidecar]
        legacy_sidecar = PretrainedPatchAttackAdapter._results_sidecar_path(artifact_path)
        if legacy_sidecar is not None:
            sidecar_candidates.append(legacy_sidecar)
        for sidecar_path in sidecar_candidates:
            if not sidecar_path.is_file():
                continue
            try:
                payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            provenance = {key: payload[key] for key in _ARTIFACT_PROVENANCE_KEYS if key in payload}
            if provenance:
                return provenance
        return None

    @staticmethod
    def _normalize_resize_to(value: tuple[int, int] | list[int] | None) -> tuple[int, int] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("resize_to must be a 2-item [height, width] sequence.")
        height = int(value[0])
        width = int(value[1])
        if height <= 0 or width <= 0:
            raise ValueError("resize_to height and width must be positive integers.")
        return height, width

    @staticmethod
    def _resize_patch(patch_bgr: np.ndarray, size_hw: tuple[int, int]) -> np.ndarray:
        height, width = size_hw
        return cv2.resize(patch_bgr, (width, height), interpolation=cv2.INTER_AREA)

    @staticmethod
    def _ensure_hwc_uint8(image: np.ndarray) -> None:
        if not isinstance(image, np.ndarray):
            raise ValueError("pretrained_patch expects a numpy.ndarray image.")
        if image.dtype != np.uint8:
            raise ValueError("pretrained_patch expects uint8 images.")
        if image.ndim != 3 or image.shape[2] != 3:
            raise ValueError("pretrained_patch expects HWC 3-channel images.")

    @staticmethod
    def _to_numpy_array(value: Any) -> np.ndarray:
        if value is None:
            return np.asarray([])
        current = value
        if hasattr(current, "detach"):
            current = current.detach()
        if hasattr(current, "cpu"):
            current = current.cpu()
        if hasattr(current, "numpy"):
            current = current.numpy()
        return np.asarray(current)

    def _detect_person_boxes(self, image_bgr: np.ndarray, model: Any | None) -> list[list[float]]:
        yolo = getattr(model, "_model", None)
        if yolo is None or not hasattr(yolo, "predict"):
            return []
        # Ultralytics treats numpy input as BGR (like cv2.imread); passing RGB swapped colours.
        results = yolo.predict(
            source=image_bgr,
            save=False,
            verbose=False,
            conf=self.clean_detect_conf,
            iou=self.clean_detect_iou,
            classes=[self.person_class_id],
        )
        if not results:
            return []
        boxes = getattr(results[0], "boxes", None)
        if boxes is None or getattr(boxes, "xyxy", None) is None:
            return []
        xyxy = self._to_numpy_array(getattr(boxes, "xyxy", None)).reshape(-1, 4)
        classes = self._to_numpy_array(getattr(boxes, "cls", None)).reshape(-1)
        output: list[list[float]] = []
        for index, row in enumerate(xyxy.tolist()):
            class_id = int(classes[index]) if index < len(classes) else self.person_class_id
            if class_id == self.person_class_id:
                output.append([float(v) for v in row[:4]])
        return output

    @staticmethod
    def _fit_patch_to_image(patch_bgr: np.ndarray, image_shape: tuple[int, int, int]) -> np.ndarray:
        img_h, img_w = image_shape[:2]
        patch_h, patch_w = patch_bgr.shape[:2]
        if patch_h <= img_h and patch_w <= img_w:
            return patch_bgr
        scale = min(img_h / max(patch_h, 1), img_w / max(patch_w, 1))
        new_h = max(1, int(np.floor(patch_h * scale)))
        new_w = max(1, int(np.floor(patch_w * scale)))
        return cv2.resize(patch_bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)

    @staticmethod
    def _off_object_position(
        image_shape: tuple[int, int, int],
        patch_shape: tuple[int, int],
        *,
        margin_ratio: float = 0.05,
    ) -> tuple[int, int]:
        img_h, img_w = image_shape[:2]
        patch_h, patch_w = patch_shape
        top = int(np.clip(round(img_h * margin_ratio), 0, max(img_h - patch_h, 0)))
        left = int(np.clip(round(img_w * margin_ratio), 0, max(img_w - patch_w, 0)))
        return top, left

    def _scaled_patch(self, box: list[float], image_shape: tuple[int, int, int]) -> np.ndarray:
        side = round(float(self.person_scale or 0.0) * (box[3] - box[1]))
        side = int(np.clip(side, self.min_patch_px, min(image_shape[0], image_shape[1])))
        interp = cv2.INTER_AREA if side < self._base_patch_bgr.shape[0] else cv2.INTER_LINEAR
        return cv2.resize(self._base_patch_bgr, (side, side), interpolation=interp)

    @staticmethod
    def _torso_position(
        box: list[float], patch_hw: tuple[int, int], image_shape: tuple[int, int, int]
    ) -> tuple[int, int]:
        x1, y1, x2, y2 = box
        patch_h, patch_w = patch_hw
        cx = int((x1 + x2) / 2)
        cy = int(y1 + 0.35 * (y2 - y1))
        top = int(np.clip(cy - patch_h // 2, 0, image_shape[0] - patch_h))
        left = int(np.clip(cx - patch_w // 2, 0, image_shape[1] - patch_w))
        return top, left

    def _apply_placement(
        self, image: np.ndarray, model: Any | None, people: Any | None, seed: Any | None
    ) -> tuple[np.ndarray, dict[str, Any]]:
        assert self._placement is not None and self.min_person_px is not None
        height, width = image.shape[:2]
        if self.needs_people:
            if people is None:
                raise ValueError("person_source=labels: the labelled people were not passed in")
            boxes = np.asarray(people, dtype=float).reshape(-1, 4)
        else:
            boxes = np.asarray(self._detect_person_boxes(image, model), dtype=float).reshape(-1, 4)
        rows = np.flatnonzero(tall_enough(boxes, height, width, self.min_person_px))
        rng = None if seed is None else np.random.default_rng(int(seed))
        squares = self._placement.squares(boxes[rows], height, width, rng)
        attacked = image.copy()
        base = self._base_patch_bgr
        for sq in squares:
            interp = cv2.INTER_AREA if sq.side < base.shape[0] else cv2.INTER_LINEAR
            attacked[sq.top : sq.top + sq.side, sq.left : sq.left + sq.side] = cv2.resize(
                base, (sq.side, sq.side), interpolation=interp
            )
        placed = [
            {
                "top": sq.top,
                "left": sq.left,
                "size": [sq.side, sq.side],
                "person": None if sq.person is None else int(rows[sq.person]),
            }
            for sq in squares
        ]
        metadata: dict[str, Any] = {
            "attack": "pretrained_patch",
            "artifact_path": str(self._artifact_path),
            "artifact_sha256": self._artifact_sha256,
            "artifact_size": [self._artifact_size[0], self._artifact_size[1]],
            "applied_patch_size": [int(base.shape[0]), int(base.shape[1])],
            "placement": self.placement,
            "placement_params": dict(self.placement_params),
            "person_source": self.person_source,
            "person_scale": self.person_scale,
            "min_patch_px": self.min_patch_px,
            "min_person_px": self.min_person_px,
            "prediction_metadata": {
                "name": "pretrained_patch",
                "placement": self.placement,
                "person_source": self.person_source,
                "person_found": bool(len(boxes)),
                "fallback_used": False,
                "people_total": len(boxes),
                "patched_persons": len({p["person"] for p in placed if p["person"] is not None}),
                "placements": placed,
            },
        }
        if not self.needs_people:
            metadata["clean_detect_conf"] = self.clean_detect_conf
            metadata["clean_detect_iou"] = self.clean_detect_iou
        if self._artifact_provenance is not None:
            metadata["artifact_provenance"] = dict(self._artifact_provenance)
        return attacked, metadata

    def apply(
        self,
        image: np.ndarray,
        model: Any | None = None,
        **kwargs: Any,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        self._ensure_hwc_uint8(image)
        if self._placement is not None:
            return self._apply_placement(image, model, kwargs.get("people"), kwargs.get("seed"))
        patch_bgr = self._fit_patch_to_image(self._base_patch_bgr, image.shape)  # type: ignore[arg-type]
        patch_h, patch_w = patch_bgr.shape[:2]
        boxes = self._detect_person_boxes(image, model)
        person_found = bool(boxes)
        placements: list[tuple[int, int, np.ndarray]] = []
        if self.placement_mode == PLACEMENT_OFF_OBJECT_FIXED:
            top, left = self._off_object_position(image.shape, (patch_h, patch_w))  # type: ignore[arg-type]
            fallback_used = False
        elif person_found:
            largest = max(boxes, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
            targets = [largest]
            if self.placement_mode == PLACEMENT_ALL_PERSONS_TORSO:
                # Smallest first, so the patch of a larger (usually nearer) person lands on top.
                targets = sorted(boxes, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
            for box in targets:
                placed_patch = patch_bgr
                if self.person_scale is not None:
                    placed_patch = self._scaled_patch(box, image.shape)  # type: ignore[arg-type]
                top_i, left_i = self._torso_position(box, placed_patch.shape[:2], image.shape)  # type: ignore[arg-type]
                placements.append((top_i, left_i, placed_patch))
            # Legacy metadata fields describe the largest person's patch (the last one placed).
            top, left, last_patch = placements[-1]
            patch_h, patch_w = last_patch.shape[:2]
            fallback_used = False
        else:
            top = image.shape[0] // 2 - patch_h // 2
            left = image.shape[1] // 2 - patch_w // 2
            fallback_used = True
        attacked = image.copy()
        if not placements:
            placements.append((top, left, patch_bgr))
        for top_i, left_i, placed_patch in placements:
            ph, pw = placed_patch.shape[:2]
            attacked[top_i : top_i + ph, left_i : left_i + pw] = placed_patch
        metadata: dict[str, Any] = {
            "attack": "pretrained_patch",
            "artifact_path": str(self._artifact_path),
            "artifact_sha256": self._artifact_sha256,
            "artifact_size": [self._artifact_size[0], self._artifact_size[1]],
            "applied_patch_size": [
                int(self._base_patch_bgr.shape[0]),
                int(self._base_patch_bgr.shape[1]),
            ],
            "placement_mode": self.placement_mode,
            "person_scale": self.person_scale,
            "fallback_mode": self.fallback_mode,
            "clean_detect_conf": self.clean_detect_conf,
            "clean_detect_iou": self.clean_detect_iou,
            "prediction_metadata": {
                "name": "pretrained_patch",
                "top": int(top),
                "left": int(left),
                "person_found": person_found,
                "applied_patch_size": [int(patch_h), int(patch_w)],
                "fallback_used": fallback_used,
                "placement_mode": self.placement_mode,
            },
        }
        if self.placement_mode == PLACEMENT_ALL_PERSONS_TORSO:
            metadata["prediction_metadata"]["placements"] = [
                {"top": int(t), "left": int(lf), "size": [int(pp.shape[0]), int(pp.shape[1])]}
                for t, lf, pp in placements
            ]
            metadata["prediction_metadata"]["patched_persons"] = (
                len(placements) if person_found else 0
            )
        if self._artifact_provenance is not None:
            metadata["artifact_provenance"] = dict(self._artifact_provenance)
        return attacked, metadata
