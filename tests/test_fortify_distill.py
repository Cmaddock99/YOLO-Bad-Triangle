"""Clean-teacher distillation for fortify runs (lab.fortify.distill; off by default)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import torch

from lab.fortify.distill import (
    Distiller,
    class_probs,
    feature_loss,
    head_inputs,
    load_teacher,
    logit_loss,
)
from lab.fortify.head_logits import HeadLogits, detect_head

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = ROOT / "yolo26n.pt"
SUBSET = ROOT / "coco" / "val2017_subset500"
needs_model = pytest.mark.skipif(not WEIGHTS.is_file(), reason="yolo26n.pt not present")
needs_subset = pytest.mark.skipif(
    not (SUBSET / "images").is_dir() or not (SUBSET / "labels").is_dir(),
    reason="coco/val2017_subset500 not present",
)


def test_feature_loss_is_the_sum_of_per_level_mean_squares() -> None:
    torch.manual_seed(0)
    t = [torch.randn(2, 4, 8, 8), torch.randn(2, 8, 4, 4)]
    s = [x + 0.5 for x in t]
    assert float(feature_loss(t, t)) == 0.0
    assert float(feature_loss(s, t)) == pytest.approx(0.25 + 0.25)
    s2 = [t[0] + 1.0, t[1]]
    assert float(feature_loss(s2, t)) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        feature_loss(s[:1], t)
    with pytest.raises(ValueError):
        feature_loss([t[1], t[0]], t)


def test_logit_loss_is_a_mean_square() -> None:
    a = torch.zeros(1, 2, 3)
    b = torch.full((1, 2, 3), 0.5)
    assert float(logit_loss(a, b)) == pytest.approx(0.25)
    with pytest.raises(ValueError):
        logit_loss(a, b[:, :1])


def test_distiller_refuses_bad_weights_and_unset_targets() -> None:
    dummy = torch.nn.Identity()
    with pytest.raises(ValueError):
        Distiller(dummy, 0.0, 0.0)
    with pytest.raises(ValueError):
        Distiller(dummy, -1.0, 0.0)
    with pytest.raises(RuntimeError):
        Distiller(dummy, 1.0).extra_loss([torch.zeros(1)], dummy)
    with pytest.raises(ValueError):
        Distiller(dummy, 1.0, bn="frozen")


@needs_model
def test_batch_bn_teacher_matches_a_training_student_and_never_changes_its_statistics() -> None:
    teacher = load_teacher(str(WEIGHTS), "cpu")
    before = {k: v.clone() for k, v in teacher.state_dict().items() if "num_batches" not in k}
    d = Distiller(teacher, weight_feat=1.0)  # default: batch statistics
    assert d.bn == "batch" and teacher.training
    student = load_teacher(
        str(WEIGHTS), "cpu"
    ).train()  # same weights, training mode as in a fine-tune
    torch.manual_seed(5)
    clean = torch.rand(4, 3, 160, 160)
    for _ in range(3):
        d.set_clean(clean)
        total, stats = d.extra_loss(head_inputs(student, clean), detect_head(student))
    assert stats["kd_feat"] == 0.0 and float(total) == 0.0
    after = {k: v for k, v in teacher.state_dict().items() if "num_batches" not in k}
    assert all(torch.equal(before[k], after[k]) for k in before)
    # in eval mode the same identical student would differ from the teacher by the BN gap alone
    d_run = Distiller(load_teacher(str(WEIGHTS), "cpu"), weight_feat=1.0, bn="running")
    d_run.set_clean(clean)
    _, gap = d_run.extra_loss(head_inputs(student, clean), detect_head(student))
    assert gap["kd_feat"] > 0


@needs_model
def test_teacher_is_frozen_and_its_probabilities_match_the_stock_branch() -> None:
    teacher = load_teacher(str(WEIGHTS), "cpu")
    assert not teacher.training and not any(p.requires_grad for p in teacher.parameters())
    torch.manual_seed(0)
    x = torch.rand(2, 3, 160, 160)
    feats = head_inputs(teacher, x)
    assert len(feats) == 3
    probs = class_probs(detect_head(teacher), feats)
    logits, _ = HeadLogits(teacher)(x)
    assert torch.allclose(probs, logits.detach().sigmoid(), atol=1e-6)


@needs_model
def test_distiller_targets_come_from_the_clean_batch_and_gradients_reach_only_the_student() -> None:
    teacher = load_teacher(str(WEIGHTS), "cpu")
    student = load_teacher(str(WEIGHTS), "cpu")  # same weights, then made trainable
    for p in student.parameters():
        p.requires_grad_(True)
    torch.manual_seed(1)
    clean = torch.rand(2, 3, 160, 160)
    patched = clean.clone()
    patched[:, :, 40:80, 40:80] = 0.5
    d = Distiller(teacher, weight_feat=1.0, weight_logit=2.0, bn="running")
    # identical student and clean input: both terms are exactly zero
    d.set_clean(clean)
    total, stats = d.extra_loss(head_inputs(student, clean), detect_head(student))
    assert float(total) == 0.0 and stats["kd_feat"] == 0.0 and stats["kd_logit"] == 0.0
    # the targets are used once per batch
    with pytest.raises(RuntimeError):
        d.extra_loss(head_inputs(student, clean), detect_head(student))
    # patched student input vs clean teacher target: positive, total = 1*feat + 2*logit
    d.set_clean(clean)
    feats = head_inputs(student, patched)
    total, stats = d.extra_loss(feats, detect_head(student))
    t_feats = head_inputs(teacher, clean)
    want_feat = float(feature_loss(feats, t_feats))
    want_logit = float(
        logit_loss(
            class_probs(detect_head(student), feats), class_probs(detect_head(teacher), t_feats)
        )
    )
    assert want_feat > 0 and want_logit > 0
    assert float(total) == pytest.approx(want_feat + 2.0 * want_logit, rel=1e-5)
    # the logit term alone, so its weight is visible (it is far smaller than the feature term)
    d_logit = Distiller(teacher, weight_feat=0.0, weight_logit=2.0, bn="running")
    d_logit.set_clean(clean)
    only, _ = d_logit.extra_loss([f.detach() for f in feats], detect_head(student))
    assert float(only) == pytest.approx(2.0 * want_logit, rel=1e-5)
    total.backward()
    assert any(p.grad is not None and float(p.grad.abs().sum()) > 0 for p in student.parameters())
    assert all(p.grad is None for p in teacher.parameters())
    # the logit term reaches the backbone through the live features (not only the head)
    backbone_first = next(student.model[0].parameters())
    assert backbone_first.grad is not None and float(backbone_first.grad.abs().sum()) > 0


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


def _common(data: Path, out: Path) -> list[str]:
    return ["--data", str(data), "--model", str(WEIGHTS), "--out", str(out), "--epochs", "1",
            "--batch", "2", "--nbs", "2", "--imgsz", "160", "--device", "cpu", "--workers", "0",
            "--amp", "0", "--close-mosaic", "0", "--warmup-epochs", "0", "--log-every", "1"]  # fmt: skip


def _run(args: list[str]) -> None:
    script = ROOT / "scripts" / "training" / "train_fortify.py"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    r = subprocess.run(
        [sys.executable, str(script), *args], env=env, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr[-3000:]


def _weights(run: Path) -> dict:
    return torch.load(run / "weights" / "last.pt", map_location="cpu", weights_only=False)[
        "model"
    ].state_dict()


@needs_model
@needs_subset
def test_distillation_trains_logs_and_saves_a_plain_ultralytics_checkpoint(tmp_path: Path) -> None:
    data = _tiny_dataset(tmp_path / "data")
    out = tmp_path / "runs"
    _run([*_common(data, out), "--name", "kd", "--adversary", "patch_pool", "--pool-noise", "2",
          "--pool-grey", "1", "--patch-frac", "1.0", "--inner-steps", "1", "--patch-size", "64",
          "--loss-schedule", "final", "--distill-feat", "1.0", "--distill-logit", "1.0"])  # fmt: skip
    _run([*_common(data, out), "--name", "plain", "--adversary", "patch_pool", "--pool-noise", "2",
          "--pool-grey", "1", "--patch-frac", "1.0", "--inner-steps", "1", "--patch-size", "64",
          "--loss-schedule", "final"])  # fmt: skip
    run = out / "kd"
    log = [json.loads(x) for x in (run / "fortify_log.jsonl").read_text().splitlines()]
    setup = [r for r in log if "distill" in r]
    assert setup and setup[0]["distill"]["feat"] == 1.0 and setup[0]["distill"]["logit"] == 1.0
    assert setup[0]["distill"]["bn"] == "batch"
    kd = [r for r in log if "kd_step" in r]
    assert kd and kd[0]["kd_step"] == 1 and all("kd_feat" in r and "kd_logit" in r for r in kd)
    assert any(r["kd_feat"] > 0 for r in kd)  # patched batches differ from the clean teacher view
    assert not any("kd_step" in r for r in
                   (json.loads(x) for x in (out / "plain" / "fortify_log.jsonl").read_text().splitlines()))  # fmt: skip
    # the checkpoint is a plain ultralytics model: no lab code pickled into it, no patched loss
    ckpt = torch.load(run / "weights" / "last.pt", map_location="cpu", weights_only=False)
    model = ckpt["ema"] if ckpt.get("model") is None else ckpt["model"]
    assert type(model).__module__.startswith("ultralytics.") and "loss" not in vars(model)
    # the distillation changed the training: weights differ from the same run without it
    kd_w, plain_w = _weights(run), _weights(out / "plain")
    assert any(not torch.equal(kd_w[k], plain_w[k]) for k in kd_w if kd_w[k].is_floating_point())
    settings = json.loads((run / "fortify_args.json").read_text())["settings"]
    assert settings["distill_feat"] == 1.0 and settings["distill_logit"] == 1.0


@needs_model
@needs_subset
def test_distillation_with_no_adversary_and_the_resume_guard(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT / "scripts" / "training"))
    try:
        import importlib

        train = importlib.import_module("train_fortify")
    finally:
        sys.path.pop(0)
    data = _tiny_dataset(tmp_path / "data")
    out = tmp_path / "runs"
    args = [*_common(data, out), "--name", "kdctl", "--adversary", "none", "--distill-feat", "0.5"]
    assert train.main(args) == 0
    log = [json.loads(x) for x in (out / "kdctl" / "fortify_log.jsonl").read_text().splitlines()]
    assert any("kd_step" in r for r in log) and not any("kd_logit" in r for r in log)
    assert train.main([*args, "--resume", "--distill-feat", "0.25"]) == 2  # changed setting refused
    # a run recorded before the distillation options existed still resumes (they default to off)
    record_path = out / "kdctl" / "fortify_args.json"
    old = [*_common(data, out), "--name", "old", "--adversary", "none"]
    assert train.main(old) == 0
    rec = json.loads((out / "old" / "fortify_args.json").read_text())
    for k in ("distill_feat", "distill_logit", "distill_teacher", "distill_bn"):
        rec["settings"].pop(k)
    (out / "old" / "fortify_args.json").write_text(json.dumps(rec))
    assert train.with_newer_defaults(rec["settings"]) == train.settings(
        train.parse_args([*old, "--resume"])
    )
    assert train.with_newer_defaults(rec["settings"]) != train.settings(
        train.parse_args([*old, "--resume", "--distill-feat", "1"])
    )
    assert record_path.is_file()


class _MarkAdversary:
    """Stub adversary: fills every image with 0.25 (so a clean/perturbed mix-up is visible)."""

    def perturb(self, images, targets, logits_fn):
        return torch.full_like(images, 0.25), {"marked": 1}

    def state_dict(self):
        return {}


class _RecordingDistiller:
    def __init__(self):
        self.seen = None

    def set_clean(self, images):
        self.seen = images.clone()


def _bare_trainer(tmp_path: Path, model=None):
    from types import SimpleNamespace

    from lab.fortify.trainer import FortifyTrainer

    t = FortifyTrainer.__new__(FortifyTrainer)
    t.device = torch.device("cpu")
    t.args = SimpleNamespace(multi_scale=0.0)
    t.save_dir = tmp_path
    t.log_every = 1
    t.adv_step = 0
    t._adv_seconds = 0.0
    t.kd_step = 0
    t.epoch = 0
    t.model = model
    return t


def _batch(n: int = 2, size: int = 64) -> dict:
    torch.manual_seed(3)
    return {
        "img": (torch.rand(n, 3, size, size) * 255).to(torch.uint8),
        "cls": torch.zeros(n, 1),
        "bboxes": torch.tensor([[0.5, 0.5, 0.4, 0.8]] * n),
        "batch_idx": torch.arange(n, dtype=torch.float32),
    }


def test_the_teacher_sees_the_batch_before_the_adversary(tmp_path: Path) -> None:
    t = _bare_trainer(tmp_path)
    t.adversary = _MarkAdversary()
    t.distiller = _RecordingDistiller()
    stub = torch.nn.Module()
    stub.model = torch.nn.ModuleList([torch.nn.Identity()])  # HeadLogits only looks up the head
    t.model = stub
    batch = _batch()
    want = batch["img"].float() / 255
    out = t.preprocess_batch(batch)
    assert torch.equal(t.distiller.seen, want)  # clean, normalised
    assert torch.all(out["img"] == 0.25)  # the student trains on the perturbed batch


@needs_model
def test_the_installed_loss_is_the_stock_loss_plus_the_weighted_terms_times_the_batch(
    tmp_path: Path,
) -> None:
    from ultralytics.cfg import get_cfg

    student = load_teacher(str(WEIGHTS), "cpu")
    for p in student.parameters():
        p.requires_grad_(True)
    student.args = get_cfg()
    t = _bare_trainer(tmp_path, model=student)
    t.distill_teacher, t.distill_feat, t.distill_logit = str(WEIGHTS), 0.7, 3.0
    t.distill_bn = "running"  # eval-mode comparison below
    t._install_distillation()
    assert "loss" in vars(student)  # patched on this instance only
    assert t.distiller.bn == "running" and not t.distiller.teacher.training
    batch = _batch(size=160)
    batch["img"] = batch["img"].float() / 255
    clean = batch["img"].clone()
    patched = clean.clone()
    patched[:, :, 60:100, 60:100] = 0.5
    batch["img"] = patched
    t.distiller.set_clean(clean)
    student.eval()  # deterministic BN for the comparison below
    total, items = student.loss(batch)
    stock_total, stock_items = type(student).loss(student, batch)
    feats = head_inputs(student, patched)
    t_feats = head_inputs(t.distiller.teacher, clean)
    extra = 0.7 * float(feature_loss(feats, t_feats)) + 3.0 * float(
        logit_loss(
            class_probs(detect_head(student), feats),
            class_probs(detect_head(t.distiller.teacher), t_feats),
        )
    )
    assert torch.equal(items, stock_items)
    assert float(total) == pytest.approx(float(stock_total.sum()) + extra * 2, rel=1e-5)
    log = [json.loads(x) for x in (tmp_path / "fortify_log.jsonl").read_text().splitlines()]
    assert log[0]["distill"] == {
        "teacher": str(WEIGHTS),
        "feat": 0.7,
        "logit": 3.0,
        "bn": "running",
    }
    assert log[1]["kd_step"] == 1 and log[1]["det_loss"] == pytest.approx(
        float(stock_total.sum()) / 2, rel=1e-5
    )
