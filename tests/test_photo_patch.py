"""One patch per photo: settings, the scored picture, both optimizers, the checks, plugin, command."""

from __future__ import annotations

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

from lab.attacks.framework_registry import build_attack_plugin
from lab.models.gradients import ClassScores
from lab.patch_training import attack_checks as checks
from lab.patch_training import per_photo
from lab.patch_training.data import IMGSZ
from lab.patch_training.per_photo import (
    SCORE_PARAMS,
    PhotoAttack,
    PhotoJob,
    PhotoPatchConfig,
    as_scored,
    make_job,
)
from lab.patch_training.validation import DamageVal, ValSet, paste_as_scored
from lab.placement import TorsoLab

ROOT = Path(__file__).resolve().parents[1]
BASE: dict[str, Any] = {
    "rungs": [4, 8],
    "seed": 3,
    "starts": ["random"],
    "optimizer": "adam",
    "hinge_margin": -7.0,
    "defense": "none",
    "patch_px": 12,
    "check_every": 2,
    "lr": 0.1,
}


def config(**changes: Any) -> PhotoPatchConfig:
    return PhotoPatchConfig.from_dict({**BASE, **changes})


class BlueHides:
    """Person score = red minus blue of each 32 px cell, so a blue patch hides people."""

    def __init__(self) -> None:
        self.batches: list[int] = []

    def scores(self, x: torch.Tensor) -> ClassScores:
        assert x.shape[1:] == (3, IMGSZ, IMGSZ)
        self.batches.append(len(x))
        cells = torch.nn.functional.avg_pool2d(x, 32)
        score = (4 * (cells[:, 0] - cells[:, 2]) + 1).flatten(1)
        grid = torch.arange(IMGSZ // 32) * 32.0 + 16
        ys, xs = torch.meshgrid(grid, grid, indexing="ij")
        centers = torch.stack([xs.reshape(-1), ys.reshape(-1)], 1)
        return ClassScores(torch.stack([score, torch.full_like(score, 9.0)], 1), centers)


class MeanBlue(BlueHides):
    """Every score is the whole picture's red minus blue, so each better square of a patch counts
    (with a top score per cell, one square of a patch rarely changes anything)."""

    def scores(self, x: torch.Tensor) -> ClassScores:
        out = super().scores(x)
        mean = 100 * (x[:, 0] - x[:, 2]).mean((1, 2)) + 60
        return ClassScores(out.logits * 0 + mean[:, None, None], out.centers)


def photo(seed: int, h: int = 480, w: int = 640) -> np.ndarray:
    """Bluish all over, so the patch (not the background) sets the top score in a person's box."""
    small = np.random.default_rng(seed).integers(0, 150, (h // 40, w // 40), dtype=np.uint8)
    grey = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    return np.stack([grey + 100, grey, grey], 2).astype(np.uint8)


def job(seed: int = 0, h: int = 480, w: int = 640) -> PhotoJob:
    people = np.array([[0.1 * w, 0.1 * h, 0.5 * w, 0.9 * h], [0, 0, 5, 5]])
    got = make_job(f"p{seed}", photo(seed, h, w), people, TorsoLab(scale=0.5), 40)
    assert got is not None
    return got


def jobs(n: int = 3) -> list[PhotoJob]:
    return [job(0), job(1, 900, 300), job(2, 333, 500)][:n]


# ---------------------------------------------------------------- settings


@pytest.mark.parametrize(
    "name", ["rungs", "seed", "starts", "optimizer", "hinge_margin", "defense"]
)
def test_settings_that_matter_must_be_spelled_out(name: str) -> None:
    with pytest.raises(ValueError, match=f"spelled out.*{name}"):
        PhotoPatchConfig.from_dict({k: v for k, v in BASE.items() if k != name})


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"defense": "sac"}, "not built yet"),
        ({"typo": 1}, "unknown settings.*typo"),
        ({"optimizer": "sgd"}, "optimizer must be"),
        ({"rungs": []}, "rungs must be"),
        ({"rungs": [0, 5]}, "rungs must be"),
        ({"rungs": [50, 99]}, "double"),
        ({"starts": []}, "at least one start"),
        ({"check_every": 0}, "check_every"),
        ({"rs_alpha_init": 0}, "rs_alpha_init"),
    ],
)
def test_bad_settings_are_refused(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        config(**change)


def test_config_survives_a_round_trip() -> None:
    cfg = config(starts=["random", "grey"])
    assert PhotoPatchConfig.from_dict(json.loads(json.dumps(cfg.to_dict()))) == cfg


# ---------------------------------------------------------------- the picture


def test_job_keeps_only_people_with_a_patch() -> None:
    got = job()
    np.testing.assert_allclose(got.boxes, [[64, 48, 320, 432]])
    assert len(got.spots) == 1 and got.spots[0][2] == 192
    nobody = make_job("x", photo(0), np.array([[0.0, 0, 5, 5]]), TorsoLab(scale=0.5), 40)
    assert nobody is None


@pytest.mark.parametrize("size", [(480, 640), (900, 300), (333, 500), (640, 640), (601, 640)])
def test_scored_picture_and_its_gradient_twin(size: tuple) -> None:
    j = job(1, *size)
    bgr = np.random.default_rng(0).integers(0, 256, (12, 12, 3), dtype=np.uint8)
    want = as_scored(j, bgr)
    rgb = torch.from_numpy(bgr[:, :, ::-1].copy()).permute(2, 0, 1) / 255
    got = PhotoAttack(BlueHides(), config()).render(j, rgb)
    gap = np.abs(got.permute(1, 2, 0).numpy()[:, :, ::-1] * 255 - want)
    assert gap.mean() < 0.6 and gap.max() < 25


def test_scored_picture_is_the_one_ultralytics_makes(tmp_path: Path) -> None:
    from ultralytics.data.dataset import YOLODataset

    sizes = [(480, 640), (427, 640), (900, 300), (333, 500), (640, 640), (601, 640), (976, 699)]
    (tmp_path / "images").mkdir()
    made = {}
    for i, size in enumerate(sizes):
        j, patch = job(i, *size), np.random.default_rng(i).integers(0, 256, (12, 12, 3), np.uint8)
        made[f"{i}.png"] = as_scored(j, patch)
        saved = paste_as_scored(j.bgr, patch, j.spots)
        cv2.imwrite(str(tmp_path / "images" / f"{i}.png"), saved)
    data = {"names": {0: "person"}, "channels": 3}
    assert SCORE_PARAMS == {"rect": False}
    loader = YOLODataset(
        img_path=str(tmp_path / "images"), data=data, imgsz=640, augment=False, **SCORE_PARAMS
    )
    for i in range(len(sizes)):
        item = loader[i]
        want = made[Path(item["im_file"]).name]
        np.testing.assert_array_equal(item["img"].permute(1, 2, 0).numpy()[:, :, ::-1], want)


def test_loss_reads_each_photo_in_its_own_place() -> None:
    model, cfg = BlueHides(), config()
    attack = PhotoAttack(model, cfg)
    blue, red = np.zeros((12, 12, 3), np.uint8), np.zeros((12, 12, 3), np.uint8)
    blue[:, :, 0], red[:, :, 2] = 255, 255
    mixed = attack.judge(jobs(), [blue, red, blue])
    alone = [attack.judge([j], [p])[0] for j, p in zip(jobs(), [blue, red, blue], strict=True)]
    np.testing.assert_allclose(mixed, alone, atol=1e-5)
    assert mixed[1] > attack.judge(jobs(), [blue] * 3)[1] + 1
    # nothing outside the person's box counts: a red strip far from them changes nothing
    j = job()
    bgr = j.bgr.copy()
    bgr[:, 420:] = (0, 0, 255)
    other = PhotoJob(j.name, bgr, j.spots, j.boxes)
    assert attack.judge([other], [blue])[0] == pytest.approx(attack.judge([j], [blue])[0])


# ---------------------------------------------------------------- the attack


@pytest.mark.parametrize("optimizer", ["adam", "rs"])
def test_attack_learns_and_never_loses_ground(optimizer: str) -> None:
    rungs = [6, 12] if optimizer == "adam" else [12, 24]
    cfg = config(optimizer=optimizer, rungs=rungs, starts=["random", "grey"])
    attack = PhotoAttack(BlueHides() if optimizer == "adam" else MeanBlue(), cfg)
    for j, r in zip(jobs(), attack.run(jobs()), strict=True):
        assert r.name == j.name and r.patches.shape == (2, 12, 12, 3) and r.losses.shape == (2, 3)
        assert (np.diff(r.losses, axis=1) <= 0).all() and (r.losses[:, -1] < r.losses[:, 0]).all()
        for i in range(2):  # the saved patch is the one the loss was measured on
            assert r.picked[i] == r.losses[:, i + 1].argmin()
            loss = attack.judge([j], [r.patches[i]])[0]
            assert loss == pytest.approx(r.losses[:, i + 1].min(), abs=1e-5)
        assert (r.starts[1] == 128).all() and r.starts[0].std() > 50
        assert r.patches[-1][:, :, 0].mean() > r.patches[-1][:, :, 2].mean()  # it learned blue


@pytest.mark.parametrize("optimizer", ["adam", "rs"])
def test_photos_do_not_affect_each_other_and_seeds_repeat(optimizer: str) -> None:
    cfg = config(optimizer=optimizer)
    together = PhotoAttack(BlueHides(), cfg).run(jobs())
    alone = PhotoAttack(BlueHides(), cfg).run([jobs()[2]])[0]
    np.testing.assert_array_equal(together[2].starts, alone.starts)
    assert np.abs(together[2].patches.astype(int) - alone.patches).max() <= 1
    assert not np.array_equal(together[0].starts, together[1].starts)
    other = PhotoAttack(BlueHides(), config(optimizer=optimizer, seed=4)).run([jobs()[2]])[0]
    assert not np.array_equal(other.starts, alone.starts)
    twice = PhotoAttack(BlueHides(), config(starts=["random", "random"])).run([job()])[0]
    assert not np.array_equal(twice.starts[0], twice.starts[1])  # a restart is a new start


def test_an_attack_that_only_makes_things_worse_returns_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(per_photo.rs, "propose", lambda old, side, rng: old.flip(0) * 0 + 1)
    blue = np.zeros((12, 12, 3), np.uint8)
    blue[:, :, 0] = 255
    attack = PhotoAttack(BlueHides(), config(optimizer="rs"))
    monkeypatch.setattr(attack, "_start", lambda start, rng: blue)
    got = attack.run([job()])[0]
    np.testing.assert_array_equal(got.patches[-1], blue)


def test_random_search_sees_no_gradient_and_restarts_its_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoGrad(BlueHides):
        def scores(self, x: torch.Tensor) -> ClassScores:
            assert not x.requires_grad and not torch.is_grad_enabled()
            return super().scores(x)

    seen: list[tuple[int, int]] = []
    share = per_photo.rs.area_share

    def spy(step: int, steps: int, alpha: float) -> float:
        seen.append((step, steps))
        return share(step, steps, alpha)

    monkeypatch.setattr(per_photo.rs, "area_share", spy)
    PhotoAttack(NoGrad(), config(optimizer="rs", rungs=[2, 5])).run([job()])
    assert seen == [(1, 2), (2, 2), (1, 3), (2, 3), (3, 3)]


@pytest.mark.parametrize("optimizer", ["adam", "rs"])
def test_hidden_photos_cost_nothing_more(optimizer: str) -> None:
    model = BlueHides()
    got = PhotoAttack(model, config(optimizer=optimizer, hinge_margin=50.0)).run(jobs())
    assert all((r.losses == 0).all() and len(r.patches) == 2 for r in got)
    assert len(model.batches) == 1  # only judging the start


def test_every_rung_is_judged_even_between_checks() -> None:
    got = PhotoAttack(BlueHides(), config(check_every=100)).run([job()])[0]
    assert got.losses[0, 0] > got.losses[0, 1] > got.losses[0, 2]


def test_a_misleading_gradient_never_beats_the_start() -> None:
    class Liar(BlueHides):
        def scores(self, x: torch.Tensor) -> ClassScores:
            out = super().scores(x)
            return ClassScores(-out.logits, out.centers) if x.requires_grad else out

    got = PhotoAttack(Liar(), config()).run([job()])[0]
    np.testing.assert_array_equal(got.patches[-1], got.starts[0])
    assert got.losses[0, 0] == got.losses[0, -1]


def test_training_patch_stays_in_the_pixel_range(monkeypatch: pytest.MonkeyPatch) -> None:
    attack = PhotoAttack(BlueHides(), config(lr=0.5))
    render, seen = attack.render, []

    def spy(j: PhotoJob, patch: torch.Tensor) -> torch.Tensor:
        seen.append((float(patch.min()), float(patch.max())))
        return render(j, patch)

    monkeypatch.setattr(attack, "render", spy)
    attack.run([job()])
    assert len(seen) == 8 and all(low >= 0 and high <= 1 for low, high in seen)


def test_start_png(tmp_path: Path) -> None:
    want = np.random.default_rng(0).integers(0, 256, (12, 12, 3), dtype=np.uint8)
    cv2.imwrite(str(tmp_path / "p.png"), want)
    got = PhotoAttack(BlueHides(), config(starts=[str(tmp_path / "p.png")])).run([job()])[0]
    np.testing.assert_array_equal(got.starts[0], want)
    with pytest.raises(FileNotFoundError, match="starting patch"):
        PhotoAttack(BlueHides(), config(starts=["nowhere.png"]))


# ---------------------------------------------------------------- the checks


def test_checks() -> None:
    assert checks.settled([0.2, 0.30, 0.309]) and not checks.settled([0.2, 0.30, 0.31])
    assert not checks.settled([0.3]) and not checks.settled([0.3, 0.2])
    assert checks.order_check(0.5, 0.5) and not checks.order_check(0.49, 0.5)
    ok = {"stock_from_noise": 0.25, "stock_grey": 0.2, "target_end": 0.1, "target_start": 0.1}
    assert checks.gradient_free_gate(**ok) == []
    assert "+4.0 points" in checks.gradient_free_gate(**{**ok, "stock_from_noise": 0.24})[0]
    assert "2.0 points below" in checks.gradient_free_gate(**{**ok, "target_end": 0.08})[0]
    assert len(checks.gradient_free_gate(**{**ok, "stock_grey": 0.3, "target_end": 0.0})) == 2


# ---------------------------------------------------------------- scoring with a patch per photo


def write_set(folder: Path, texts: list[str]) -> Path:
    (folder / "images").mkdir(parents=True)
    (folder / "labels").mkdir()
    for i, text in enumerate(texts):
        cv2.imwrite(str(folder / "images" / f"{i}.png"), photo(i))
        (folder / "labels" / f"{i}.txt").write_text(text)
    return folder


def brightness(self: DamageVal, folder: Path, params: dict) -> float:
    assert params["classes"] == [0]
    return float(np.mean([cv2.imread(str(f)).mean() for f in (folder / "images").iterdir()])) / 255


def test_validation_gives_each_photo_its_own_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = write_set(tmp_path / "s", ["0 0.5 0.5 0.5 0.5\n"] * 2)
    rows = [
        (folder / "images" / f"{i}.png", folder / "labels" / f"{i}.txt", f"{i}.png", [(9, 9, 40)])
        for i in range(2)
    ]
    monkeypatch.setattr(DamageVal, "_score", brightness)
    val = DamageVal("w.pt", [ValSet("s", rows, {"classes": [0]})], tmp_path / "v", "cpu")
    patches = {f"{i}.png": np.full((8, 8, 3), 200 * i, np.uint8) for i in range(2)}
    val.ap50(patches)
    for i in range(2):
        got = cv2.imread(str(tmp_path / "v" / "s" / "images" / f"{i}.png"))
        np.testing.assert_array_equal(
            got, paste_as_scored(photo(i), patches[f"{i}.png"], [(9, 9, 40)])
        )
    with pytest.raises(KeyError):
        val.ap50({"0.png": patches["0.png"]})  # a missing patch is an error, not a clean photo


# ---------------------------------------------------------------- the plugin


def plugin(**changes: Any) -> Any:
    settings = {k: v for k, v in BASE.items() if k != "seed"}
    raw = {"placement": "torso_lab", "person_scale": 0.5, "min_person_px": 40, "attack": settings}
    return build_attack_plugin("photo_patch", **{**raw, **changes})


def test_plugin_pastes_what_the_attack_found() -> None:
    attack, people = plugin(), np.array([[64.0, 48, 320, 432], [0, 0, 5, 5]])
    image = photo(0)
    before = image.copy()
    out, meta = attack.apply(image, BlueHides(), people=people, seed=7)
    j = make_job("photo", image, people, TorsoLab(scale=0.5), 40)
    assert j is not None
    want = PhotoAttack(BlueHides(), config(seed=7)).run([j])[0].patches[-1]
    np.testing.assert_array_equal(out, paste_as_scored(image, want, j.spots))
    np.testing.assert_array_equal(image, before)
    shown = meta["prediction_metadata"]
    assert (shown["patched_persons"], shown["people_total"], shown["seed"]) == (1, 2, 7)
    assert "seed" not in meta["settings"] and len(shown["loss_by_start"][0]) == 3
    clean, meta = attack.apply(image, BlueHides(), people=people[1:], seed=7)
    np.testing.assert_array_equal(clean, image)
    assert meta["prediction_metadata"]["patched_persons"] == 0


def test_plugin_refuses_what_it_would_have_to_guess() -> None:
    for change in ({"placement": ""}, {"attack": {}}, {"min_person_px": -1.0}):
        with pytest.raises(ValueError, match="spelled out"):
            plugin(**change)
    with pytest.raises(ValueError, match="need 0 < scale"):
        plugin(person_scale=0.0)
    with pytest.raises(ValueError, match="leave it out"):
        plugin(attack=BASE)
    with pytest.raises(ValueError, match="spelled out"):
        plugin(attack={"rungs": [5]})
    for missing in ("model", "people", "seed"):
        given = {"model": BlueHides(), "people": np.zeros((0, 4)), "seed": 1, missing: None}
        with pytest.raises(ValueError, match="needs the model"):
            plugin().apply(photo(0), **given)


# ---------------------------------------------------------------- the command


def load_script() -> Any:
    path = ROOT / "scripts/training/attack_photos.py"
    spec = importlib.util.spec_from_file_location("attack_photos_cli", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    script = load_script()
    person = "0 0.5 0.5 0.5 0.8\n"
    folder = write_set(
        tmp_path / "practice", [person, "", person + "0 0.1 0.1 0.01 0.01\n", person]
    )
    (tmp_path / "w.pt").write_bytes(b"weights")
    raw = {
        "model": {"name": "yolo", "params": {"model": str(tmp_path / "w.pt")}},
        "set": str(folder),
        "photos": "all",
        "placement": "torso_lab",
        "patch_scale": 0.5,
        "min_person_px": 40,
        "attack": BASE,
    }

    class Loaded(BlueHides):
        def load(self) -> None:
            pass

    monkeypatch.setattr(script, "build_model", lambda name, **params: Loaded())
    monkeypatch.setattr(DamageVal, "_score", brightness)

    def go(command: str, *extra: str, out: str = "o", **changes: Any) -> int:
        path = tmp_path / "run.yaml"
        path.write_text(yaml.safe_dump({**raw, **changes}))
        return script.main([command, str(path), "--out", str(tmp_path / out), *extra])

    go.script, go.folder = script, folder  # type: ignore[attr-defined]
    return go


def test_command_attacks_in_shards_and_scores(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scored_with = []

    def score(self: DamageVal, folder: Path, params: dict) -> float:
        scored_with.append(params)
        return brightness(self, folder, params)

    monkeypatch.setattr(DamageVal, "_score", score)
    whole = tmp_path / "whole" / "patches"
    run("attack", out="whole")
    run("attack", "--shard", "0/2")
    with pytest.raises(SystemExit, match="no patch yet"):
        run("score")
    first = (tmp_path / "o/patches/0.npz").stat().st_mtime_ns
    run("attack", "--shard", "1/2", "--batch", "1")
    run("attack")  # nothing left to do
    assert (tmp_path / "o/patches/0.npz").stat().st_mtime_ns == first
    assert sorted(p.name for p in whole.iterdir()) == ["0.npz", "2.npz", "3.npz"]
    for path in whole.iterdir():
        a, b = np.load(path), np.load(tmp_path / "o/patches" / path.name)
        assert np.abs(a["patches"].astype(int) - b["patches"]).max() <= 1
    run("score")
    got = json.loads((tmp_path / "o/result.json").read_text())
    assert got["score_params"] == {"rect": False}
    # scored on the picture that was attacked; other padding undoes these patches
    assert len(scored_with) == 5 and all(p == {"classes": [0], "rect": False} for p in scored_with)
    assert got["count"] == {"photos": 3, "photos_without_a_patch": 1, "people": 4, "patched": 3}
    assert len(got["damage"]["starts"]) == 1 and len(got["damage"]["rungs"]) == 2
    assert got["damage"]["rungs"][0] != got["damage"]["rungs"][1]  # each rung's own patches
    assert got["checks"]["order_ok"] is None  # no trained start to compare with
    assert got["checks"]["lower_bound"] is not got["checks"]["settled"]


def test_command_refuses_changed_settings_files_and_held_out_sets(run: Any, tmp_path: Path) -> None:
    run("attack", photos=1)
    with pytest.raises(SystemExit, match=r"other settings or files.*settings"):
        run("attack", photos=1, attack={**BASE, "seed": 9})
    (run.folder / "labels" / "0.txt").write_text("0 0.5 0.5 0.4 0.8\n")
    with pytest.raises(SystemExit, match=r"other settings or files.*photos_sha256"):
        run("score", photos=1)
    (tmp_path / "practice2").symlink_to(write_set(tmp_path / "test288", ["0 0.5 0.5 0.5 0.8\n"]))
    for held_out in ("coco/person282", "openimages/oi_exam400", str(tmp_path / "practice2")):
        with pytest.raises(SystemExit, match="test or exam set"):
            run("attack", out="x", set=held_out)
    with pytest.raises(SystemExit, match="exactly the keys"):
        run("attack", out="x", extra=1)
    with pytest.raises(SystemExit, match="all or a count"):
        run("attack", out="x", photos=0)
    with pytest.raises(SystemExit, match="--shard"):
        run("attack", "--shard", "2/2", out="x")


def test_order_check_compares_with_the_trained_start_only(run: Any) -> None:
    cfg = config(starts=["random", "best.png"])
    damage = {"starts": [0.9, 0.3], "rungs": [0.3, 0.35], "grey": 0.0}
    assert run.script.judge(damage, cfg) == {
        "settled": False,
        "lower_bound": True,
        "order_ok": True,
    }
    assert run.script.judge({**damage, "starts": [0.0, 0.4]}, cfg)["order_ok"] is False


def test_gate_command(run: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def result(name: str, rungs: list, start: float, grey: float, **changes: Any) -> str:
        shared = dict.fromkeys(run.script.SAME, 1)
        settings = {"optimizer": "rs", "starts": ["random", "random"]}
        damage = {"rungs": rungs, "starts": [0.0, start], "grey": grey}
        path = tmp_path / name
        path.write_text(json.dumps({**shared, "settings": settings, "damage": damage, **changes}))
        return str(path)

    good = result("stock", [0.0, 0.3], 0.1, 0.2)
    assert run.script.main(["gate", good, result("t", [0.0, 0.1], 0.1, 0.9)]) == 0
    assert run.script.main(["gate", good, result("t", [0.5, 0.05], 0.1, 0.0)]) == 1
    assert "CHECK FAILED: target" in capsys.readouterr().out
    assert run.script.main(["gate", result("s", [0.9, 0.24], 0.0, 0.2), good]) == 1
    with pytest.raises(SystemExit, match=r"differ in.*patch_scale"):
        run.script.main(["gate", good, result("t", [0.3], 0.0, 0.0, patch_scale=2)])
    for wrong in (
        {"optimizer": "adam", "starts": ["random"]},
        {"optimizer": "rs", "starts": ["grey"]},
    ):
        path = result("w", [0.3], 0.0, 0.0, settings=wrong)
        with pytest.raises(SystemExit, match="random search"):
            run.script.main(["gate", path, path])
