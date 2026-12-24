"""BaseModel.scores: the gradient path of a model plugin (legacy audit fix 6)."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest
import torch
from ultralytics.nn.modules.head import (
    Detect,
    RTDETRDecoder,
    Segment,
    WorldDetect,
    YOLOEDetect,
    v10Detect,
)

import lab.plugins.core.models.yolo_adapter as yolo_adapter
from lab.models.gradients import (
    DetectHeadScores,
    GradientsUnavailable,
    WorldDetectScores,
    build_head_scores,
    guard_batch_norms,
)
from lab.plugins.core.models.yolo_adapter import YOLOModelAdapter
from lab.plugins.extra.models.torchvision_adapter import FasterRCNNAdapter

ROOT = Path(__file__).resolve().parents[1]
AP_TRAINER = Path(
    os.environ.get("AP_UNIVERSAL_PATCH", "~/Adversarial_Patch/experiments/universal_patch.py")
).expanduser()
PRACTICE = (ROOT / "inria/val100", ROOT / "coco/person_val150")  # practice sets only
MODELS = ("yolo26n.pt", "yolov8n.pt")
WORLD = "yolov8s-worldv2.pt"
needs_models = pytest.mark.skipif(
    not all((ROOT / m).is_file() for m in MODELS), reason="yolo26n.pt / yolov8n.pt not present"
)
needs_world = pytest.mark.skipif(not (ROOT / WORLD).is_file(), reason=f"{WORLD} not present")
needs_parity_data = pytest.mark.skipif(
    not AP_TRAINER.is_file() or not all((p / "images").is_dir() for p in PRACTICE),
    reason="Adversarial_Patch's universal_patch.py or the practice sets are not present",
)


@pytest.fixture(scope="module", params=[*MODELS, pytest.param(WORLD, marks=needs_world)])
def adapter(request: pytest.FixtureRequest) -> YOLOModelAdapter:
    return YOLOModelAdapter(model=str(ROOT / request.param))


def _noise(side: int = 160) -> torch.Tensor:
    return torch.rand(1, 3, side, side, generator=torch.Generator().manual_seed(0))


def _load_ap():
    spec = importlib.util.spec_from_file_location("_ap_universal_patch", AP_TRAINER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@needs_models
@needs_parity_data
@pytest.mark.parametrize("name", MODELS)  # the trainer's handle can't read YOLO-World
def test_logits_centers_and_gradients_equal_the_patch_trainers_handle(name: str) -> None:
    adapter = YOLOModelAdapter(model=str(ROOT / name))
    ap = _load_ap()
    handle = ap.Handle(str(adapter.model), "cpu")
    for folder in PRACTICE:
        item = ap.load_dataset(folder / "images", folder / "labels", limit=1)[0]
        x = ap.to_tensor(item["img"], "cpu")[None]
        old_x, new_x = x.clone().requires_grad_(True), x.clone().requires_grad_(True)
        old = handle(old_x)
        new = adapter.scores(new_x)
        assert torch.equal(new.logits, old)
        assert torch.equal(new.centers, handle.centers())
        # every logit counts, with random weights: any wrong path in the graph shows up
        weights = torch.randn(old.shape, generator=torch.Generator().manual_seed(1))
        (old * weights).sum().backward()
        (new.logits * weights).sum().backward()
        assert float(old_x.grad.abs().sum()) > 0
        assert torch.equal(new_x.grad, old_x.grad)


@needs_models
def test_scores_are_the_confidences_the_stock_detector_reports(adapter) -> None:
    from ultralytics import YOLO

    x = _noise()
    probs = adapter.scores(x).logits.sigmoid()
    model = YOLO(str(adapter.model)).model.eval()
    with torch.no_grad():
        reported = model(x)[0]
    if model.model[-1].end2end:  # (B, 300, [xyxy, conf, class]): the best conf, best first
        best = probs.flatten(1).topk(reported.shape[1]).values
        assert torch.allclose(best, reported[..., 4], atol=1e-6)
    else:  # (B, 4 + nc, A)
        assert torch.allclose(probs, reported[:, 4:], atol=1e-6)


@needs_models
def test_gradient_matches_a_finite_difference(adapter) -> None:
    from ultralytics import YOLO

    scores = build_head_scores(YOLO(str(adapter.model)).model.eval().double())
    x = _noise().double() * 0.8 + 0.1
    direction = torch.randn(x.shape, generator=torch.Generator().manual_seed(2), dtype=torch.double)

    def loss(z: torch.Tensor) -> torch.Tensor:
        return scores(z).logits[:, 0].logsumexp(dim=1).sum()

    xg = x.clone().requires_grad_(True)
    loss(xg).backward()
    slope = float((xg.grad * direction).sum())
    step = 1e-6
    numeric = float(loss(x + step * direction) - loss(x - step * direction)) / (2 * step)
    assert abs(slope) > 1e-3
    assert slope == pytest.approx(numeric, rel=1e-4)


def _world_photo(folder: Path) -> np.ndarray:
    """A practice photo as RGB, 320 high and 256 wide: not square, so swapped axes show up."""
    path = sorted((folder / "images").iterdir())[0]
    return cv2.resize(cv2.imread(str(path)), (256, 320), interpolation=cv2.INTER_AREA)[:, :, ::-1]


def _batch(rgb: np.ndarray) -> torch.Tensor:
    return torch.from_numpy(rgb.copy()).permute(2, 0, 1)[None].float() / 255


@needs_world
def test_yolo_world_gradient_and_centers_are_the_stock_detectors() -> None:
    from ultralytics import YOLO

    adapter = YOLOModelAdapter(model=str(ROOT / WORLD))
    stock = YOLO(str(ROOT / WORLD)).model.eval()
    for folder in PRACTICE:
        x = _batch(_world_photo(folder))
        stock_x, our_x = x.clone().requires_grad_(True), x.clone().requires_grad_(True)
        # the photo twice, reading the first: for a batch of one the stock gradient itself is wrong
        reported = stock(torch.cat([stock_x, x]))[0][:1, 4:]
        ours = adapter.scores(our_x)
        # every reported confidence counts, with random weights
        weights = torch.randn(reported.shape, generator=torch.Generator().manual_seed(1))
        (reported * weights).sum().backward()
        (ours.logits.sigmoid() * weights).sum().backward()
        largest = float(stock_x.grad.abs().max())
        assert largest > 0
        assert torch.allclose(our_x.grad, stock_x.grad, rtol=0, atol=1e-3 * largest)
        head = stock.model[-1]
        assert torch.equal(ours.centers, (head.anchors * head.strides).T)


def test_guarded_batch_norm_has_the_right_gradient_for_one_image() -> None:
    """Plain PyTorch, no weights: in eval mode a batch norm is one scale per channel, so the exact
    gradient is known. Without the guard torch 2.5.1 is off by more than the gradient's own size."""
    make = torch.Generator().manual_seed(0)
    norm = torch.nn.BatchNorm2d(8).double().eval()
    norm.running_var.copy_(torch.linspace(0.01, 0.1, 8))
    guard_batch_norms(norm)
    for batch in (1, 2):
        x = torch.randn(batch, 8, 5, 6, generator=make, dtype=torch.double, requires_grad=True)
        text = torch.randn(batch, 3, 8, generator=make, dtype=torch.double)
        weights = torch.randn(batch, 3, 5, 6, generator=make, dtype=torch.double)
        (torch.einsum("bchw,bkc->bkhw", norm(x), text) * weights).sum().backward()
        scale = 1 / (norm.running_var + norm.eps).sqrt()
        exact = torch.einsum("bkhw,bkc->bchw", weights, text) * scale[None, :, None, None]
        assert torch.allclose(x.grad, exact)


@needs_world
def test_yolo_world_class_0_is_the_person_predict_reports(tmp_path: Path) -> None:
    rgb = _world_photo(PRACTICE[1])
    cv2.imwrite(str(tmp_path / "p.png"), rgb[:, :, ::-1])
    model = YOLOModelAdapter(model=str(ROOT / WORLD))
    found = model.predict([tmp_path / "p.png"], imgsz=320, conf=0.05, verbose=False)[0]
    people = [i for i, c in enumerate(found["class_ids"]) if c == 0]
    best = max(people, key=lambda i: found["scores"][i])
    out = model.scores(_batch(rgb))
    top = int(out.logits[0, 0].argmax())
    assert float(out.logits[0, 0, top].sigmoid()) == pytest.approx(found["scores"][best], abs=1e-3)
    x1, y1, x2, y2 = found["boxes"][best]
    x, y = out.centers[top].tolist()
    assert x1 < x < x2 and y1 < y < y2


@needs_models
def test_off_until_called_and_untouched_by_predict(tmp_path: Path) -> None:
    photo = tmp_path / "p.png"
    cv2.imwrite(str(photo), np.random.default_rng(0).integers(0, 255, (160, 160, 3), np.uint8))
    model = YOLOModelAdapter(model=str(ROOT / "yolo26n.pt"))
    model.predict([photo], imgsz=160, verbose=False)
    assert model._grad is None  # the old path never builds the gradient copy
    x = _noise().requires_grad_(True)
    after = model.scores(x)
    after.logits[:, 0].max().backward()
    assert float(x.grad.abs().sum()) > 0
    fresh = YOLOModelAdapter(model=str(ROOT / "yolo26n.pt")).scores(_noise())
    assert torch.equal(after.logits, fresh.logits)  # predict fuses the shared model, not this one
    model.model = str(ROOT / "yolov8n.pt")
    model.load()
    assert not torch.equal(model.scores(_noise()).logits, fresh.logits)  # load() drops the old copy


@needs_models
def test_private_copy_is_frozen_and_in_eval_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    real = yolo_adapter.YOLO

    def training_yolo(path: str) -> SimpleNamespace:
        return SimpleNamespace(model=real(path).model.train().requires_grad_(True))

    monkeypatch.setattr(yolo_adapter, "YOLO", training_yolo)
    model = YOLOModelAdapter(model=str(ROOT / "yolo26n.pt"))
    model.scores(_noise())
    assert model._grad is not None
    assert not any(p.requires_grad for p in model._grad.model.parameters())


class _OneHead(torch.nn.Module):
    """A 'model' that is only a head: the smallest thing DetectHeadScores looks at."""

    def __init__(self, head: torch.nn.Module) -> None:
        super().__init__()
        self.model = torch.nn.ModuleList([head])


def _only(head_class: type) -> _OneHead:
    head = head_class.__new__(head_class)
    torch.nn.Module.__init__(head)
    return _OneHead(head)


@pytest.mark.parametrize("head_class", [RTDETRDecoder, v10Detect, Segment, YOLOEDetect])
def test_refuses_heads_it_does_not_know(head_class: type) -> None:
    for build in (build_head_scores, DetectHeadScores, WorldDetectScores):
        with pytest.raises(GradientsUnavailable, match=head_class.__name__):
            build(_only(head_class))


def test_each_class_takes_only_its_own_head() -> None:
    with pytest.raises(GradientsUnavailable, match="WorldDetect head"):
        DetectHeadScores(_only(WorldDetect))
    with pytest.raises(GradientsUnavailable, match="Detect head"):
        WorldDetectScores(_only(Detect))


def test_models_without_a_gradient_path_refuse() -> None:
    with pytest.raises(GradientsUnavailable, match="FasterRCNNAdapter"):
        FasterRCNNAdapter().scores(_noise())


@needs_models
@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (torch.zeros(3, 160, 160), "float"),
        (torch.zeros(160, 3, 160), "float"),  # no batch dimension, but shape[1] is 3
        (torch.zeros(1, 4, 160, 160), "float"),
        (torch.zeros(1, 3, 160, 160, dtype=torch.uint8), "float"),
        (torch.zeros(1, 3, 160, 150), "multiples of 32"),
        (torch.zeros(1, 3, 150, 160), "multiples of 32"),
        (torch.full((1, 3, 160, 160), 114.0), r"\[0, 1\]"),
        (torch.full((1, 3, 160, 160), -0.5), r"\[0, 1\]"),
        (torch.full((1, 3, 160, 160), float("nan")), r"\[0, 1\]"),
    ],
)
def test_refuses_bad_input(adapter, bad: torch.Tensor, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        adapter.scores(bad)


def _fresh_scores(name: str = "yolo26n.pt") -> Any:
    from ultralytics import YOLO

    return build_head_scores(YOLO(str(ROOT / name)).model.eval())


@needs_models
@pytest.mark.parametrize("name", ["yolo26n.pt", pytest.param(WORLD, marks=needs_world)])
def test_refuses_train_mode(name: str) -> None:
    scores = _fresh_scores(name)
    scores.model.model[1].train()  # one block is enough to change BatchNorm
    with pytest.raises(GradientsUnavailable, match="train mode"):
        scores(_noise())


@needs_models
def test_refuses_logits_that_are_not_the_stock_detectors(monkeypatch: pytest.MonkeyPatch) -> None:
    scores = _fresh_scores()
    monkeypatch.setattr(scores._hook, "branch", lambda: scores.head.one2many)
    with pytest.raises(GradientsUnavailable, match="differ from the stock"):
        scores(_noise())


@needs_models
def test_refuses_logits_without_a_gradient(monkeypatch: pytest.MonkeyPatch) -> None:
    scores = _fresh_scores()
    scores.model.requires_grad_(False)

    def detached_grab(module: Detect, inputs: tuple) -> None:  # what ultralytics does for YOLO26
        scores._hook._feats = [f.detach() for f in inputs[0]]

    monkeypatch.setattr(scores._hook, "_grab", detached_grab)
    with pytest.raises(GradientsUnavailable, match="no gradient"):
        scores(_noise().requires_grad_(True))
    with torch.no_grad():  # a gradient-free attack may still ask for the values
        assert scores(_noise().requires_grad_(True)).logits.shape[1] == 80
    assert not scores.head._forward_hooks and not scores.head._forward_pre_hooks


@needs_world
def test_yolo_world_refuses_scores_it_did_not_report_or_without_a_gradient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scores = _fresh_scores(WORLD)
    scores.model.requires_grad_(False)
    stock = scores.model.forward

    def side_scores(change: Any) -> None:
        def forward(x: torch.Tensor) -> tuple:
            reported, side = stock(x)
            return reported, {**side, "scores": change(side["scores"])}

        monkeypatch.setattr(scores.model, "forward", forward)

    side_scores(lambda s: s + 0.5)
    with pytest.raises(GradientsUnavailable, match="differ from the stock"):
        scores(_noise() * 0.5)
    side_scores(lambda s: s.detach())
    with pytest.raises(GradientsUnavailable, match="no gradient"):
        scores(_noise().requires_grad_(True))
    with torch.no_grad():  # a gradient-free attack may still ask for the values
        assert scores(_noise().requires_grad_(True)).logits.shape[1] == 80
