"""Tests for scripts/analysis/blend_weights.py (WiSE-FT-style weight blending)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import torch
from torch import nn

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location(
        "blend_weights", ROOT / "scripts" / "analysis" / "blend_weights.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["blend_weights"] = mod
    spec.loader.exec_module(mod)
    return mod


bw = load()


def tiny(seed: int) -> nn.Sequential:
    torch.manual_seed(seed)
    m = nn.Sequential(
        nn.Conv2d(3, 4, 3, padding=1), nn.BatchNorm2d(4), nn.ReLU(), nn.Conv2d(4, 2, 1)
    )
    m[1].running_mean.uniform_(-1, 1)
    m[1].running_var.uniform_(0.5, 2)
    m[1].num_batches_tracked.fill_(seed + 7)
    return m.eval()


def test_alpha_zero_and_one_return_the_inputs_exactly():
    a, b = tiny(0), tiny(1)
    for alpha, ref in ((0.0, a), (1.0, b)):
        out = bw.blend_state(a, b, alpha)
        for k, t in ref.state_dict().items():
            if t.is_floating_point():
                assert torch.equal(out[k], t), k


def test_midpoint_blends_every_float_entry_including_bn_statistics():
    a, b = tiny(0), tiny(1)
    out = bw.blend_state(a, b, 0.25)
    sa, sb = a.state_dict(), b.state_dict()
    for k in (
        "0.weight",
        "0.bias",
        "1.weight",
        "1.bias",
        "1.running_mean",
        "1.running_var",
        "3.weight",
    ):
        want = (0.75 * sa[k].double() + 0.25 * sb[k].double()).float()
        assert torch.allclose(out[k], want, atol=0, rtol=0), k


def test_integer_entries_come_from_a():
    a, b = tiny(0), tiny(1)
    out = bw.blend_state(a, b, 0.5)
    assert int(out["1.num_batches_tracked"]) == 7


def test_refuses_mismatched_models_and_bad_alpha():
    a = tiny(0)
    other = nn.Sequential(
        nn.Conv2d(3, 5, 3, padding=1), nn.BatchNorm2d(5), nn.ReLU(), nn.Conv2d(5, 2, 1)
    )
    with pytest.raises(ValueError):
        bw.blend_state(a, other, 0.5)
    renamed = nn.Sequential(nn.Conv2d(3, 4, 3, padding=1))
    with pytest.raises(ValueError):
        bw.blend_state(a, renamed, 0.5)
    for alpha in (-0.1, 1.1):
        with pytest.raises(ValueError):
            bw.blend_state(a, tiny(1), alpha)


def test_distance_is_relative_l2_over_float_entries():
    a, b = tiny(0), tiny(1)
    sa, sb = a.state_dict(), b.state_dict()
    assert bw.distance(sa, sa) == 0.0
    num = sum(
        float((sb[k].double() - sa[k].double()).pow(2).sum())
        for k in sa
        if sa[k].is_floating_point()
    )
    den = sum(float(sa[k].double().pow(2).sum()) for k in sa if sa[k].is_floating_point())
    assert bw.distance(sb, sa) == pytest.approx((num / den) ** 0.5, rel=1e-12)


def test_main_writes_a_half_precision_checkpoint_and_a_record(tmp_path):
    a, b = tiny(0).half(), tiny(1).half()
    pa, pb, out = tmp_path / "a.pt", tmp_path / "b.pt", tmp_path / "out.pt"
    torch.save({"model": a, "train_args": {"x": 1}}, pa)
    torch.save({"model": b, "train_args": {"x": 2}}, pb)
    assert bw.main(["--a", str(pa), "--b", str(pb), "--alpha", "0.5", "--out", str(out)]) == 0
    ck = torch.load(out, map_location="cpu", weights_only=False)
    assert ck["train_args"] == {"x": 2}
    sd = ck["model"].state_dict()
    assert sd["0.weight"].dtype == torch.float16
    want = (
        (0.5 * a.state_dict()["0.weight"].double() + 0.5 * b.state_dict()["0.weight"].double())
        .float()
        .half()
    )
    assert torch.equal(sd["0.weight"], want)
    rec = json.loads(out.with_suffix(".json").read_text())
    assert rec["alpha"] == 0.5 and rec["out_sha256"] == bw.sha256(out)
    assert rec["distance_from_a"] > 0 and rec["distance_from_b"] > 0
    with pytest.raises(SystemExit):
        bw.main(["--a", str(pa), "--b", str(pb), "--alpha", "0.5", "--out", str(out)])


def test_main_alpha_endpoints_reproduce_the_inputs_tensor_for_tensor(tmp_path):
    a, b = tiny(0).half(), tiny(1).half()
    pa, pb = tmp_path / "a.pt", tmp_path / "b.pt"
    torch.save({"model": a}, pa)
    torch.save({"model": b}, pb)
    for alpha, ref in (("0", a), ("1", b)):
        out = tmp_path / f"o{alpha}.pt"
        bw.main(["--a", str(pa), "--b", str(pb), "--alpha", alpha, "--out", str(out)])
        sd = torch.load(out, map_location="cpu", weights_only=False)["model"].state_dict()
        for k, t in ref.state_dict().items():
            if t.is_floating_point():
                assert torch.equal(sd[k], t), (alpha, k)


@pytest.mark.skipif(not (ROOT / "yolo26n.pt").exists(), reason="yolo26n.pt not present")
def test_yolo26n_blended_with_itself_is_yolo26n(tmp_path):
    w = ROOT / "yolo26n.pt"
    out = tmp_path / "self.pt"
    bw.main(["--a", str(w), "--b", str(w), "--alpha", "0.5", "--out", str(out)])
    ref = bw.load_checkpoint(w)[2].state_dict()
    got = bw.load_checkpoint(out)[2].state_dict()
    assert set(ref) == set(got)
    for k in ref:
        assert torch.equal(ref[k], got[k]), k
