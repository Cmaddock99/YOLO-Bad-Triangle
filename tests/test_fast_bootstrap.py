"""lab.eval.fast_bootstrap gives the slow paired bootstrap's numbers."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

from lab.eval.fast_bootstrap import PackedRun, paired_draws, protection_left

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "bootstrap_ap_for_fast", ROOT / "scripts/analysis/bootstrap_ap.py"
)
assert _spec and _spec.loader
slow = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = slow
_spec.loader.exec_module(slow)


def photos(seed: int, n: int = 25, classes: int = 1, empty: float = 0.2) -> list[dict]:
    """Photos with random matches; some have no labels, some no detections. Confidences are unique."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n):
        n_gt = 0 if rng.random() < empty else int(rng.integers(1, 5))
        n_det = 0 if rng.random() < empty else int(rng.integers(1, 9))
        hit = np.zeros((n_det, 10), dtype=bool)
        hit[:, 0] = rng.random(n_det) < 0.6
        hit[:, 1:] = hit[:, :1] & (rng.random((n_det, 9)) < 0.5)
        out.append(
            {
                "tp": hit,
                "conf": rng.random(n_det),
                "pred_cls": rng.integers(0, classes, n_det).astype(float),
                "target_cls": rng.integers(0, classes, n_gt).astype(float),
            }
        )
    return out


@pytest.mark.parametrize("classes", [1, 3])
@pytest.mark.parametrize("seed", range(4))
def test_same_ap50_and_draws_as_the_slow_path(seed: int, classes: int) -> None:
    runs = {"a": photos(seed, classes=classes), "b": photos(seed + 100, classes=classes)}
    packed = {k: PackedRun(v) for k, v in runs.items()}
    for name in runs:
        assert packed[name].ap50() == pytest.approx(slow.ap50(runs[name]), abs=1e-12)
    want = slow.paired_bootstrap(runs, 40, seed)
    got = paired_draws(packed, 40, seed)
    for name in runs:
        np.testing.assert_allclose(got[name], want[name], rtol=0, atol=1e-12)


def test_predicted_class_without_labels_and_label_never_predicted() -> None:
    images = photos(5, classes=2)
    for im in images:
        im["pred_cls"][:] = 7.0  # nothing labelled is ever predicted
    assert slow.ap50(images) == PackedRun(images).ap50() == 0.0


def test_no_labels_is_nan_and_counts_are_checked() -> None:
    images = photos(6)
    for im in images:
        im["target_cls"] = np.zeros(0)
    run = PackedRun(images)
    assert np.isnan(run.ap50()) and np.isnan(slow.ap50(images))
    with pytest.raises(ValueError, match="whole count per photo"):
        run.ap50(np.ones(3, dtype=int))
    with pytest.raises(ValueError, match="whole count per photo"):
        run.ap50(np.ones(run.n))


def test_a_photo_not_drawn_does_not_count() -> None:
    images = photos(7, n=10)
    weights = np.array([2, 0, 1, 1, 0, 3, 0, 1, 1, 1])
    want = slow.ap50([images[i] for i in np.repeat(np.arange(10), weights)])
    assert PackedRun(images).ap50(weights) == pytest.approx(want, abs=1e-12)


def test_equal_confidences_stay_close() -> None:
    images = photos(8, n=60)
    for im in images:
        im["conf"] = np.round(im["conf"], 2)
    assert PackedRun(images).ap50() == pytest.approx(slow.ap50(images), abs=0.02)


def test_mixed_ties_finds_a_hit_and_a_miss_with_one_confidence() -> None:
    images = photos(9)
    assert not PackedRun(images).mixed_ties()
    dets = [im for im in images if len(im["conf"])]
    dets[0]["conf"][0] = dets[1]["conf"][0] = 0.5
    dets[0]["tp"][0, 0], dets[1]["tp"][0, 0] = True, True
    assert not PackedRun(images).mixed_ties()  # two hits: their order changes nothing
    dets[1]["tp"][0, 0] = False
    assert PackedRun(images).mixed_ties()


def test_runs_of_different_sizes_are_refused() -> None:
    with pytest.raises(ValueError, match="same images"):
        paired_draws({"a": PackedRun(photos(1, n=5)), "b": PackedRun(photos(1, n=6))}, 2, 0)


def test_protection_left() -> None:
    got = protection_left(np.array([0.4, 0.4, 0.4, 0.0]), np.array([0.0, 0.1, 0.6, 0.1]))
    np.testing.assert_allclose(got[:3], [1.0, 0.75, -0.5])
    assert np.isnan(got[3])
    assert float(protection_left(0.282, 0.157)) == pytest.approx(0.4433, abs=1e-4)


def test_fast_flag_writes_the_same_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {n: {f"p{i:02d}": im for i, im in enumerate(photos(s))} for n, s in (("a", 1), ("b", 2))}
    monkeypatch.setattr(slow, "versions", dict)

    def fake(name: str, run_dir: Path, out: Path, model: Path | None = None) -> tuple:
        return data[name], sorted(data[name]), True

    monkeypatch.setattr(slow, "load_or_validate", fake)
    reports = {}
    for flag in ([], ["--fast"]):
        args = []
        for name, images in data.items():
            run = tmp_path / name
            run.mkdir(exist_ok=True)
            score, recall = slow.ap50_recall([images[k] for k in sorted(images)])
            run.joinpath("metrics.json").write_text(
                json.dumps({"validation": {"mAP50": score, "recall": recall}})
            )
            args += ["--run", f"{name}={run}"]
        out = tmp_path / f"out{len(flag)}"
        assert slow.main([*args, "--diff", "a:b", "--out", str(out), "--n", "50", *flag]) == 0
        reports[len(flag)] = json.loads((out / "bootstrap.json").read_text())
    before, after = reports[0], reports[1]
    assert "fast" not in before["method"] and "fast" in after["method"]
    for name in data:
        assert after["runs"][name]["ci95"] == pytest.approx(before["runs"][name]["ci95"], abs=1e-12)
    assert after["diffs"][0]["ci95"] == pytest.approx(before["diffs"][0]["ci95"], abs=1e-12)
