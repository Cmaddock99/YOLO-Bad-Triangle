"""lab.patch_training: settings, random changes, both optimizers, resuming, validation, refusals."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
import torch
import yaml

from lab.fortify.patches import paste
from lab.models.gradients import ClassScores
from lab.patch_training import EotConfig, PatchTrainConfig, PatchTrainer, PlateauSchedule
from lab.patch_training import random_search as rs
from lab.patch_training.data import TrainPhoto, add_unlabelled, letterbox, load_photos
from lab.patch_training.losses import paste_random, person_loss, total_variation
from lab.patch_training.validation import (
    DamageVal,
    exported_sets,
    label_sets,
    paste_as_scored,
    patch_to_bgr,
)
from lab.placement import TorsoLab
from lab.plugins.extra.attacks.pretrained_patch_adapter import PretrainedPatchAttackAdapter

ROOT = Path(__file__).resolve().parents[1]
STILL = EotConfig(0, 0, 0, 0, 0, 0)
BASE: dict[str, Any] = {
    "steps": 6,
    "seed": 3,
    "patch_scales": [0.3],
    "min_person_px": 40,
    "loss": "boxmax",
    "optimizer": "adam",
    "init": "random",
    "defense": "none",
    "patch_px": 12,
    "batch_size": 2,
}


def config(**changes: Any) -> PatchTrainConfig:
    raw = {**BASE, **changes}
    if raw["optimizer"] == "rs":
        raw = {"lr_decays": 0, "rs_batch": 3, "rs_resample": 4, **raw}
    return PatchTrainConfig.from_dict(raw)


class BrightnessModel:
    """Person score = mean red minus mean blue of each 40 px cell, so a blue patch hides people."""

    def scores(self, x: torch.Tensor) -> ClassScores:
        cells = torch.nn.functional.avg_pool2d(x, 40)
        score = (4 * (cells[:, 0] - cells[:, 2]) + 1).flatten(1)
        grid = torch.arange(16) * 40.0 + 20
        ys, xs = torch.meshgrid(grid, grid, indexing="ij")
        centers = torch.stack([xs.reshape(-1), ys.reshape(-1)], 1)
        return ClassScores(torch.stack([score, torch.full_like(score, 9.0)], 1), centers)


def photos(n: int = 4) -> list[TrainPhoto]:
    rng = np.random.default_rng(0)
    people = np.array([[100, 80, 300, 560], [400, 200, 520, 500], [10, 10, 30, 40]], np.float32)
    return [
        TrainPhoto(f"p{i}", rng.integers(0, 256, (640, 640, 3), dtype=np.uint8), people + i)
        for i in range(n)
    ]


def trainer(cfg: PatchTrainConfig, **extra: Any) -> PatchTrainer:
    return PatchTrainer(BrightnessModel(), photos(), cfg, **extra)


# ---------------------------------------------------------------- settings


@pytest.mark.parametrize(
    "name",
    ["steps", "seed", "patch_scales", "min_person_px", "loss", "optimizer", "init", "defense"],
)
def test_settings_that_matter_must_be_spelled_out(name: str) -> None:
    raw = {k: v for k, v in BASE.items() if k != name}
    with pytest.raises(ValueError, match=f"spelled out.*{name}"):
        PatchTrainConfig.from_dict(raw)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"defense": "learned_patch_recover"}, "not built yet"),
        ({"typo": 1}, "unknown settings.*typo"),
        ({"loss": "nope"}, "loss must be"),
        ({"optimizer": "sgd"}, "optimizer must be"),
        ({"resume_rule": "nope"}, "resume_rule must be"),
        ({"patch_scales": []}, "patch_scales"),
        ({"patch_scales": [0.25, 1.2]}, "patch_scales"),
        ({"steps": 0}, "steps must be"),
        ({"val_every": 0}, "val_every must be"),
        ({"optimizer": "rs", "lr_decays": 1}, "lr_decays 0"),
        ({"optimizer": "rs", "rs_batch": 0}, "rs needs"),
    ],
)
def test_bad_settings_are_refused(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        config(**change)


def test_config_survives_a_round_trip() -> None:
    cfg = config(patch_scales=[0.25, 0.35], eot={"noise": 0.0})
    assert cfg.eot == EotConfig(noise=0.0)
    assert PatchTrainConfig.from_dict(json.loads(json.dumps(cfg.to_dict()))) == cfg


# ---------------------------------------------------------------- pieces


def test_plateau_cuts_then_stops_and_not_before_min_step() -> None:
    s = PlateauSchedule(patience=2, min_delta=0.01, max_decays=1, min_step=30)
    s.start(0.1)
    assert [s.update(10 * i, v) for i, v in enumerate([0.105, 0.105, 0.105], 1)] == [
        "continue",
        "continue",
        "decay",
    ]
    assert s.update(40, 0.11) == "continue" and s.best == 0.11  # exactly min_delta is progress
    copy = PlateauSchedule(2, 0.01, 1, 30)
    copy.load_state_dict(s.state_dict())
    for one in (s, copy):
        assert [one.update(50, 0.0), one.update(60, 0.0)] == ["continue", "stop"]
        assert one.stopped == 60
    assert PlateauSchedule(0).update(1, 0.0) == "continue"


def test_random_search_schedule_and_proposal() -> None:
    assert [rs.area_share(s, 10000, 0.32) for s in (10, 11, 8000, 8001)] == [
        0.32,
        0.16,
        0.32 / 256,
        0.32 / 512,
    ]
    assert (rs.square_side(0.25, 100), rs.square_side(1e-9, 100)) == (50, 1)
    assert [rs.period_of(s, 4) for s in (1, 4, 5)] == [0, 0, 1]
    old = torch.full((3, 10, 10), 0.5)
    new = rs.propose(old, 4, np.random.default_rng(0))
    changed = (new != old).any(0)
    assert int(changed.sum()) == 16 and set(new[:, changed].unique().tolist()) <= {0.0, 1.0}
    assert (old == 0.5).all()


def test_paste_without_random_changes_is_the_plain_paste() -> None:
    img, patch = torch.rand(3, 90, 80), torch.rand(3, 20, 20)
    spots = [(5, 6, 11), (10, 9, 30)]
    noise = torch.Generator().manual_seed(0)
    got = paste_random(img, patch, spots, STILL, np.random.default_rng(0), noise)
    torch.testing.assert_close(got, paste(img, patch, spots), rtol=0, atol=1e-6)


def test_random_changes_repeat_with_the_seed_and_each_one_acts() -> None:
    img, patch, spots = torch.zeros(3, 90, 80), torch.full((3, 20, 20), 0.5), [(20, 20, 40)]

    def run(eot: EotConfig, seed: int = 1) -> torch.Tensor:
        noise = torch.Generator().manual_seed(seed)
        return paste_random(img, patch, spots, eot, np.random.default_rng(seed), noise)

    plain = run(STILL)
    for name in ("rot_max", "bright", "contrast", "noise"):
        eot = dataclasses.replace(STILL, **{name: 0.2 if name != "rot_max" else 30.0})
        assert torch.equal(run(eot), run(eot)), name
        assert not torch.equal(run(eot), plain), name
        assert not torch.equal(run(eot), run(eot, seed=2)), name


def test_losses() -> None:
    logits, centers = torch.tensor([[1.0, -3.0, 2.0]]), torch.tensor([[5.0, 5], [50, 50], [90, 90]])
    box = [np.array([[0.0, 0, 60, 60]])]
    assert float(person_loss(logits, centers, box, config())) == pytest.approx(2.5)
    assert float(person_loss(logits, centers, box, config(loss="hinge"))) == pytest.approx(6.0)
    top = torch.tensor(2.0).sigmoid()
    assert float(person_loss(logits, centers, box, config(loss="max"))) == pytest.approx(float(top))
    mean = logits.sigmoid().topk(2).values.mean()
    got = person_loss(logits, centers, box, config(loss="topk", topk=2))
    assert float(got) == pytest.approx(float(mean))
    step = torch.zeros(3, 2, 2)
    step[:, 1] = 1.0
    assert float(total_variation(step)) == 1.0


# ---------------------------------------------------------------- photos


def write_set(folder: Path, texts: list[str], h: int = 320, w: int = 200) -> Path:
    (folder / "images").mkdir(parents=True)
    (folder / "labels").mkdir()
    for i, text in enumerate(texts):
        photo = np.random.default_rng(i).integers(0, 256, (h, w, 3), dtype=np.uint8)
        cv2.imwrite(str(folder / "images" / f"{i}.png"), photo)
        (folder / "labels" / f"{i}.txt").write_text(text)
    return folder


def test_load_photos_maps_boxes_and_adds_unlabelled_people(tmp_path: Path) -> None:
    folder = write_set(tmp_path / "s", ["0 0.5 0.5 0.5 0.5\n", ""])
    got, empty = load_photos(folder, None)
    assert (len(got), empty) == (1, 1)
    np.testing.assert_allclose(got[0].people, [[220, 160, 420, 480]])  # x2, then 120 px of bar
    bgr = cv2.imread(str(folder / "images" / "0.png"))
    np.testing.assert_array_equal(got[0].rgb, letterbox(bgr[:, :, ::-1])[0])
    assert (got[0].rgb[:, :120] == 114).all() and (got[0].rgb[:, 520:] == 114).all()
    seen = []

    def detect(image: np.ndarray) -> np.ndarray:
        seen.append(image)
        return np.array([[221.0, 161, 420, 480], [150, 10, 200, 100]])

    got, _ = load_photos(folder, detect)
    np.testing.assert_allclose(got[0].people, [[220, 160, 420, 480], [150, 10, 200, 100]])
    np.testing.assert_array_equal(seen[0], got[0].rgb[:, :, ::-1])  # detectors take BGR
    (folder / "labels" / "0.txt").unlink()
    with pytest.raises(FileNotFoundError, match="no label file"):
        load_photos(folder, None)


def test_add_unlabelled_counts_a_new_person_once() -> None:
    det = np.array([[0.0, 0, 10, 10], [1, 0, 10, 10], [50, 50, 60, 60]])
    assert len(add_unlabelled(np.zeros((0, 4)), det)) == 2


# ---------------------------------------------------------------- training


@pytest.mark.parametrize("optimizer", ["adam", "rs"])
def test_training_lowers_the_loss_and_stays_a_photo(optimizer: str) -> None:
    t = trainer(config(optimizer=optimizer, steps=60, lr=0.1, tv_weight=0.0, rs_resample=100))
    first = t.step()["det"]
    last = min(t.step()["det"] for _ in range(59))
    assert last < first - 0.05
    patch = t.patch.detach()
    assert float(patch.min()) >= 0 and float(patch.max()) <= 1
    assert float(patch[2].mean()) > float(patch[0].mean())  # it learned blue


@pytest.mark.parametrize("optimizer", ["adam", "rs"])
def test_a_resumed_run_repeats_the_uninterrupted_one(optimizer: str, tmp_path: Path) -> None:
    cfg = config(optimizer=optimizer, steps=9, checkpoint_every=5, val_every=3)

    def damage(patch: torch.Tensor) -> dict:
        score = float(patch[2].mean() - patch[0].mean())
        return {"damage": {"s": score}, "damage_mean": score}

    whole = trainer(cfg, validate=damage)
    want = whole.run(tmp_path / "whole")

    class Stop(Exception):
        pass

    broken = trainer(cfg, validate=damage)
    step = broken.step

    def fail_after_seven() -> dict:
        if broken.steps_done == 7:
            raise Stop
        return step()

    broken.step = fail_after_seven  # type: ignore[method-assign]
    with pytest.raises(Stop):
        broken.run(tmp_path / "cut")
    again = trainer(cfg, validate=damage)
    got = again.run(tmp_path / "cut", resume=True)
    assert torch.equal(again.patch, whole.patch)
    assert got == want
    history = [(tmp_path / d / "history.jsonl").read_text() for d in ("whole", "cut")]
    assert history[0] == history[1]


def test_loading_restores_both_generators() -> None:
    a = trainer(config())
    a.step()
    b = trainer(config())
    assert not torch.equal(a.noise.get_state(), b.noise.get_state())
    b.load_state_dict(a.state_dict())
    assert torch.equal(a.noise.get_state(), b.noise.get_state())
    assert a.rng.bit_generator.state == b.rng.bit_generator.state


def test_total_loss_includes_the_smoothness_term() -> None:
    t = trainer(config(tv_weight=0.5))
    x = torch.rand(1, 3, 640, 640, generator=torch.Generator().manual_seed(0))
    total, det, tv = t._loss(x, [t.photos[0].people], t.patch)
    assert float(tv) > 0 and float(total) == pytest.approx(float(det) + 0.5 * float(tv))


def test_reseed_rule_restarts_the_generators() -> None:
    cfg = config(resume_rule="reseed")
    a = trainer(cfg)
    for _ in range(3):
        a.step()
    b = trainer(cfg)
    b.load_state_dict(a.state_dict())
    assert b.rng.bit_generator.state == np.random.default_rng(3 + 3).bit_generator.state
    assert torch.equal(b.noise.get_state(), torch.Generator().manual_seed(3).get_state())
    a.step()
    b.step()
    assert not torch.equal(a.patch, b.patch)


def test_seed_changes_the_run_and_repeats_it() -> None:
    def patch_after(seed: int) -> torch.Tensor:
        t = trainer(config(seed=seed))
        t.step()
        t.step()
        return t.patch.detach()

    assert torch.equal(patch_after(1), patch_after(1))
    assert not torch.equal(patch_after(1), patch_after(2))


def test_several_sizes_are_all_used() -> None:
    t = trainer(config(patch_scales=[0.2, 0.4], eot={"scale_jitter": 0, "pos_jitter": 0}))
    photo = t.photos[0]
    sides = {t._squares(photo, t.rng)[0][0][2] for _ in range(30)}
    assert sides == {96, 192}  # person 0 is 480 px tall


def test_only_people_with_a_patch_count_in_the_loss() -> None:
    t = trainer(config())
    spots, boxes = t._squares(t.photos[0], t.rng)
    assert len(spots) == 2
    np.testing.assert_array_equal(boxes, t.photos[0].people[:2])  # the third is 30 px tall


def test_saved_run_with_other_settings_is_refused() -> None:
    state = trainer(config()).state_dict()
    with pytest.raises(ValueError, match=r"other settings.*lr"):
        trainer(config(lr=0.01)).load_state_dict(state)
    trainer(config(steps=50)).load_state_dict(state)  # more steps is fine for adam
    state = trainer(config(optimizer="rs")).state_dict()
    with pytest.raises(ValueError, match=r"other settings.*steps"):
        trainer(config(optimizer="rs", steps=50)).load_state_dict(state)


def scripted(values: list[float]) -> Any:
    left = iter(values)

    def validate(patch: torch.Tensor) -> dict:
        score = next(left)
        return {"damage": {"s": score}, "damage_mean": score}

    return validate


def test_run_keeps_the_best_patch_and_flags_an_unsettled_run(tmp_path: Path) -> None:
    cfg = config(steps=6, val_every=2, plateau_patience=1, lr_decays=1, plateau_min_delta=0.1)
    t = trainer(cfg, validate=scripted([0.0, 0.5, 0.3, 0.2]))
    out = t.run(tmp_path / "a")
    assert (out["best"]["step"], out["steps_done"], out["lower_bound"]) == (2, 6, False)
    best = (tmp_path / "a" / "patch_best.png").read_bytes()
    assert best == (tmp_path / "a" / "patch_step000002.png").read_bytes()
    assert t.opt is not None and t.opt.param_groups[0]["lr"] == pytest.approx(0.015)
    out = trainer(cfg, validate=scripted([0.0, 0.2, 0.4, 0.6])).run(tmp_path / "b")
    assert out["lower_bound"] and out["best"]["step"] == 6  # still rising at the last step
    out = trainer(cfg, validate=scripted([0.9, 0.2, 0.2])).run(tmp_path / "c")
    assert (out["best"]["step"], out["steps_done"]) == (0, 4)  # never beat its start, stopped early
    with pytest.raises(FileExistsError, match="already holds a run"):
        trainer(cfg).run(tmp_path / "a")


def test_a_best_patch_at_the_very_end_is_a_lower_bound(tmp_path: Path) -> None:
    cfg = config(steps=8, val_every=2, plateau_patience=2, lr_decays=0, plateau_min_delta=0.1)
    out = trainer(cfg, validate=scripted([0.0, 0.05, 0.09])).run(tmp_path / "a")
    assert (out["steps_done"], out["best"]["step"], out["lower_bound"]) == (4, 4, True)


def test_start_patch_keeps_its_colours(tmp_path: Path) -> None:
    want = torch.rand(3, 12, 12, generator=torch.Generator().manual_seed(0))
    cv2.imwrite(str(tmp_path / "p.png"), patch_to_bgr(want))
    got = trainer(config(init=str(tmp_path / "p.png"))).patch.detach()
    torch.testing.assert_close(got, want, rtol=0, atol=0.5 / 255 + 1e-6)


def test_missing_start_patch_and_no_photos_are_refused() -> None:
    with pytest.raises(FileNotFoundError, match="starting patch"):
        trainer(config(init="nowhere.png"))
    with pytest.raises(ValueError, match="no training photos"):
        PatchTrainer(BrightnessModel(), [], config())


# ---------------------------------------------------------------- validation


def fake_score(self: DamageVal, folder: Path, params: dict) -> float:
    files = sorted((folder / "images").iterdir())
    assert params == {"classes": [0]} and len(files) == len(list((folder / "labels").iterdir()))
    return float(np.mean([cv2.imread(str(f)).mean() for f in files])) / 255


def test_label_validation_patches_like_the_attack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = write_set(tmp_path / "s", ["0 0.5 0.5 0.5 0.5\n0 0.1 0.1 0.1 0.03\n", ""])
    sets = label_sets(folder, [(k, TorsoLab(scale=k)) for k in (0.25, 0.35)], 40)
    assert [(s.name, s.patched, s.people) for s in sets] == [("s@0.25", 1, 2), ("s@0.35", 1, 2)]
    monkeypatch.setattr(DamageVal, "_score", fake_score)
    val = DamageVal("w.pt", sets, tmp_path / "work", "cpu")
    patch = torch.rand(3, 30, 30, generator=torch.Generator().manual_seed(0))
    out = val(patch)
    assert out["damage"]["s@0.35"] == pytest.approx(val.clean["s@0.35"] - out["ap50"]["s@0.35"])
    assert out["damage_mean"] == pytest.approx(np.mean(list(out["damage"].values())))
    png = tmp_path / "patch.png"
    cv2.imwrite(str(png), patch_to_bgr(patch))
    for scale in (0.25, 0.35):
        attack = PretrainedPatchAttackAdapter(
            artifact_path=str(png),
            placement="torso_lab",
            person_scale=scale,
            person_source="labels",
            min_person_px=40,
        )
        people = np.array([[50.0, 80, 150, 240], [10, 27.2, 30, 36.8]])
        photo = cv2.imread(str(folder / "images" / "0.png"))
        want, _ = attack.apply(photo, None, people=people)
        got = cv2.imread(str(tmp_path / "work" / f"s@{scale}" / "images" / "0.png"))
        np.testing.assert_array_equal(got, want)
    with pytest.raises(ValueError, match="own name"):
        DamageVal("w.pt", [sets[0], sets[0]], tmp_path / "work2", "cpu")


def test_exported_sets_check_the_photo_and_the_fallback_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    folder = write_set(tmp_path / "s", ["0 0.5 0.5 0.5 0.5\n"])
    data = (folder / "images" / "0.png").read_bytes()
    photo = {
        "file": "0.png",
        "saved_as": "0.png",
        "sha256": hashlib.sha256(data).hexdigest(),
        "fallback": True,
        "spots": [[1, 2, 30]],
    }
    raw = {"source_dir": "s/images", "labels_dir": "s/labels", "images": [photo]}
    spec = {
        "format": "ybt-pipeline-val/1",
        "val_params": {"classes": [0]},
        "patch_px": [30, 30],
        "sets": {"s": raw},
    }
    path = tmp_path / "spec.json"

    def load() -> list:
        path.write_text(json.dumps(spec))
        return exported_sets(path, tmp_path)

    monkeypatch.setattr(DamageVal, "_score", fake_score)
    val = DamageVal("w.pt", load(), tmp_path / "work", "cpu")
    val(torch.rand(3, 30, 30))
    with pytest.raises(ValueError, match="needs a 30 px patch"):
        val(torch.rand(3, 20, 20))
    with pytest.raises(ValueError, match="none of the sets"):
        exported_sets(path, tmp_path, only=["other"])
    photo["sha256"] = "0"
    with pytest.raises(ValueError, match="not the photo"):
        load()
    spec["format"] = "x"
    with pytest.raises(ValueError, match="not a ybt-pipeline-val/1"):
        load()


def test_patch_png_rounding() -> None:
    patch = torch.tensor([0.0, 0.5, 1.2]).view(3, 1, 1).expand(3, 2, 2)
    assert patch_to_bgr(patch)[0, 0].tolist() == [255, 128, 0]
    image = np.zeros((9, 9, 3), np.uint8)
    out = paste_as_scored(image, patch_to_bgr(patch), [(1, 2, 4)])
    assert out[1:5, 2:6, 0].min() == 255 and out.sum() == 16 * 383 and image.sum() == 0


# ---------------------------------------------------------------- the command


def load_script() -> Any:
    path = ROOT / "scripts/training/train_universal_patch.py"
    spec = importlib.util.spec_from_file_location("train_universal_patch_cli", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("folder", ["inria/test288", "coco/person282", "openimages/person_exam400"])
def test_command_refuses_test_and_exam_sets(folder: str, tmp_path: Path) -> None:
    raw: dict[str, Any] = {
        "model": {"name": "yolo", "params": {"model": "none.pt"}},
        "train_sets": [folder],
        "unlabelled_people": "none",
        "validation": {"sets": ["inria/val100"], "placement": "torso_lab"},
        "training": BASE,
    }
    script, path = load_script(), tmp_path / "run.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(SystemExit, match="test or exam set"):
        script.main([str(path), "--out", str(tmp_path / "o")])
    with pytest.raises(SystemExit, match="test or exam set"):
        script.validation_sets({"sets": [folder], "placement": "torso_lab"}, config())
    exported = tmp_path / "e.json"
    exported.write_text(json.dumps({"sets": {"x": {"source_dir": f"{folder}/images"}}}))
    with pytest.raises(SystemExit, match="test or exam set"):
        script.validation_sets({"exported": str(exported), "root": "."}, config())
    del raw["unlabelled_people"]
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(SystemExit, match="exactly the keys"):
        script.main([str(path), "--out", str(tmp_path / "o")])
