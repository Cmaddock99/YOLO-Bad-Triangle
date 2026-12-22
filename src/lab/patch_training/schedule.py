"""Stop when more steps stop helping (ported unchanged from Adversarial_Patch universal_patch.py)."""

from __future__ import annotations

from typing import Any


class PlateauSchedule:
    """``update`` gets every validation score (higher = stronger attack). A score is progress when it
    beats the best by at least ``min_delta``. After ``patience`` checks in a row without progress,
    and not before ``min_step``, it says "decay" until ``max_decays`` cuts are used, then "stop".
    ``patience`` 0 switches it off."""

    def __init__(
        self, patience: int, min_delta: float = 0.005, max_decays: int = 1, min_step: int = 0
    ) -> None:
        self.patience, self.min_delta = patience, min_delta
        self.max_decays, self.min_step = max_decays, min_step
        self.best: float | None = None
        self.bad = 0
        self.decays = 0
        self.stopped: int | None = None

    def start(self, score: float) -> None:
        """The starting patch's score sets the first bar (a warm start must beat it)."""
        self.best = score

    def update(self, step: int, score: float) -> str:
        if self.patience <= 0:
            return "continue"
        if self.best is None or score - self.best >= self.min_delta - 1e-9:
            self.best, self.bad = score, 0
            return "continue"
        self.bad += 1
        if self.bad < self.patience or step < self.min_step:
            return "continue"
        if self.decays < self.max_decays:
            self.decays, self.bad = self.decays + 1, 0
            return "decay"
        self.stopped = step
        return "stop"

    def state_dict(self) -> dict[str, Any]:
        return {
            "best": self.best,
            "bad": self.bad,
            "decays": self.decays,
            "stopped": self.stopped,
        }

    def load_state_dict(self, state: dict[str, Any]) -> None:
        self.best, self.bad = state["best"], state["bad"]
        self.decays, self.stopped = state["decays"], state["stopped"]
