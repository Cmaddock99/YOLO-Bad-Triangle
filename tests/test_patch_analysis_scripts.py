"""Tests for the promoted patch-analysis scripts (scoring, sweep analysis, hidden-or-split)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "analysis" / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_classify_people_proper_partial_and_missed() -> None:
    m = load("hidden_or_split_eval")
    gt = np.array([[0, 0, 100, 200], [300, 0, 400, 200], [600, 0, 700, 200]])
    pred = np.array(
        [
            [2, 2, 98, 198],  # proper box on person 0
            [320, 10, 380, 60],
        ]
    )  # head-only box on person 1; person 2 missed
    assert m.classify_people(gt, pred) == (1, 2)
    assert m.classify_people(gt, np.zeros((0, 4))) == (0, 0)


def test_yolo_to_xyxy_keeps_only_person_class() -> None:
    m = load("hidden_or_split_eval")
    g = m.yolo_to_xyxy(["0 0.5 0.5 0.2 0.4", "2 0.1 0.1 0.1 0.1", ""], w=100, h=50)
    np.testing.assert_allclose(g, [[40, 15, 60, 35]])


def test_score_universal_patch_args() -> None:
    m = load("score_universal_patch")
    a = m.parse_args(
        ["--out", "x", "--patch", "best=a.png", "--patch", "last=b.png", "--reuse", "k=dir"]
    )
    assert dict(a.patch) == {"best": Path("a.png"), "last": Path("b.png")}
    assert dict(a.reuse) == {"k": Path("dir")}
    assert a.transfer_model is None and a.model == "yolo26n.pt"
    assert not a.with_controls and not a.no_transfer
    b = m.parse_args(
        [
            "--out",
            "x",
            "--patch",
            "p=a.png",
            "--model",
            "yolo26s.pt",
            "--with-controls",
            "--no-transfer",
        ]
    )
    assert b.with_controls and b.no_transfer and b.model == "yolo26s.pt"
    c = m.parse_args(["--out", "x", "--patch", "p=a.png", "--set", "validation.params.batch=4"])
    assert c.extra_set == ["validation.params.batch=4"]
    with pytest.raises(SystemExit):
        m.parse_args(["--out", "x", "--patch", "no-equals-sign"])


def test_score_universal_patch_shuffled_keeps_colours(tmp_path: Path) -> None:
    from PIL import Image

    m = load("score_universal_patch")
    m.OUT = tmp_path
    (tmp_path / "patches").mkdir()
    arr = (np.arange(8 * 8 * 3) % 256).astype(np.uint8).reshape(8, 8, 3)
    src = tmp_path / "p.png"
    Image.fromarray(arr).save(src)
    out = np.asarray(Image.open(m.shuffled(src, "shuf_p")))
    assert not np.array_equal(out, arr)
    assert sorted(map(tuple, out.reshape(-1, 3))) == sorted(map(tuple, arr.reshape(-1, 3)))


@pytest.mark.parametrize("check_writes_json", [False, True])
def test_score_universal_patch_says_failed_only_when_the_fake_person_check_wrote_nothing(
    check_writes_json: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    m = load("score_universal_patch")
    patch = tmp_path / "p.png"
    patch.write_bytes(b"")

    def fake_check(cmd: list[str], **kwargs: object) -> None:
        if check_writes_json:
            Path(cmd[cmd.index("--out") + 1]).write_text("{}")

    monkeypatch.setattr(m, "run", lambda *a, **k: None)  # no YBT runs
    monkeypatch.setattr(m.subprocess, "run", fake_check)
    m.main(
        [
            "--out",
            str(tmp_path / "out"),
            "--patch",
            f"p={patch}",
            "--no-shuffled",
            "--no-transfer",
            "--no-default-reuse",
        ]
    )
    out = capsys.readouterr().out
    assert "== patch_only_fp\n" in out
    assert ("FAILED" in out) is not check_writes_json


def test_analyze_patch_sweep_derives_clean_dirs(tmp_path: Path) -> None:
    m = load("analyze_patch_sweep")
    m.configure(
        m.parse_args(
            [
                "--sweep-dir",
                str(tmp_path),
                "--baseline-dir",
                "outputs/baseline_v26n",
                "--model-label",
                "yolo26n",
            ]
        )
    )
    assert m.CLEAN["inria288"] == Path("outputs/baseline_v26n/clean_v26n_inria288")
    assert tmp_path == m.OUT
    assert m.MODEL_LABEL == "yolo26n"
