from __future__ import annotations

import ast
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch

from lab.defenses import residual_localiser as rl
from lab.defenses.framework_registry import build_defense_plugin, list_available_defense_plugins

VARELA_ROOT = Path(
    os.environ.get("VARELA_ROOT", "~/third_party/yolo26-purple-team-threat-map")
).expanduser()
WEIGHTS = VARELA_ROOT / "weights/denoiser/run_seed42_v2/best/ema.pt"
needs_clone = pytest.mark.skipif(
    not (VARELA_ROOT / "lab/defence/t10_patch_localisation.py").is_file() or not WEIGHTS.is_file(),
    reason="Varela clone ($VARELA_ROOT) not present",
)


def _his_dpc_module():
    """His dpc_phase1, imported by file path; his module prepends his lab folders to sys.path, so
    sys.path is restored afterwards."""
    path = VARELA_ROOT / "lab/core/denoiser/dpc_phase1.py"
    saved = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("varela_dpc_phase1", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved
    return module


def _his_functions(script: str, names: set[str], namespace: dict) -> dict:
    """Module-level functions from one of his scripts, without running the script's top level
    (t10/t13 load data, the detector and the denoiser at import)."""
    path = VARELA_ROOT / script
    tree = ast.parse(path.read_text())
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {f.name for f in funcs} == names
    exec(compile(ast.Module(body=funcs, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def _random_map(seed: int, squares=()) -> np.ndarray:
    rng = np.random.default_rng(seed)
    R = rng.gamma(2.0, 0.05, size=(640, 640)).astype(np.float32)
    for top, left, side, value in squares:
        R[top : top + side, left : left + side] += np.float32(value)
    return R


def test_registered_as_extra_defense() -> None:
    assert "residual_localiser" in set(list_available_defense_plugins())
    assert "residual_localiser" not in set(list_available_defense_plugins(include_extra=False))


@needs_clone
def test_denoiser_matches_his_class_and_weights() -> None:
    his = _his_dpc_module()
    ours = rl.load_denoiser(WEIGHTS)
    theirs = his.TinyUNetDenoiser()
    theirs.load_state_dict(torch.load(WEIGHTS, map_location="cpu", weights_only=True))
    theirs.eval()
    assert sum(p.numel() for p in ours.parameters()) == 1_013_091
    assert [(k, tuple(v.shape)) for k, v in ours.state_dict().items()] == [
        (k, tuple(v.shape)) for k, v in theirs.state_dict().items()
    ]
    torch.manual_seed(0)
    x = torch.rand(2, 3, 128, 128)
    t = torch.tensor([11, 165])
    with torch.no_grad():
        assert torch.equal(ours(x, t), theirs(x, t))
    assert torch.equal(rl.make_schedule(), his.make_schedule("cpu"))


@needs_clone
def test_residual_map_matches_his_level_map() -> None:
    his = _his_dpc_module()
    den = his.TinyUNetDenoiser()
    den.load_state_dict(torch.load(WEIGHTS, map_location="cpu", weights_only=True))
    den.eval()
    probes = [
        11,
        165,
    ]  # two of his eight levels keep the test short; the generator runs on across levels
    ns = _his_functions(
        "lab/defence/t10_patch_localisation.py",
        {"level_map"},
        {
            "torch": torch,
            "np": np,
            "DEV": "cpu",
            "PROBES": probes,
            "TILE_RC": [(r, c) for r in range(0, 640, 128) for c in range(0, 640, 128)],
            "den": den,
            "D": his,
            "ab": his.make_schedule("cpu"),
        },
    )
    rng = np.random.default_rng(3)
    img = rng.integers(0, 256, size=(640, 640, 3), dtype=np.uint8)
    x = rl.to_input(img)
    theirs = ns["level_map"](x, 7003)
    ours = rl.residual_map(rl.load_denoiser(WEIGHTS), x, seed=7003, probes=probes)
    assert ours.dtype == np.float32 and ours.shape == (640, 640)
    assert np.array_equal(ours, theirs)


@needs_clone
def test_best_window_matches_his_and_the_vectorised_version_matches_the_reference() -> None:
    ns = _his_functions(
        "lab/defence/t10_patch_localisation.py", {"best_window"}, {"np": np, "STRIDE": 8}
    )
    maps = [
        _random_map(0),
        _random_map(1, squares=[(200, 320, 157, 0.8)]),
        _random_map(2, squares=[(8, 8, 64, 0.5), (500, 500, 90, 0.5)]),
        np.zeros((640, 640), np.float32),  # all windows tie: first one wins
    ]
    for R in maps:
        for side in rl.T13_SIDES:
            his = ns["best_window"](R, side, False)
            assert rl.best_window_reference(R, side) == his
            got = rl.best_window(R, side)
            # same window; the score may differ in the last float32 digits (numpy 1.x vs 2.x
            # integral-image sums), as in the random-map test below
            assert got[:2] == his[:2]
            assert got[2] == pytest.approx(his[2], rel=1e-6)


def test_best_window_vectorised_is_exact_on_random_maps() -> None:
    for seed in range(6):
        R = _random_map(10 + seed, squares=[(16 * seed, 40 * seed, 64 + 20 * seed, 0.3)])
        for side in (32, 64, 90, 128, 157, 202):
            got, want = rl.best_window(R, side), rl.best_window_reference(R, side)
            # same window; the score may differ in the last float32 digits across CPUs
            assert got[:2] == want[:2]
            assert got[2] == pytest.approx(want[2], rel=1e-6)


def _t13_two_patch(R: np.ndarray, sides: list[int], null: dict, best_window) -> list[tuple]:
    """His t13 two-patch step (windows / flagged / chosen helpers taken from t13; the step itself
    copied from its main loop): which windows get masked."""
    ns = _his_functions(
        "lab/defence/t13_localiser_extensions.py",
        {"windows", "flagged", "chosen"},
        {"np": np, "SIDES": sides, "T": SimpleNamespace(best_window=best_window)},
    )
    windows, flagged, chosen = ns["windows"], ns["flagged"], ns["chosen"]
    w = windows(R)
    f = flagged(w, null)
    cs = chosen(w, null)
    win = (w[cs][0], w[cs][1], cs)
    R2 = R.copy()
    R2[win[0] : win[0] + cs, win[1] : win[1] + cs] = float(np.median(R))
    w2 = windows(R2)
    f2 = flagged(w2, null)
    cs2 = chosen(w2, null)
    win2 = (w2[cs2][0], w2[cs2][1], cs2)
    if f and f2:
        return [win, win2]
    return [win] if f else []


@needs_clone
def test_localise_two_windows_matches_his_t13_step() -> None:
    his_bw = _his_functions(
        "lab/defence/t10_patch_localisation.py", {"best_window"}, {"np": np, "STRIDE": 8}
    )["best_window"]
    sides = list(rl.T13_SIDES)
    null = {str(s): {"median": 0.02, "sd": 0.05, "thr95": 0.12} for s in sides}
    cases = [
        _random_map(20, squares=[(80, 80, 157, 0.9), (403, 403, 157, 0.6)]),  # both flagged
        _random_map(21, squares=[(300, 100, 90, 0.9)]),  # only the first
        _random_map(22),  # nothing flagged
        _random_map(23, squares=[(0, 0, 202, 0.4), (430, 430, 64, 2.0)]),
    ]
    for R in cases:
        expected = _t13_two_patch(R, sides, null, his_bw)
        found, _ = rl.localise(R, sides, null, max_windows=2)
        assert [(w.top, w.left, w.side) for w in found] == expected


def test_localise_repeats_until_no_flag_and_respects_max_windows() -> None:
    sides = [64, 90]
    null = {str(s): {"median": 0.0, "sd": 0.05, "thr95": 0.2} for s in sides}
    squares = [(40, 40, 64, 1.0), (304, 304, 64, 1.0), (520, 104, 64, 1.0)]  # on the 8 px grid
    R = np.zeros((640, 640), np.float32)
    for top, left, side, value in squares:
        R[top : top + side, left : left + side] = value
    found, first = rl.localise(R, sides, null, max_windows=8)
    assert sorted((w.top, w.left) for w in found) == sorted((t, left) for t, left, _, _ in squares)
    assert all(w.side == 64 for w in found)
    assert set(first) == {64, 90}
    found2, _ = rl.localise(R, sides, null, max_windows=2)
    assert len(found2) == 2
    found0, _ = rl.localise(np.zeros((640, 640), np.float32), sides, null, max_windows=8)
    assert found0 == []
    with pytest.raises(ValueError):
        rl.localise(R, [64, 128], null)  # no null for 128


def test_letterbox_params_match_ultralytics() -> None:
    from ultralytics.data.augment import LetterBox

    for h, w in [(480, 640), (1300, 900), (333, 777), (640, 640), (100, 50), (959, 1281)]:
        img = np.full((h, w, 3), 200, np.uint8)
        out = LetterBox(new_shape=(640, 640), auto=False)(image=img)
        rows = np.where((out != 114).any(axis=(1, 2)))[0]
        cols = np.where((out != 114).any(axis=(0, 2)))[0]
        lb = rl.letterbox_params(h, w)
        assert (rows[0], cols[0]) == (lb.top, lb.left), (h, w)
        assert (rows[-1] - rows[0] + 1, cols[-1] - cols[0] + 1) == (lb.new_h, lb.new_w), (h, w)
        ours, params = rl.letterbox(img)
        assert np.array_equal(ours, out) and params == lb


def test_window_box_native_maps_back_and_clips() -> None:
    lb = rl.letterbox_params(960, 1280)  # ratio 0.5, 80 px padding top and bottom
    assert (lb.ratio, lb.top, lb.left) == (0.5, 80, 0)
    assert rl.window_box_native(rl.Window(200, 100, 64, 1.0, 9.0), lb) == (200, 240, 328, 368)
    assert rl.window_box_native(rl.Window(0, 0, 64, 1.0, 9.0), lb) == (
        0,
        0,
        128,
        0,
    )  # in the padding
    img = np.random.default_rng(0).integers(0, 256, size=(960, 1280, 3), dtype=np.uint8)
    assert np.array_equal(rl.mask_boxes(img, [(0, 0, 128, 0)]), img)
    grey = rl.mask_boxes(img, [(200, 240, 328, 368)])
    assert (grey[240:368, 200:328] == 114).all()
    untouched = np.ones(img.shape[:2], bool)
    untouched[240:368, 200:328] = False
    assert np.array_equal(grey[untouched], img[untouched])
    inpainted = rl.mask_boxes(img, [(200, 240, 328, 368)], fill="telea", inpaint_radius=3)
    assert np.array_equal(inpainted[untouched], img[untouched])
    assert not np.array_equal(inpainted[240:368, 200:328], img[240:368, 200:328])
    with pytest.raises(ValueError):
        rl.mask_boxes(img, [], fill="black")


class _FakeMapper:
    def __init__(self, R: np.ndarray) -> None:
        self.R = R
        self.weights_sha256 = "f" * 64

    def map(self, img640):
        assert img640.shape == (640, 640, 3)
        return self.R, {"cache_hit": False, "map_ms": 1.0}


def _plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, R: np.ndarray, **params):
    weights = tmp_path / "ema.pt"
    weights.write_bytes(b"fake")
    monkeypatch.setattr(rl, "ResidualMapper", lambda *a, **k: _FakeMapper(R))
    return build_defense_plugin("residual_localiser", weights_path=str(weights), **params)


def test_plugin_masks_the_flagged_window_on_the_full_size_photo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    R = np.full((640, 640), 0.1, np.float32)
    R[200:357, 320:477] = 1.0  # a 157 px anomaly in 640 space
    defense = _plugin(monkeypatch, tmp_path, R)
    img = np.random.default_rng(1).integers(0, 256, size=(960, 1280, 3), dtype=np.uint8)
    out, meta = defense.preprocess(img)
    assert meta["applied"] is True and meta["windows_found"] == 1
    assert meta["windows_640"][0][:3] == [200, 320, 157]
    x0, y0, x1, y1 = meta["boxes_xyxy"][0]
    assert (x0, y0, x1, y1) == (640, 240, 954, 554)
    assert (out[y0:y1, x0:x1] == 114).all()
    outside = np.ones(img.shape[:2], bool)
    outside[y0:y1, x0:x1] = False
    assert np.array_equal(out[outside], img[outside])
    assert meta["null_path"] == "paper_t18" and meta["sides"] == [128, 157, 202]


def test_plugin_leaves_an_unflagged_photo_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    defense = _plugin(monkeypatch, tmp_path, np.full((640, 640), 0.1, np.float32))
    img = np.random.default_rng(2).integers(0, 256, size=(480, 640, 3), dtype=np.uint8)
    out, meta = defense.preprocess(img)
    assert meta["applied"] is False and meta["windows_found"] == 0
    assert np.array_equal(out, img) and out is not img


def test_plugin_params_from_text_and_a_null_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    null = tmp_path / "null.json"
    null.write_text(
        '{"null_per_side": {"64": {"median": 0.1, "sd": 0.05, "thr95": 0.2},'
        ' "90": {"median": 0.1, "sd": 0.05, "thr95": 0.2}}}'
    )
    defense = _plugin(
        monkeypatch,
        tmp_path,
        np.zeros((640, 640), np.float32),
        sides="[64, 90]",
        null_path=str(null),
        max_windows=8,
        fill="telea",
    )
    assert defense.sides == (64, 90) and defense.max_windows == 8 and defense.fill == "telea"
    with pytest.raises(ValueError):  # the paper null has no 64 px side
        _plugin(monkeypatch, tmp_path, np.zeros((640, 640), np.float32), sides="64,90")
    monkeypatch.delenv("VARELA_DENOISER_PATH", raising=False)
    with pytest.raises(ValueError):
        build_defense_plugin("residual_localiser", weights_path="")


def test_mapper_cache_round_trip(tmp_path: Path) -> None:
    weights = tmp_path / "random.pt"
    torch.manual_seed(0)
    torch.save(rl.TinyUNetDenoiser().state_dict(), weights)
    img = np.random.default_rng(4).integers(0, 256, size=(640, 640, 3), dtype=np.uint8)
    mapper = rl.ResidualMapper(weights, probes=(55,), cache_dir=tmp_path / "cache")
    R1, info1 = mapper.map(img)
    R2, info2 = mapper.map(img)
    assert info1["cache_hit"] is False and info2["cache_hit"] is True
    assert np.array_equal(R1, R2)
    other = rl.ResidualMapper(weights, probes=(55,), seed=1, cache_dir=tmp_path / "cache")
    assert other.key(img) != mapper.key(img)
    assert len(list((tmp_path / "cache").rglob("*.npy"))) == 1


@needs_clone
def test_paper_null_equals_his_tuning_file() -> None:
    assert rl.load_null(VARELA_ROOT / "results/t18_thresholds_tuning.json") == rl.PAPER_NULL


def test_null_from_scores_uses_his_formulas() -> None:
    scores = {64: [0.1, 0.3, 0.2, 0.5], 90: [1.0, 2.0, 3.0]}
    null = rl.null_from_scores(scores)
    assert null["64"]["median"] == float(np.median([0.1, 0.3, 0.2, 0.5]))
    assert null["64"]["sd"] == float(np.std([0.1, 0.3, 0.2, 0.5]) + 1e-9)
    assert null["90"]["thr95"] == float(np.quantile([1.0, 2.0, 3.0], 0.95))
