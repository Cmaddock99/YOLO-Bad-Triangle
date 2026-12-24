"""The class goals ("hide a class", "turn into a class") on end-to-end models (YOLO26), 2026-12-23.

The legacy loss took the final detections (300 rows, no gradient) for class scores and crashed, in
every attack that shares it. Those goals now follow the scores the detector reports."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest
import torch

from lab.attacks.framework_registry import build_attack_plugin
from lab.attacks.objective import AttackObjective
from lab.plugins.core.attacks.fgsm_adapter import FGSMAttack
from lab.plugins.core.models.yolo_adapter import YOLOModelAdapter

ROOT = Path(__file__).resolve().parents[1]
PHOTOS = ROOT / "coco/person_val150/images"  # a practice set
needs_lab = pytest.mark.skipif(
    not PHOTOS.is_dir() or not (ROOT / "yolo26n.pt").is_file(),
    reason="weights or practice photos not present",
)
HIDE = {"objective_mode": "class_conditional_hiding", "target_class": 0}
INTO = {"objective_mode": "target_class_misclassification", "target_class": 0}
SHORT: dict[str, dict[str, Any]] = {
    "fgsm": {},
    "fgsm_center_mask": {},
    "fgsm_edge_mask": {},
    "pgd": {"steps": 2, "random_start": False},
    "eot_pgd": {"steps": 2, "eot_samples": 1, "random_start": False},
}


class _Net(torch.nn.Module):
    """The raw output of YOLO26 (detections without a gradient, then side outputs) or of YOLOv8."""

    def __init__(self, end2end: bool) -> None:
        super().__init__()
        self.model = torch.nn.Sequential(torch.nn.Identity())
        self.model[-1].end2end = end2end
        self.end2end = end2end
        self.weight = torch.nn.Parameter(torch.ones(1))

    def forward(self, x: torch.Tensor) -> Any:
        rows = _class_rows(self.weight * x)
        if self.end2end:
            return x.mean().detach().expand(1, 300, 6), {"one2many": {"scores": rows}}
        return torch.cat([torch.zeros(1, 4, 400), torch.sigmoid(rows)], dim=1)


def _class_rows(x: torch.Tensor) -> torch.Tensor:
    """Eight classes: 0 is brightness, the others are darkness."""
    bright = 8 * (x.mean() - 0.5)
    return torch.stack([bright, *[-bright] * 7])[None, :, None].expand(1, 8, 400)


class _Plugin:
    def __init__(self, end2end: bool = True) -> None:
        self._model = SimpleNamespace(model=_Net(end2end))
        self.calls = 0

    def scores(self, x: torch.Tensor) -> SimpleNamespace:
        self.calls += 1
        return SimpleNamespace(logits=_class_rows(x))


def _picture() -> np.ndarray:
    image = np.full((64, 64, 3), 150, np.uint8)
    image[24:40, 24:40] = 90  # an edge, for the edge mask
    return image


def _run(plugin: str, model: _Plugin, **settings: Any) -> tuple[float, dict[str, Any]]:
    image = _picture()
    hit, meta = build_attack_plugin(plugin, **{**SHORT.get(plugin, {}), **settings}).apply(
        image, model=model, seed=0
    )
    return float(hit.astype(float).mean() - image.mean()), meta


@pytest.mark.parametrize("plugin", SHORT)
def test_both_class_goals_follow_the_reported_scores_on_an_end_to_end_model(plugin: str) -> None:
    for goal, sign in ((HIDE, -1), (INTO, 1)):
        model = _Plugin()
        change, meta = _run(plugin, model, **goal)
        assert change * sign > 0, (goal, change)
        assert model.calls > 0
        assert meta["gradient_path"] == "scores"  # what was used, not what was asked for


@pytest.mark.parametrize("plugin", SHORT)
def test_everything_that_worked_before_stays_on_the_legacy_loss(plugin: str) -> None:
    for model, goal in (
        (_Plugin(), {}),
        (_Plugin(end2end=False), HIDE),
        (_Plugin(end2end=False), {}),
    ):
        _, meta = _run(plugin, model, **goal)
        assert model.calls == 0
        assert meta["gradient_path"] == "legacy"


def test_one_attack_object_picks_the_path_for_each_model() -> None:
    attack = build_attack_plugin("fgsm", **HIDE)
    for end2end, path in ((True, "scores"), (False, "legacy"), (True, "scores")):
        _, meta = attack.apply(_picture(), model=_Plugin(end2end))
        assert meta["gradient_path"] == path


@pytest.mark.parametrize("plugin", ["fgsm", "pgd", "deepfool"])
def test_the_switch_is_said_once_and_the_old_warning_is_not(
    plugin: str, caplog: pytest.LogCaptureFixture
) -> None:
    attack = build_attack_plugin(plugin, **HIDE, **({} if plugin == "fgsm" else {"steps": 2}))
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            attack.apply(_picture(), model=_Plugin(), seed=0)
    said = [r.getMessage() for r in caplog.records]
    assert len(said) == 1, said
    assert "end-to-end model" in said[0] and "scores the detector reports" in said[0]
    if plugin != "deepfool":  # who asks for that path needs no message
        caplog.clear()
        _run(plugin, _Plugin(), gradient_path="scores", **HIDE)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_bare_end_to_end_network_gets_a_clear_refusal() -> None:
    attack = FGSMAttack(objective=AttackObjective.from_params(HIDE))
    with pytest.raises(TypeError, match=r"class goal .* scores\(\)"):
        attack._apply_to_tensor(torch.full((1, 3, 64, 64), 0.6), _Plugin()._model)


def test_target_still_compares_raw_outputs() -> None:
    attack, model = FGSMAttack(objective=AttackObjective.from_params(HIDE)), _Plugin()
    x = torch.full((1, 3, 64, 64), 0.6)
    with pytest.raises(RuntimeError, match="grad"):  # raw detections have none, as before
        attack._apply_to_tensor(x, model, target=torch.zeros(1, 300, 6))
    assert model.calls == 0


def test_deepfool_hides_a_class_and_refuses_the_goal_it_cannot_reach() -> None:
    model = _Plugin()
    change, meta = _run("deepfool", model, steps=2, **HIDE)
    assert change < 0
    assert model.calls == 2
    assert meta["gradient_path"] == "scores"
    with pytest.raises(ValueError, match="DeepFool"):
        _run("deepfool", _Plugin(), steps=2, **INTO)
    for old, goal in (
        (_Plugin(), {}),
        (_Plugin(end2end=False), HIDE),
        (_Plugin(end2end=False), INTO),
    ):
        _, meta = _run("deepfool", old, steps=2, **goal)
        assert old.calls == 0
        assert meta["gradient_path"] == "legacy"


@pytest.fixture(scope="module")
def yolo26() -> YOLOModelAdapter:
    model = YOLOModelAdapter(model=str(ROOT / "yolo26n.pt"))
    model.load()
    return model


def _top(model: YOLOModelAdapter, image: np.ndarray, target_class: int) -> float:
    x = torch.from_numpy(image[:, :, ::-1].copy()).permute(2, 0, 1)[None].float() / 255
    with torch.no_grad():
        return float(torch.sigmoid(model.scores(x).logits[:, target_class]).max())


def _photos(model: YOLOModelAdapter, count: int, side: int) -> list[np.ndarray]:
    """Photos in which the model is sure of a person."""
    found: list[np.ndarray] = []
    for path in sorted(PHOTOS.glob("*.jpg")):
        image = cv2.resize(cv2.imread(str(path)), (side, side), interpolation=cv2.INTER_AREA)
        if _top(model, image, 0) > 0.6:
            found.append(image)
        if len(found) == count:
            return found
    raise AssertionError(f"only {len(found)} photos")


@needs_lab
@pytest.mark.parametrize("plugin", ["fgsm", "pgd", "eot_pgd"])
@pytest.mark.parametrize("goal", [HIDE, {**INTO, "target_class": 2}], ids=["hide", "into"])
def test_on_yolo26_the_default_equals_asking_for_the_scores_path(
    plugin: str, goal: dict[str, Any], yolo26
) -> None:
    image = _photos(yolo26, 1, side=160)[0]
    default, asked = (
        build_attack_plugin(plugin, **SHORT[plugin], **goal, **more).apply(
            image, model=yolo26, seed=3
        )[0]
        for more in ({}, {"gradient_path": "scores"})
    )
    assert (default != image).any()
    assert np.array_equal(default, asked)


@needs_lab
def test_on_yolo26_the_goals_do_what_they_say_and_noise_does_not(yolo26) -> None:
    photos = _photos(yolo26, 2, side=320)
    rng = np.random.default_rng(0)
    # let both finish: stopped at 8 steps, rounding (1 or 3 threads) decided single photos
    pgd = {"steps": 20, "alpha": 0.004}
    # attack, settings, its largest change per pixel, class, direction, how far beyond noise
    cases = [
        ("pgd", {**pgd, **HIDE}, 0.016, 0, -1, 0.3),
        ("pgd", {**pgd, **INTO, "target_class": 2}, 0.016, 2, 1, 0.3),
        ("deepfool", {"steps": 16, **HIDE}, 0.05, 0, -1, 0.3),
    ]
    for plugin, settings, eps, c, sign, margin in cases:
        attack = build_attack_plugin(plugin, **settings)
        gain = []
        for i, image in enumerate(photos):
            hit = attack.apply(image, model=yolo26, seed=i)[0]
            assert np.abs(hit.astype(int) - image.astype(int)).max() <= round(eps * 255) + 1
            noise = image + eps * 255 * rng.choice([-1.0, 1.0], image.shape)
            noise = np.rint(noise).clip(0, 255).astype(np.uint8)
            gain.append(sign * (_top(yolo26, hit, c) - _top(yolo26, noise, c)))
        assert min(gain) > 0, (plugin, settings, gain)
        assert np.mean(gain) > margin, (plugin, settings, gain)
