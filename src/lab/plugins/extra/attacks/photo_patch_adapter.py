"""A patch made for each photo, as an attack plugin (``lab.patch_training.per_photo``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from lab.attacks.base_attack import BaseAttack
from lab.attacks.framework_registry import register_attack_plugin
from lab.patch_training.per_photo import SCORE_PARAMS, PhotoAttack, PhotoPatchConfig, make_job
from lab.patch_training.validation import paste_as_scored
from lab.placement import build_placement


@dataclass
@register_attack_plugin("photo_patch")
class PhotoPatchAttackAdapter(BaseAttack):
    """Trains on every photo it is given, so it is slow without a GPU. Patches go on the labelled
    people; a photo with nobody tall enough stays clean. ``attack`` holds the ``PhotoPatchConfig``
    settings except ``seed``, which the runner passes in. Score such a run with
    ``validation.params.rect=false``, or the patches lose most of their effect (see ``per_photo``)."""

    placement: str = ""
    person_scale: float = 0.0
    min_person_px: float = -1.0
    attack: dict[str, Any] = field(default_factory=dict)
    placement_params: dict[str, Any] = field(default_factory=dict)
    device: str = "cpu"
    name: str = "photo_patch"
    needs_people: bool = field(default=True, init=False)

    def __post_init__(self) -> None:
        if not self.placement or not self.attack or self.min_person_px < 0:
            raise ValueError(
                "photo_patch needs placement, person_scale, min_person_px and attack spelled out"
            )
        if "seed" in self.attack:
            raise ValueError("the runner sets the seed: leave it out of attack")
        self._place = build_placement(
            self.placement, scale=float(self.person_scale), **self.placement_params
        )
        PhotoPatchConfig.from_dict({**self.attack, "seed": 0})  # refuse bad settings now

    def apply(
        self, image: np.ndarray, model: Any | None = None, **kwargs: Any
    ) -> tuple[np.ndarray, dict[str, Any]]:
        if model is None or kwargs.get("people") is None or kwargs.get("seed") is None:
            raise ValueError("photo_patch needs the model, the labelled people and a seed")
        seed = int(kwargs["seed"])
        cfg = PhotoPatchConfig.from_dict({**self.attack, "seed": seed})
        people = np.asarray(kwargs["people"], float).reshape(-1, 4)
        rng = np.random.default_rng(seed)
        job = make_job("photo", image, people, self._place, self.min_person_px, rng)
        shown: dict[str, Any] = {"name": self.name, "people_total": len(people)}
        run = {
            "attack": self.name,
            "placement": self.placement,
            "person_scale": self.person_scale,
            "min_person_px": self.min_person_px,
            "person_source": "labels",
            "score_params": dict(SCORE_PARAMS),
            "settings": {k: v for k, v in cfg.to_dict().items() if k != "seed"},
        }
        if job is None:
            shown |= {"person_found": bool(len(people)), "patched_persons": 0, "placements": []}
            return image.copy(), {**run, "prediction_metadata": shown}
        result = PhotoAttack(model, cfg, self.device).run([job])[0]
        shown |= {
            "person_found": True,
            "patched_persons": len(job.boxes),
            "placements": [{"top": t, "left": lf, "size": [s, s]} for t, lf, s in job.spots],
            "loss_by_start": result.losses.round(4).tolist(),
            "seed": seed,
        }
        attacked = paste_as_scored(image, result.patches[-1], job.spots)
        return attacked, {**run, "prediction_metadata": shown}
