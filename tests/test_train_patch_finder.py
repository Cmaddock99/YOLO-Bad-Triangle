"""Tests for scripts/training/train_patch_finder.py (synthesis, loss, evaluation, selection, run)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
import torch

ROOT = Path(__file__).resolve().parents[1]
BAR = {"inria/val100": 0.70, "coco/person_val150": 0.50}
POST = {"min_area_px": 16, "max_area_frac": 0.25, "complete": "bbox", "close_px": 2}


def load():
    spec = importlib.util.spec_from_file_location(
        "train_patch_finder", ROOT / "scripts" / "training" / "train_patch_finder.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["train_patch_finder"] = mod
    spec.loader.exec_module(mod)
    return mod


def photo(h: int = 120, w: int = 160, seed: int = 0) -> np.ndarray:
    return np.random.default_rng(seed).integers(60, 200, (h, w, 3), dtype=np.uint8)


class _FixedMapNet(torch.nn.Module):
    """Patch probability high inside one box (top, left, bottom, right), low elsewhere."""

    def __init__(self, box: tuple[int, int, int, int]) -> None:
        super().__init__()
        self.box = box
        self.dummy = torch.nn.Parameter(torch.zeros(1))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = torch.full((x.shape[0], 1, x.shape[-2], x.shape[-1]), -10.0)
        top, left, bottom, right = self.box
        out[..., top:bottom, left:right] = 10.0
        return out + 0 * self.dummy


class _RedNet(torch.nn.Module):
    """Differentiable stand-in finder: logit = 20 x (red - 0.5), so pure red is marked. Records the
    train/eval mode of every forward pass."""

    def __init__(self) -> None:
        super().__init__()
        self.conv = torch.nn.Conv2d(3, 1, 1)
        with torch.no_grad():
            self.conv.weight.zero_()
            self.conv.weight[0, 0] = 20.0
            self.conv.bias.fill_(-10.0)
        self.modes: list[bool] = []

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        self.modes.append(self.training)
        return self.conv(x)


class _HaloNet(torch.nn.Module):
    """A finder whose marks spill around red: logit = 5 x 5 conv on red (centre 20, the other 24
    taps 1, bias -5). A half-red patch is marked with certainty, and the pixels around it get
    marked once the patch turns redder: v1's whole-image BCE attack failure in miniature."""

    def __init__(self) -> None:
        super().__init__()
        self.conv = torch.nn.Conv2d(3, 1, 5, padding=2)
        with torch.no_grad():
            self.conv.weight.zero_()
            self.conv.weight[0, 0] = 1.0
            self.conv.weight[0, 0, 2, 2] = 20.0
            self.conv.bias.fill_(-5.0)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.conv(x)


def halo_batch() -> tuple[torch.Tensor, torch.Tensor]:
    """One black 24 x 24 image with a half-red 8 x 8 patch (target = its pixels)."""
    x = torch.zeros(1, 3, 24, 24)
    target = torch.zeros(1, 1, 24, 24)
    x[0, 0, 8:16, 8:16] = 0.5
    target[0, :, 8:16, 8:16] = 1.0
    return x, target


def red_square_batch() -> tuple[torch.Tensor, torch.Tensor]:
    """Two dark 16 x 16 images; the first carries a pure red 6 x 6 patch (target = its pixels)."""
    x = torch.full((2, 3, 16, 16), 0.2)
    target = torch.zeros(2, 1, 16, 16)
    x[0, :, 4:10, 4:10] = torch.tensor([1.0, 0.0, 0.0])[:, None, None]
    target[0, :, 4:10, 4:10] = 1.0
    return x, target


def write_pack(root: Path) -> Path:
    entries = []
    for variant, placements in [
        ("clean", []),
        ("r3_20k", [{"top": 10, "left": 10, "size": [20, 20]}]),
    ]:
        rel = f"images/set_a/{variant}/a.png"
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(root / rel), np.zeros((60, 80, 3), np.uint8))
        entries.append(
            {
                "set": "set/a",
                "image": "a.png",
                "variant": variant,
                "file": rel,
                "placements": placements,
            }
        )
    (root / "index.json").write_text(
        json.dumps({"entries": entries, "settings": {}, "versions": {}})
    )
    return root


def write_red_pack(root: Path) -> Path:
    """Pack with one clean image and two r3_20k images carrying a pure red 20 x 20 patch."""
    clean = "images/set_a/clean/a.png"
    (root / clean).parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(root / clean), np.zeros((60, 80, 3), np.uint8))
    entries = [
        {"set": "set/a", "image": "a.png", "variant": "clean", "file": clean, "placements": []}
    ]
    for name in ("a.png", "b.png"):
        rel = f"images/set_a/r3_20k/{name}"
        image = np.zeros((60, 80, 3), np.uint8)
        image[10:30, 10:30] = (0, 0, 255)  # BGR red
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(root / rel), image)
        placement = {"top": 10, "left": 10, "size": [20, 20]}
        entries.append(
            {
                "set": "set/a",
                "image": name,
                "variant": "r3_20k",
                "file": rel,
                "placements": [placement],
            }
        )
    (root / "index.json").write_text(
        json.dumps({"entries": entries, "settings": {}, "versions": {}})
    )
    return root


def write_halo_pack(root: Path, patches_per_image: list[int]) -> Path:
    """Pack: one clean black image, then one r3_20k image per item of patches_per_image: a black
    48 x 48 image carrying that many half-red 8 x 8 patches, 12 px apart."""
    clean = "images/set_a/clean/c.png"
    (root / clean).parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(root / clean), np.zeros((48, 48, 3), np.uint8))
    entries = [
        {"set": "set/a", "image": "c.png", "variant": "clean", "file": clean, "placements": []}
    ]
    for i, count in enumerate(patches_per_image):
        image = np.zeros((48, 48, 3), np.uint8)
        placements = []
        for k in range(count):
            top, left = 6 + 20 * (k // 2), 6 + 20 * (k % 2)
            image[top : top + 8, left : left + 8] = (0, 0, 128)  # BGR half red
            placements.append({"top": top, "left": left, "size": [8, 8]})
        rel = f"images/set_a/r3_20k/p{i}.png"
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(root / rel), image)
        entries.append(
            {
                "set": "set/a",
                "image": f"p{i}.png",
                "variant": "r3_20k",
                "file": rel,
                "placements": placements,
            }
        )
    (root / "index.json").write_text(
        json.dumps({"entries": entries, "settings": {}, "versions": {}})
    )
    return root


def fake_eval(step, f_inria, f_coco, a_inria, a_coco, adv=0.5, thr=0.5):
    def row(set_name, patch, found):
        return {"threshold": thr, "set": set_name, "patch": patch, "found": found}

    return {
        "step": step,
        "checkpoint": f"ckpt{step}.pth",
        "results": {
            "patched": [
                row("inria/val100", "r3_20k", f_inria),
                row("coco/person_val150", "r3_20k", f_coco),
                row("inria/val100", "advcloak_v2_unseen", adv),
                row("coco/person_val150", "advcloak_v2_unseen", adv),
            ],
            "clean": [
                {"threshold": thr, "set": "inria/val100", "marked_area": a_inria},
                {"threshold": thr, "set": "coco/person_val150", "marked_area": a_coco},
            ],
        },
    }


def test_read_person_boxes_keeps_people_only(tmp_path: Path) -> None:
    m = load()
    label = tmp_path / "a.txt"
    label.write_text("0 0.5 0.5 0.2 0.4\n2 0.1 0.1 0.1 0.1\n")
    np.testing.assert_allclose(m.read_person_boxes(label, 200, 100), [[80, 30, 120, 70]])
    assert m.read_person_boxes(tmp_path / "missing.txt", 10, 10).shape == (0, 4)


def test_paste_clips_at_border_and_marks_target() -> None:
    m = load()
    image = np.zeros((20, 20, 3), np.uint8)
    target = np.zeros((20, 20), np.float32)
    patch = np.full((8, 8, 3), 200, np.uint8)
    pmask = np.full((8, 8), 255, np.uint8)
    assert m.paste(image, target, patch, pmask, top=-4, left=16)
    assert target.sum() == 16
    assert (image[target > 0] == 200).all() and (image[target == 0] == 0).all()
    assert not m.paste(image, target, patch, pmask, top=30, left=0)


def test_render_patch_sizes_and_rotation_mask() -> None:
    m = load()
    rng = np.random.default_rng(1)
    base = np.full((50, 50, 3), 128, np.uint8)
    plain_cfg = m.SynthConfig(p_color=0, p_blur=0, p_rotate=0)
    plain, plain_mask = m.render_patch(base, 12, 9, rng, plain_cfg)
    assert plain.shape == (9, 12, 3) and (plain_mask == 255).all()
    rot_cfg = m.SynthConfig(p_color=0, p_blur=0, p_rotate=1.0, max_rotate=30)
    patch, mask = m.render_patch(base, 20, 20, rng, rot_cfg)
    assert patch.shape[:2] == mask.shape
    assert 0 < (mask > 0).mean() <= 1.0


def test_synth_sample_clean_crop_has_empty_target() -> None:
    m = load()
    boxes = np.array([[40, 10, 100, 110]], np.float32)
    cfg = m.SynthConfig(crop=64, p_clean=1.0)
    img, tgt, n = m.synth_sample(photo(), boxes, [], np.random.default_rng(0), cfg)
    assert img.shape == (64, 64, 3) and tgt.shape == (64, 64)
    assert n == 0 and tgt.sum() == 0


def test_synth_sample_target_is_exactly_the_pasted_pixels() -> None:
    m = load()
    boxes = np.array([[40, 10, 100, 110]], np.float32)
    pool = [np.full((30, 30, 3), (0, 0, 255), np.uint8)]
    cfg = m.SynthConfig(
        crop=64,
        p_clean=0.0,
        noise_frac=0.0,
        p_anywhere=0.0,
        p_on_person=0.0,
        p_crop_on_target=1.0,
        p_color=0,
        p_blur=0,
        p_rotate=0,
        p_aspect=0,
        p_photo_jitter=0,
        rescale_min=1.0,
        rescale_max=1.0,
        scale_min=0.3,
        scale_max=0.3,
    )
    img, tgt, n = m.synth_sample(photo(), boxes, pool, np.random.default_rng(0), cfg)
    assert n == 1 and tgt.sum() > 0
    # photo values are 60-199, so pure red pixels can only come from the patch
    red = (img[..., 2] == 255) & (img[..., 1] == 0) & (img[..., 0] == 0)
    np.testing.assert_array_equal(red, tgt > 0)


def test_make_batch_shapes_and_rgb_order() -> None:
    m = load()
    bgr = np.zeros((120, 160, 3), np.uint8)
    bgr[:] = (10, 100, 200)
    data = [[(bgr, np.array([[40, 10, 100, 110]], np.float32))]]
    cfg = m.SynthConfig(crop=48, p_clean=1.0, p_photo_jitter=0)
    x, y = m.make_batch(data, [], np.random.default_rng(0), cfg, batch=3)
    assert x.shape == (3, 3, 48, 48) and y.shape == (3, 1, 48, 48)
    assert float(x[:, 0].mean()) == pytest.approx(200 / 255, abs=1e-3)  # channel 0 = red
    assert float(x[:, 2].mean()) == pytest.approx(10 / 255, abs=1e-3)


def test_finder_loss_rewards_the_right_mask_and_skips_dice_on_clean() -> None:
    m = load()
    target = torch.zeros(2, 1, 8, 8)
    target[0, :, 2:5, 2:5] = 1
    good = (target * 2 - 1) * 8
    loss_good, _, _ = m.finder_loss(good, target, 0.5)
    loss_bad, _, _ = m.finder_loss(-good, target, 0.5)
    assert float(loss_good) < 0.01 < float(loss_bad)
    _, _, dice_clean = m.finder_loss(torch.full((1, 1, 8, 8), -8.0), torch.zeros(1, 1, 8, 8), 0.5)
    assert dice_clean == 0.0


def test_lr_factor_warms_up_then_decays() -> None:
    m = load()
    assert m.lr_factor(0, 1000, 100) == pytest.approx(0.1)
    assert m.lr_factor(100, 1000, 100) == pytest.approx(1.0)
    assert m.lr_factor(1000, 1000, 100) == pytest.approx(0.02)


def test_evaluate_counts_found_patches_and_clean_false_alarms(tmp_path: Path) -> None:
    m = load()
    pack = write_pack(tmp_path)
    _, entries = m.load_pack(pack, ["clean", "r3_20k"])
    res = m.evaluate(_FixedMapNet((10, 10, 30, 30)), pack, entries, [0.5], POST, "cpu")
    assert res["patched"][0]["found"] == 1.0 and res["patched"][0]["patches"] == 1
    assert res["clean"][0]["any_marked"] == 1.0  # the same map fires on the clean copy
    assert res["clean"][0]["marked_area"] == pytest.approx(400 / 4800, abs=1e-4)
    with pytest.raises(ValueError, match="clean"):
        m.load_pack(pack, ["r3_20k"])


def test_selection_picks_the_best_passing_candidate() -> None:
    m = load()
    evals = [
        fake_eval(0, 0.71, 0.61, 0.018, 0.088),  # fails: COCO false alarms
        fake_eval(1000, 0.75, 0.55, 0.010, 0.015),  # passes
        fake_eval(2000, 0.80, 0.60, 0.012, 0.019, adv=0.7),  # passes, higher score
        fake_eval(3000, 0.90, 0.80, 0.010, 0.030),  # fails: COCO area
    ]
    sel = m.select_candidate(evals, BAR, "r3_20k", 0.02, ["r3_20k", "advcloak_v2_unseen"])
    assert sel["passed"] is True
    assert sel["best"]["step"] == 2000 and sel["n_passing"] == 2 and sel["n_candidates"] == 4


def test_selection_reports_failure_when_nothing_passes() -> None:
    m = load()
    evals = [fake_eval(0, 0.71, 0.61, 0.018, 0.088), fake_eval(1000, 0.60, 0.40, 0.01, 0.015)]
    sel = m.select_candidate(evals, BAR, "r3_20k", 0.02, ["r3_20k"])
    assert sel["passed"] is False and sel["best"]["step"] == 1000
    assert "NO candidate passed" in sel["reason"]


def test_attack_patches_hides_the_patch_and_changes_nothing_else() -> None:
    m = load()
    x, target = red_square_batch()
    x_adv, stats = m.attack_patches(_RedNet(), x, target, steps=10, step_size=0.1)
    outside = target.expand_as(x) == 0
    assert torch.equal(x_adv[outside], x[outside])
    assert float(x_adv.min()) >= 0.0 and float(x_adv.max()) <= 1.0
    scaled = x_adv.numpy() * 255.0
    np.testing.assert_allclose(scaled, np.round(scaled), atol=1e-3)  # on the uint8 grid
    assert stats == {"marked_before": 1.0, "marked_after": 0.0}


def test_attack_patches_runs_in_eval_mode_and_leaves_the_weights_alone() -> None:
    m = load()
    net = _RedNet().train()
    before = {k: v.clone() for k, v in net.state_dict().items()}
    x, target = red_square_batch()
    m.attack_patches(net, x, target, steps=3, step_size=0.05)
    assert net.modes and not any(net.modes)  # every forward pass of the attack ran in eval mode
    assert net.training  # restored afterwards
    assert all(p.requires_grad and p.grad is None for p in net.parameters())
    assert all(torch.equal(v, before[k]) for k, v in net.state_dict().items())


def test_attack_patches_does_nothing_without_steps_or_patch_pixels() -> None:
    m = load()
    x, target = red_square_batch()
    x_adv, stats = m.attack_patches(_RedNet(), x, torch.zeros_like(target), steps=5, step_size=0.1)
    assert torch.equal(x_adv, x) and stats == {}
    x_adv, stats = m.attack_patches(_RedNet(), x, target, steps=0, step_size=0.1)
    assert torch.equal(x_adv, x) and stats == {}


def test_hide_objective_hides_a_patch_that_the_bce_objective_only_spills_around() -> None:
    m = load()
    x, target = halo_batch()
    net = _HaloNet()
    _, bce = m.attack_patches(net, x, target, steps=10, step_size=0.1)
    assert bce["marked_after"] >= bce["marked_before"] == 1.0  # raised its loss around the patch
    x_adv, hide = m.attack_patches(
        net, x, target, steps=10, step_size=0.1, objective="hide", margin=1.0
    )
    assert hide == {"marked_before": 1.0, "marked_after": 0.0}
    outside = target.expand_as(x) == 0
    assert torch.equal(x_adv[outside], x[outside])


def test_attack_patches_rejects_an_unknown_objective() -> None:
    m = load()
    x, target = halo_batch()
    with pytest.raises(ValueError, match="objective"):
        m.attack_patches(_HaloNet(), x, target, steps=1, step_size=0.1, objective="spill")


def tiny_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[object, list[str], Path, torch.nn.Module]:
    """Two training photos, a one-patch pool, a two-image pack and a tiny conv net as the finder."""
    m = load()
    train = tmp_path / "train"
    (train / "images").mkdir(parents=True)
    (train / "labels").mkdir()
    for i in range(2):
        cv2.imwrite(str(train / "images" / f"p{i}.png"), photo(seed=i))
        (train / "labels" / f"p{i}.txt").write_text("0 0.5 0.5 0.4 0.8\n")
    pool = tmp_path / "pool"
    pool.mkdir()
    cv2.imwrite(str(pool / "a.png"), np.full((30, 30, 3), (0, 0, 255), np.uint8))
    pack = write_pack(tmp_path / "pack")
    init = tmp_path / "init.pth"
    init.write_bytes(b"weights")
    torch.manual_seed(0)
    tiny = torch.nn.Conv2d(3, 1, 3, padding=1)
    monkeypatch.setattr(m.patch_finder, "load_patch_finder", lambda *a, **k: tiny)
    out = tmp_path / "out"
    argv = [
        "--init",
        str(init),
        "--train-set",
        str(train),
        "--patches",
        str(pool),
        "--practice-pack",
        str(pack),
        "--out",
        str(out),
        "--batch",
        "2",
        "--crop",
        "32",
        "--eval-every",
        "1",
        "--thresholds",
        "0.5",
        "--samples",
        "2",
        "--log-every",
        "1",
        "--eval-variants",
        "clean",
        "r3_20k",
        "--bar-found",
        "set/a=0.5",
        "--rank-patches",
        "r3_20k",
        "--cpu",
    ]
    return m, argv, out, tiny


def test_evaluate_scores_a_white_box_attacked_copy_of_the_chosen_variant(tmp_path: Path) -> None:
    m = load()
    pack = write_red_pack(tmp_path)
    _, entries = m.load_pack(pack, ["clean", "r3_20k"])
    res = m.evaluate(
        _RedNet(),
        pack,
        entries,
        [0.5],
        POST,
        "cpu",
        adv_steps=12,
        adv_step_size=0.1,
        adv_variants=["r3_20k"],
        adv_per_set=1,
    )
    rows = {r["patch"]: r for r in res["patched"]}
    assert rows["r3_20k"]["found"] == 1.0 and rows["r3_20k"]["images"] == 2
    assert rows["r3_20k+pgd12"]["found"] == 0.0  # the per-image attack hides the red patch
    assert rows["r3_20k+pgd12"]["images"] == 1  # capped at adv_per_set per set
    assert res["clean"][0]["any_marked"] == 0.0
    plain = m.evaluate(_RedNet(), pack, entries, [0.5], POST, "cpu")
    assert {r["patch"] for r in plain["patched"]} == {"r3_20k"}  # off by default


def test_parse_args_needs_the_attacked_variant_among_the_evaluated_ones() -> None:
    m = load()
    base = ["--init", "i", "--train-set", "t", "--patches", "p", "--practice-pack", "k"]
    base += ["--out", "o", "--eval-variants", "clean", "r3_20k", "--adv-eval-steps", "5"]
    assert m.parse_args([*base, "--adv-eval-variants", "r3_20k"]).adv_eval_steps == 5
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-eval-variants", "grey"])


def test_attacked_copy_rows_can_rank_the_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    robust = ["--adv-eval-steps", "2", "--adv-eval-step-size", "0.05"]
    m.main([*argv, *robust, "--rank-patches", "r3_20k+pgd2", "--steps", "1"])
    first = json.loads((out / "eval_log.jsonl").read_text().splitlines()[0])
    assert "r3_20k+pgd2" in {r["patch"] for r in first["results"]["patched"]}
    selection = json.loads((out / "selection.json").read_text())
    assert selection["bar"]["rank_patches"] == ["r3_20k+pgd2"]
    assert "set/a|r3_20k+pgd2" in selection["best"]["found"]
    assert "found r3_20k+pgd2" in (out / "results.md").read_text()


def test_tiny_run_trains_selects_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, tiny = tiny_setup(tmp_path, monkeypatch)
    m.main([*argv, "--steps", "2"])
    steps = [json.loads(line)["step"] for line in (out / "eval_log.jsonl").read_text().splitlines()]
    assert steps == [0, 1, 2]
    selection = json.loads((out / "selection.json").read_text())
    assert selection["n_candidates"] == 3 and (out / "best.pth").is_file()
    assert torch.load(out / "best.pth", weights_only=True).keys() == tiny.state_dict().keys()
    assert (out / "samples.jpg").is_file() and (out / "results.md").is_file()
    assert json.loads((out / "run.json").read_text())["patch_pool"]["count"] == 1
    m.main([*argv, "--steps", "3"])  # resumes from last.pt (step 2) instead of starting over
    steps = [json.loads(line)["step"] for line in (out / "eval_log.jsonl").read_text().splitlines()]
    assert steps == [0, 1, 2, 3]


def test_self_adversarial_run_attacks_only_patched_crops_and_logs_the_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    calls = []
    real = m.attack_patches

    def spy(net, x, target, **kwargs):
        calls.append((float(target.flatten(1).amax(1).min()), kwargs["steps"], kwargs["step_size"]))
        return real(net, x, target, **kwargs)

    monkeypatch.setattr(m, "attack_patches", spy)
    adv = ["--adv-steps", "2", "--adv-step-size", "0.05", "--p-clean", "0"]
    m.main([*argv, *adv, "--p-crop-on-target", "1", "--steps", "2"])
    assert calls and all(c == (1.0, 2, 0.05) for c in calls)  # every attacked crop has a patch
    rows = [json.loads(line) for line in (out / "train_log.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and all("adv_marked_after" in r for r in rows)
    assert any(r["adv_crops"] for r in rows)
    args = json.loads((out / "run.json").read_text())["args"]
    assert (args["adv_steps"], args["adv_step_size"], args["adv_frac"]) == (2, 0.05, 1.0)


def test_parse_args_rejects_bad_self_adversarial_settings() -> None:
    m = load()
    base = ["--init", "i", "--train-set", "t", "--patches", "p", "--practice-pack", "k"]
    base += ["--out", "o"]
    args = m.parse_args([*base, "--adv-frac", "0.5", "--adv-steps", "3"])
    assert (args.adv_frac, args.adv_steps) == (0.5, 3)
    assert m.parse_args(base).adv_steps == 0  # off by default: the v1 behaviour
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-frac", "1.5"])
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-steps", "-1"])


def test_parse_args_takes_the_attack_objective_and_margin() -> None:
    m = load()
    base = ["--init", "i", "--train-set", "t", "--patches", "p", "--practice-pack", "k"]
    base += ["--out", "o"]
    defaults = m.parse_args(base)
    assert (defaults.adv_objective, defaults.adv_margin) == ("bce", 1.0)  # v1's attack
    args = m.parse_args([*base, "--adv-objective", "hide", "--adv-margin", "2"])
    assert (args.adv_objective, args.adv_margin) == ("hide", 2.0)
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-objective", "spill"])
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-margin", "-1"])


def test_self_adversarial_run_attacks_with_the_chosen_objective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    calls = []
    real = m.attack_patches

    def spy(net, x, target, **kwargs):
        calls.append((kwargs["objective"], kwargs["margin"]))
        return real(net, x, target, **kwargs)

    monkeypatch.setattr(m, "attack_patches", spy)
    adv = ["--adv-steps", "2", "--adv-objective", "hide", "--adv-margin", "2", "--p-clean", "0"]
    m.main([*argv, *adv, "--p-crop-on-target", "1", "--steps", "2"])
    assert calls and all(c == ("hide", 2.0) for c in calls)
    args = json.loads((out / "run.json").read_text())["args"]
    assert (args["adv_objective"], args["adv_margin"]) == ("hide", 2.0)


def test_evaluate_keeps_the_strongest_objective_per_image(tmp_path: Path) -> None:
    m = load()
    pack = write_halo_pack(tmp_path, [1, 1])
    _, entries = m.load_pack(pack, ["clean", "r3_20k"])
    common = {"adv_steps": 10, "adv_step_size": 0.1, "adv_variants": ["r3_20k"], "adv_per_set": 0}
    bce = m.evaluate(_HaloNet(), pack, entries, [0.5], POST, "cpu", **common)
    both = m.evaluate(
        _HaloNet(), pack, entries, [0.5], POST, "cpu", adv_objectives=("hide", "bce"), **common
    )
    bce_rows = {r["patch"]: r for r in bce["patched"]}
    both_rows = {r["patch"]: r for r in both["patched"]}
    assert bce_rows["r3_20k"]["found"] == 1.0
    assert bce_rows["r3_20k+pgd10"]["found"] == 1.0  # bce only spills around the patch
    assert both_rows["r3_20k+pgd10_hide_bce"]["found"] == 0.0  # hide wins on every image
    assert both_rows["r3_20k+pgd10_hide_bce"]["images"] == 2


def test_evaluate_attacks_only_the_images_after_the_skip(tmp_path: Path) -> None:
    m = load()
    pack = write_halo_pack(tmp_path, [2, 1, 1])  # the first image carries two patches
    _, entries = m.load_pack(pack, ["clean", "r3_20k"])
    common = {"adv_steps": 1, "adv_step_size": 0.1, "adv_variants": ["r3_20k"]}
    common["adv_objectives"] = ("hide",)
    rest = m.evaluate(
        _HaloNet(), pack, entries, [0.5], POST, "cpu", adv_skip=1, adv_per_set=0, **common
    )
    row = {r["patch"]: r for r in rest["patched"]}["r3_20k+pgd1_hide"]
    assert (row["images"], row["patches"]) == (2, 2)  # images 2 and 3, not the first one
    one = m.evaluate(
        _HaloNet(), pack, entries, [0.5], POST, "cpu", adv_skip=1, adv_per_set=1, **common
    )
    row = {r["patch"]: r for r in one["patched"]}["r3_20k+pgd1_hide"]
    assert (row["images"], row["patches"]) == (1, 1)


def test_parse_args_takes_square_completion_for_the_finder_mask() -> None:
    m = load()
    base = ["--init", "i", "--train-set", "t", "--patches", "p", "--practice-pack", "k"]
    base += ["--out", "o"]
    assert m.parse_args(base).complete == "bbox"  # default unchanged
    assert m.parse_args([*base, "--complete", "square"]).complete == "square"


def test_parse_args_takes_the_check_objectives_and_skip() -> None:
    m = load()
    base = ["--init", "i", "--train-set", "t", "--patches", "p", "--practice-pack", "k"]
    base += ["--out", "o"]
    defaults = m.parse_args(base)
    assert (defaults.adv_eval_objectives, defaults.adv_eval_skip) == (["bce"], 0)  # v1's check
    args = m.parse_args([*base, "--adv-eval-objectives", "hide", "bce", "--adv-eval-skip", "50"])
    assert (args.adv_eval_objectives, args.adv_eval_skip) == (["hide", "bce"], 50)
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-eval-objectives", "spill"])
    with pytest.raises(SystemExit):
        m.parse_args([*base, "--adv-eval-skip", "-1"])


def test_checks_with_several_objectives_can_rank_the_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    check = ["--adv-eval-steps", "2", "--adv-eval-objectives", "hide", "bce"]
    m.main([*argv, *check, "--rank-patches", "r3_20k+pgd2_hide_bce", "--steps", "1"])
    first = json.loads((out / "eval_log.jsonl").read_text().splitlines()[0])
    assert "r3_20k+pgd2_hide_bce" in {r["patch"] for r in first["results"]["patched"]}
    selection = json.loads((out / "selection.json").read_text())
    assert "set/a|r3_20k+pgd2_hide_bce" in selection["best"]["found"]


def test_eval_only_scores_the_init_weights_once_without_training(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    out.mkdir(parents=True)
    (out / "last.pt").write_bytes(b"not a checkpoint")  # never resumed in eval-only mode

    def no_training_photos(*args, **kwargs):
        raise AssertionError("eval-only must not load the training photos")

    monkeypatch.setattr(m, "load_train_set", no_training_photos)
    m.main([*argv, "--eval-only", "--adv-eval-steps", "1"])
    evals = [json.loads(line) for line in (out / "eval_log.jsonl").read_text().splitlines()]
    assert [e["step"] for e in evals] == [0]
    assert "r3_20k+pgd1" in {r["patch"] for r in evals[0]["results"]["patched"]}
    selection = json.loads((out / "selection.json").read_text())
    assert selection["n_candidates"] == 1 and (out / "best.pth").is_file()
    train_log = out / "train_log.jsonl"
    assert not train_log.exists() or not train_log.read_text()
    record = json.loads((out / "run.json").read_text())
    assert record["args"]["eval_only"] is True and record["train_sets"] == {}


# --------------------------------------------------------------------------- pool off = unchanged


def _digest(*arrays: np.ndarray) -> str:
    h = hashlib.sha256()
    for a in arrays:
        h.update(np.ascontiguousarray(a).tobytes())
    return h.hexdigest()[:16]


def busy_data() -> tuple[list, list[np.ndarray]]:
    """Two photos with several people and a three-patch pool, so every synthesis branch runs."""
    rng = np.random.default_rng(7)
    a = rng.integers(0, 256, (120, 160, 3), dtype=np.uint8)
    b = rng.integers(0, 256, (200, 150, 3), dtype=np.uint8)
    boxes_a = np.array([[10, 5, 60, 115], [70, 20, 110, 100], [120, 40, 150, 90]], np.float32)
    boxes_b = np.array([[20, 30, 100, 190], [90, 10, 140, 120]], np.float32)
    pool = [rng.integers(0, 256, (s, s, 3), dtype=np.uint8) for s in (20, 33, 48)]
    return [[(a, boxes_a)], [(b, boxes_b)]], pool


def test_make_batch_output_is_pinned() -> None:
    # Characterization, pinned 2026-11-30 before the meta-patch pool was added: with the pool off,
    # a seeded batch must not change.
    m = load()
    data, pool = busy_data()
    x, y = m.make_batch(data, pool, np.random.default_rng(3), m.SynthConfig(crop=64), batch=16)
    assert _digest(x.numpy(), y.numpy()) == "7d6173a51c665c4f"


def test_seeded_tiny_run_is_pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Characterization, pinned the same way: a seeded self-adversarial run ends on the same weights.
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    adv = ["--adv-steps", "2", "--adv-objective", "hide", "--p-clean", "0", "--steps", "3"]
    m.main([*argv, *adv])
    state = torch.load(out / "last.pt", weights_only=False)["model"]
    assert _digest(*(v.numpy() for v in state.values())) == "d8844a55348619fd"


# --------------------------------------------------------------------------- meta-patch pool (MAT)


def flat_photo(bgr: tuple[int, int, int], h: int = 90, w: int = 120) -> np.ndarray:
    image = np.zeros((h, w, 3), np.uint8)
    image[:] = bgr
    return image


def test_meta_patch_pool_starts_from_photo_crops_and_noise() -> None:
    m = load()
    data = [[(flat_photo((10, 100, 200)), np.zeros((0, 4), np.float32))]]
    kw = {"data_frac": 0.5, "step_min": 0.002, "step_max": 0.05}
    patches, steps = m.init_uni_pool(4, 24, data, np.random.default_rng(0), **kw)
    assert patches.shape == (4, 3, 24, 24) and patches.dtype == torch.float32
    assert float(patches.min()) >= 0.0 and float(patches.max()) <= 1.0
    rgb = (torch.tensor([200.0, 100.0, 10.0]) / 255)[:, None, None].expand(3, 24, 24)
    assert torch.allclose(patches[0], rgb) and torch.allclose(patches[1], rgb)  # crops of the photo
    assert float(patches[2:].std()) > 0.2  # the rest start as uniform noise
    assert steps.shape == (4,) and len(set(steps.tolist())) == 4
    again, again_steps = m.init_uni_pool(4, 24, data, np.random.default_rng(0), **kw)
    assert torch.equal(again, patches) and np.array_equal(again_steps, steps)  # seeded


def test_meta_patch_step_sizes_are_log_uniform_within_the_range() -> None:
    m = load()
    data = [[(flat_photo((0, 0, 0)), np.zeros((0, 4), np.float32))]]
    kw = {"data_frac": 0.0, "step_min": 0.002, "step_max": 0.05}
    _, steps = m.init_uni_pool(2000, 4, data, np.random.default_rng(1), **kw)
    assert float(steps.min()) >= 0.002 and float(steps.max()) <= 0.05
    assert 0.008 < float(np.median(steps)) < 0.0125  # geometric mean 0.01; uniform would give 0.026


def test_universal_sample_marks_exactly_its_squares_and_pastes_nothing() -> None:
    m = load()
    boxes = np.array([[40, 10, 100, 110], [100, 20, 150, 100]], np.float32)
    cfg = m.SynthConfig(crop=64, p_clean=0.0, p_photo_jitter=0.0)
    total = 0
    for seed in range(20):
        rng = np.random.default_rng(seed)
        crop, target, squares = m.synth_universal_sample(photo(), boxes, rng, cfg)
        assert crop.shape == (64, 64, 3) and target.shape == (64, 64)
        drawn = np.zeros((64, 64), bool)
        for top, left, side in squares:
            assert side >= cfg.min_side and top + side > 0 and left + side > 0
            drawn[max(0, top) : top + side, max(0, left) : left + side] = True
        np.testing.assert_array_equal(drawn, target > 0)  # flipped crops included
        assert int(crop.min()) >= 60 and int(crop.max()) <= 199  # photo pixels only (60-199)
        total += len(squares)
    assert total > 0


def test_universal_squares_are_sized_like_the_other_patches() -> None:
    m = load()
    boxes = np.array([[40, 10, 100, 110]], np.float32)  # one person, 100 px tall
    cfg = m.SynthConfig(crop=64, p_clean=0.0, rescale_min=1.0, rescale_max=1.0)
    cfg.scale_min = cfg.scale_max = 0.3
    sides = []
    for seed in range(10):
        _, _, squares = m.synth_universal_sample(photo(), boxes, np.random.default_rng(seed), cfg)
        sides += [side for _, _, side in squares]
    assert sides and all(27 <= s <= 33 for s in sides)  # 0.3 x 100 px x U(0.9, 1.1)


def test_universal_sample_of_a_clean_draw_has_no_squares() -> None:
    m = load()
    boxes = np.array([[40, 10, 100, 110]], np.float32)
    cfg = m.SynthConfig(crop=64, p_clean=1.0)
    _, target, squares = m.synth_universal_sample(photo(), boxes, np.random.default_rng(0), cfg)
    assert squares == [] and target.sum() == 0


def test_paste_universal_puts_the_patch_on_each_square_clipped_at_the_border() -> None:
    m = load()
    background = torch.zeros(3, 20, 20)
    out = m.paste_universal(background, torch.ones(3, 12, 12), [(2, 3, 6), (15, -4, 10)])
    expected = torch.zeros(20, 20, dtype=torch.bool)
    expected[2:8, 3:9] = True
    expected[15:20, 0:6] = True
    assert all(torch.equal(out[c] > 0.5, expected) for c in range(3))
    assert torch.equal(out[0][~expected], torch.zeros(int((~expected).sum())))
    assert torch.equal(background, torch.zeros(3, 20, 20))  # not changed in place


def test_paste_universal_shrinks_with_antialiasing_so_every_patch_pixel_gets_gradient() -> None:
    m = load()
    patch = torch.rand(3, 9, 9, requires_grad=True)
    m.paste_universal(torch.zeros(3, 8, 8), patch, [(1, 1, 3)]).sum().backward()
    assert patch.grad is not None and bool((patch.grad != 0).all())  # plain bilinear: 1 in 9


def red_meta_batch() -> tuple[torch.Tensor, torch.Tensor, list, torch.Tensor]:
    """Two dark 16 x 16 crops with one square each, and a pure red 12 x 12 meta-patch per crop."""
    background = torch.full((2, 3, 16, 16), 0.2)
    squares = [[(4, 4, 6)], [(2, 8, 5)]]
    target = torch.zeros(2, 1, 16, 16)
    target[0, :, 4:10, 4:10] = 1.0
    target[1, :, 2:7, 8:13] = 1.0
    red = torch.zeros(3, 12, 12)
    red[0] = 1.0
    return background, target, squares, torch.stack([red, red])


def test_meta_patch_copies_adapt_to_hide_and_change_nothing_outside_their_squares() -> None:
    m = load()
    background, target, squares, copies = red_meta_batch()
    x, adapted, stats = m.adapt_universal(
        _RedNet(), background, target, copies, squares, steps=10, step_sizes=np.array([0.1, 0.1])
    )
    assert stats == {"marked_before": 1.0, "marked_after": 0.0}
    outside = target.expand_as(x) == 0
    assert torch.equal(x[outside], background[outside])
    scaled = x.numpy() * 255.0
    np.testing.assert_allclose(scaled, np.round(scaled), atol=1e-3)  # on the uint8 grid
    assert adapted.shape == copies.shape and float(adapted[:, 0].max()) < 0.5
    assert float(copies[0, 0].min()) == 1.0  # the meta-patches handed in are not changed


def test_meta_patch_adaptation_runs_in_eval_mode_and_leaves_the_weights_alone() -> None:
    m = load()
    net = _RedNet().train()
    before = {k: v.clone() for k, v in net.state_dict().items()}
    background, target, squares, copies = red_meta_batch()
    m.adapt_universal(net, background, target, copies, squares, steps=3, step_sizes=[0.05, 0.05])
    assert net.modes and not any(net.modes) and net.training
    assert all(p.requires_grad and p.grad is None for p in net.parameters())
    assert all(torch.equal(v, before[k]) for k, v in net.state_dict().items())


def test_each_meta_patch_copy_steps_with_its_own_step_size() -> None:
    m = load()
    background, target, squares, copies = red_meta_batch()
    _, adapted, _ = m.adapt_universal(
        _RedNet(), background, target, copies, squares, steps=3, step_sizes=[0.1, 0.0]
    )
    assert not torch.equal(adapted[0], copies[0]) and torch.equal(adapted[1], copies[1])


def test_meta_patch_adaptation_without_steps_only_pastes() -> None:
    m = load()
    background, target, squares, copies = red_meta_batch()
    x, adapted, stats = m.adapt_universal(
        _RedNet(), background, target, copies, squares, steps=0, step_sizes=[0.1, 0.1]
    )
    assert torch.equal(adapted, copies) and stats == {"marked_before": 1.0, "marked_after": 1.0}
    assert torch.equal(x[0], m.paste_universal(background[0], copies[0], squares[0]))


def test_reptile_moves_each_used_meta_patch_toward_the_mean_of_its_adapted_copies() -> None:
    m = load()
    pool = torch.zeros(3, 3, 4, 4)
    adapted = torch.stack([torch.full((3, 4, 4), v) for v in (1.0, 0.5, 1.0)])
    new = m.reptile_update(pool, [0, 0, 2], adapted, beta=0.25)
    assert torch.allclose(new[0], torch.full((3, 4, 4), 0.1875))  # 0.25 x mean(1.0, 0.5)
    assert torch.equal(new[1], torch.zeros(3, 4, 4))  # not used this step: unchanged
    assert torch.allclose(new[2], torch.full((3, 4, 4), 0.25))
    assert torch.equal(pool, torch.zeros(3, 3, 4, 4))  # not changed in place


def test_uni_batch_hands_meta_patch_crops_over_unpatched_with_their_squares() -> None:
    m = load()
    boxes = np.array([[40, 10, 100, 110], [100, 20, 150, 100]], np.float32)
    data = [[(photo(seed=0), boxes), (photo(seed=1), boxes)]]
    red_pool = [np.full((30, 30, 3), (0, 0, 255), np.uint8)]  # BGR red: never in photo()
    cfg = m.SynthConfig(crop=64, p_clean=0.0, p_photo_jitter=0.0)
    rng = np.random.default_rng(0)
    x, y, items = m.make_uni_batch(data, red_pool, rng, cfg, 8, uni_frac=1.0, uni_count=5)
    assert x.shape == (8, 3, 64, 64) and y.shape == (8, 1, 64, 64)
    assert {i for i, _, _ in items} == {i for i in range(8) if float(y[i].sum()) > 0}
    assert all(0 <= j < 5 and squares for _, j, squares in items)
    assert not bool(((x[:, 0] == 1.0) & (x[:, 1] == 0.0) & (x[:, 2] == 0.0)).any())  # no pool patch
    for i, _, squares in items:
        drawn = m.paste_universal(torch.zeros(3, 64, 64), torch.ones(3, 8, 8), squares)
        assert torch.equal(drawn[0] > 0.5, y[i, 0] > 0.5)


def test_uni_batch_without_meta_crops_is_make_batch() -> None:
    m = load()
    data, pool = busy_data()
    cfg = m.SynthConfig(crop=64)
    x, y = m.make_batch(data, pool, np.random.default_rng(3), cfg, batch=16)
    rng = np.random.default_rng(3)
    x2, y2, items = m.make_uni_batch(data, pool, rng, cfg, 16, uni_frac=0.0, uni_count=0)
    assert torch.equal(x, x2) and torch.equal(y, y2) and items == []


def test_parse_args_takes_the_meta_patch_pool_settings() -> None:
    m = load()
    base = ["--init", "i", "--train-set", "t", "--patches", "p", "--practice-pack", "k"]
    base += ["--out", "o"]
    d = m.parse_args(base)
    assert d.uni_pool == 0  # off by default: the selfat_v2 behaviour
    assert (d.uni_frac, d.uni_steps, d.uni_step_min, d.uni_step_max) == (0.5, 5, 0.002, 0.05)
    assert (d.uni_beta, d.uni_data_frac, d.uni_size, d.uni_objective) == (0.25, 0.5, 300, "hide")
    assert d.uni_pool_frac == 0.0
    a = m.parse_args([*base, "--uni-pool", "16", "--uni-frac", "0.25", "--uni-steps", "3"])
    assert (a.uni_pool, a.uni_frac, a.uni_steps) == (16, 0.25, 3)
    on = ["--uni-pool", "4"]
    for bad in (
        ["--uni-pool", "-1"],
        [*on, "--uni-frac", "0"],
        [*on, "--uni-frac", "1.5"],
        [*on, "--uni-steps", "-1"],
        [*on, "--uni-step-min", "0"],
        [*on, "--uni-step-min", "0.1", "--uni-step-max", "0.01"],
        [*on, "--uni-beta", "0"],
        [*on, "--uni-beta", "1.5"],
        [*on, "--uni-data-frac", "2"],
        [*on, "--uni-pool-frac", "-0.1"],
        [*on, "--uni-data-frac", "0.6", "--uni-pool-frac", "0.6"],
        [*on, "--uni-size", "4"],
        [*on, "--uni-objective", "spill"],
        [*on, "--eval-only"],
    ):
        with pytest.raises(SystemExit):
            m.parse_args([*base, *bad])


UNI = ["--uni-pool", "3", "--uni-frac", "1", "--uni-steps", "2", "--uni-size", "16"]
ON_TARGET = ["--p-clean", "0", "--p-crop-on-target", "1"]


def test_pool_run_adapts_meta_patches_and_logs_their_marked_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    calls = []
    real = m.adapt_universal

    def spy(net, background, target, copies, squares, **kwargs):
        calls.append((tuple(copies.shape[1:]), kwargs["steps"], kwargs["objective"]))
        return real(net, background, target, copies, squares, **kwargs)

    monkeypatch.setattr(m, "adapt_universal", spy)
    m.main([*argv, *UNI, *ON_TARGET, "--steps", "2"])
    assert calls and all(c == ((3, 16, 16), 2, "hide") for c in calls)
    rows = [json.loads(line) for line in (out / "train_log.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and all("uni_marked_after" in r for r in rows)
    assert any(r["uni_crops"] for r in rows)
    record = json.loads((out / "run.json").read_text())
    assert len(record["uni_pool"]["step_sizes"]) == 3


def test_pool_run_saves_a_picture_of_the_meta_patches_at_every_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    m.main([*argv, *UNI, *ON_TARGET, "--steps", "2"])
    for step in (0, 1, 2):
        grid = cv2.imread(str(out / f"uni_pool_step{step:06d}.png"))
        assert grid is not None and grid.shape == (16, 64, 3)  # 3 meta-patches, rows of 4


def test_pool_run_moves_the_meta_patches_and_resumes_with_the_same_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, out, _ = tiny_setup(tmp_path, monkeypatch)
    seen: list[torch.Tensor] = []
    real = m.adapt_universal

    def spy(net, background, target, copies, squares, **kwargs):
        seen.append(copies.clone())
        return real(net, background, target, copies, squares, **kwargs)

    monkeypatch.setattr(m, "adapt_universal", spy)
    bce = ["--uni-objective", "bce"]  # BCE always has a gradient, so every use moves its copy
    m.main([*argv, *UNI, *bce, *ON_TARGET, "--steps", "2"])
    saved = torch.load(out / "last.pt", weights_only=False)["uni_pool"]
    start = cv2.imread(str(out / "uni_pool_step000000.png"))[..., ::-1].astype(np.float32) / 255
    tiles = [
        torch.from_numpy(start[:, 16 * j : 16 * (j + 1)].copy()).permute(2, 0, 1) for j in range(3)
    ]
    assert any(float((saved[j] - tiles[j]).abs().max()) > 0.01 for j in range(3))  # REPTILE moved
    seen.clear()
    m.main([*argv, *UNI, *bce, *ON_TARGET, "--steps", "3"])  # resumes from last.pt (step 2)
    assert seen and all(any(torch.equal(c, saved[j]) for j in range(3)) for c in seen[0])


def test_pool_run_refuses_to_resume_a_run_that_had_no_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, _out, _ = tiny_setup(tmp_path, monkeypatch)
    m.main([*argv, "--steps", "1"])
    with pytest.raises(SystemExit, match="pool"):
        m.main([*argv, *UNI, "--steps", "2"])


def test_meta_patches_can_start_from_the_training_pool_patches() -> None:
    m = load()
    data = [[(flat_photo((10, 100, 200)), np.zeros((0, 4), np.float32))]]
    pool = [
        np.full((40, 40, 3), (0, 0, 255), np.uint8),
        np.full((20, 30, 3), (255, 0, 0), np.uint8),
    ]
    kw = {"data_frac": 0.25, "pool_frac": 0.5, "step_min": 0.001, "step_max": 0.005}
    patches, _ = m.init_uni_pool(4, 16, data, np.random.default_rng(0), pool=pool, **kw)
    red = torch.tensor([1.0, 0.0, 0.0])[:, None, None].expand(3, 16, 16)
    blue = torch.tensor([0.0, 0.0, 1.0])[:, None, None].expand(3, 16, 16)
    rgb = (torch.tensor([200.0, 100.0, 10.0]) / 255)[:, None, None].expand(3, 16, 16)
    assert torch.allclose(patches[0], rgb)  # 1 of 4 from photo crops
    assert {torch.equal(patches[k], red) or torch.equal(patches[k], blue) for k in (1, 2)} == {True}
    assert not torch.equal(patches[1], patches[2])  # 2 of 4 from distinct pool patches (RGB)
    assert float(patches[3].std()) > 0.2  # the rest: noise


def test_pool_run_trains_on_adapted_meta_patches_without_the_per_crop_attack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, argv, _out, _ = tiny_setup(tmp_path, monkeypatch)
    per_crop, meta = [], []
    real_attack, real_adapt = m.attack_patches, m.adapt_universal

    def spy_attack(net, x, target, **kwargs):
        per_crop.append(int(x.shape[0]))
        return real_attack(net, x, target, **kwargs)

    def spy_adapt(net, background, target, copies, squares, **kwargs):
        meta.append(int(copies.shape[0]))
        return real_adapt(net, background, target, copies, squares, **kwargs)

    monkeypatch.setattr(m, "attack_patches", spy_attack)
    monkeypatch.setattr(m, "adapt_universal", spy_adapt)
    adv = ["--adv-steps", "2", "--adv-frac", "1"]
    m.main([*argv, *UNI, *adv, *ON_TARGET, "--steps", "2"])  # every crop takes a meta-patch
    assert meta and not per_crop
