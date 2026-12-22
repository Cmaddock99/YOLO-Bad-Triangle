"""May an attack's result be used to say a model held? Damage is AP50 lost, as a fraction of 1.

A failed check says the attack is broken or unfinished. It never says the model is strong."""

from __future__ import annotations

from collections.abc import Sequence

SETTLED_BELOW = 0.01  # the last doubling of steps adds less than 1 point
GREY_MARGIN = (
    0.05  # a working gradient-free attack beats a grey square by 5 points on the stock model
)
ROUNDING = 1e-9


def settled(damage_by_rung: Sequence[float]) -> bool:
    """False = more steps may still help, so the damage is a lower bound."""
    if len(damage_by_rung) < 2:
        return False
    return abs(damage_by_rung[-1] - damage_by_rung[-2]) < SETTLED_BELOW - ROUNDING


def order_check(per_photo: float, universal_start: float) -> bool:
    """One patch per photo must do at least as much damage as the universal patch it began with, on
    the same model, photos and placement."""
    return per_photo >= universal_start - ROUNDING


def gradient_free_works(stock_from_noise: float, stock_grey: float) -> bool:
    """On the stock model, from noise, it must beat a plain grey square by 5 points."""
    return stock_from_noise - stock_grey >= GREY_MARGIN - ROUNDING


def gradient_free_gate(
    *, stock_from_noise: float, stock_grey: float, target_end: float, target_start: float
) -> list[str]:
    """Reasons the gradient-free check failed (empty = it counts). With any reason, no "holds"."""
    reasons = []
    if not gradient_free_works(stock_from_noise, stock_grey):
        gain = 100 * (stock_from_noise - stock_grey)
        reasons.append(f"stock model: {gain:+.1f} points over a grey square, needs +5.0")
    if target_end < target_start - ROUNDING:
        loss = 100 * (target_start - target_end)
        reasons.append(f"target: ended {loss:.1f} points below its start")
    return reasons
