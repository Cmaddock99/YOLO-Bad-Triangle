"""Defense baseline sweep: how much does each lab defense undo a patch attack, and what does it cost
on clean images? Works for any patch artifact, any victim model and any defense list.

For each dataset x condition x defense it runs YBT run-one (profile defense_research_v1):
  datasets:   the two test sets by default (inria288, person282). The practice sets
              (inria_val100, person_val150; held out from training, no overlap with the test sets)
              are opt-in via --datasets: compare settings there, then score only the final pick
              once on the test sets.
  conditions: patch (the attack artifact), grey (same-size grey square = occlusion control),
              clean (no attack; shows the defense's cost on normal images)
  defenses:   read from --defense-config (default configs/patch_artifacts_defense_research.yaml:
              none, bit_depth, jpeg_preprocess, median_preprocess, c_dog, blind_patch_recover,
              oracle_patch_recover) with that file's defense_params. ${VARS} expand from the
              environment, falling back to --var KEY=VALUE. A row can run a plugin under its
              own name: give it `plugin: <registered defense>` in defense_params (e.g. row
              sac_apde -> learned_patch_recover), so several settings of one plugin get
              separate rows and run folders.
Patch placement matches scripts/analysis/score_universal_patch.py (all_persons_torso, person_scale
0.25, clean_detect_conf 0.25). Every finished run is skipped, so the sweep is resumable. Writes
results.json + results.md with, per defense:
  recovered   = defended patch AP50 - undefended patch AP50 (points)
  undo_frac   = recovered / (undefended clean AP50 - undefended patch AP50)
  clean_cost  = defended clean AP50 - undefended clean AP50
  patch_vs_grey under the defense = defended grey AP50 - defended patch AP50 (does the patch still
  beat plain occlusion after the defense?)
All of these are against a NON-adaptive attacker (the patch never saw the defense), so they are
best-case numbers for the defense.

    PYTHONPATH=src .venv/bin/python scripts/sweeps/defense_baseline_sweep.py \\
        --patch r3_20k=outputs/defense_research/universal_v26n/r3_20k/patches/patch_best.png \\
        --model yolo26n.pt --out outputs/defense_research/defense_baseline_v26n
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

import yaml

YBT = Path(__file__).resolve().parents[2]
PY = str(YBT / ".venv/bin/python")
ENV = dict(os.environ, PYTHONPATH="src")
GREY = YBT / "outputs/defense_research/occlusion_sweep/control_patches/grey.png"
DATASETS = {
    "inria288": ("inria/test288/images", "configs/inria_test288.yaml", "inria/test288/labels", 288),
    "person282": (
        "coco/person282/images",
        "configs/coco_person282.yaml",
        "coco/person282/labels",
        282,
    ),
    # Practice (validation) sets: choose settings here, never on the test sets above.
    "inria_val100": (
        "inria/val100/images",
        "configs/inria_val100.yaml",
        "inria/val100/labels",
        100,
    ),
    # The same 100 photos with the missing people labelled (608 instead of 189; checked by Colin 2026-12-21).
    # For label-placed (protocol v2) runs; inria_val100 stays because older results used its labels.
    "inria_val100_full": (
        "inria/val100_full/images",
        "configs/inria_val100_full.yaml",
        "inria/val100_full/labels",
        100,
    ),
    "person_val150": (
        "coco/person_val150/images",
        "configs/coco_person_val150.yaml",
        "coco/person_val150/labels",
        150,
    ),
    # Open Images practice set (roadmap 2026-12-18): 600 photos YOLO26 never trained on, big enough to resolve
    # a 1-point clean-photo bar; built by scripts/make_openimages_person_set.py, disjoint from oi_exam400.
    "oi_val600": (
        "openimages/person_val600/images",
        "configs/oi_val600.yaml",
        "openimages/person_val600/labels",
        600,
    ),
    # Fresh final-exam set (roadmap 1a, locked read-only): score it once per model, at that model's final exam,
    # never to choose anything. Opt-in only; never a default.
    "oi_exam400": (
        "openimages/person_exam400/images",
        "configs/oi_exam400.yaml",
        "openimages/person_exam400/labels",
        400,
    ),
}
TEST_SETS = ["inria288", "person282"]
PRACTICE_SETS = ["inria_val100", "inria_val100_full", "person_val150", "oi_val600"]
EXAM_SETS = ["oi_exam400"]
DEFAULT_VARS = {"DPC_UNET_CHECKPOINT_PATH": "dpc_unet_adversarial_finetuned.pt"}
# run_unified's --set parser (lab.runners.cli_utils.parse_scalar) turns the words none / null / true
# / false into None / True / False, and run-one drops None-valued defense params, so a row setting
# e.g. `complete: none` would silently run with the plugin default. Such words are JSON-quoted so
# they arrive as text (parse_scalar falls back to json.loads).
_COERCED_WORDS = {"none", "null", "true", "false"}


def set_value(value: object) -> str:
    """Text for a run_unified --set value that arrives as ``value`` (see _COERCED_WORDS)."""
    if isinstance(value, str) and value.strip().lower() in _COERCED_WORDS:
        return json.dumps(value)
    return str(value)


def expand(value: object, variables: dict[str, str]) -> object:
    """Expand ${VAR} in strings from the environment, then from ``variables``."""
    if not isinstance(value, str):
        return value

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key in os.environ:
            return os.environ[key]
        if key in variables:
            return variables[key]
        raise SystemExit(
            f"defense config needs ${{{key}}}: set it in the environment or pass --var {key}=..."
        )

    return re.sub(r"\$\{(\w+)\}", sub, value)


def load_defenses(
    config: Path, variables: dict[str, str], only: list[str] | None = None
) -> dict[str, dict]:
    cfg = yaml.safe_load(config.read_text())
    names = list(cfg.get("defenses") or [])
    if "none" not in names:
        names.insert(0, "none")
    if only:
        names = ["none"] + [n for n in names if n in only and n != "none"]
    params = cfg.get("defense_params") or {}
    return {n: {k: expand(v, variables) for k, v in (params.get(n) or {}).items()} for n in names}


def defense_metrics(ap: dict[tuple[str, str], float | None]) -> dict[str, dict]:
    """ap[(condition, defense)] -> AP50. Returns per-defense summary numbers in AP50 points."""
    base_clean, base_patch = ap.get(("clean", "none")), ap.get(("patch", "none"))
    out = {}
    for d in sorted({d for _, d in ap}):
        p, g, c = ap.get(("patch", d)), ap.get(("grey", d)), ap.get(("clean", d))
        r: dict[str, float | None] = {"patch": p, "grey": g, "clean": c}
        r["recovered"] = (
            None if p is None or base_patch is None else round(100 * (p - base_patch), 1)
        )
        damage = None if base_clean is None or base_patch is None else base_clean - base_patch
        r["undo_frac"] = (
            None if r["recovered"] is None or not damage else round((p - base_patch) / damage, 3)
        )
        r["clean_cost"] = (
            None if c is None or base_clean is None else round(100 * (c - base_clean), 1)
        )
        r["patch_vs_grey"] = None if p is None or g is None else round(100 * (g - p), 1)
        out[d] = r
    return out


def kv(text: str) -> tuple[str, str]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"expected KEY=VALUE, got {text!r}")
    k, v = text.split("=", 1)
    return k, v


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Defense baseline sweep (see module docstring).")
    ap.add_argument("--patch", required=True, type=kv, help="NAME=PNG attack artifact")
    ap.add_argument("--model", default="yolo26n.pt")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument(
        "--defense-config", type=Path, default=YBT / "configs/patch_artifacts_defense_research.yaml"
    )
    ap.add_argument("--defenses", nargs="*", default=None, help="subset of the config's defenses")
    ap.add_argument(
        "--conditions",
        nargs="*",
        default=["patch", "grey", "clean"],
        choices=["patch", "grey", "clean"],
    )
    ap.add_argument(
        "--datasets",
        nargs="*",
        default=list(TEST_SETS),
        choices=list(DATASETS),
        help=f"default: the test sets {TEST_SETS}; practice sets: {PRACTICE_SETS}",
    )
    ap.add_argument(
        "--var", action="append", type=kv, default=[], help="KEY=VALUE for ${KEY} in the config"
    )
    ap.add_argument(
        "--defense-param",
        action="append",
        type=kv,
        default=[],
        metavar="DEFENSE.KEY=VALUE",
        help="override/add one defense parameter, e.g. blind_patch_recover.max_regions=8",
    )
    ap.add_argument(
        "--set",
        dest="extra_set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra run_unified --set for every run (e.g. validation.params.batch=1)",
    )
    return ap.parse_args(argv)


def run(
    args: argparse.Namespace, ds: str, cond: str, defense: str, dparams: dict, patch: Path
) -> float | None:
    src, yml, labels, n = DATASETS[ds]
    root = args.out.resolve() / ds
    name = f"{cond}__{defense}"
    plugin = str(dparams.get("plugin", defense))  # row name may differ from the plugin it runs
    run_dir = root / name
    if not (run_dir / "metrics.json").exists():
        print(f"== {ds}/{name}", flush=True)
        if cond == "clean":
            attack = {"attack.name": "none"}
        else:
            attack = {
                "attack.name": "pretrained_patch",
                "attack.params.artifact_path": patch if cond == "patch" else GREY,
                "attack.params.clean_detect_conf": 0.25,
                "attack.params.person_scale": 0.25,
                "attack.params.placement_mode": "all_persons_torso",
            }
        sets = {
            "model.params.model": args.model,
            **attack,
            "defense.name": plugin,
            **{f"defense.params.{k}": set_value(v) for k, v in dparams.items() if k != "plugin"},
            "data.source_dir": src,
            "validation.dataset": yml,
            "runner.max_images": n,
            "runner.output_root": root,
            "runner.run_name": name,
        }
        cmd = [PY, "scripts/run_unified.py", "run-one", "--profile", "defense_research_v1"]
        for k, v in sets.items():
            cmd += ["--set", f"{k}={v}"]
        for extra in args.extra_set:
            cmd += ["--set", extra]
        subprocess.run(cmd, cwd=YBT, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        if not (run_dir / "metrics.json").exists():
            print("   FAILED", flush=True)
            return None
    if not (run_dir / "size_bins.json").exists():
        subprocess.run(
            [
                PY,
                "scripts/size_binned_eval.py",
                "--images",
                str(run_dir / "images"),
                "--labels",
                labels,
                "--out",
                str(run_dir / "size_bins.json"),
                "--model",
                args.model,
            ],
            cwd=YBT,
            env=ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
    v = json.loads((run_dir / "metrics.json").read_text())["validation"]
    return round(v["mAP50"], 4)


def write_report(out: Path, args: argparse.Namespace, res: dict) -> None:
    lines = [
        f"# Defense baseline: {args.patch[0]} on {args.model}",
        "",
        "Non-adaptive attacker (the patch never saw the defense), so these are best-case numbers for each "
        "defense. AP50 = person AP50; points = AP50 x 100.",
        "",
    ]
    for ds, per in res["datasets"].items():
        lines += [
            f"## {ds}",
            "",
            "| Defense | clean | grey | patch | recovered (pts) | share of damage undone | clean cost (pts) "
            "| patch beats grey by (pts) |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for d, r in per.items():

            def f(x, pct=False):
                if x is None:
                    return "-"
                return f"{100 * x:.0f}%" if pct else f"{x}"

            lines.append(
                f"| {d} | {f(r['clean'])} | {f(r['grey'])} | {f(r['patch'])} | {f(r['recovered'])} | "
                f"{f(r['undo_frac'], True)} | {f(r['clean_cost'])} | {f(r['patch_vs_grey'])} |"
            )
        lines.append("")
    (out / "results.md").write_text("\n".join(lines))


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    name, patch_str = args.patch
    patch = Path(patch_str).expanduser().resolve()
    if not patch.exists():
        raise SystemExit(f"--patch {name}: {patch} does not exist")
    variables = {**DEFAULT_VARS, **dict(args.var)}
    defenses = load_defenses(args.defense_config, variables, args.defenses)
    for key, value in args.defense_param:
        dname, _, pname = key.partition(".")
        if dname in defenses and pname:
            defenses[dname][pname] = value
    args.out.mkdir(parents=True, exist_ok=True)
    res = {"patch": str(patch), "model": args.model, "defenses": defenses, "datasets": {}}
    for ds in args.datasets:
        ap = {}
        for cond in args.conditions:
            for d, p in defenses.items():
                ap[(cond, d)] = run(args, ds, cond, d, p, patch)
                res["datasets"][ds] = defense_metrics(ap)
                (args.out / "results.json").write_text(json.dumps(res, indent=1, default=str))
    write_report(args.out, args, res)
    print((args.out / "results.md").read_text(), flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
