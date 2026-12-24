from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import torch
from PIL import Image

from lab.attacks.framework_registry import build_attack_plugin, list_available_attack_plugins


class _DummyGradModel(torch.nn.Module):
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # Keep shape >= 3 dims and last dim >= 5 for FGSM/PGD confidence proxy.
        return x


def _write_patch_artifact(
    path: Path,
    *,
    size: tuple[int, int],
    color_rgb: tuple[int, int, int],
) -> None:
    height, width = size
    rgb = np.zeros((height, width, 3), dtype=np.uint8)
    rgb[:, :] = np.asarray(color_rgb, dtype=np.uint8)
    Image.fromarray(rgb, mode="RGB").save(path)


def _write_patch_results(
    path: Path,
    *,
    payload: dict[str, object],
) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_patch_sidecar(
    path: Path,
    *,
    payload: dict[str, object],
) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class FrameworkAttackPluginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.image = np.full((64, 64, 3), 127, dtype=np.uint8)

    def test_plugin_list_is_non_empty(self) -> None:
        available = list_available_attack_plugins()
        self.assertGreater(len(available), 0, "At least one attack adapter plugin must be loaded")

    def test_plugin_registry_contains_phase7_attacks(self) -> None:
        available = set(list_available_attack_plugins())
        self.assertIn("fgsm", available)
        self.assertIn("pgd", available)
        self.assertIn("deepfool", available)
        self.assertIn("eot_pgd", available)
        self.assertIn("fgsm_center_mask", available)
        self.assertIn("fgsm_edge_mask", available)

    def test_core_only_plugin_list_excludes_extra_attack_aliases(self) -> None:
        available = set(list_available_attack_plugins(include_extra=False))
        self.assertIn("fgsm", available)
        self.assertIn("pgd", available)
        self.assertIn("deepfool", available)
        self.assertIn("ifgsm", available)
        self.assertIn("bim", available)
        self.assertIn("gaussian_blur", available)
        self.assertNotIn("cw", available)
        self.assertNotIn("cw_l2", available)
        self.assertNotIn("pretrained_patch", available)
        self.assertNotIn("adv_patch", available)

    def test_core_only_build_succeeds_for_core_attack(self) -> None:
        attack = build_attack_plugin("fgsm", include_extra=False, epsilon=0.005)
        self.assertEqual(type(attack).__name__, "FGSMAttackAdapter")

    def test_core_only_build_rejects_extra_attack(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported attack plugin 'cw'"):
            build_attack_plugin(
                "cw",
                include_extra=False,
                c=10.0,
                max_iter=4,
                lr=0.01,
                binary_search_steps=1,
                device="cpu",
            )

    def test_fgsm_pgd_deepfool_adapters_run_with_torch_model(self) -> None:
        model = _DummyGradModel()
        fgsm = build_attack_plugin("fgsm", epsilon=0.005)
        pgd = build_attack_plugin("pgd", epsilon=0.01, alpha=0.002, steps=2, restarts=1)
        deepfool = build_attack_plugin("deepfool", epsilon=0.05, steps=2)

        fgsm_img, fgsm_meta = fgsm.apply(self.image, model=model)
        pgd_img, pgd_meta = pgd.apply(self.image, model=model, seed=7)
        df_img, df_meta = deepfool.apply(self.image, model=model)

        for img, meta, name in [
            (fgsm_img, fgsm_meta, "fgsm"),
            (pgd_img, pgd_meta, "pgd"),
            (df_img, df_meta, "deepfool"),
        ]:
            self.assertEqual(img.shape, self.image.shape)
            self.assertEqual(img.dtype, np.uint8)
            self.assertEqual(meta["attack"], name)

    def test_semantic_objective_metadata_is_reported(self) -> None:
        model = _DummyGradModel()
        attack = build_attack_plugin(
            "fgsm",
            epsilon=0.005,
            objective_mode="class_conditional_hiding",
            target_class=1,
            attack_roi=[0.25, 0.25, 0.5, 0.5],
        )
        _, meta = attack.apply(self.image, model=model)
        self.assertEqual(meta["objective_mode"], "class_conditional_hiding")
        self.assertEqual(meta["target_class"], 1)
        self.assertEqual(meta["attack_roi"], [0.25, 0.25, 0.5, 0.5])

    def test_pretrained_patch_registered_with_alias(self) -> None:
        available = set(list_available_attack_plugins())
        self.assertIn("pretrained_patch", available)
        self.assertIn("adv_patch", available)

        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "patch.png"
            _write_patch_artifact(artifact, size=(8, 6), color_rgb=(255, 0, 0))
            canonical = build_attack_plugin("pretrained_patch", artifact_path=str(artifact))
            alias = build_attack_plugin("adv_patch", artifact_path=str(artifact))

        self.assertEqual(type(canonical), type(alias))


class _StubBoxes:
    def __init__(self, xyxy: list[list[float]], cls: list[float] | None = None) -> None:
        self.xyxy = np.asarray(xyxy, dtype=np.float32)
        classes = cls if cls is not None else [0.0] * len(xyxy)
        self.cls = np.asarray(classes, dtype=np.float32)


class _StubResult:
    def __init__(self, boxes: _StubBoxes) -> None:
        self.boxes = boxes


class _StubInnerYOLO:
    def __init__(self, xyxy: list[list[float]], cls: list[float] | None = None) -> None:
        self._boxes = _StubBoxes(xyxy, cls=cls)
        self.last_kwargs: dict[str, object] | None = None

    def predict(self, **kwargs: object) -> list[_StubResult]:
        self.last_kwargs = dict(kwargs)
        return [_StubResult(self._boxes)]


class _StubYOLOAdapter:
    def __init__(self, xyxy: list[list[float]], cls: list[float] | None = None) -> None:
        self._model = _StubInnerYOLO(xyxy, cls=cls)


class PretrainedPatchAttackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.image = np.full((64, 64, 3), 127, dtype=np.uint8)

    def _build_attack(
        self,
        *,
        size: tuple[int, int] = (10, 8),
        color_rgb: tuple[int, int, int] = (255, 0, 0),
        **kwargs: object,
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        artifact = Path(tmp.name) / "patch.png"
        _write_patch_artifact(artifact, size=size, color_rgb=color_rgb)
        return build_attack_plugin("pretrained_patch", artifact_path=str(artifact), **kwargs)

    def test_pretrained_patch_output_shape_dtype_and_metadata_keys(self) -> None:
        attack = self._build_attack()

        attacked, meta = attack.apply(self.image, model=None, seed=7)

        self.assertEqual(attacked.shape, self.image.shape)
        self.assertEqual(attacked.dtype, np.uint8)
        self.assertEqual(meta["attack"], "pretrained_patch")
        self.assertEqual(
            set(meta),
            {
                "attack",
                "artifact_path",
                "artifact_sha256",
                "artifact_size",
                "applied_patch_size",
                "placement_mode",
                "person_scale",
                "fallback_mode",
                "clean_detect_conf",
                "clean_detect_iou",
                "prediction_metadata",
            },
        )

    def test_pretrained_patch_loads_artifact_provenance_from_results_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "outputs" / "yolov8n_patch_v2"
            artifact = run_dir / "patches" / "patch.png"
            artifact.parent.mkdir(parents=True, exist_ok=True)
            _write_patch_artifact(artifact, size=(10, 8), color_rgb=(255, 0, 0))
            _write_patch_results(
                run_dir / "results.json",
                payload={
                    "run_name": "yolov8n_patch_v2",
                    "model": "yolov8n",
                    "joint_models": ["yolov8n", "yolo11n"],
                    "patch_size": 100,
                    "training_images": 18,
                    "detection_suppression_pct": 90.0,
                    "manifest_path": "/tmp/common_all_models.txt",
                    "checkpoint_path": "/tmp/checkpoint.pt",
                },
            )

            attack = build_attack_plugin("pretrained_patch", artifact_path=str(artifact))

        _, meta = attack.apply(self.image, model=None, seed=7)

        self.assertEqual(
            meta["artifact_provenance"],
            {
                "run_name": "yolov8n_patch_v2",
                "model": "yolov8n",
                "joint_models": ["yolov8n", "yolo11n"],
                "patch_size": 100,
                "training_images": 18,
                "detection_suppression_pct": 90.0,
                "manifest_path": "/tmp/common_all_models.txt",
            },
        )
        self.assertNotIn("artifact_provenance", meta["prediction_metadata"])

    def test_pretrained_patch_prefers_patch_artifact_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "outputs" / "yolov8n_patch_v3"
            artifact = run_dir / "patches" / "patch.png"
            artifact.parent.mkdir(parents=True, exist_ok=True)
            _write_patch_artifact(artifact, size=(10, 8), color_rgb=(255, 0, 0))
            _write_patch_results(
                run_dir / "results.json",
                payload={"run_name": "legacy_results_name", "model": "legacy-model"},
            )
            _write_patch_sidecar(
                artifact.parent / "patch_artifact.json",
                payload={
                    "artifact_sha256": "abc123",
                    "run_name": "preferred_patch_sidecar",
                    "model": "yolov8n",
                    "joint_models": ["yolov8n"],
                    "joint_weights": [1.0],
                    "patch_size": 100,
                    "training_images": 18,
                    "detection_suppression_pct": 90.0,
                    "manifest_path": "/tmp/common_all_models.txt",
                    "loss_source": "channel4",
                    "placement_regime": "off_object_fixed",
                    "self_ensemble_mode": "shakedrop",
                    "self_ensemble_prob": 0.3,
                    "cloth_eot": "tps",
                    "repo_commit": "deadbeef",
                    "created_at": "2026-04-23T18:00:00+00:00",
                },
            )

            attack = build_attack_plugin("pretrained_patch", artifact_path=str(artifact))

        _, meta = attack.apply(self.image, model=None, seed=7)

        self.assertEqual(meta["artifact_provenance"]["run_name"], "preferred_patch_sidecar")
        self.assertEqual(meta["artifact_provenance"]["placement_regime"], "off_object_fixed")
        self.assertEqual(meta["artifact_provenance"]["repo_commit"], "deadbeef")

    def test_pretrained_patch_standalone_artifact_omits_provenance(self) -> None:
        attack = self._build_attack()

        _, meta = attack.apply(self.image, model=None, seed=7)

        self.assertNotIn("artifact_provenance", meta)

    def test_pretrained_patch_ignores_malformed_results_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "outputs" / "yolo11n_patch_v2"
            artifact = run_dir / "patches" / "patch.png"
            artifact.parent.mkdir(parents=True, exist_ok=True)
            _write_patch_artifact(artifact, size=(10, 8), color_rgb=(255, 0, 0))
            (run_dir / "results.json").write_text("{not valid json", encoding="utf-8")

            attack = build_attack_plugin("pretrained_patch", artifact_path=str(artifact))

        _, meta = attack.apply(self.image, model=None, seed=7)

        self.assertNotIn("artifact_provenance", meta)

    def test_pretrained_patch_is_deterministic(self) -> None:
        attack = self._build_attack()

        out_a, meta_a = attack.apply(self.image, model=None, seed=1)
        out_b, meta_b = attack.apply(self.image, model=None, seed=999)

        np.testing.assert_array_equal(out_a, out_b)
        self.assertEqual(meta_a["prediction_metadata"], meta_b["prediction_metadata"])

    def test_pretrained_patch_center_fallback_and_bgr_conversion(self) -> None:
        attack = self._build_attack(size=(10, 8), color_rgb=(255, 0, 0))

        attacked, meta = attack.apply(np.zeros((20, 20, 3), dtype=np.uint8), model=None)

        prediction_meta = meta["prediction_metadata"]
        self.assertEqual(prediction_meta["top"], 5)
        self.assertEqual(prediction_meta["left"], 6)
        self.assertFalse(prediction_meta["person_found"])
        self.assertTrue(prediction_meta["fallback_used"])
        np.testing.assert_array_equal(attacked[5, 6], np.array([0, 0, 255], dtype=np.uint8))

    def test_pretrained_patch_placement_uses_largest_person_torso(self) -> None:
        attack = self._build_attack(size=(20, 20), color_rgb=(0, 255, 0))
        model = _StubYOLOAdapter([[100, 50, 200, 300], [5, 10, 15, 20]])
        image = np.zeros((320, 320, 3), dtype=np.uint8)
        image[:, :] = np.array([10, 20, 30], dtype=np.uint8)

        attacked, meta = attack.apply(image, model=model)

        prediction_meta = meta["prediction_metadata"]
        self.assertEqual(prediction_meta["top"], 127)
        self.assertEqual(prediction_meta["left"], 140)
        self.assertTrue(prediction_meta["person_found"])
        self.assertFalse(prediction_meta["fallback_used"])
        np.testing.assert_array_equal(attacked[127, 140], np.array([0, 255, 0], dtype=np.uint8))

        assert model._model.last_kwargs is not None
        source = model._model.last_kwargs["source"]
        self.assertIsInstance(source, np.ndarray)
        # Ultralytics expects BGR numpy input, so the image is passed through unchanged.
        np.testing.assert_array_equal(source[0, 0], np.array([10, 20, 30], dtype=np.uint8))

    def test_pretrained_patch_person_scale_sizes_patch_to_person_box(self) -> None:
        attack = self._build_attack(size=(20, 20), color_rgb=(0, 255, 0), person_scale=0.2)
        model = _StubYOLOAdapter([[100, 50, 200, 300]])  # box height 250 -> side 50
        image = np.zeros((320, 320, 3), dtype=np.uint8)

        attacked, meta = attack.apply(image, model=model)

        prediction_meta = meta["prediction_metadata"]
        self.assertEqual(prediction_meta["applied_patch_size"], [50, 50])
        self.assertEqual(meta["person_scale"], 0.2)
        top, left = prediction_meta["top"], prediction_meta["left"]
        np.testing.assert_array_equal(
            attacked[top + 25, left + 25], np.array([0, 255, 0], dtype=np.uint8)
        )

    def test_pretrained_patch_all_persons_torso_patches_every_person(self) -> None:
        attack = self._build_attack(
            size=(20, 20),
            color_rgb=(0, 255, 0),
            person_scale=0.2,
            placement_mode="all_persons_torso",
        )
        # Two people: heights 250 (side 50) and 100 (side 20).
        model = _StubYOLOAdapter([[100, 50, 200, 300], [230, 100, 290, 200]])
        image = np.zeros((320, 320, 3), dtype=np.uint8)

        attacked, meta = attack.apply(image, model=model)

        prediction_meta = meta["prediction_metadata"]
        self.assertEqual(prediction_meta["patched_persons"], 2)
        placements = prediction_meta["placements"]
        self.assertEqual(sorted(p["size"][0] for p in placements), [20, 50])
        for p in placements:
            centre = (p["top"] + p["size"][0] // 2, p["left"] + p["size"][1] // 2)
            np.testing.assert_array_equal(attacked[centre], np.array([0, 255, 0], dtype=np.uint8))
        # Legacy fields still describe the largest person's patch.
        self.assertEqual(prediction_meta["applied_patch_size"], [50, 50])

    def test_pretrained_patch_legacy_mode_has_no_placements_list(self) -> None:
        attack = self._build_attack(size=(20, 20), color_rgb=(0, 255, 0), person_scale=0.2)
        model = _StubYOLOAdapter([[100, 50, 200, 300], [230, 100, 290, 200]])
        image = np.zeros((320, 320, 3), dtype=np.uint8)

        attacked, meta = attack.apply(image, model=model)

        self.assertNotIn("placements", meta["prediction_metadata"])
        # Only the largest person is patched in the default mode.
        np.testing.assert_array_equal(attacked[135, 260], np.array([0, 0, 0], dtype=np.uint8))

    def test_pretrained_patch_accepts_off_object_fixed_placement_mode(self) -> None:
        attack = self._build_attack(
            size=(20, 20), color_rgb=(0, 255, 0), placement_mode="off_object_fixed"
        )
        model = _StubYOLOAdapter([[100, 50, 200, 300]])
        image = np.zeros((320, 320, 3), dtype=np.uint8)

        attacked, meta = attack.apply(image, model=model)

        prediction_meta = meta["prediction_metadata"]
        self.assertEqual(prediction_meta["top"], 16)
        self.assertEqual(prediction_meta["left"], 16)
        self.assertEqual(prediction_meta["placement_mode"], "off_object_fixed")
        self.assertFalse(prediction_meta["fallback_used"])
        np.testing.assert_array_equal(attacked[16, 16], np.array([0, 255, 0], dtype=np.uint8))

    def test_pretrained_patch_downscales_to_fit_small_images(self) -> None:
        attack = self._build_attack(size=(80, 120), color_rgb=(0, 0, 255))
        image = np.zeros((40, 60, 3), dtype=np.uint8)

        attacked, meta = attack.apply(image, model=None)

        prediction_meta = meta["prediction_metadata"]
        self.assertEqual(prediction_meta["applied_patch_size"], [40, 60])
        self.assertEqual(prediction_meta["top"], 0)
        self.assertEqual(prediction_meta["left"], 0)
        np.testing.assert_array_equal(attacked[0, 0], np.array([255, 0, 0], dtype=np.uint8))
        np.testing.assert_array_equal(attacked[-1, -1], np.array([255, 0, 0], dtype=np.uint8))

    def test_pretrained_patch_surfaces_predict_failures(self) -> None:
        attack = self._build_attack()
        model = _StubYOLOAdapter([[100, 50, 200, 300]])

        with mock.patch.object(model._model, "predict", side_effect=RuntimeError("detect failed")):
            with self.assertRaisesRegex(RuntimeError, "detect failed"):
                attack.apply(self.image, model=model)


class _DummyDetectionModel(torch.nn.Module):
    """Returns a fixed high-confidence detection tensor for any input."""

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # Shape (batch, anchors, 85): last dim has conf at index 4
        batch = x.shape[0]
        # 1 anchor, conf=0.9
        out = torch.zeros(batch, 1, 85)
        out[:, :, 4] = 0.9
        return out


class _EveryTryHelpsModel(torch.nn.Module):
    """Scores a little lower on every call, so the Square attack keeps every square it tries."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = torch.zeros(x.shape[0], 1, 85)
        out[:, :, 4] = 0.9 - 0.001 * self.calls
        self.calls += 1
        return out


class SquareAttackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.image = np.full((64, 64, 3), 127, dtype=np.uint8)

    def test_square_attack_registered(self) -> None:
        available = set(list_available_attack_plugins())
        self.assertIn("square", available)

    def test_square_attack_output_shape_and_dtype(self) -> None:
        model = _DummyDetectionModel()
        attack = build_attack_plugin("square", eps=0.05, n_queries=10, p_init=0.1)
        out_img, meta = attack.apply(self.image, model=model, seed=42)
        self.assertEqual(out_img.shape, self.image.shape)
        self.assertEqual(out_img.dtype, np.uint8)
        self.assertEqual(meta["attack"], "square")
        self.assertIn("queries_used", meta)

    def test_square_attack_is_black_box(self) -> None:
        """Square Attack must never call .backward() or access .grad."""
        backward_called = []

        class _GradSentinelModel(torch.nn.Module):
            def forward(self, x: torch.Tensor) -> torch.Tensor:
                # Record any gradient-related access
                if x.requires_grad:
                    backward_called.append(True)
                out = torch.zeros(x.shape[0], 1, 85)
                out[:, :, 4] = 0.9
                return out

        model = _GradSentinelModel()
        attack = build_attack_plugin("square", eps=0.05, n_queries=5, p_init=0.1)
        attack.apply(self.image, model=model, seed=0)

        # A black-box attack never enables requires_grad on its input
        self.assertEqual(
            backward_called, [], "Square Attack must not enable requires_grad on inputs"
        )

    def test_square_attack_is_deterministic_with_seed(self) -> None:
        model = _DummyDetectionModel()
        attack = build_attack_plugin("square", eps=0.05, n_queries=10, p_init=0.1)
        img_a, _ = attack.apply(self.image, model=model, seed=123)
        img_b, _ = attack.apply(self.image, model=model, seed=123)
        np.testing.assert_array_equal(img_a, img_b)

    @staticmethod
    def _square_on_tensor(x: torch.Tensor, **settings: float) -> torch.Tensor:
        from lab.attacks.square_adapter import SquareAttack

        generator = torch.Generator(device="cpu").manual_seed(0)
        out, _ = SquareAttack(**settings)._apply_to_tensor(
            x, _EveryTryHelpsModel(), generator=generator
        )
        return out

    def test_square_overlapping_squares_stay_within_eps(self) -> None:
        """Squares that land on each other must not add up past eps (they did until 2026-12-22)."""
        # 50 x 70 also covers the padded edge; the values include black and white
        x = torch.rand((1, 3, 50, 70), generator=torch.Generator().manual_seed(1))
        x[..., :10], x[..., -10:] = 0.0, 1.0
        out = self._square_on_tensor(x, eps=0.05, n_queries=60, p_init=1.0)
        self.assertEqual(out.shape, x.shape)
        self.assertLessEqual(float((out - x).abs().max()), 0.05 + 1e-6)
        self.assertGreaterEqual(float(out.min()), 0.0)
        self.assertLessEqual(float(out.max()), 1.0)

    def test_square_saved_image_stays_within_eps(self) -> None:
        image = np.random.default_rng(0).integers(0, 256, (64, 64, 3), dtype=np.uint8)
        attack = build_attack_plugin("square", eps=0.05, n_queries=60, p_init=1.0)
        out, _ = attack.apply(image, model=_EveryTryHelpsModel(), seed=0)
        change = np.abs(out.astype(int) - image.astype(int))
        self.assertEqual(
            int(change.max()), 13
        )  # 0.05 * 255 = 12.75, rounded to a whole pixel value

    def _square_queries(
        self, x: torch.Tensor, scores: list[float], **settings: float
    ) -> tuple[torch.Tensor, dict, list[torch.Tensor]]:
        """Run the attack against scripted scores (the first is the clean photo's); also return
        every picture the model was shown."""
        from lab.attacks.square_adapter import SquareAttack

        shown: list[torch.Tensor] = []

        class _Scripted(torch.nn.Module):
            def forward(self, z: torch.Tensor) -> torch.Tensor:
                out = torch.zeros(1, 1, 85)
                out[..., 4] = scores[min(len(shown), len(scores) - 1)]
                shown.append(z.clone())
                return out

        generator = torch.Generator(device="cpu").manual_seed(0)
        out, meta = SquareAttack(**settings)._apply_to_tensor(x, _Scripted(), generator=generator)
        return out, meta, shown

    def test_square_starts_from_vertical_stripes(self) -> None:
        x = torch.full((1, 3, 64, 64), 0.5)
        out, meta, shown = self._square_queries(x, [0.9, 0.8], eps=0.05, n_queries=1)
        torch.testing.assert_close((out - x).abs(), torch.full_like(x, 0.05))
        self.assertTrue(torch.equal(out, out[:, :, :1].expand_as(out)))  # one colour per column
        self.assertGreater(len(torch.unique(out[0, :, 0], dim=1).T), 4)  # columns differ
        self.assertEqual((meta["queries_used"], len(shown)), (1, 2))

    def test_square_repaints_one_solid_square_per_query(self) -> None:
        """5% is a share of the area (side 14 of 64), and each colour channel moves as a whole."""
        x = torch.full((1, 3, 64, 64), 0.5)
        scores = [0.9 - 0.01 * i for i in range(12)]  # every try helps
        out, _, shown = self._square_queries(x, scores, eps=0.05, n_queries=11, p_init=0.05)
        # square i sits at i/11 of the run, where the authors' code divides p by 1, 16, 32, 64, 64,
        # 128, 128, 256, 256 and 512: sqrt(0.05 / that) * 64, rounded, at least 1
        sides = [14, 4, 3, 2, 2, 1, 1, 1, 1, 1]
        for before, after, side in zip(shown[1:-1], shown[2:], sides, strict=True):
            rows, cols = torch.nonzero((after != before)[0].any(dim=0), as_tuple=True)
            top, bottom, left, right = (
                int(v) for v in (rows.min(), rows.max(), cols.min(), cols.max())
            )
            self.assertLessEqual(max(bottom - top, right - left) + 1, side)
            self.assertEqual(bottom - top + 1, side)
            window = after[0, :, top : bottom + 1, left : right + 1].flatten(1)
            self.assertTrue(torch.equal(window, window[:, :1].expand_as(window)))
        self.assertTrue(torch.equal(out, shown[-1]))  # each step built on the one before

    def test_square_drops_a_try_that_does_not_help_and_never_repeats_its_best(self) -> None:
        x = torch.full((1, 3, 64, 64), 0.5)
        out, meta, shown = self._square_queries(
            x, [0.9, 0.5, 0.5, 0.6], eps=0.05, n_queries=40, p_init=0.01
        )
        self.assertTrue(torch.equal(out, shown[1]))  # the stripes, the only step that helped
        self.assertTrue(all(not torch.equal(z, shown[1]) for z in shown[2:]))
        self.assertEqual(meta["queries_used"], 40)

    def test_square_keeps_the_stripes_as_its_start_even_if_they_hurt(self) -> None:
        x = torch.full((1, 3, 64, 64), 0.5)
        out, _, _ = self._square_queries(x, [0.5, 0.7, 0.6, 0.4], eps=0.05, n_queries=3)
        torch.testing.assert_close((out - x).abs(), torch.full_like(x, 0.05))

    def test_square_returns_the_photo_when_nothing_beats_it(self) -> None:
        x = torch.rand((1, 3, 64, 64), generator=torch.Generator().manual_seed(1))
        out, meta, _ = self._square_queries(x, [0.3, 0.9, 0.8, 0.7], eps=0.05, n_queries=9)
        self.assertTrue(torch.equal(out, x))
        self.assertAlmostEqual(meta["final_score"], 0.3, places=5)

    def test_square_stops_once_nothing_is_detected(self) -> None:
        x = torch.full((1, 3, 64, 64), 0.5)
        out, meta, _ = self._square_queries(x, [0.9, 0.5, 0.05], eps=0.05, n_queries=50)
        self.assertEqual((meta["queries_used"], meta["final_score"]), (2, 0.0))
        self.assertFalse(torch.equal(out, x))
        _, meta, _ = self._square_queries(x, [0.05], eps=0.05, n_queries=50)
        self.assertEqual(meta["queries_used"], 0)

    def test_square_pads_the_picture_the_model_sees_not_the_photo(self) -> None:
        x = torch.rand((1, 3, 50, 70), generator=torch.Generator().manual_seed(1))
        out, _, shown = self._square_queries(x, [0.9, 0.8, 0.7, 0.6], eps=0.05, n_queries=3)
        self.assertEqual(out.shape, x.shape)
        self.assertTrue(all(z.shape[-2:] == (64, 96) for z in shown))
        self.assertTrue(torch.equal(shown[-1][..., :50, :70], out))
        self.assertTrue(
            torch.equal(shown[-1][..., 50:, :70], out[..., -1:, :].expand(1, 3, 14, 70))
        )

    def test_square_score_reads_only_the_reported_detections(self) -> None:
        """YOLO26 returns its detections first, then side outputs that must not steer the search."""
        from lab.attacks.square_adapter import SquareAttack

        found = torch.zeros(1, 300, 6)
        found[0, :3, 4] = torch.tensor([0.9, 0.5, 0.05])  # the last one is under the 0.1 floor
        side = {"one2many": {"boxes": torch.ones(1, 4, 84), "feats": [torch.ones(1, 64, 8, 8)]}}
        attack = SquareAttack()
        self.assertAlmostEqual(attack._score((found, side)), 1.4, places=5)
        self.assertEqual(attack._score((torch.zeros(1, 300, 6), side)), 0.0)
        self.assertEqual(attack._score(torch.ones(1, 3)), 0.0)  # nothing to read
        # YOLOv8 and YOLO11 (classes in the rows) are read as before
        rows = torch.zeros(1, 84, 100)
        rows[0, 4, 0], rows[0, 7, 0], rows[0, 5, 1] = 0.8, 0.3, 0.6
        self.assertAlmostEqual(attack._score((rows, side)), 1.4, places=5)


class _DummyCWModel(torch.nn.Module):
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        batch = x.shape[0]
        out = torch.zeros(batch, 1, 85, device=x.device, dtype=x.dtype)
        out[:, :, 4] = x.mean(dim=(1, 2, 3)).unsqueeze(-1)
        return out


class CWAttackBehaviorTest(unittest.TestCase):
    def test_cw_marks_success_when_detections_drop_without_hitting_zero(self) -> None:
        image = np.full((64, 64, 3), 127, dtype=np.uint8)
        model = _DummyCWModel()
        attack = build_attack_plugin(
            "cw", c=10.0, max_iter=4, lr=0.01, binary_search_steps=1, device="cpu"
        )

        with mock.patch(
            "lab.attacks.cw_adapter.CWAttack._count_detections",
            side_effect=[5] + [3] * 32,
        ):
            attacked, meta = attack.apply(image, model=model)

        self.assertEqual(attacked.shape, image.shape)
        self.assertEqual(attacked.dtype, np.uint8)
        self.assertTrue(meta.get("success"))


class WS4AttackCorrectnessTest(unittest.TestCase):
    """WS4 tests: CPU generator fix, DR seed determinism, threshold constant, objective contracts."""

    def setUp(self) -> None:
        self.image = np.full((64, 64, 3), 127, dtype=np.uint8)

    def test_square_sign_generated_on_cpu_not_device(self) -> None:
        """SquareAttack must not pass a device= arg to torch.randint for the sign tensor.

        Previously: generator=generator, device=device was passed, causing CUDA/MPS crash
        when generator is CPU-pinned but device is GPU.  The fix generates on CPU then .to(device).
        """
        from lab.attacks.square_adapter import SquareAttack

        attack = SquareAttack(eps=0.05, n_queries=2, p_init=0.5)
        generator = torch.Generator(device="cpu")
        generator.manual_seed(42)
        model = _DummyDetectionModel()
        # Run on CPU — this should complete without error (device mismatch would raise).
        x = torch.zeros(1, 3, 64, 64)
        result, _ = attack._apply_to_tensor(x, model, generator=generator)
        self.assertEqual(result.shape, x.shape)

    def test_dr_seed_produces_identical_output(self) -> None:
        """DispersionReduction with the same seed must produce identical outputs."""
        from lab.attacks.dispersion_reduction_adapter import _DispersionReductionCore

        class _TinyModel(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.model = torch.nn.ModuleList([torch.nn.Identity()])

            def forward(self, x):
                return x

        impl = _DispersionReductionCore(epsilon=0.1, steps=2, alpha=0.05, layer_indices=[0])
        x0 = torch.full((1, 3, 32, 32), 0.5)
        model = _TinyModel()
        out_a = impl.apply_to_tensor(x0.clone(), model, seed=7)
        out_b = impl.apply_to_tensor(x0.clone(), model, seed=7)
        self.assertTrue(torch.allclose(out_a, out_b), "Same seed must give identical DR output")

    def test_dr_different_seeds_produce_different_output(self) -> None:
        """Different seeds must produce different DR outputs (probabilistic check)."""
        from lab.attacks.dispersion_reduction_adapter import _DispersionReductionCore

        class _TinyModel(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.model = torch.nn.ModuleList([torch.nn.Identity()])

            def forward(self, x):
                return x

        impl = _DispersionReductionCore(epsilon=0.1, steps=2, alpha=0.05, layer_indices=[0])
        x0 = torch.full((1, 3, 32, 32), 0.5)
        model = _TinyModel()
        out_a = impl.apply_to_tensor(x0.clone(), model, seed=1)
        out_b = impl.apply_to_tensor(x0.clone(), model, seed=2)
        self.assertFalse(
            torch.allclose(out_a, out_b), "Different seeds must give different DR output"
        )

    def test_detection_conf_threshold_constant_visible(self) -> None:
        """_DETECTION_CONF_THRESHOLD must be a named constant in both square and cw modules."""
        from lab.attacks import cw_adapter, square_adapter

        self.assertEqual(square_adapter._DETECTION_CONF_THRESHOLD, 0.1)
        self.assertEqual(cw_adapter._DETECTION_CONF_THRESHOLD, 0.1)

    def test_fgsm_uses_contract_objective_constants(self) -> None:
        """FGSM loss function must branch on contract constants, not raw string literals."""
        import inspect

        import lab.attacks.fgsm_adapter as fgsm_mod

        source = inspect.getsource(fgsm_mod.FGSMAttack._compute_loss)
        # Must reference the contract constant, not the bare string
        self.assertIn("ATTACK_OBJECTIVE_TARGET_CLASS", source)
        self.assertIn("ATTACK_OBJECTIVE_CLASS_HIDE", source)
        self.assertNotIn('"target_class_misclassification"', source)
        self.assertNotIn('"class_conditional_hiding"', source)

    def test_deepfool_uses_contract_objective_constants(self) -> None:
        """DeepFool _detection_confidence must use contract constants, not raw strings."""
        import inspect

        import lab.attacks.deepfool_adapter as df_mod

        source = inspect.getsource(df_mod.DeepFoolAttack._detection_confidence)
        self.assertIn("ATTACK_OBJECTIVE_TARGET_CLASS", source)
        self.assertIn("ATTACK_OBJECTIVE_CLASS_HIDE", source)
        self.assertNotIn('"target_class_misclassification"', source)
        self.assertNotIn('"class_conditional_hiding"', source)

    def test_cw_metadata_includes_confidence_used_false(self) -> None:
        """CW _apply_to_tensor metadata must include confidence_used=False."""
        from lab.attacks.cw_adapter import CWAttack

        model = _DummyCWModel()
        attack = CWAttack(c=1.0, max_iter=2, lr=0.01, binary_search_steps=1, early_stop=False)
        x = torch.zeros(1, 3, 64, 64)
        with mock.patch.object(
            CWAttack,
            "_count_detections",
            side_effect=[0],  # baseline=0 → skipped path
        ):
            _, meta = attack._apply_to_tensor(x, model)
        # skipped path does not include confidence_used
        # Test the non-skipped path instead
        with mock.patch.object(
            CWAttack,
            "_count_detections",
            side_effect=[5] + [3] * 20,
        ):
            _, meta = attack._apply_to_tensor(x, model)
        self.assertIn("confidence_used", meta)
        self.assertFalse(meta["confidence_used"])


if __name__ == "__main__":
    unittest.main()
