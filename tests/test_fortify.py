from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import cv2
import numpy as np
import pytest
import torch

from lab.fortify import (
    HeadLogits,
    NoAdversary,
    PatchPoolAdversary,
    PatchPoolConfig,
    boxmax_loss,
    paste,
    torso_squares,
)
from lab.fortify.adversary import reptile_update
from lab.fortify.trainer import person_boxes

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = ROOT / "yolo26n.pt"
SUBSET = ROOT / "coco" / "val2017_subset500"
needs_model = pytest.mark.skipif(not WEIGHTS.is_file(), reason="yolo26n.pt not present")
needs_subset = pytest.mark.skipif(
    not (SUBSET / "images").is_dir() or not (SUBSET / "labels").is_dir(),
    reason="coco/val2017_subset500 not present",
)


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_torso_squares_match_the_pretrained_patch_attack(tmp_path: Path) -> None:
    from lab.plugins.extra.attacks.pretrained_patch_adapter import PretrainedPatchAttackAdapter

    patch = tmp_path / "p.png"
    cv2.imwrite(str(patch), np.full((300, 300, 3), 128, np.uint8))
    attack = PretrainedPatchAttackAdapter(
        artifact_path=str(patch),
        person_scale=0.25,
        placement_mode="all_persons_torso",
        min_patch_px=16,
    )
    rng = np.random.default_rng(0)
    for _ in range(50):
        h, w = int(rng.integers(200, 900)), int(rng.integers(200, 900))
        boxes = []
        for _ in range(int(rng.integers(1, 6))):
            x1, y1 = rng.uniform(-20, w - 10), rng.uniform(-20, h - 10)
            boxes.append([x1, y1, x1 + rng.uniform(5, w / 2), y1 + rng.uniform(5, h)])
        ours = torso_squares(np.asarray(boxes), h, w)
        expected = []
        for box in sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])):
            side = attack._scaled_patch(box, (h, w, 3)).shape[0]
            top, left = type(attack)._torso_position(box, (side, side), (h, w, 3))
            expected.append((top, left, side))
        assert ours == expected


def test_paste_writes_the_resized_patch_and_passes_gradients() -> None:
    img = torch.rand(3, 64, 80)
    patch = torch.rand(3, 30, 30, requires_grad=True)
    out = paste(img, patch, [(5, 6, 20), (10, 10, 30)])  # the second covers part of the first
    assert torch.equal(
        out[:, 10:40, 10:40],
        torch.nn.functional.interpolate(
            patch[None], size=(30, 30), mode="bilinear", align_corners=False
        )[0].detach(),
    )
    mask = torch.ones(64, 80, dtype=torch.bool)
    mask[5:25, 6:26] = False
    mask[10:40, 10:40] = False
    assert torch.equal(out[:, mask], img[:, mask])
    out.sum().backward()
    assert patch.grad is not None and float(patch.grad.abs().sum()) > 0
    assert paste(img, patch, []) is img


def test_boxmax_loss_is_the_mean_hinged_box_max() -> None:
    logits = torch.tensor([[0.0, 2.0, -3.0, 1.0], [5.0, -1.0, -2.0, -4.0]])
    centers = torch.tensor([[1.0, 1.0], [3.0, 3.0], [8.0, 8.0], [9.0, 2.0]])
    boxes = [np.array([[0, 0, 4, 4], [7, 7, 9, 9]]), np.array([[8, 0, 10, 4], [20, 20, 30, 30]])]
    # image 0: box A max(0, 2) = 2 -> 3.5; box B -3 -> relu(-1.5) = 0; image 1: box C anchor 3 = -4 -> 0; box D no anchor
    expected = torch.tensor([3.5, 0.0, 0.0]).mean()
    assert torch.allclose(boxmax_loss(logits, centers, boxes, margin=-1.5), expected)
    assert float(boxmax_loss(logits, centers, [np.zeros((0, 4)), np.zeros((0, 4))])) == 0.0


def test_person_boxes_from_an_ultralytics_batch() -> None:
    batch = {
        "img": torch.zeros(3, 3, 100, 200),
        "cls": torch.tensor([[0.0], [2.0], [0.0], [0.0]]),
        "batch_idx": torch.tensor([0.0, 0.0, 2.0, 2.0]),
        "bboxes": torch.tensor(
            [
                [0.5, 0.5, 0.2, 0.4],
                [0.1, 0.1, 0.1, 0.1],
                [0.25, 0.5, 0.1, 0.2],
                [0.75, 0.25, 0.5, 0.5],
            ]
        ),
    }
    out = person_boxes(batch, 100, 200)
    assert [len(b) for b in out] == [1, 0, 2]
    assert torch.allclose(out[0], torch.tensor([[80.0, 30.0, 120.0, 70.0]]))
    assert torch.allclose(out[2][1], torch.tensor([100.0, 0.0, 200.0, 50.0]))


def test_reptile_moves_only_used_patches() -> None:
    pool = torch.zeros(4, 3, 8, 8)
    adapted = torch.ones(3, 3, 8, 8)
    adapted[1] = 0.5
    new = reptile_update(pool, np.array([2, 2, 0]), adapted, beta=0.5)
    assert torch.allclose(new[2], torch.full((3, 8, 8), 0.375))  # half way to mean(1, 0.5)
    assert torch.allclose(new[0], torch.full((3, 8, 8), 0.5))
    assert torch.equal(new[1], pool[1]) and torch.equal(new[3], pool[3])


def _model():
    from ultralytics import YOLO

    return YOLO(str(WEIGHTS)).model.float().eval()


@needs_model
def test_head_logits_equal_the_stock_branch_and_carry_gradients() -> None:
    model = _model()
    head = model.model[-1]
    torch.manual_seed(0)
    x = torch.rand(2, 3, 320, 320)
    with torch.no_grad():
        _, preds = model(x)
    stock = preds["one2one"]["scores"] if isinstance(preds, dict) and "one2one" in preds else None
    xg = x.clone().requires_grad_(True)
    logits, centers = HeadLogits(model)(xg)
    assert logits.shape[:2] == (2, len(model.names)) and centers.shape == (logits.shape[2], 2)
    if stock is not None:
        assert torch.allclose(logits.detach(), stock, atol=1e-5)
    assert bool(getattr(head, "end2end", False))
    logits[:, 0].max().backward()
    assert xg.grad is not None and float(xg.grad.abs().sum()) > 0


@needs_model
def test_sync_loss_schedule_puts_a_rebuilt_loss_where_an_uninterrupted_run_is() -> None:
    from ultralytics.cfg import get_cfg

    from lab.fortify.trainer import sync_loss_schedule

    model = _model()
    model.args = get_cfg(overrides={"epochs": 15})
    reference = model.init_criterion()  # stepped the ultralytics way: once per finished epoch
    for _ in range(5):
        reference.update()
    weight = sync_loss_schedule(model, 5)  # no criterion yet, as right after a resume
    assert model.criterion.updates == 5 and weight == reference.o2m
    assert weight == pytest.approx((1 - 5 / 14) * (0.8 - 0.1) + 0.1)
    assert (
        sync_loss_schedule(model, 5) == weight and model.criterion.updates == 5
    )  # no double stepping
    fresh = _model()
    fresh.args = get_cfg(overrides={"epochs": 15})
    assert sync_loss_schedule(fresh, 0) == pytest.approx(0.8)  # a fresh run starts at 0.8


def _person_photos(n: int, size: int = 320) -> tuple[torch.Tensor, list[torch.Tensor]]:
    imgs, targets = [], []
    for label in sorted((SUBSET / "labels").glob("*.txt")):
        rows = [r.split() for r in label.read_text().splitlines() if r.startswith("0 ")]
        big = [r for r in rows if float(r[4]) > 0.3]
        if not big:
            continue
        img = cv2.imread(str(SUBSET / "images" / f"{label.stem}.jpg"))
        if img is None:
            continue
        img = cv2.resize(img, (size, size))
        imgs.append(torch.from_numpy(img[..., ::-1].copy()).permute(2, 0, 1).float() / 255.0)
        xyxy = []
        for r in big:
            cx, cy, w, h = (float(v) * size for v in r[1:5])
            xyxy.append([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2])
        targets.append(torch.tensor(xyxy))
        if len(imgs) == n:
            break
    return torch.stack(imgs), targets


@needs_model
@needs_subset
def test_patch_pool_adversary_bites_and_leaves_the_weights_alone(tmp_path: Path) -> None:
    model = _model()
    images, targets = _person_photos(3)
    targets.append(torch.zeros(0, 4))  # a photo without people is never patched
    images = torch.cat([images, torch.rand(1, 3, 320, 320)])
    cfg = PatchPoolConfig(
        patch_frac=1.0, inner_steps=3, step_min=0.03, step_max=0.03, size=64, seed=0
    )
    adv = PatchPoolAdversary.from_sources(None, n_noise=2, n_grey=1, cfg=cfg)
    before = adv.pool.clone()
    out, stats = adv.perturb(images, targets, HeadLogits(model))
    assert stats["patched_images"] == 3 and stats["patched_persons"] >= 3
    assert stats["loss_after"] < stats["loss_before"]
    assert torch.equal(out[3], images[3])
    assert not torch.equal(out[:3], images[:3])
    assert all(p.grad is None for p in model.parameters())
    used = np.flatnonzero(adv.uses)
    assert len(used) >= 1
    for j in range(adv.pool.shape[0]):
        assert torch.equal(adv.pool[j], before[j]) == (j not in used)
    # state round trip; settings must match
    state = adv.state_dict()
    again = PatchPoolAdversary.from_sources(None, n_noise=2, n_grey=1, cfg=cfg)
    again.load_state_dict(state)
    assert torch.equal(again.pool, adv.pool) and again.rng.random() == adv.rng.random()
    other = PatchPoolAdversary.from_sources(
        None, n_noise=2, n_grey=1, cfg=PatchPoolConfig(size=64, seed=0, beta=0.5)
    )
    with pytest.raises(ValueError):
        other.load_state_dict(state)
    with pytest.raises(ValueError):
        NoAdversary().load_state_dict(state)


def _overlap(a: Sequence[float], b: Sequence[float]) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def test_background_squares_avoid_people_and_each_other() -> None:
    from lab.fortify.patches import background_squares

    avoid = np.array([[100.0, 50.0, 200.0, 300.0], [400.0, 0.0, 450.0, 120.0]])
    squares = background_squares(avoid, 320, 480, 3, 16, 0.25, np.random.default_rng(0))
    assert len(squares) == 3
    boxes = [(left, top, left + side, top + side) for top, left, side in squares]
    for top, left, side in squares:
        assert 16 <= side <= 80 and 0 <= top <= 320 - side and 0 <= left <= 480 - side
    assert not any(_overlap(b, a) for b in boxes for a in avoid)
    assert not any(_overlap(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1 :])
    assert background_squares(avoid, 320, 480, 3, 16, 0.25, np.random.default_rng(0)) == squares
    full = np.array([[0.0, 0.0, 480.0, 320.0]])  # a person filling the photo leaves no free spot
    assert background_squares(full, 320, 480, 2, 16, 0.25, np.random.default_rng(0)) == []


def _stub_logits(x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """A differentiable stand-in for HeadLogits: anchors every 16 px; person logit = image mean x a
    per-anchor weight."""
    h, w = int(x.shape[-2]), int(x.shape[-1])
    ys, xs = torch.meshgrid(torch.arange(8.0, h, 16.0), torch.arange(8.0, w, 16.0), indexing="ij")
    centers = torch.stack([xs.reshape(-1), ys.reshape(-1)], dim=1)
    person = x.mean(dim=(1, 2, 3))[:, None] * torch.linspace(0.5, 1.5, centers.shape[0])[None]
    return person[:, None, :].repeat(1, 80, 1), centers


def test_background_patches_go_off_people_and_leave_the_torso_patches_alone() -> None:
    torch.manual_seed(0)
    images = torch.rand(4, 3, 160, 160)
    targets = [
        torch.tensor([[20.0, 30.0, 60.0, 150.0]]),
        torch.tensor([[90.0, 10.0, 150.0, 130.0], [10.0, 10.0, 40.0, 60.0]]),
        torch.zeros(0, 4),  # no people: background patches only, from the pool
        torch.tensor([[0.0, 0.0, 160.0, 160.0]]),  # no free spot: nothing extra
    ]
    base = {"patch_frac": 1.0, "inner_steps": 2, "step_min": 0.03, "step_max": 0.03, "size": 32}
    off = PatchPoolAdversary.from_sources(None, 2, 1, PatchPoolConfig(**base))
    on_cfg = PatchPoolConfig(**base, bg_frac=1.0, bg_count=2, bg_min_px=8)
    on = PatchPoolAdversary.from_sources(None, 2, 1, on_cfg)
    out_off, stats_off = off.perturb(images, targets, _stub_logits)
    out_on, stats_on = on.perturb(images, targets, _stub_logits)
    # the torso patches are drawn, adapted and fed back to the pool exactly as without background ones
    assert np.array_equal(on.uses, off.uses) and torch.equal(on.pool, off.pool)
    assert on.rng.random() == off.rng.random()
    assert {k: stats_on[k] for k in stats_off} == stats_off and "bg_images" not in stats_off
    assert stats_on["bg_images"] == 3 and 3 <= stats_on["bg_patches"] <= 6
    changed = (out_on != out_off).any(dim=1)  # (4, H, W): pixels the background patches changed
    for i, boxes in enumerate(targets):
        for x1, y1, x2, y2 in boxes.int().tolist():
            assert not changed[i, y1:y2, x1:x2].any()  # never on a person
    assert changed[2].any() and not changed[3].any()
    # resume: the background stream is saved; a state from before background patches resumes only with them off
    again = PatchPoolAdversary.from_sources(None, 2, 1, on_cfg)
    again.load_state_dict(on.state_dict())
    assert again.bg_rng.random() == on.bg_rng.random()
    old = off.state_dict()
    old["cfg"] = {k: v for k, v in old["cfg"].items() if not k.startswith("bg_")}
    assert "bg_rng" not in old
    PatchPoolAdversary.from_sources(None, 2, 1, PatchPoolConfig(**base)).load_state_dict(old)
    with pytest.raises(ValueError):
        PatchPoolAdversary.from_sources(None, 2, 1, on_cfg).load_state_dict(old)
    with pytest.raises(ValueError):
        PatchPoolConfig(bg_frac=1.5).check()


@needs_model
def test_hold_loss_schedule_keeps_the_final_weights() -> None:
    from ultralytics.cfg import get_cfg

    from lab.fortify.trainer import hold_loss_schedule

    model = _model()
    model.args = get_cfg(overrides={"epochs": 15})
    assert hold_loss_schedule(model) == pytest.approx(0.1)
    for _ in range(7):
        model.criterion.update()  # ultralytics steps the loss once per finished epoch
    assert model.criterion.o2m == pytest.approx(0.1) and model.criterion.o2o == pytest.approx(0.9)


def test_build_data_helpers() -> None:
    build = _load("build_fortify_data", "scripts/training/build_fortify_data.py")
    gt = np.array([[0, 0, 10, 10]], float)
    det = np.array([[0, 0, 10, 9], [50, 50, 60, 70]], float)
    assert np.array_equal(build.extra_detections(gt, det, 0.5), det[1:])
    assert np.array_equal(build.extra_detections(np.zeros((0, 4)), det, 0.5), det)
    rows = build.to_rows(np.array([[-5, 10, 50, 30]], float), 100, 50)
    assert rows == ["0 0.250000 0.400000 0.500000 0.400000"]
    xyxy = build.xywhn_to_xyxy([[0, 0.5, 0.5, 0.2, 0.4]], 100, 50)
    assert np.allclose(xyxy, [[40, 15, 60, 35]])


def test_assemble_rebuilds_the_photo_folders_from_the_source_sets(tmp_path: Path) -> None:
    import shutil

    build = _load("build_fortify_data", "scripts/training/build_fortify_data.py")
    sets = tmp_path / "sets"
    (sets / "coco/person_train/images").mkdir(parents=True)
    (sets / "coco/person_train/images/a.jpg").write_bytes(b"photo a")
    (sets / "inria/val100/images").mkdir(parents=True)
    (sets / "inria/val100/images/b.png").write_bytes(b"photo b")
    ds = tmp_path / "ds"
    ds.mkdir()
    mapping = {
        "images/train/coco_a.jpg": "coco/person_train/images/a.jpg",
        "images/val/val_inria_val100_b.png": "inria/val100/images/b.png",
    }
    (ds / "sources.json").write_text(json.dumps(mapping))
    argv = ["assemble", "--dataset", str(ds), "--sets", str(sets)]
    assert build.main(argv) == 0 and build.main(argv) == 0  # the second run keeps what's there
    assert (ds / "images/train/coco_a.jpg").read_bytes() == b"photo a"
    assert (ds / "images/val/val_inria_val100_b.png").read_bytes() == b"photo b"
    shutil.rmtree(ds / "images")
    (sets / "inria/val100/images/b.png").unlink()
    with pytest.raises(SystemExit):
        build.main(argv)


def _tiny_dataset(root: Path, n: int = 4) -> Path:
    for split in ("train", "val"):
        (root / "images" / split).mkdir(parents=True)
        (root / "labels" / split).mkdir(parents=True)
    picked = 0
    for label in sorted((SUBSET / "labels").glob("*.txt")):
        if not any(r.startswith("0 ") for r in label.read_text().splitlines()):
            continue
        img = SUBSET / "images" / f"{label.stem}.jpg"
        for split in ("train", "val"):
            (root / "images" / split / img.name).write_bytes(img.read_bytes())
            (root / "labels" / split / label.name).write_text(label.read_text())
        picked += 1
        if picked == n:
            break
    from ultralytics import YOLO

    names = YOLO(str(WEIGHTS)).names
    lines = ["train: images/train", "val: images/val", "names:"] + [
        f"  {i}: {json.dumps(names[i])}" for i in sorted(names)
    ]
    (root / "data.yaml").write_text("\n".join(lines) + "\n")
    return root / "data.yaml"


STOCK_CODE = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("train_fortify", sys.argv[1])
tf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tf)
overrides = tf.ultralytics_overrides(tf.parse_args(sys.argv[3:]))
overrides["name"] = sys.argv[2]
from ultralytics.models.yolo.detect import DetectionTrainer
DetectionTrainer(overrides=overrides).train()
"""


@needs_model
@needs_subset
def test_control_arm_trains_exactly_like_the_stock_trainer(tmp_path: Path) -> None:
    """``--adversary none`` (the control arm) is a plain ultralytics fine-tune: bit-identical weights
    to a stock DetectionTrainer given the same settings. Each run gets its own process: two
    trainings in one process differ even for the stock trainer (measured 2026-12-04)."""
    import os
    import subprocess

    script = ROOT / "scripts" / "training" / "train_fortify.py"
    data = _tiny_dataset(tmp_path / "data")
    common = ["--data", str(data), "--model", str(WEIGHTS), "--out", str(tmp_path / "runs"),
              "--epochs", "1", "--batch", "2", "--nbs", "2", "--imgsz", "160", "--device", "cpu",
              "--workers", "0", "--amp", "0", "--close-mosaic", "0", "--warmup-epochs", "0"]  # fmt: skip
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    subprocess.run([sys.executable, str(script), *common, "--name", "ctl", "--adversary", "none"],
                   env=env, check=True, capture_output=True)  # fmt: skip
    subprocess.run([sys.executable, "-c", STOCK_CODE, str(script), "stock", *common, "--name", "x"],
                   env=env, check=True, capture_output=True)  # fmt: skip

    def weights(name: str) -> dict:
        path = tmp_path / "runs" / name / "weights" / "last.pt"
        return torch.load(path, map_location="cpu", weights_only=False)["model"].state_dict()

    ctl, stock = weights("ctl"), weights("stock")
    assert ctl.keys() == stock.keys() and all(torch.equal(ctl[k], stock[k]) for k in ctl)
    start = torch.load(WEIGHTS, map_location="cpu", weights_only=False)["model"].state_dict()
    assert any(
        not torch.equal(ctl[k].float(), start[k].float()) for k in ctl if ctl[k].is_floating_point()
    )  # it trained (nbs = batch: an optimizer step every batch)


@needs_model
@needs_subset
def test_train_fortify_end_to_end_and_resume_guard(tmp_path: Path) -> None:
    train = _load("train_fortify", "scripts/training/train_fortify.py")
    data = _tiny_dataset(tmp_path / "data")
    args = [
        "--data",
        str(data),
        "--model",
        str(WEIGHTS),
        "--out",
        str(tmp_path / "runs"),
        "--name",
        "pilot",
        "--epochs",
        "1",
        "--batch",
        "2",
        "--imgsz",
        "320",
        "--device",
        "cpu",
        "--workers",
        "0",
        "--amp",
        "0",
        "--adversary",
        "patch_pool",
        "--pool-noise",
        "2",
        "--pool-grey",
        "1",
        "--patch-frac",
        "1.0",
        "--inner-steps",
        "1",
        "--patch-size",
        "64",
        "--log-every",
        "1",
        "--close-mosaic",
        "0",
    ]
    assert train.main(args) == 0
    run = tmp_path / "runs" / "pilot"
    assert (run / "weights" / "last.pt").is_file() and (
        run / "weights" / "adversary_last.pt"
    ).is_file()
    log = [json.loads(line) for line in (run / "fortify_log.jsonl").read_text().splitlines()]
    assert log and log[0]["step"] == 1 and "loss_before" in log[0]
    record = json.loads((run / "fortify_args.json").read_text())
    assert record["settings"]["adversary"] == "patch_pool" and len(record["pool_sources"]) == 3
    state = torch.load(run / "weights" / "adversary_last.pt", weights_only=False)
    assert int(state["uses"].sum()) >= 1
    assert train.main(args) == 2  # a finished run isn't silently restarted
    assert (
        train.main([*args, "--resume", "--inner-steps", "2"]) == 2
    )  # resume refuses changed settings


@needs_model
@needs_subset
def test_train_fortify_background_patches_and_held_loss_end_to_end(tmp_path: Path) -> None:
    train = _load("train_fortify", "scripts/training/train_fortify.py")
    data = _tiny_dataset(tmp_path / "data")
    args = ["--data", str(data), "--model", str(WEIGHTS), "--out", str(tmp_path / "runs"), "--name", "v2",
            "--epochs", "1", "--batch", "2", "--imgsz", "320", "--device", "cpu", "--workers", "0",
            "--amp", "0", "--adversary", "patch_pool", "--pool-noise", "2", "--pool-grey", "1",
            "--patch-frac", "1.0", "--inner-steps", "1", "--patch-size", "64", "--log-every", "1",
            "--close-mosaic", "0", "--warmup-epochs", "0", "--loss-schedule", "final",
            "--bg-frac", "1.0", "--bg-count", "2"]  # fmt: skip
    assert train.main(args) == 0
    run = tmp_path / "runs" / "v2"
    log = [json.loads(line) for line in (run / "fortify_log.jsonl").read_text().splitlines()]
    held = [r for r in log if r.get("loss_schedule") == "final"]
    assert held and held[0]["one2many_weight"] == pytest.approx(0.1)
    steps = [r for r in log if "step" in r]
    assert (
        steps and all("bg_images" in r for r in steps) and sum(r["bg_patches"] for r in steps) >= 1
    )
    settings = json.loads((run / "fortify_args.json").read_text())["settings"]
    assert settings["loss_schedule"] == "final" and settings["bg_frac"] == 1.0
    state = torch.load(run / "weights" / "adversary_last.pt", weights_only=False)
    assert "bg_rng" in state and state["cfg"]["bg_frac"] == 1.0
