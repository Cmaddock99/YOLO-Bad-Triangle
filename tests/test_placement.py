"""lab.placement: the rules, the label reader, and the pretrained_patch attack using them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from lab.fortify.patches import torso_squares
from lab.placement import (
    AnywhereOnPerson,
    TorsoLab,
    TorsoTrainer,
    build_placement,
    label_file,
    list_placements,
    read_people,
    tall_enough,
)
from lab.plugins.extra.attacks.pretrained_patch_adapter import PretrainedPatchAttackAdapter
from lab.runners.run_experiment import UnifiedExperimentRunner

PEOPLE = np.array(
    [[100.0, 50.0, 220.0, 450.0], [300.0, 100.0, 340.0, 220.0], [5.0, 5.0, 30.0, 35.0]]
)


def random_boxes(rng: np.random.Generator, n: int, h: int, w: int) -> np.ndarray:
    x, y = np.sort(rng.uniform(0, w, (n, 2))), np.sort(rng.uniform(0, h, (n, 2)))
    return np.stack([x[:, 0], y[:, 0], x[:, 1], y[:, 1]], 1)


# ---------------------------------------------------------------- rules


def test_registry() -> None:
    assert list_placements() == ["anywhere_on_person", "torso_lab", "torso_trainer"]
    with pytest.raises(ValueError, match="unknown placement"):
        build_placement("nope", scale=0.25)


@pytest.mark.parametrize("scale", [0.0, 1.5])
@pytest.mark.parametrize("name", ["anywhere_on_person", "torso_lab", "torso_trainer"])
def test_bad_scale_is_refused(name: str, scale: float) -> None:
    with pytest.raises(ValueError, match="scale"):
        build_placement(name, scale=scale)


def test_torso_lab_is_the_scoring_rule() -> None:
    rng = np.random.default_rng(0)
    for _ in range(50):
        h, w = (int(v) for v in rng.integers(60, 900, 2))
        boxes = random_boxes(rng, int(rng.integers(0, 6)), h, w)
        got = TorsoLab(scale=0.35).squares(boxes, h, w)
        assert [s.spot() for s in got] == torso_squares(boxes, h, w, 0.35, 16)
        for s in got:
            assert s.person is not None
            assert TorsoLab(scale=0.35).squares(boxes[[s.person]], h, w)[0].spot() == s.spot()


def test_torso_lab_by_hand() -> None:
    got = TorsoLab(scale=0.25).squares(PEOPLE, 480, 400)
    # person 0: 400 tall -> side 100, centre (160, 190); person 1: 120 -> 30, (320, 142);
    # person 2: 30 -> 8, raised to 16, centre (17, 15); smallest box first
    assert [(s.person, *s.spot()) for s in got] == [
        (2, 7, 9, 16),
        (1, 127, 305, 30),
        (0, 140, 110, 100),
    ]


def test_torso_trainer_by_hand() -> None:
    people = np.array([[100.0, 50.0, 221.0, 450.0], [300.0, 100.0, 340.0, 139.0]])
    got = TorsoTrainer(scale=0.25, min_person_px=40).squares(people, 480, 400)
    assert [(s.person, *s.spot()) for s in got] == [(0, 140, 110, 100)]  # 39 px is skipped
    got = TorsoTrainer(scale=0.25).squares(people, 480, 400)
    # the 39 px person: side round(9.75) = 10, centre (320, 113.65) -> top 109; label order
    assert [(s.person, *s.spot()) for s in got] == [(0, 140, 110, 100), (1, 109, 315, 10)]


def test_torso_trainer_keeps_people_exactly_at_the_limit() -> None:
    people = np.array([[0.0, 0.0, 50.0, 40.0], [0.0, 0.0, 50.0, 40.5], [0.0, 0.0, 50.0, 39.9]])
    got = TorsoTrainer(scale=0.25, min_person_px=40).squares(people, 480, 400)
    assert [s.person for s in got] == [0, 1]


def test_torso_trainer_random_draws_come_in_the_trainers_order() -> None:
    rng = np.random.default_rng(3)
    size, moves = rng.uniform(-0.15, 0.15), rng.uniform(-0.05, 0.05, 2)
    side = round(0.25 * (1 + size) * 400)
    cx, cy = 160 + moves[0] * 400, 190 + moves[1] * 400
    rule = TorsoTrainer(scale=0.25, scale_jitter=0.15, pos_jitter=0.05)
    got = rule.squares(PEOPLE[:1], 640, 640, np.random.default_rng(3))[0]
    assert got.spot() == (round(cy - side / 2), round(cx - side / 2), side)
    with pytest.raises(ValueError, match="needs an rng"):
        rule.squares(PEOPLE, 640, 640)


def test_anywhere_stays_on_the_person_and_repeats() -> None:
    rule = AnywhereOnPerson(scale=0.25, count=20)
    got = rule.squares(PEOPLE[:2], 480, 400, np.random.default_rng(1))
    assert [s.person for s in got] == [1] * 20 + [0] * 20
    for s in got:
        assert s.person is not None
        x1, y1, x2, y2 = PEOPLE[s.person]
        assert x1 <= s.left and s.left + s.side <= x2 and y1 <= s.top and s.top + s.side <= y2
    assert len({s.spot() for s in got}) > 20
    assert got == rule.squares(PEOPLE[:2], 480, 400, np.random.default_rng(1))
    with pytest.raises(ValueError, match="needs an rng"):
        rule.squares(PEOPLE, 480, 400)
    with pytest.raises(ValueError, match="count"):
        AnywhereOnPerson(scale=0.25, count=0)


def test_anywhere_wider_than_the_box_is_centred() -> None:
    thin = np.array([[200.0, 0.0, 210.0, 400.0]])
    got = AnywhereOnPerson(scale=0.25).squares(thin, 480, 400, np.random.default_rng(0))[0]
    assert (got.side, got.left) == (100, 155)


@pytest.mark.parametrize("name", ["anywhere_on_person", "torso_lab", "torso_trainer"])
def test_squares_stay_inside_the_photo(name: str) -> None:
    rng = np.random.default_rng(5)
    for _ in range(100):
        h, w = (int(v) for v in rng.integers(20, 500, 2))
        boxes = random_boxes(rng, 4, h, w) + rng.uniform(-40, 40, (4, 1))
        for s in build_placement(name, scale=1.0).squares(boxes, h, w, rng):
            assert 0 <= s.top <= h - s.side and 0 <= s.left <= w - s.side and s.side >= 1


# ---------------------------------------------------------------- people


def test_label_file_and_reader(tmp_path: Path) -> None:
    assert label_file(Path("a/images/x.1.jpg")) == Path("a/labels/x.1.txt")
    path = tmp_path / "x.txt"
    path.write_text("0 0.5 0.5 0.2 0.4\n2 0.5 0.5 1 1\n\n0 0.1 0.25 0.2 0.5\n")
    np.testing.assert_allclose(read_people(path, 100, 200), [[80, 30, 120, 70], [0, 0, 40, 50]])
    np.testing.assert_allclose(read_people(path, 100, 200, class_id=2), [[0, 0, 200, 100]])
    path.write_text("")
    assert read_people(path, 100, 200).shape == (0, 4)
    path.write_text("0 0.5 0.5 0.2\n")
    with pytest.raises(ValueError, match=r"x\.txt:1"):
        read_people(path, 100, 200)
    with pytest.raises(FileNotFoundError, match="no label file"):
        read_people(tmp_path / "missing.txt", 100, 200)


def test_tall_enough_counts_height_after_the_resize() -> None:
    boxes = np.array([[0.0, 0.0, 10.0, 80.0], [0.0, 0.0, 10.0, 79.9]])
    assert tall_enough(boxes, 1280, 500, 40).tolist() == [True, False]  # shrunk by 2
    assert tall_enough(boxes, 500, 1280, 40).tolist() == [True, False]
    assert tall_enough(boxes, 320, 200, 160).tolist() == [True, False]  # enlarged by 2
    assert tall_enough(np.zeros((0, 4)), 320, 200, 40).shape == (0,)


# ---------------------------------------------------------------- the attack


@pytest.fixture
def patch_png(tmp_path: Path) -> str:
    path = tmp_path / "patch.png"
    cv2.imwrite(str(path), np.random.default_rng(0).integers(0, 256, (50, 50, 3), dtype=np.uint8))
    return str(path)


def detector(boxes: np.ndarray) -> SimpleNamespace:
    result = SimpleNamespace(boxes=SimpleNamespace(xyxy=boxes, cls=np.zeros(len(boxes))))
    return SimpleNamespace(_model=SimpleNamespace(predict=lambda **_: [result]))


def photo(h: int = 480, w: int = 400) -> np.ndarray:
    return np.random.default_rng(1).integers(0, 256, (h, w, 3), dtype=np.uint8)


def test_plugin_repeats_the_old_mode_exactly(patch_png: str) -> None:
    old = PretrainedPatchAttackAdapter(
        artifact_path=patch_png, placement_mode="all_persons_torso", person_scale=0.25
    )
    new = PretrainedPatchAttackAdapter(
        artifact_path=patch_png, placement="torso_lab", person_scale=0.25, min_person_px=0
    )
    a, meta_a = old.apply(photo(), detector(PEOPLE))
    b, meta_b = new.apply(photo(), detector(PEOPLE))
    np.testing.assert_array_equal(a, b)
    old_spots = meta_a["prediction_metadata"]["placements"]
    new_spots = meta_b["prediction_metadata"]["placements"]
    assert [p.pop("person") for p in new_spots] == [2, 1, 0]
    assert new_spots == old_spots


def test_labels_patch_only_tall_enough_people(patch_png: str) -> None:
    attack = PretrainedPatchAttackAdapter(
        artifact_path=patch_png,
        placement="torso_lab",
        person_scale=0.25,
        person_source="labels",
        min_person_px=40,
    )
    assert attack.needs_people
    people = PEOPLE[[2, 0, 1]]  # the first is 30 px tall, 40 px once a 480 photo is resized to 640
    out, meta = attack.apply(photo(), None, people=people)
    info = meta["prediction_metadata"]
    assert [p["person"] for p in info["placements"]] == [0, 2, 1]
    out, meta = attack.apply(photo(640, 400), None, people=people)
    info = meta["prediction_metadata"]
    assert [p["person"] for p in info["placements"]] == [2, 1]
    assert (info["people_total"], info["patched_persons"], info["fallback_used"]) == (3, 2, False)
    changed = (out != photo(640, 400)).any(axis=2)
    assert changed[140:240, 110:210].mean() > 0.9 and not changed[:60].any()


def test_nobody_to_patch_leaves_the_photo_clean(patch_png: str) -> None:
    attack = PretrainedPatchAttackAdapter(
        artifact_path=patch_png,
        placement="torso_lab",
        person_scale=0.25,
        person_source="labels",
        min_person_px=40,
    )
    for people in (np.zeros((0, 4)), np.array([[0.0, 0.0, 5.0, 10.0]])):
        out, meta = attack.apply(photo(), None, people=people)
        np.testing.assert_array_equal(out, photo())
        info = meta["prediction_metadata"]
        assert info["placements"] == [] and not info["fallback_used"]
        assert (info["people_total"], info["patched_persons"]) == (len(people), 0)
    with pytest.raises(ValueError, match="were not passed in"):
        attack.apply(photo(), None)


def test_smallest_patch_setting_reaches_the_placement(patch_png: str) -> None:
    attack = PretrainedPatchAttackAdapter(
        artifact_path=patch_png,
        placement="torso_lab",
        person_scale=0.25,
        min_person_px=0,
        min_patch_px=33,
    )
    _, meta = attack.apply(photo(), detector(PEOPLE))
    sizes = [p["size"][0] for p in meta["prediction_metadata"]["placements"]]
    assert sizes == [33, 33, 100]


def test_random_placement_follows_the_seed(patch_png: str) -> None:
    attack = PretrainedPatchAttackAdapter(
        artifact_path=patch_png,
        placement="anywhere_on_person",
        placement_params={"count": 2},
        person_scale=0.25,
        min_person_px=0,
    )
    a, meta = attack.apply(photo(), detector(PEOPLE), seed=1)
    assert meta["prediction_metadata"]["patched_persons"] == 3
    assert len(meta["prediction_metadata"]["placements"]) == 6
    np.testing.assert_array_equal(a, attack.apply(photo(), detector(PEOPLE), seed=1)[0])
    assert (a != attack.apply(photo(), detector(PEOPLE), seed=2)[0]).any()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"placement": "torso_lab", "person_scale": 0.25}, "spelled out"),
        ({"placement": "torso_lab", "min_person_px": 40}, "spelled out"),
        ({"person_source": "labels"}, "need a placement"),
        ({"min_person_px": 40}, "need a placement"),
        ({"placement_params": {"count": 2}}, "need a placement"),
        ({"person_source": "guess"}, "detector or labels"),
        (
            {
                "placement": "torso_lab",
                "person_scale": 0.25,
                "min_person_px": 40,
                "placement_mode": "all_persons_torso",
            },
            "not both",
        ),
        (
            {
                "placement": "torso_lab",
                "person_scale": 0.25,
                "min_person_px": 40,
                "placement_params": {"scale": 0.35},
            },
            "person_scale",
        ),
    ],
)
def test_unclear_settings_are_refused(patch_png: str, extra: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        PretrainedPatchAttackAdapter(artifact_path=patch_png, **extra)


def test_runner_reads_the_labels_and_counts_people(patch_png: str, tmp_path: Path) -> None:
    images = tmp_path / "set" / "images"
    labels = tmp_path / "set" / "labels"
    images.mkdir(parents=True)
    labels.mkdir()
    for name, text in (("a", "0 0.4 0.5 0.3 0.8\n0 0.8 0.3 0.05 0.05\n"), ("b", ""), ("c", "")):
        cv2.imwrite(str(images / f"{name}.png"), photo())
        (labels / f"{name}.txt").write_text(text)
    runner = UnifiedExperimentRunner(config={"runner": {"lossless_images": True}})
    attack = PretrainedPatchAttackAdapter(
        artifact_path=patch_png,
        placement="torso_lab",
        person_scale=0.25,
        person_source="labels",
        min_person_px=40,
    )

    def prepare(folder: str) -> tuple:
        return runner._prepare_images(
            run_dir=tmp_path / folder,
            model=None,
            attack=attack,
            defense=SimpleNamespace(preprocess=lambda image, **_: (image, {})),
            images=sorted(images.iterdir()),
            seed=0,
            attack_name="pretrained_patch",
        )

    paths, _, _, meta, per_photo, _ = prepare("run")
    assert (meta["people_total"], meta["people_patched"], meta["images_without_patch"]) == (2, 1, 2)
    assert (meta["images_with_person_detection"], meta["images_with_center_fallback"]) == (1, 0)
    assert "images_with_patch_downscale" not in meta
    want, _ = attack.apply(photo(), None, people=read_people(labels / "a.txt", 480, 400))
    np.testing.assert_array_equal(cv2.imread(str(paths[0])), want)
    np.testing.assert_array_equal(cv2.imread(str(paths[1])), photo())
    assert len(per_photo["a.png"]["placements"]) == 1
    (labels / "b.txt").unlink()
    with pytest.raises(FileNotFoundError, match="no label file"):
        prepare("run2")
