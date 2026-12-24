# YOLO-Bad-Triangle

**The question:** can an object detector be made robust against an attacker who keeps adapting? If not, how fast does each defense fall, and why?

This is the lab for finding out. It attacks a detector, defends or hardens it, attacks it again with full knowledge of the defense, and scores each study by rules written down before it starts. Hardened models have had one such round so far; three rounds in a row are the next step, under [a rule that is already fixed](docs/rules/curve_v1_rule_2026-12-23.md). So far that means Ultralytics YOLO models, the person class, and digital adversarial patches: small squares pasted on a person that make a detector miss them.

It began as a capstone project (spring 2026) and has been a personal research project since November 2026.

## Start here

| To see | Go to |
|---|---|
| What was found, with the weak spots | [Results so far](#results-so-far-december-2026), below |
| One number from below, repeated on your side: free, in a browser | [This Colab notebook](https://colab.research.google.com/github/Cmaddock99/YOLO-Bad-Triangle/blob/main/notebooks/reproduce_w30_b80_coco150.ipynb) (Runtime → Run all) |
| How a defense gets scored, and what counts as "holds" | [`docs/ADAPTIVE_EVALUATION_PROTOCOL.md`](docs/ADAPTIVE_EVALUATION_PROTOCOL.md) |
| What the next study will do and what will count, fixed before it starts | [`docs/rules/`](docs/rules/README.md) |
| The code | [What's in the lab](#whats-in-the-lab) and [Quick start](#quick-start) |
| The rule each main study was held to, the Colab notebooks and 136 paper notes | [Patch_Yolo](https://github.com/Cmaddock99/Patch_Yolo), the record of the patch studies |

New code lands in this repo. Patch_Yolo stays up as the study record.

## Results so far (December 2026)

Scores are person AP50. **Damage** is how many AP50 points a patch takes away. **Protection left** is the share of the original patch's damage to the stock model that is still blocked when the attacker comes back with the strongest patch tried: 100% means the patch does nothing, 0% means no better than the undefended model.

| Step | Result |
|---|---|
| **Attack.** One patch that hides any person from YOLO26n | INRIA test 0.962 → **0.562** (a plain grey square of the same size: 0.924). COCO test 0.742 → **0.489** (grey: 0.574). |
| **Simple defenses.** JPEG, bit depth, median filter, denoiser | Win back 0 to 2 points. |
| **Learned defense.** A patch finder that erases what it marks | Undid 97% / 69% of the damage (INRIA / COCO) from that fixed patch. **Then a patch was trained through the defense, and its gain fell from 39.0 to 2.2 points on INRIA and from 17.4 to 1.5 on COCO.** Retraining the finder against such attacks kept only about a quarter of its protection. |
| **Hardening.** YOLO26n fine-tuned against 64 patches that keep attacking it, then 40% of it blended into the stock weights (`b40`) | Final exam, 400 locked Open Images photos scored once: no cost on normal photos (+0.5 points, 95% range −0.2 to +1.2). **Protection left: 44% (39 to 49)** against the strongest patch, which was trained against `b40` itself. That is a partial defense: it blocks less than half. |
| **Stronger hardening.** The same recipe with the stock model as a teacher, 80% blended (`w30_b80`) | Against the worst of 12 patches, 6 of them trained on it, with a patch on every labelled person (practice photos): **protection left 60% (55 to 66)** on INRIA and **46% (36 to 56)** on COCO. An earlier, easier test (one patch, patches only where the stock model finds people, test photos) gave 85% and 45%. It costs 1.8 points on normal COCO test photos, more than the 1 point allowed. |

**What these numbers don't show.** Read them with the results.

- **"Held against these attacks" is not "robust".** The attacks so far used one patch shared by everyone, few restarts, and a gradient-free check that turned out to be weak. A stronger attacker will probably do better.
- **Size matters a lot.** The hardened models were trained and tested with patches 0.25 of a person's height. At 0.35, `b40` blocks only 17% (INRIA) and 33% (COCO) of the damage on practice photos.
- **Stricter placement lowers the numbers.** With a patch on every labelled person, against the worst of 12 patches on practice photos, `b40` has 38% (INRIA) and 35% (COCO) protection left; `w30_b80` has 60% and 46%. All new results use this placement and aren't comparable with the older rows of the table above.
- **Covering a person costs points by itself.** A plain grey square of the same size already takes `b40` down to 80% (INRIA) and 60% (COCO) protection left, so those are the most any defense of this kind could show.
- **Re-training the patch helps the attacker more against the stronger model.** Against `b40` a re-trained patch does about 15% more damage than the original. Against `w30_b80` it does 75% to 98% more, though `w30_b80` still ends ahead.
- **The INRIA and COCO test photos helped choose between models,** so they count as development data. Only the locked exam is a clean test.
- **Digital patches only,** on one model family. Nothing in these studies was printed or filmed.
- The hardened models were fine-tuned on photos from COCO val2017, so their scores can't be compared with papers that report on it.

**How the studies are run.** Practice photos decide; exam photos confirm, once per study. Each main study's pass/fail rule is committed before its training starts. For the studies above that was in the private working repo, so the dates here are later. The rules for the next two are [public before their first run](docs/rules/README.md). Ranges are paired bootstraps over photos. AI assistants (mostly Claude) help write the code and draft the rules; the author approves each rule before it takes effect.

## What's in the lab

- **Attacks** as plugins: patches (one for everyone, or one per photo), FGSM, PGD, EOT-PGD, DeepFool, CW, Square and others.
- **Patch training** ([`src/lab/patch_training/`](src/lab/patch_training/)): the universal and per-photo patch trainers, with gradients or by random search. Entry points: [`scripts/training/train_universal_patch.py`](scripts/training/train_universal_patch.py), [`scripts/training/attack_photos.py`](scripts/training/attack_photos.py).
- **Patch placement** ([`src/lab/placement/`](src/lab/placement/)): where a patch goes on a person, from labels or from what a detector finds.
- **Defenses** as plugins: the learned patch finder, a training-free localiser, and blur/JPEG-style filters.
- **Hardening** ([`src/lab/fortify/`](src/lab/fortify/), [`scripts/training/train_fortify.py`](scripts/training/train_fortify.py)): fine-tuning against a pool of patches that keep attacking, with an optional clean teacher and a range of patch sizes. Weight blending: [`scripts/analysis/blend_weights.py`](scripts/analysis/blend_weights.py).
- **Gradients through a model's reported scores** ([`src/lab/models/gradients.py`](src/lab/models/gradients.py)): refuses model heads it doesn't know instead of returning numbers that only look like gradients. It can't catch every wrong gradient, so each attack is also measured against same-size random noise.
- **Scoring** ([`scripts/analysis/`](scripts/analysis/)): grey-square and shuffled-pixel controls, paired bootstrap ranges, a check for patches that get mistaken for people.

**Attacks on YOLO26**

- YOLO26 reports its detections without a gradient. For FGSM, PGD and EOT-PGD, set `gradient_path: scores` in the attack's `params` to follow the scores the detector reports. The default, `legacy`, stays so that older runs repeat; on YOLO26 it is weaker than it should be and logs a warning. On 8 practice photos, PGD took the top person score from 0.82 to 0.64 with `legacy` and to 0.12 with `scores`.
- DeepFool, CW and the two masked FGSM attacks don't have that option. In the same check (4 photos) DeepFool still worked and CW barely moved the score. A weak result there from CW or a masked FGSM says nothing about the model.
- Square was rebuilt in December 2026 to match the published attack, and it now stays within its per-pixel limit. Square numbers from before that don't compare with new ones.

To repeat the check: [`scripts/diagnostics/yolo26_attack_check.py`](scripts/diagnostics/yolo26_attack_check.py).

**To repeat one number:** `python scripts/reproduce_number.py`, or [the same in Colab](https://colab.research.google.com/github/Cmaddock99/YOLO-Bad-Triangle/blob/main/notebooks/reproduce_w30_b80_coco150.ipynb). It downloads the hardened model `w30_b80`, two patches and 150 COCO photos, checks every file against its checksum, runs the four scores behind "46% protection left on COCO" and compares them with the published ones. The model and the patches are in the release [`check-w30_b80-coco150`](https://github.com/Cmaddock99/YOLO-Bad-Triangle/releases/tag/check-w30_b80-coco150); [where they come from](configs/reproduce/CREDITS.md). `b40` and the other patches aren't public yet.

**To reproduce the rest:** the photo sets aren't included. The `scripts/make_*` scripts rebuild them from the public INRIA, COCO and Open Images downloads, and `ultralytics` downloads the model weights on first use. This is a trimmed copy of the working lab: past run outputs and presentation files stay out.

## Quick start

Requires **Python 3.11** by default; **Python 3.13** is also supported (see [`requirements.txt`](requirements.txt)).

```bash
python3.11 -m venv .venv  # preferred; python3.13 also supported
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export PYTHONPATH=src       # Windows: set PYTHONPATH=src
python scripts/run_unified.py run-one \
  --config configs/ci_demo.yaml \
  --set runner.output_root=outputs/framework_runs/local \
  --set runner.run_name=demo
```

The CI demo uses the same config shape as [`.github/workflows/ci.yml`](.github/workflows/ci.yml) / [`scripts/ci/run_repo_quality_gate.py`](scripts/ci/run_repo_quality_gate.py): [`configs/ci_demo.yaml`](configs/ci_demo.yaml) with a tiny image budget.

For matrix sweeps and HTML reports:

```bash
python scripts/run_unified.py sweep --help
```

Canonical single-run engine: [`src/lab/runners/run_experiment.py`](src/lab/runners/run_experiment.py) (`UnifiedExperimentRunner`). Entrypoints: [`scripts/run_unified.py`](scripts/run_unified.py), [`scripts/sweep_and_report.py`](scripts/sweep_and_report.py).

## Attack, defend, and “fortify”

| Layer | What runs it | Notes |
|--------|----------------|--------|
| **Attack** | `attack.apply` in the runner | Registered via [`src/lab/attacks/framework_registry.py`](src/lab/attacks/framework_registry.py) (plugins under `lab.plugins.core/extra.attacks`). |
| **Defend** | `defense.preprocess` / `defense.postprocess` | [`src/lab/defenses/framework_registry.py`](src/lab/defenses/framework_registry.py). |
| **Model** | `model.predict` | [`src/lab/models/framework_registry.py`](src/lab/models/framework_registry.py). |
| **Fortify (training / cycles)** | Outside the per-image runner | Phased automation in [`scripts/automation/auto_cycle.py`](scripts/automation/auto_cycle.py); training helpers under [`scripts/training/`](scripts/training/). This is the closest end-to-end “strengthen the stack” loop; it is **not** a third transform inside `UnifiedExperimentRunner`. |

**Pipeline order (runner):** `attack.apply` → `defense.preprocess` → `model.predict` → `defense.postprocess` ([`src/lab/config/contracts.py`](src/lab/config/contracts.py), `CURRENT_PIPELINE_TRANSFORM_ORDER`). The runner always uses this order; `defense_then_attack` exists for **reporting and cycle metadata** (`LEGACY_PIPELINE_TRANSFORM_ORDER`), not as a selectable runner mode today.

**`fortify_mode` in profiles:** Required in [`configs/pipeline_profiles.yaml`](configs/pipeline_profiles.yaml) and merged into resolved config ([`src/lab/config/profiles.py`](src/lab/config/profiles.py)). It describes **how the lab intends to use** ranking/tuning/validation (e.g. via `auto_cycle`); it does **not** toggle transforms inside a single `run-one` invocation.

## Plugins vs compatibility shims

Canonical implementations live under [`src/lab/plugins/`](src/lab/plugins/) (`core` vs `extra`). Many modules under [`src/lab/attacks/`](src/lab/attacks/) are **thin re-exports** (e.g. `fgsm_adapter.py` → `lab.plugins.core.attacks.fgsm_adapter`) so older import paths keep working. Prefer `lab.plugins…` for new code.

## Quality gates

- Tests: `pytest -q` from repo root with `PYTHONPATH=src`.
- Artifact + schema gate: [`scripts/ci/validate_outputs.py`](scripts/ci/validate_outputs.py) (metrics, run summary, legacy CSV, **predictions.jsonl** line records, and optional **`framework_run_summary.csv`** under `--framework-report-dir` when passed with `--require-schema`).

## `outputs/` and version control

Runs write under `outputs/framework_runs/`, sweeps under `outputs/framework_reports/`, and automation under paths like `outputs/cycle_*`. In the public repo these are treated as **generated local artifacts**, not committed deliverables. [`scripts/ci/check_tracked_outputs.py`](scripts/ci/check_tracked_outputs.py) enforces that policy.

## Dev dependencies

```bash
pip install -r requirements-dev.txt
```

Then `ruff`, `mypy`, and full CI-parity checks are available via [`scripts/ci/run_repo_quality_gate.py`](scripts/ci/run_repo_quality_gate.py) (`--lane ci`).

## License

[AGPL-3.0](LICENSE), the same license as the Ultralytics library this lab is built on. You may use, change and share the code, for commercial work too. If you pass it on, changed or not, or let people use a changed version over a network, you have to offer them the source under the same license.

Three parts have their own terms:

- [`src/lab/defenses/residual_localiser.py`](src/lab/defenses/residual_localiser.py) includes code by Christian David Varela under the MIT License. The notice is in the file.
- [`coco/val2017_subset500/instances_val2017_subset500.json`](coco/val2017_subset500/instances_val2017_subset500.json) is a 500-photo subset of the COCO 2017 annotations, by the COCO Consortium, under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- The two patches in the release `check-w30_b80-coco150` were trained starting from the TC-EGA patch of Hu et al. 2022 (MIT). The notice is in [`configs/reproduce/CREDITS.md`](configs/reproduce/CREDITS.md), which also credits the COCO person boxes.

Photos, models and other packages that the scripts download keep their own licenses.

Copyright © 2026 Cmaddock99.
