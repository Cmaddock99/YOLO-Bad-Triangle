"""Attacks on end-to-end models (YOLO26), 2026-12-22: FGSM, PGD and EOT-PGD with
gradient_path="scores" (design step 6), and the score the Square attack searches on. The same checks
on YOLO-World (step 7), where the legacy loss works too."""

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
from lab.plugins.core.attacks.fgsm_adapter import FGSMAttack
from lab.plugins.core.attacks.pgd_adapter import PGDAttack
from lab.plugins.core.attacks.square_adapter import SquareAttack
from lab.plugins.core.models.yolo_adapter import YOLOModelAdapter

ROOT = Path(__file__).resolve().parents[1]
PHOTOS = ROOT / "coco/person_val150/images"  # a practice set
needs_lab = pytest.mark.skipif(
    not PHOTOS.is_dir() or not all((ROOT / m).is_file() for m in ("yolo26n.pt", "yolov8n.pt")),
    reason="weights or practice photos not present",
)
needs_world = pytest.mark.skipif(
    not PHOTOS.is_dir() or not (ROOT / "yolov8s-worldv2.pt").is_file(),
    reason="YOLO-World weights or practice photos not present",
)
PGD = {"steps": 4, "alpha": 0.004}


def _model(name: str) -> YOLOModelAdapter:
    model = YOLOModelAdapter(model=str(ROOT / name))
    model.load()
    return model


@pytest.fixture(scope="module")
def yolo26() -> YOLOModelAdapter:
    return _model("yolo26n.pt")


@pytest.fixture(scope="module")
def yolov8() -> YOLOModelAdapter:
    return _model("yolov8n.pt")


@pytest.fixture(scope="module")
def world() -> YOLOModelAdapter:
    return _model("yolov8s-worldv2.pt")


def _person(model: YOLOModelAdapter, image: np.ndarray) -> float:
    x = torch.from_numpy(image[:, :, ::-1].copy()).permute(2, 0, 1)[None].float() / 255
    with torch.no_grad():
        return float(torch.sigmoid(model.scores(x).logits[:, 0]).max())


def _photos(model: YOLOModelAdapter, count: int, side: int = 320) -> list[np.ndarray]:
    """Photos in which the model is sure of a person."""
    found = []
    for path in sorted(PHOTOS.glob("*.jpg")):
        image = cv2.resize(cv2.imread(str(path)), (side, side), interpolation=cv2.INTER_AREA)
        if _person(model, image) > 0.6:
            found.append(image)
        if len(found) == count:
            break
    assert len(found) == count
    return found


@needs_lab
@pytest.mark.parametrize("plugin", ["fgsm", "pgd", "eot_pgd"])
@pytest.mark.parametrize(
    "objective",
    [
        {},
        {"objective_mode": "target_class_misclassification", "target_class": 2},
        {"objective_mode": "class_conditional_hiding", "target_class": 0},
    ],
    ids=["untargeted", "target_class", "class_hide"],
)
@pytest.mark.parametrize(
    "name", ["yolov8n.pt", pytest.param("yolov8s-worldv2.pt", marks=needs_world)]
)
def test_where_the_legacy_loss_works_both_paths_take_the_same_step(
    name: str, plugin: str, objective: dict[str, Any]
) -> None:
    model = _model(name)  # fresh: predict() would fuse the legacy path's copy
    image = _photos(model, 1, side=160)[0]
    more = {} if plugin == "fgsm" else PGD
    old, new = (
        build_attack_plugin(plugin, gradient_path=path, **objective, **more).apply(
            image, model=model, seed=3
        )[0]
        for path in ("legacy", "scores")
    )
    assert np.abs(old.astype(int) - image.astype(int)).max() > 0
    assert np.mean(old == new) > 0.999  # equal up to the sign of gradients that round to 0


@needs_lab
@pytest.mark.parametrize("plugin", ["pgd", "eot_pgd"])
def test_on_yolo26_the_scores_path_lowers_person_scores_and_beats_the_legacy_loss(
    plugin: str, yolo26
) -> None:
    # EOT-PGD costs one pass per view, so fewer photos and views
    photos = _photos(yolo26, 4 if plugin == "pgd" else 2)
    more = {} if plugin == "pgd" else {"eot_samples": 2}
    clean = [_person(yolo26, image) for image in photos]
    after = {}
    for path in ("legacy", "scores"):
        attack = build_attack_plugin(plugin, gradient_path=path, steps=8, alpha=0.004, **more)
        hit = [attack.apply(image, model=yolo26, seed=i)[0] for i, image in enumerate(photos)]
        after[path] = [_person(yolo26, image) for image in hit]
    # measured 2026-12-22, clean / legacy / scores: PGD 0.81 / 0.77 / 0.21, EOT-PGD 0.76 / 0.76 / 0.47
    margin = 0.3 if plugin == "pgd" else 0.15
    assert all(a < c for a, c in zip(after["scores"], clean, strict=True)), (clean, after)
    assert np.mean(after["scores"]) < np.mean(after["legacy"]) - margin, (clean, after)


@needs_lab
def test_one_fgsm_step_on_the_scores_path_lowers_yolo26s_person_scores(yolo26) -> None:
    photos = _photos(yolo26, 4)
    clean = [_person(yolo26, image) for image in photos]
    fgsm = build_attack_plugin("fgsm", gradient_path="scores")
    single = [_person(yolo26, fgsm.apply(image, model=yolo26)[0]) for image in photos]
    assert np.mean(single) < np.mean(clean) - 0.01, (clean, single)


@needs_lab
@pytest.mark.parametrize("plugin", ["fgsm", "pgd", "eot_pgd", "deepfool", "cw"])
def test_the_legacy_loss_warns_once_on_yolo26_and_never_on_yolov8(
    plugin: str, yolo26, yolov8, caplog: pytest.LogCaptureFixture
) -> None:
    short = {"fgsm": {}, "cw": {"max_iter": 1}, "deepfool": {"steps": 1}}
    image = _photos(yolo26, 1, side=160)[0]

    def warnings(model: YOLOModelAdapter, **extra: Any) -> int:
        attack = build_attack_plugin(plugin, **short.get(plugin, {"steps": 1}), **extra)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            for _ in range(2):
                attack.apply(image, model=model, seed=0)
        return sum("end-to-end model" in r.getMessage() for r in caplog.records)

    assert warnings(yolo26) == 1
    assert warnings(yolov8) == 0
    if plugin in {"fgsm", "pgd", "eot_pgd"}:
        assert warnings(yolo26, gradient_path="scores") == 0


class _Raw(torch.nn.Module):
    """A bare network: raw numbers out, no ``scores``."""

    def __init__(self) -> None:
        super().__init__()
        self.weight = torch.nn.Parameter(torch.ones(1))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.weight * x.mean() * torch.ones(1, 3, 5)


class _OnlyScores:
    """A model plugin whose confidences follow the picture: class 0 is brightness, class 1 darkness.
    ``calls`` shows whether an attack used them."""

    def __init__(self, classes: int = 2) -> None:
        self._model = _Raw()
        self.classes = classes
        self.calls = 0

    def scores(self, x: torch.Tensor) -> SimpleNamespace:
        self.calls += 1
        bright = 8 * (x.mean(dim=(1, 2, 3)) - 0.5)
        rows = torch.stack([bright, -bright][: self.classes], dim=1)
        return SimpleNamespace(logits=rows[:, :, None].expand(-1, -1, 4))


def _shift(attack: FGSMAttack, model: _OnlyScores, level: float = 0.6) -> float:
    x = torch.full((1, 3, 32, 32), level)
    return float((attack._apply_to_tensor(x, model) - x).mean())


@pytest.mark.parametrize("kind", [FGSMAttack, PGDAttack])
def test_each_objective_moves_the_picture_the_right_way(kind: type[FGSMAttack]) -> None:
    from lab.attacks.objective import AttackObjective

    def attack(**objective: Any) -> FGSMAttack:
        extra = {"random_start": False, "alpha": 0.004, "steps": 3} if kind is PGDAttack else {}
        return kind(
            epsilon=0.01,
            objective=AttackObjective.from_kwargs(**objective),
            gradient_path="scores",
            **extra,
        )

    hide = {"mode": "class_conditional_hiding", "target_class": 0}
    want = {"mode": "target_class_misclassification", "target_class": 0}
    assert _shift(attack(), _OnlyScores()) == pytest.approx(-0.01)  # the strongest class falls
    assert _shift(attack(), _OnlyScores(), level=0.4) == pytest.approx(0.01)
    assert _shift(attack(**want), _OnlyScores()) == pytest.approx(0.01)
    assert _shift(attack(**hide), _OnlyScores()) == pytest.approx(-0.01)
    # a one-class detector: the legacy loss can't read that layout, this one can
    assert _shift(attack(), _OnlyScores(classes=1)) == pytest.approx(-0.01)
    assert _shift(attack(**hide), _OnlyScores(classes=1)) == pytest.approx(-0.01)
    # hiding also pushes the other classes up, by preserve_weight
    conf = torch.tensor([[[0.8, 0.6], [0.1, 0.3]]])
    assert float(attack(**hide, preserve_weight=0.5)._confidence_loss(conf)) == pytest.approx(-0.6)
    one = attack(**hide)._confidence_loss(torch.tensor([[[0.8, 0.6]]]))  # no other class: not NaN
    assert float(one) == pytest.approx(-0.7)
    with pytest.raises(ValueError, match="out of range"):
        _shift(attack(mode="target_class_misclassification", target_class=2), _OnlyScores())


def test_the_scores_path_refuses_what_it_cannot_do_and_the_default_stays_legacy() -> None:
    attack = FGSMAttack(gradient_path="scores")
    x = torch.full((1, 3, 32, 32), 0.5)
    with pytest.raises(TypeError, match=r"scores\(\)"):
        attack._apply_to_tensor(x, _Raw())
    with pytest.raises(ValueError, match="target="):
        attack._apply_to_tensor(x, _OnlyScores(), target=x)
    for plugin in ("fgsm", "pgd", "eot_pgd"):
        with pytest.raises(ValueError, match="gradient_path"):
            build_attack_plugin(plugin, gradient_path="score")
        assert build_attack_plugin(plugin).gradient_path == "legacy"
    model = _OnlyScores()
    FGSMAttack()._apply_to_tensor(x, model)
    assert model.calls == 0


def test_the_run_record_says_which_path_was_used() -> None:
    image = np.full((32, 32, 3), 150, np.uint8)
    for plugin in ("fgsm", "pgd", "eot_pgd"):
        for path in ("legacy", "scores"):
            _, meta = build_attack_plugin(plugin, gradient_path=path).apply(
                image, model=_OnlyScores()
            )
            assert meta["gradient_path"] == path


@needs_lab
@pytest.mark.parametrize("name", ["yolo26", "yolov8", pytest.param("world", marks=needs_world)])
def test_square_searches_on_the_confidences_the_detector_reports(name: str, request) -> None:
    model = request.getfixturevalue(name)
    image = _photos(model, 1)[0]
    x = torch.from_numpy(image[:, :, ::-1].copy()).permute(2, 0, 1)[None].float() / 255
    with torch.no_grad():
        score = SquareAttack()._score(FGSMAttack._resolve_torch_model(model)(x))
        conf = torch.sigmoid(model.scores(x).logits.float())
    # YOLO26 reports every class of a spot; for YOLOv8 and YOLO-World the best class of each counts
    conf = conf if name == "yolo26" else conf.amax(dim=1)
    expected = float(conf[conf > 0.1].sum())
    assert expected > 0.6
    assert score == pytest.approx(expected, rel=1e-3)


@needs_world
def test_pgd_and_square_lower_yolo_worlds_person_scores(world) -> None:
    photos = _photos(world, 3)
    clean = np.array([_person(world, image) for image in photos])
    pgd = build_attack_plugin("pgd", gradient_path="scores", steps=8, alpha=0.004)
    square = build_attack_plugin("square", n_queries=60)
    for attack in (pgd, square):
        hit = [attack.apply(image, model=world, seed=i)[0] for i, image in enumerate(photos)]
        after = np.array([_person(world, image) for image in hit])
        assert (after < clean).all(), (attack.name, clean, after)
        assert after.mean() < clean.mean() - 0.1, (attack.name, clean, after)
