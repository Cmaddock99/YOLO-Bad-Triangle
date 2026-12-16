"""Tests for scripts/analysis/bootstrap_ap.py (paired bootstrap of person AP50)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location(
        "bootstrap_ap", ROOT / "scripts" / "analysis" / "bootstrap_ap.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bootstrap_ap"] = mod
    spec.loader.exec_module(mod)
    return mod


bap = load()


def image(hits: list[bool], confs: list[float], people: int) -> dict:
    """One image's matches as ultralytics records them: person predictions that hit or miss."""
    tp = np.zeros((len(hits), 10), dtype=bool)
    tp[:, 0] = hits
    return {
        "tp": tp,
        "conf": np.array(confs, dtype=float),
        "pred_cls": np.zeros(len(hits)),
        "target_cls": np.zeros(people),
    }


def test_parse_run_and_diff():
    assert bap.parse_run("a=some/dir") == ("a", Path("some/dir"))
    assert bap.parse_diff("a:b") == ("a", "b", 0.0)
    assert bap.parse_diff("a:b:-0.05") == ("a", "b", -0.05)
    for bad in ("a", "=x", "a="):
        with pytest.raises(argparse.ArgumentTypeError):
            bap.parse_run(bad)
    for bad in ("a", "a:", ":b", "a:b:c:d", "a:b:x"):
        with pytest.raises(argparse.ArgumentTypeError):
            bap.parse_diff(bad)


def test_ap50_behaves_like_average_precision():
    perfect = [image([True], [0.9], 1), image([True], [0.8], 1)]
    false_alarm_first = [image([False, True], [0.95, 0.9], 1), image([True], [0.8], 1)]
    one_missed = [image([True], [0.9], 1), image([], [], 1)]
    assert bap.ap50(perfect) > 0.99
    assert bap.ap50(false_alarm_first) < bap.ap50(perfect)
    assert bap.ap50(one_missed) < bap.ap50(perfect)


def test_runs_must_share_the_same_images():
    a = {"x": image([True], [0.9], 1), "y": image([False], [0.5], 1)}
    with pytest.raises(ValueError):
        bap.align({"a": a, "b": {"x": a["x"]}})
    with pytest.raises(ValueError):
        bap.paired_bootstrap({"a": [a["x"]], "b": [a["x"], a["y"]]}, n=2, seed=0)
    aligned = bap.align({"a": a, "b": {"y": a["y"], "x": a["x"]}})
    assert [im["conf"][0] for im in aligned["a"]] == [im["conf"][0] for im in aligned["b"]]


def test_draws_are_shared_between_runs_and_reproducible():
    rng = np.random.default_rng(1)
    ims = [image([bool(rng.random() < 0.6)], [float(rng.random())], 1) for _ in range(30)]
    first = bap.paired_bootstrap({"a": ims, "b": list(ims)}, n=50, seed=3)
    again = bap.paired_bootstrap({"a": ims, "b": list(ims)}, n=50, seed=3)
    assert np.array_equal(first["a"], first["b"])
    assert np.array_equal(first["a"], again["a"])
    assert first["a"].std() > 0


def test_pairing_keeps_a_uniform_improvement_positive_in_every_draw():
    rng = np.random.default_rng(2)
    base, better = [], []
    for _ in range(40):
        conf = float(rng.random())
        hit = bool(rng.random() < 0.5)
        base.append(image([hit], [conf], 1))
        better.append(image([True], [conf], 1))  # same photo, the person is found
    draws = bap.paired_bootstrap({"base": base, "better": better}, n=200, seed=0)
    assert (draws["better"] - draws["base"] >= -1e-12).all()


def test_cache_round_trip_keeps_every_image(tmp_path):
    stats = {"img2": image([True, False], [0.9, 0.2], 2), "img1": image([], [], 1)}
    order = ["img2", "img1"]
    bap.pack(tmp_path / "c.npz", stats, order, metrics_sha256="abc", run_dir="/x")
    with np.load(tmp_path / "c.npz", allow_pickle=False) as data:
        back, back_order = bap.unpack(data)
        assert str(data["metrics_sha256"]) == "abc"
    assert back_order == order
    for stem in order:
        for key in bap.KEYS:
            assert np.array_equal(back[stem][key], stats[stem][key])
    assert back["img1"]["tp"].shape == (0, 10)


def fake_run(tmp_path: Path, name: str, stats: dict, order: list[str]) -> Path:
    run = tmp_path / name
    run.mkdir()
    ap50, recall = bap.ap50_recall([stats[s] for s in order])
    (run / "metrics.json").write_text(json.dumps({"validation": {"mAP50": ap50, "recall": recall}}))
    return run


def test_main_writes_paired_intervals_uses_the_cache_and_refuses_non_reproducing_numbers(
    tmp_path, monkeypatch
):
    rng = np.random.default_rng(0)
    order = [f"img{i}" for i in range(40)]
    base = {s: image([bool(rng.random() < 0.5)], [float(rng.random())], 1) for s in order}
    better = {s: image([True], [float(base[s]["conf"][0])], 1) for s in order}
    runs = {"base": base, "better": better}
    dirs = {name: fake_run(tmp_path, name, st, order) for name, st in runs.items()}
    calls: list[str] = []

    def fake_validation(run_dir, save_dir):
        calls.append(run_dir.name)
        return runs[run_dir.name], order

    monkeypatch.setattr(bap, "run_validation", fake_validation)
    monkeypatch.setattr(bap, "versions", lambda: {})
    out = tmp_path / "out"
    argv = [
        "--out", str(out), "--n", "200",
        "--run", f"base={dirs['base']}", "--run", f"better={dirs['better']}",
        "--diff", "better:base", "--diff", "better:base:0.05",
    ]  # fmt: skip
    assert bap.main(argv) == 0
    assert sorted(calls) == ["base", "better"]
    res = json.loads((out / "bootstrap.json").read_text())
    plain, shifted = res["diffs"]
    assert plain["estimate"] > 0 and plain["ci95"][0] >= 0
    assert shifted["estimate"] == pytest.approx(plain["estimate"] - 0.05)
    assert shifted["ci95"][0] == pytest.approx(plain["ci95"][0] - 0.05)
    lo, hi = res["runs"]["base"]["ci95"]
    assert lo <= res["runs"]["base"]["mAP50"] <= hi
    assert "better" in (out / "bootstrap.md").read_text()

    calls.clear()
    assert bap.main(argv) == 0
    assert calls == []

    (dirs["base"] / "metrics.json").write_text(
        json.dumps({"validation": {"mAP50": 0.123, "recall": 0.5}})
    )
    with pytest.raises(SystemExit):
        bap.main(argv)


def test_unknown_run_in_a_diff_is_an_error(tmp_path):
    with pytest.raises(SystemExit):
        bap.main(["--out", str(tmp_path), "--run", f"a={tmp_path}", "--diff", "a:zzz"])


def test_model_override_scores_a_runs_photos_with_other_weights(tmp_path, monkeypatch):
    rng = np.random.default_rng(1)
    order = [f"img{i}" for i in range(30)]
    own = {s: image([bool(rng.random() < 0.4)], [float(rng.random())], 1) for s in order}
    other = {s: image([True], [float(own[s]["conf"][0])], 1) for s in order}
    run = fake_run(tmp_path, "run", own, order)
    weights = tmp_path / "hardened.pt"
    weights.write_bytes(b"weights v1")
    calls: list[tuple[str, str | None]] = []

    def fake_validation(run_dir, save_dir, model=None):
        calls.append((run_dir.name, None if model is None else model.name))
        return (own if model is None else other), order

    monkeypatch.setattr(bap, "run_validation", fake_validation)
    monkeypatch.setattr(bap, "versions", lambda: {})
    out = tmp_path / "out"
    argv = [
        "--out", str(out), "--n", "100",
        "--run", f"orig={run}", "--run", f"hard={run}", "--model", f"hard={weights}",
        "--diff", "hard:orig",
    ]  # fmt: skip
    assert bap.main(argv) == 0
    assert sorted(calls, key=str) == [("run", "hardened.pt"), ("run", None)]
    res = json.loads((out / "bootstrap.json").read_text())
    hard = res["runs"]["hard"]
    assert (
        hard["mAP50"]
        == hard["recomputed_mAP50"]
        == pytest.approx(bap.ap50([other[s] for s in order]))
    )
    assert hard["model_override"] == str(weights) and res["runs"]["orig"]["model_override"] is None
    assert res["diffs"][0]["estimate"] > 0
    assert "hardened.pt" in (out / "bootstrap.md").read_text()
    calls.clear()
    assert bap.main(argv) == 0 and calls == []  # both from the cache
    weights.write_bytes(b"weights v2")  # new weights: that run is scored again, the other isn't
    assert bap.main(argv) == 0 and calls == [("run", "hardened.pt")]
    with pytest.raises(SystemExit):  # an override for a run that isn't there
        bap.main([*argv, "--model", f"zzz={weights}"])
