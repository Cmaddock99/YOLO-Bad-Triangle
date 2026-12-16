"""Tests for scripts/analysis/bn_recalibrate.py (re-measure or copy BatchNorm statistics)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest
import torch
from torch import nn

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location(
        "bn_recalibrate", ROOT / "scripts" / "analysis" / "bn_recalibrate.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bn_recalibrate"] = mod
    spec.loader.exec_module(mod)
    return mod


br = load()


def tiny(seed: int = 0) -> nn.Sequential:
    torch.manual_seed(seed)
    m = nn.Sequential(
        nn.Conv2d(3, 4, 3, padding=1),
        nn.BatchNorm2d(4),
        nn.ReLU(),
        nn.Conv2d(4, 5, 3, stride=2, padding=1),
        nn.BatchNorm2d(5),
    )
    for bn in (m[1], m[4]):  # non-trivial starting statistics and affine parameters
        bn.running_mean.uniform_(-1, 1)
        bn.running_var.uniform_(0.5, 2)
        bn.weight.data.uniform_(0.5, 1.5)
        bn.bias.data.uniform_(-0.5, 0.5)
    return m.eval()


def data(sizes=(4, 4, 2), hw=16, seed=1):
    g = torch.Generator().manual_seed(seed)
    return [torch.rand(n, 3, hw, hw, generator=g) for n in sizes]


def test_pooled_equals_statistics_of_all_positions_at_once():
    g = torch.Generator().manual_seed(0)
    xs = [torch.randn(n, 3, 5, 7, generator=g) * 3 + 10 for n in (2, 5, 1)]
    p = br.Pooled()
    for x in xs:
        p.add(x)
    allx = torch.cat(xs).double().permute(1, 0, 2, 3).reshape(3, -1)
    assert p.n == allx.shape[1]
    assert torch.allclose(p.mean, allx.mean(1), rtol=1e-6, atol=1e-6)  # float32 per batch
    assert torch.allclose(p.m2 / (p.n - 1), allx.var(1, unbiased=True), rtol=1e-6, atol=1e-9)


def test_remeasure_first_layer_gets_pooled_stats_of_its_inputs():
    m = tiny()
    batches = data()
    with torch.no_grad():
        conv_out = torch.cat([m[0](x) for x in batches]).double()
    flat = conv_out.permute(1, 0, 2, 3).reshape(4, -1)
    info = br.remeasure(m, iter(batches))
    assert info == {"batches": 3, "images": 10, "layers": 2}
    assert torch.allclose(m[1].running_mean.double(), flat.mean(1), rtol=1e-5, atol=1e-6)
    assert torch.allclose(
        m[1].running_var.double(), flat.var(1, unbiased=True), rtol=1e-5, atol=1e-6
    )
    assert int(m[1].num_batches_tracked) == 3 and int(m[4].num_batches_tracked) == 3


def test_remeasure_changes_only_batchnorm_statistics_and_restores_modes():
    m = tiny()
    before = {k: v.clone() for k, v in m.state_dict().items()}
    momentum = [m[1].momentum, m[4].momentum]
    br.remeasure(m, iter(data()))
    after = m.state_dict()
    changed = {k for k in before if not torch.equal(before[k], after[k])}
    assert changed == {f"{i}.{s}" for i in (1, 4) for s in br.STATS}
    assert not m.training and not m[1].training and not m[4].training
    assert [m[1].momentum, m[4].momentum] == momentum


def test_remeasure_is_deterministic():
    a, b = tiny(), tiny()
    br.remeasure(a, iter(data()))
    br.remeasure(b, iter(data()))
    for k, v in a.state_dict().items():
        assert torch.equal(v, b.state_dict()[k]), k


def test_shuffled_order_is_a_seeded_permutation(tmp_path):
    names = [f"{i:02d}.jpg" for i in range(20)]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    paths = br.list_images(tmp_path)
    assert [p.name for p in paths] == names  # sorted by name
    a, b = br.shuffled(paths, 0), br.shuffled(paths, 0)
    assert a == b and sorted(a) == paths and a != paths  # same seed, same order; a real shuffle
    assert br.shuffled(paths, 1) != a and br.shuffled(paths, -1) == paths
    assert [p.name for p in br.list_images(tmp_path, limit=3)] == names[:3]  # the sorted head


def test_remeasure_refuses_a_layer_that_never_runs():
    m = tiny()
    m.add_module("unused", nn.BatchNorm2d(5))

    class Skip(nn.Module):
        def __init__(self, inner):
            super().__init__()
            self.inner = inner

        def forward(self, x):
            return self.inner[:5](x)

    with pytest.raises(RuntimeError, match="got no input"):
        br.remeasure(Skip(m), iter(data()))


def test_copy_stats_is_exact_and_refuses_other_layers():
    m, ref = tiny(0), tiny(1)
    assert br.copy_stats(m, ref) == 2
    for i in (1, 4):
        assert torch.equal(m[i].running_mean, ref[i].running_mean)
        assert torch.equal(m[i].running_var, ref[i].running_var)
        assert not torch.equal(m[i].weight, ref[i].weight)  # learned parameters untouched
    other = nn.Sequential(nn.Conv2d(3, 4, 3), nn.BatchNorm2d(4))
    with pytest.raises(ValueError, match="layers differ"):
        br.copy_stats(m, other)
    wide = tiny()
    wide[4] = nn.BatchNorm2d(6)
    with pytest.raises(ValueError):
        br.copy_stats(m, wide)


def test_prepare_resizes_the_long_side_and_letterboxes_with_grey(tmp_path):
    import cv2

    img = np.zeros((100, 200, 3), np.uint8)
    img[:, :] = (255, 0, 0)  # pure blue in BGR
    cv2.imwrite(str(tmp_path / "a.png"), img)
    out = br.prepare(tmp_path / "a.png", 64)
    assert out.shape == (3, 64, 64) and out.dtype == np.uint8
    assert (out[:, :16, :] == 114).all() and (out[:, 48:, :] == 114).all()  # 16 grey rows each side
    assert (out[2, 16:48, :] == 255).all() and (out[0, 16:48, :] == 0).all()  # RGB order


def save_ck(path: Path, model: nn.Module, ema: nn.Module | None = None) -> None:
    torch.save({"model": model.half(), "ema": ema, "train_args": {"imgsz": 32}, "date": "x"}, path)


def test_main_copy_mode_end_to_end(tmp_path):
    save_ck(tmp_path / "in.pt", tiny(0))
    save_ck(tmp_path / "ref.pt", tiny(1))
    assert (
        br.main(
            [
                "--weights",
                str(tmp_path / "in.pt"),
                "--out",
                str(tmp_path / "out.pt"),
                "--stats-from",
                str(tmp_path / "ref.pt"),
            ]
        )
        == 0
    )
    out = torch.load(tmp_path / "out.pt", map_location="cpu", weights_only=False)
    ref = torch.load(tmp_path / "ref.pt", map_location="cpu", weights_only=False)["model"]
    src = torch.load(tmp_path / "in.pt", map_location="cpu", weights_only=False)["model"]
    assert out["train_args"] == {"imgsz": 32} and out["date"] == "x" and out["ema"] is None
    assert next(out["model"].parameters()).dtype == torch.float16
    for k, v in out["model"].state_dict().items():
        want = (
            ref.state_dict()[k]
            if k.endswith(("running_mean", "running_var"))
            else src.state_dict()[k]
        )
        assert torch.equal(v, want), k
    rec = json.loads((tmp_path / "out.json").read_text())
    assert (
        rec["mode"] == "copy"
        and rec["layers"] == 2
        and rec["out_sha256"] == br.sha256(tmp_path / "out.pt")
    )
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        br.main(
            [
                "--weights",
                str(tmp_path / "in.pt"),
                "--out",
                str(tmp_path / "out.pt"),
                "--stats-from",
                str(tmp_path / "ref.pt"),
            ]
        )


def test_main_identity_copy_is_bit_exact(tmp_path):
    save_ck(tmp_path / "in.pt", tiny(0))
    br.main(
        [
            "--weights",
            str(tmp_path / "in.pt"),
            "--out",
            str(tmp_path / "same.pt"),
            "--stats-from",
            str(tmp_path / "in.pt"),
        ]
    )
    a = torch.load(tmp_path / "in.pt", map_location="cpu", weights_only=False)["model"].state_dict()
    b = torch.load(tmp_path / "same.pt", map_location="cpu", weights_only=False)[
        "model"
    ].state_dict()
    assert a.keys() == b.keys() and all(torch.equal(a[k], b[k]) for k in a)


def test_main_remeasure_mode_writes_the_ema_entry_when_there_is_one(tmp_path):
    import cv2

    imgs = tmp_path / "imgs"
    imgs.mkdir()
    rng = np.random.default_rng(0)
    for i in range(5):
        cv2.imwrite(str(imgs / f"{i}.jpg"), rng.integers(0, 255, (24 + i, 40, 3), dtype=np.uint8))
    (imgs / "notes.txt").write_text("not an image")
    save_ck(tmp_path / "in.pt", tiny(0), ema=tiny(2).half())
    br.main(
        [
            "--weights",
            str(tmp_path / "in.pt"),
            "--out",
            str(tmp_path / "out.pt"),
            "--images",
            str(imgs),
            "--imgsz",
            "32",
            "--batch",
            "2",
        ]
    )
    out = torch.load(tmp_path / "out.pt", map_location="cpu", weights_only=False)
    src = torch.load(tmp_path / "in.pt", map_location="cpu", weights_only=False)
    for k, v in out["model"].state_dict().items():  # 'model' untouched: ultralytics loads 'ema'
        assert torch.equal(v, src["model"].state_dict()[k]), k
    assert not torch.equal(out["ema"][1].running_mean, src["ema"][1].running_mean)
    assert torch.equal(out["ema"][1].weight, src["ema"][1].weight)
    rec = json.loads((tmp_path / "out.json").read_text())
    assert rec["mode"] == "remeasure" and rec["checkpoint_key"] == "ema"
    assert (rec["images"], rec["batches"], rec["first_image"], rec["last_image"]) == (
        5,
        3,
        "0.jpg",
        "4.jpg",
    )
    order = br.shuffled(sorted(imgs.glob("*.jpg")), 0)
    assert rec["seed"] == 0 and rec["order_first_images"] == [p.name for p in order[:3]]
    assert rec["stats_change"]["running_mean"]["mean_relative_change"] > 0
