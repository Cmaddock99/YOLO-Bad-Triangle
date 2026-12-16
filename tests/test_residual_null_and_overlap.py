from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
import torch

from lab.defenses import residual_localiser as rl

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fit = _load("fit_residual_null", "scripts/analysis/fit_residual_null.py")
overlap = _load("erase_overlap_eval", "scripts/analysis/erase_overlap_eval.py")


def _photos(folder: Path, n: int, seed: int) -> None:
    folder.mkdir(parents=True)
    rng = np.random.default_rng(seed)
    for i in range(n):
        cv2.imwrite(
            str(folder / f"p{i:02d}.png"), rng.integers(0, 256, size=(96, 128, 3), dtype=np.uint8)
        )


def test_fit_null_refuses_test_and_practice_sets(tmp_path: Path) -> None:
    for name in (
        "inria/test288/images",
        "coco/person282/images",
        "inria/val100/images",
        "coco/person_val150/images",
    ):
        folder = tmp_path / name
        _photos(folder, 1, 0)
        assert (
            fit.main(["--images", str(folder), "--weights", "x", "--out", str(tmp_path / "n.json")])
            == 2
        )


def test_fit_null_matches_the_plugin_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = tmp_path / "train_a", tmp_path / "train_b"
    _photos(a, 5, 1)
    _photos(b, 4, 2)
    weights = tmp_path / "w.pt"
    torch.manual_seed(0)
    torch.save(rl.TinyUNetDenoiser().state_dict(), weights)
    monkeypatch.setattr(rl, "PROBES", (55,))  # one level keeps the test short
    out = tmp_path / "null.json"
    args = [
        "--images",
        str(a),
        "--images",
        str(b),
        "--n-per-folder",
        "3",
        "--weights",
        str(weights),
        "--sides",
        "64,128",
        "--cache-dir",
        str(tmp_path / "cache"),
        "--out",
        str(out),
    ]
    assert fit.main(args) == 0
    data = json.loads(out.read_text())
    assert data["n_images"] == 6 and data["sides"] == [64, 128]
    mapper = rl.ResidualMapper(weights, probes=(55,))
    expected: dict[int, list[float]] = {64: [], 128: []}
    for row in data["photos"]:
        img640, _ = rl.letterbox(cv2.imread(row["image"]))
        R, _ = mapper.map(img640)
        for s in (64, 128):
            score = rl.best_window(R, s)[2]
            assert row["scores"][str(s)] == score
            expected[s].append(score)
    assert data["null_per_side"] == rl.null_from_scores(expected)
    assert rl.load_null(out) == data["null_per_side"]
    # the same sample again: every map now comes from the cache
    assert fit.main(args) == 0
    assert all(row["cache_hit"] for row in json.loads(out.read_text())["photos"])


def _run(folder: Path, imgs: dict[str, np.ndarray], places: dict[str, list] | None = None) -> Path:
    (folder / "images").mkdir(parents=True)
    for name, img in imgs.items():
        cv2.imwrite(str(folder / "images" / name), img)
    with (folder / "predictions.jsonl").open("w") as handle:
        for name in imgs:
            meta = {"attack": {"placements": (places or {}).get(name, [])}}
            handle.write(json.dumps({"image_id": name, "metadata": meta}) + "\n")
    return folder


def test_erase_overlap_counts_found_patches_and_clean_changes(tmp_path: Path) -> None:
    rng = np.random.default_rng(5)
    clean = {
        f"c{i}.png": rng.integers(0, 256, size=(200, 300, 3), dtype=np.uint8) for i in range(2)
    }
    places = {
        "c0.png": [
            {"top": 10, "left": 10, "size": [40, 40]},
            {"top": 100, "left": 150, "size": [100, 100]},
        ],
        "c1.png": [{"top": 50, "left": 50, "size": [20, 20]}],
    }
    patched = {}
    for name, img in clean.items():
        p = img.copy()
        for pl in places[name]:
            t, left, (h, w) = pl["top"], pl["left"], pl["size"]
            p[t : t + h, left : left + w] = rng.integers(
                0, 256, size=(min(h, 200 - t), w, 3), dtype=np.uint8
            )
        patched[name] = p
    defended = {k: v.copy() for k, v in patched.items()}
    defended["c0.png"][10:50, 10:50] = 114  # all of the 40 px patch
    defended["c0.png"][100:200, 150:190] = (
        114  # 40 % of the 100 px patch (its visible 100 x 100 part)
    )
    defended["c1.png"][0:5, 0:5] = 114  # outside any patch
    clean_def = {k: v.copy() for k, v in clean.items()}
    clean_def["c1.png"][0:20, 0:30] = 114
    pr = _run(tmp_path / "patch__none", patched, places)
    dr = _run(tmp_path / "patch__row", defended, places)
    cr = _run(tmp_path / "clean__none", clean)
    cd = _run(tmp_path / "clean__row", clean_def)
    out = tmp_path / "out"
    assert (
        overlap.main(
            [
                "--patched",
                str(pr),
                "--defended",
                f"row={dr}",
                "--clean",
                str(cr),
                "--clean-defended",
                f"row={cd}",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    res = json.loads((out / "results.json").read_text())
    row = res["rows"]["row"]
    assert row["images"] == 2 and row["patches"] == 3 and row["photos_changed"] == 1.0
    assert row["found"] == round(
        1 / 3, 3
    )  # only the 40 px patch: 40 % of the big one, none of the 20 px
    assert row["by_size"]["lt32"] == {"patches": 1, "found": 0.0}
    assert row["by_size"]["32to95"] == {"patches": 1, "found": 1.0}
    assert row["by_size"]["ge96"] == {"patches": 1, "found": 0.0}
    clean_row = res["clean"]["row"]
    assert clean_row["images"] == 2 and clean_row["any_marked"] == 0.5
    assert clean_row["marked_area"] == round((20 * 30 / (200 * 300)) / 2, 4)
    assert "| row |" in (out / "results.md").read_text()
