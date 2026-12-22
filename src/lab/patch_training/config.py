"""Settings of one patch training run. What changes a result's meaning has no default."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

LOSSES = ("boxmax", "topk", "max", "hinge")
OPTIMIZERS = ("adam", "rs")
RESUME_RULES = ("state", "reseed")


@dataclass(frozen=True)
class EotConfig:
    """Random changes per pasted patch during training (Adversarial_Patch's defaults)."""

    scale_jitter: float = 0.15
    pos_jitter: float = 0.05
    rot_max: float = 10.0
    bright: float = 0.08
    contrast: float = 0.15
    noise: float = 0.03


@dataclass(frozen=True)
class PatchTrainConfig:
    steps: int
    seed: int
    patch_scales: tuple[float, ...]  # patch side / person height; several = one drawn per photo
    min_person_px: float  # people shorter than this on the 640 px photo get no patch
    loss: str
    optimizer: str  # adam, or rs = gradient-free random search (the gradient masking check)
    init: str  # random | grey | a PNG path
    defense: str  # only "none" until defenses have a gradient path (audit fix 7)
    patch_px: int = 100
    batch_size: int = 8
    lr: float = 0.03
    tv_weight: float = 0.1
    hinge_margin: float = -1.5
    topk: int = 10
    eot: EotConfig = field(default_factory=EotConfig)
    val_every: int = 100
    checkpoint_every: int = 100
    plateau_patience: int = 0  # 0 = run all steps
    plateau_min_delta: float = 0.005
    lr_decays: int = 1
    lr_decay_factor: float = 0.5
    min_steps: int = 0
    rs_alpha_init: float = 0.3
    rs_batch: int = 30
    rs_resample: int = 2000
    # state: a resumed run repeats the uninterrupted one. reseed: Adversarial_Patch's rule
    # (generators restarted from seed + step), kept to compare with its runs.
    resume_rule: str = "state"

    def __post_init__(self) -> None:
        object.__setattr__(self, "patch_scales", tuple(float(s) for s in self.patch_scales))
        if isinstance(self.eot, dict):
            object.__setattr__(self, "eot", EotConfig(**self.eot))
        for name, options in (
            ("loss", LOSSES),
            ("optimizer", OPTIMIZERS),
            ("resume_rule", RESUME_RULES),
        ):
            if getattr(self, name) not in options:
                raise ValueError(f"{name} must be one of {options}, got {getattr(self, name)!r}")
        if self.defense != "none":
            raise ValueError(
                f"defense {self.defense!r}: training through a defense is not built yet, so this run "
                "would attack the undefended model. Say defense: none if that is what you want"
            )
        if not self.patch_scales or not all(0 < s <= 1 for s in self.patch_scales):
            raise ValueError(f"patch_scales must be in (0, 1], got {self.patch_scales}")
        for name in ("steps", "patch_px", "batch_size", "val_every", "checkpoint_every"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1, got {getattr(self, name)}")
        if self.optimizer == "rs":
            if self.lr_decays > 0:
                raise ValueError(
                    "rs has a fixed size schedule and no learning rate: set lr_decays 0"
                )
            if self.rs_batch < 1 or self.rs_resample < 1 or not 0 < self.rs_alpha_init <= 1:
                raise ValueError(
                    "rs needs rs_batch and rs_resample >= 1 and 0 < rs_alpha_init <= 1"
                )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PatchTrainConfig:
        known = {f.name for f in dataclasses.fields(cls)}
        required = {
            f.name
            for f in dataclasses.fields(cls)
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
        }
        if unknown := sorted(set(raw) - known):
            raise ValueError(f"unknown settings: {unknown}")
        if missing := sorted(required - set(raw)):
            raise ValueError(f"these settings must be spelled out: {missing}")
        return cls(**raw)

    def to_dict(self) -> dict[str, Any]:
        out = dataclasses.asdict(self)
        out["patch_scales"] = list(self.patch_scales)
        return out
