"""Tests for scripts/sweeps/defense_baseline_sweep.py (config loading + defense summary math)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location(
        "defense_baseline_sweep", ROOT / "scripts" / "sweeps" / "defense_baseline_sweep.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["defense_baseline_sweep"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_defense_metrics_recovery_and_costs() -> None:
    m = load()
    ap = {
        ("clean", "none"): 0.96,
        ("patch", "none"): 0.56,
        ("grey", "none"): 0.92,
        ("clean", "jpeg"): 0.95,
        ("patch", "jpeg"): 0.76,
        ("grey", "jpeg"): 0.91,
    }
    r = m.defense_metrics(ap)
    assert r["jpeg"]["recovered"] == 20.0
    assert r["jpeg"]["undo_frac"] == 0.5  # 0.20 of 0.40 damage
    assert r["jpeg"]["clean_cost"] == -1.0
    assert r["jpeg"]["patch_vs_grey"] == 15.0
    assert r["none"]["recovered"] == 0.0
    assert m.defense_metrics({("patch", "x"): None})["x"]["recovered"] is None


def test_load_defenses_expands_vars_and_keeps_none_first(tmp_path: Path, monkeypatch) -> None:
    m = load()
    monkeypatch.delenv("CKPT", raising=False)
    cfg = tmp_path / "d.yaml"
    cfg.write_text(
        "defenses: [jpeg_preprocess, c_dog]\ndefense_params:\n  c_dog:\n    checkpoint_path: ${CKPT}\n"
    )
    d = m.load_defenses(cfg, {"CKPT": "w.pt"})
    assert list(d) == ["none", "jpeg_preprocess", "c_dog"]
    assert d["c_dog"] == {"checkpoint_path": "w.pt"}
    assert list(m.load_defenses(cfg, {"CKPT": "w.pt"}, only=["c_dog"])) == ["none", "c_dog"]
    with pytest.raises(SystemExit):
        m.load_defenses(cfg, {})


def test_default_config_lists_the_lab_defenses() -> None:
    m = load()
    d = m.load_defenses(ROOT / "configs" / "patch_artifacts_defense_research.yaml", m.DEFAULT_VARS)
    assert {
        "none",
        "jpeg_preprocess",
        "bit_depth",
        "median_preprocess",
        "c_dog",
        "blind_patch_recover",
        "oracle_patch_recover",
    } <= set(d)
    a = m.parse_args(["--patch", "p=x.png", "--out", "o"])
    assert a.conditions == ["patch", "grey", "clean"] and a.model == "yolo26n.pt"
    b = m.parse_args(
        ["--patch", "p=x.png", "--out", "o", "--defense-param", "blind_patch_recover.max_regions=8"]
    )
    assert b.defense_param == [("blind_patch_recover.max_regions", "8")]


def test_square_completion_config_differs_from_selfat_v2_n0_only_in_completion() -> None:
    m = load()
    env = {"SAC_ROOT": "sac", "SELFAT_V2_CHECKPOINT_PATH": "f.pth", "SELFAT_V2_THRESHOLD": "0.7"}
    rows = m.load_defenses(ROOT / "configs" / "patch_defenses_selfat_v2_sc.yaml", env)
    assert list(rows) == ["none", "selfat_v2_n0", "selfat_v2_sq"]
    old = m.load_defenses(
        ROOT / "configs" / "patch_defenses_selfat_v2.yaml",
        {**env, "SAC_FT_CHECKPOINT_PATH": "s.pth", "SAC_FT_THRESHOLD": "0.3"},
    )
    assert rows["selfat_v2_n0"] == old["selfat_v2_n0"]
    assert rows["selfat_v2_sq"] == {**old["selfat_v2_n0"], "complete": "square"}


def test_selfat_v3_rows_differ_from_selfat_v2_n0_only_in_checkpoint_and_threshold() -> None:
    m = load()
    env = {"SAC_ROOT": "sac", "SELFAT_V2_CHECKPOINT_PATH": "f.pth", "SELFAT_V2_THRESHOLD": "0.7"}
    env |= {"SELFAT_V3_CTL_CHECKPOINT_PATH": "c.pth", "SELFAT_V3_CTL_THRESHOLD": "0.5"}
    env |= {"SELFAT_V3_UNI_CHECKPOINT_PATH": "u.pth", "SELFAT_V3_UNI_THRESHOLD": "0.9"}
    rows = m.load_defenses(ROOT / "configs" / "patch_defenses_selfat_v3.yaml", env)
    assert list(rows) == ["none", "selfat_v2_n0", "selfat_v3_ctl_n0", "selfat_v3_uni_n0"]
    old = m.load_defenses(
        ROOT / "configs" / "patch_defenses_selfat_v2.yaml",
        {**env, "SAC_FT_CHECKPOINT_PATH": "s.pth", "SAC_FT_THRESHOLD": "0.3"},
    )
    assert rows["selfat_v2_n0"] == old["selfat_v2_n0"]
    for row, ckpt, thr in (("selfat_v3_ctl_n0", "c.pth", 0.5), ("selfat_v3_uni_n0", "u.pth", 0.9)):
        assert float(rows[row]["threshold"]) == thr
        assert rows[row] == {
            **old["selfat_v2_n0"],
            "checkpoint_path": ckpt,
            "threshold": rows[row]["threshold"],
        }


def test_row_alias_runs_its_plugin_without_passing_plugin_as_a_param(
    tmp_path: Path, monkeypatch
) -> None:
    m = load()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        if "run-one" in calls[-1]:
            sets = dict(c.split("=", 1) for c in calls[-1] if "=" in c)
            run_dir = Path(sets["runner.output_root"]) / sets["runner.run_name"]
            run_dir.mkdir(parents=True)
            (run_dir / "metrics.json").write_text('{"validation": {"mAP50": 0.5}}')
        else:
            Path(calls[-1][calls[-1].index("--out") + 1]).write_text("{}")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    args = m.parse_args(["--patch", f"p={tmp_path / 'p.png'}", "--out", str(tmp_path / "o")])
    params = {"plugin": "learned_patch_recover", "threshold": 0.5}
    assert m.run(args, "inria288", "clean", "sac_apde", params, tmp_path / "p.png") == 0.5
    run_one = calls[0]
    assert "defense.name=learned_patch_recover" in run_one
    assert "defense.params.threshold=0.5" in run_one
    assert not any(c.startswith("defense.params.plugin") for c in run_one)
    assert (tmp_path / "o" / "inria288" / "clean__sac_apde" / "metrics.json").is_file()


def test_practice_sets_are_opt_in_and_use_their_own_folder_config_and_count(
    tmp_path: Path, monkeypatch
) -> None:
    m = load()
    assert m.parse_args(["--patch", "p=x.png", "--out", "o"]).datasets == ["inria288", "person282"]
    a = m.parse_args(
        ["--patch", "p=x.png", "--out", "o", "--datasets", "person_val150", "inria_val100"]
    )
    assert a.datasets == ["person_val150", "inria_val100"]
    assert set(m.TEST_SETS).isdisjoint(m.PRACTICE_SETS)
    assert set(m.EXAM_SETS).isdisjoint(set(m.TEST_SETS) | set(m.PRACTICE_SETS))
    assert set(m.TEST_SETS) | set(m.PRACTICE_SETS) | set(m.EXAM_SETS) == set(m.DATASETS)
    for ds, folder in (
        ("inria_val100", "inria/val100"),
        ("inria_val100_full", "inria/val100_full"),
        ("person_val150", "coco/person_val150"),
        ("oi_val600", "openimages/person_val600"),
        ("oi_exam400", "openimages/person_exam400"),
    ):
        src, yml, labels, _ = m.DATASETS[ds]
        cfg = yaml.safe_load((ROOT / yml).read_text())
        assert cfg["path"] == folder and cfg["val"] == "images" and cfg["names"][0] == "person"
        assert (src, labels) == (f"{folder}/images", f"{folder}/labels")

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        if "run-one" in calls[-1]:
            sets = dict(c.split("=", 1) for c in calls[-1] if "=" in c)
            run_dir = Path(sets["runner.output_root"]) / sets["runner.run_name"]
            run_dir.mkdir(parents=True)
            (run_dir / "metrics.json").write_text('{"validation": {"mAP50": 0.25}}')
        else:
            Path(calls[-1][calls[-1].index("--out") + 1]).write_text("{}")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    args = m.parse_args(["--patch", f"p={tmp_path / 'p.png'}", "--out", str(tmp_path / "o")])
    assert m.run(args, "person_val150", "clean", "none", {}, tmp_path / "p.png") == 0.25
    sets = dict(c.split("=", 1) for c in calls[0] if "=" in c)
    assert sets["data.source_dir"] == "coco/person_val150/images"
    assert sets["validation.dataset"] == "configs/coco_person_val150.yaml"
    assert sets["runner.max_images"] == "150"
    assert sets["runner.output_root"] == str((tmp_path / "o" / "person_val150").resolve())
    assert calls[1][calls[1].index("--labels") + 1] == "coco/person_val150/labels"


def test_words_the_run_tool_would_turn_into_none_or_bools_arrive_as_text(
    tmp_path: Path, monkeypatch
) -> None:
    from lab.runners.cli_utils import parse_scalar

    m = load()
    for word in ("none", "None", "null", "true", "false"):
        assert parse_scalar(m.set_value(word)) == word
    assert parse_scalar("none") is None  # what an unquoted value would have become
    assert [m.set_value(v) for v in (0.3, 8, "0.3", "bbox", True)] == [
        "0.3",
        "8",
        "0.3",
        "bbox",
        "True",
    ]

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        if "run-one" in calls[-1]:
            sets = dict(c.split("=", 1) for c in calls[-1] if "=" in c)
            run_dir = Path(sets["runner.output_root"]) / sets["runner.run_name"]
            run_dir.mkdir(parents=True)
            (run_dir / "metrics.json").write_text('{"validation": {"mAP50": 0.5}}')
        else:
            Path(calls[-1][calls[-1].index("--out") + 1]).write_text("{}")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    args = m.parse_args(["--patch", f"p={tmp_path / 'p.png'}", "--out", str(tmp_path / "o")])
    params = {"plugin": "learned_patch_recover", "complete": "none", "dilate_px": 0}
    m.run(args, "person_val150", "patch", "sac_ft_n0", params, tmp_path / "p.png")
    assert 'defense.params.complete="none"' in calls[0]
    assert "defense.params.dilate_px=0" in calls[0]
    assert "attack.name=pretrained_patch" in calls[0]
