"""Tests for scripts/analysis/patch_finder_eval.py (patch bookkeeping + summary math)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location(
        "patch_finder_eval", ROOT / "scripts" / "analysis" / "patch_finder_eval.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["patch_finder_eval"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_owner_map_later_patch_covers_earlier_one() -> None:
    m = load()
    placements = [
        {"top": 0, "left": 0, "size": [10, 10]},
        {"top": 5, "left": 5, "size": [10, 10]},
    ]
    owner = m.owner_map((20, 20, 3), placements)
    assert owner[2, 2] == 0
    assert owner[7, 7] == 1  # overlap belongs to the patch pasted last
    assert owner[18, 18] == -1
    assert int((owner == 0).sum()) == 100 - 25


def test_patch_rows_use_visible_pixels_only() -> None:
    m = load()
    placements = [
        {"top": 0, "left": 0, "size": [10, 10]},
        {"top": 5, "left": 5, "size": [10, 10]},
    ]
    owner = m.owner_map((20, 20, 3), placements)
    marked = np.zeros((20, 20), dtype=bool)
    marked[5:15, 5:15] = True  # exactly the second patch
    rows = m.patch_rows(marked, owner, placements)
    assert rows == [(10, 0.0), (10, 1.0)]


def test_summarize_patched_found_rate_and_size_bins() -> None:
    m = load()
    acc = {
        "cov": [0.9, 0.4, 0.6, 0.0],
        "side": [20, 20, 50, 120],
        "extra": [0.0, 0.02],
        "images": 2,
    }
    out = m.summarize_patched(acc)
    assert out["patches"] == 4
    assert out["found"] == 0.5
    assert out["by_size"]["lt32"] == {"patches": 2, "found": 0.5}
    assert out["by_size"]["32to95"] == {"patches": 1, "found": 1.0}
    assert out["by_size"]["ge96"] == {"patches": 1, "found": 0.0}
    assert out["extra_area"] == 0.01


def test_tally_mask_matches_the_old_inline_bookkeeping() -> None:
    m = load()
    placements = [{"top": 0, "left": 0, "size": [10, 10]}]
    marked = np.zeros((20, 20), dtype=bool)
    marked[0:10, 0:5] = True  # half of the patch
    marked[15:20, 15:20] = True  # 25 px of false alarm
    patched = m.patch_finder.new_patched_tally()
    m.patch_finder.tally_mask(patched, marked, placements, clean=False)
    assert patched == {"cov": [0.5], "side": [10], "extra": [25 / 400], "images": 1}
    clean = m.patch_finder.new_clean_tally()
    m.patch_finder.tally_mask(clean, marked, [], clean=True)
    assert clean == {"any": [True], "area": [75 / 400]}


def test_square_completion_is_a_complete_option() -> None:
    m = load()
    base = ["--finder", "a=x.pth", "--patch", "p=x.png", "--out", "o", "--set", "inria/val100"]
    assert m.parse_args(base).complete == "bbox"  # default unchanged
    assert m.parse_args([*base, "--complete", "square"]).complete == "square"


def test_test_sets_are_refused_without_override() -> None:
    m = load()
    base = ["--finder", "a=x.pth", "--patch", "p=x.png", "--out", "o"]
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--set", "inria/test288"])
    args = m.parse_args([*base, "--set", "inria/test288", "--allow-test-sets"])
    assert args.sets == ["inria/test288"]
    assert 0.5 in m.parse_args([*base, "--set", "inria/val100", "--thresholds", "0.3"]).thresholds


def test_a_finder_or_an_export_dir_is_required() -> None:
    m = load()
    base = ["--patch", "p=x.png", "--out", "o", "--set", "inria/val100"]
    with pytest.raises(SystemExit):
        m.parse_args(base)
    assert m.parse_args([*base, "--export-dir", "pack"]).finder == []


def test_export_writes_every_variant_with_its_placements(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    m = load()

    class FakeAttack:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        def apply(self, image, model=None):
            out = image.copy()
            out[2:6, 2:6] = 255
            meta = {"prediction_metadata": {"placements": [{"top": 2, "left": 2, "size": [4, 4]}]}}
            return out, meta

    monkeypatch.setattr(m, "PretrainedPatchAttackAdapter", FakeAttack)
    monkeypatch.setattr(m, "_ModelHandle", lambda weights: object())
    monkeypatch.setattr(m, "versions", lambda root: {"ybt_commit": "test"})
    images = tmp_path / "set" / "images"
    images.mkdir(parents=True)
    for name in ("a.png", "b.png"):
        cv2.imwrite(str(images / name), np.zeros((12, 16, 3), np.uint8))
    patch = tmp_path / "p.png"
    cv2.imwrite(str(patch), np.zeros((4, 4, 3), np.uint8))
    pack, out = tmp_path / "pack", tmp_path / "out"
    m.main(
        [
            "--patch",
            f"p={patch}",
            "--set",
            str(tmp_path / "set"),
            "--out",
            str(out),
            "--export-dir",
            str(pack),
        ]
    )
    index = json.loads((pack / "index.json").read_text())
    assert index["variants"] == ["clean", "p"]
    assert len(index["entries"]) == 4
    patched = [e for e in index["entries"] if e["variant"] == "p"]
    assert patched[0]["placements"] == [{"top": 2, "left": 2, "size": [4, 4]}]
    saved = cv2.imread(str(pack / patched[0]["file"]))
    assert saved[3, 3].tolist() == [255, 255, 255] and saved[8, 8].tolist() == [0, 0, 0]
    assert not (out / "results.json").exists()  # no finder: export only


def test_versions_are_recorded_before_any_work(monkeypatch, tmp_path: Path) -> None:
    m = load()
    order: list[str] = []
    monkeypatch.setattr(m, "versions", lambda root: order.append("versions") or {})

    def stop(*args, **kwargs):
        order.append("load")
        raise RuntimeError("stop")

    monkeypatch.setattr(m.patch_finder, "load_patch_finder", stop)
    argv = ["--finder", "a=x.pth", "--patch", "p=x.png", "--set", "inria/val100"]
    with pytest.raises(RuntimeError, match="stop"):
        m.main([*argv, "--out", str(tmp_path)])
    assert order == ["versions", "load"]
