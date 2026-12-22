"""Pick a defense setting on the practice sets with a rule fixed before the run.

Reads defense_baseline_sweep.py results.json files from the PRACTICE sets, one per attack patch.
The first --results is the main attack and must include the clean condition. Candidate rows are
compared with the current row:

  won back   = defended patch AP50 - undefended patch AP50, in points (the sweep's "recovered")
  clean cost = defended clean AP50 - undefended clean AP50, in points

A candidate is eligible only if all of these hold:
  1. its clean cost is no worse than -MAX_CLEAN_COST on every practice set;
  2. on GAIN_SET it wins back at least MIN_GAIN points more than the current row (main attack);
  3. on every other practice set it wins back at most MAX_DROP points less than the current row
     (main attack);
  4. for every extra attack, its won back averaged over the practice sets is at most MAX_DROP
     points below the current row's.
The pick is the eligible candidate with the most won back on GAIN_SET (ties: more won back
averaged over the practice sets, then the order given). With no eligible candidate the current
row stays. Writes selection.json and selection.md to --out. Test-set results are refused: score
only the pick on the test sets, once.

    PYTHONPATH=src .venv/bin/python scripts/analysis/pick_defense_setting.py \\
        --results r3_20k=E/r3_20k/results.json --results advcloak=E/advcloak/results.json \\
        --current sac_ft --candidates sac_ft_b4 sac_ft_n0 --gain-set person_val150 --out E
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean
from typing import Any

TEST_SETS = {"inria288", "person282", "oi_exam400"}  # oi_exam400: the locked fresh exam set


def kv(text: str) -> tuple[str, str]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"expected NAME=PATH, got {text!r}")
    name, value = text.split("=", 1)
    return name, value


def row_numbers(results: dict[str, dict], row: str) -> dict[str, Any]:
    """Won back and clean cost per practice set (main attack) + mean won back per extra attack."""
    names = list(results)
    out: dict[str, Any] = {"won_back": {}, "clean_cost": {}, "extra_mean_won_back": {}}
    for ds, per in results[names[0]]["datasets"].items():
        r = per.get(row) or {}
        out["won_back"][ds] = r.get("recovered")
        out["clean_cost"][ds] = r.get("clean_cost")
    for name in names[1:]:
        vals = [(per.get(row) or {}).get("recovered") for per in results[name]["datasets"].values()]
        nums = [float(v) for v in vals if v is not None]
        complete = bool(vals) and len(nums) == len(vals)
        out["extra_mean_won_back"][name] = round(mean(nums), 2) if complete else None
    return out


def _complete(n: dict[str, Any]) -> bool:
    values = [*n["won_back"].values(), *n["clean_cost"].values()]
    values += list(n["extra_mean_won_back"].values())
    return all(v is not None for v in values)


def reasons_against(
    current: dict[str, Any],
    cand: dict[str, Any],
    gain_set: str,
    min_gain: float,
    max_clean_cost: float,
    max_drop: float,
) -> list[str]:
    """Why a candidate is not eligible (empty list = eligible)."""
    if not _complete(cand):
        return ["incomplete: some runs are missing"]
    why = []
    for ds, cost in cand["clean_cost"].items():
        if cost < -max_clean_cost:
            why.append(f"clean cost {cost:+.1f} pts on {ds} (limit -{max_clean_cost:g})")
    gain = round(cand["won_back"][gain_set] - current["won_back"][gain_set], 1)
    if gain < min_gain:
        why.append(f"wins back {gain:+.1f} pts vs current on {gain_set} (needs +{min_gain:g})")
    for ds, won in cand["won_back"].items():
        drop = round(won - current["won_back"][ds], 1)
        if ds != gain_set and drop < -max_drop:
            why.append(f"wins back {drop:+.1f} pts vs current on {ds} (limit -{max_drop:g})")
    for name, won in cand["extra_mean_won_back"].items():
        drop = round(won - current["extra_mean_won_back"][name], 1)
        if drop < -max_drop:
            why.append(f"{name}: mean won back {drop:+.1f} pts vs current (limit -{max_drop:g})")
    return why


def pick(
    results: dict[str, dict],
    current: str,
    candidates: list[str],
    gain_set: str,
    min_gain: float = 1.0,
    max_clean_cost: float = 2.0,
    max_drop: float = 2.0,
    allow_test_sets: bool = False,
) -> dict[str, Any]:
    if not results:
        raise SystemExit("need at least one --results file")
    sets = {ds for res in results.values() for ds in res["datasets"]}
    test_sets = sorted(sets & TEST_SETS)
    if test_sets and not allow_test_sets:
        raise SystemExit(f"refusing test-set results {test_sets}: pick on the practice sets")
    main = next(iter(results))
    if gain_set not in results[main]["datasets"]:
        raise SystemExit(f"--gain-set {gain_set} is not in the {main} results")
    cur = row_numbers(results, current)
    if not _complete(cur):
        raise SystemExit(f"current row {current} has missing runs: {cur}")
    rows: dict[str, Any] = {current: {**cur, "eligible": None, "reasons": ["current setting"]}}
    ranked = []
    for i, cand in enumerate(candidates):
        n = row_numbers(results, cand)
        why = reasons_against(cur, n, gain_set, min_gain, max_clean_cost, max_drop)
        rows[cand] = {**n, "eligible": not why, "reasons": why}
        if not why:
            ranked.append((n["won_back"][gain_set], mean(n["won_back"].values()), -i, cand))
    chosen = max(ranked)[-1] if ranked else current
    return {
        "rule": {
            "gain_set": gain_set,
            "min_gain": min_gain,
            "max_clean_cost": max_clean_cost,
            "max_drop": max_drop,
            "main_attack": main,
            "extra_attacks": list(results)[1:],
            "defined_in": "scripts/analysis/pick_defense_setting.py (module docstring)",
        },
        "current": current,
        "candidates": candidates,
        "rows": rows,
        "eligible": [r[-1] for r in sorted(ranked, reverse=True)],
        "pick": chosen,
        "changed": chosen != current,
    }


def write_markdown(selection: dict[str, Any], path: Path) -> None:
    rule = selection["rule"]
    first = selection["rows"][selection["current"]]
    sets = [rule["gain_set"]] + [ds for ds in first["won_back"] if ds != rule["gain_set"]]
    extras = rule["extra_attacks"]
    head = (
        ["row"]
        + [f"won back {ds}" for ds in sets]
        + [f"clean cost {ds}" for ds in sets]
        + [f"{e} mean won back" for e in extras]
        + ["eligible", "notes"]
    )
    lines = [
        "# Defense setting pick (practice sets)",
        "",
        f"Main attack: {rule['main_attack']}. Points = AP50 x 100. Rule (fixed before the run): "
        f"eligible if clean cost >= -{rule['max_clean_cost']:g} on every set, won back on "
        f"{rule['gain_set']} >= current + {rule['min_gain']:g}, and no drop of more than "
        f"{rule['max_drop']:g} vs current on the other set(s) or in the extra attacks' mean won "
        f"back. Pick = most won back on {rule['gain_set']}.",
        "",
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
    ]
    for row, n in selection["rows"].items():
        eligible = {None: "current", True: "yes", False: "no"}[n["eligible"]]
        cells = (
            [row]
            + [str(n["won_back"][ds]) for ds in sets]
            + [str(n["clean_cost"][ds]) for ds in sets]
            + [str(n["extra_mean_won_back"][e]) for e in extras]
            + [eligible, "; ".join(n["reasons"]) if n["eligible"] is False else ""]
        )
        lines.append("| " + " | ".join(cells) + " |")
    verdict = "changed" if selection["changed"] else "unchanged: keep the current setting"
    lines += ["", f"**Pick:** {selection['pick']} ({verdict}).", ""]
    path.write_text("\n".join(lines))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Pick a defense setting (see module docstring).")
    ap.add_argument("--results", action="append", type=kv, required=True, metavar="NAME=PATH")
    ap.add_argument("--current", required=True)
    ap.add_argument("--candidates", nargs="+", required=True)
    ap.add_argument("--gain-set", required=True)
    ap.add_argument("--min-gain", type=float, default=1.0)
    ap.add_argument("--max-clean-cost", type=float, default=2.0)
    ap.add_argument("--max-drop", type=float, default=2.0)
    ap.add_argument("--allow-test-sets", action="store_true")
    ap.add_argument("--out", required=True, type=Path)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    results = {name: json.loads(Path(p).read_text()) for name, p in args.results}
    selection = pick(
        results,
        args.current,
        args.candidates,
        args.gain_set,
        min_gain=args.min_gain,
        max_clean_cost=args.max_clean_cost,
        max_drop=args.max_drop,
        allow_test_sets=args.allow_test_sets,
    )
    selection["results_files"] = {name: str(Path(p).resolve()) for name, p in args.results}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "selection.json").write_text(json.dumps(selection, indent=1))
    write_markdown(selection, args.out / "selection.md")
    print((args.out / "selection.md").read_text(), flush=True)


if __name__ == "__main__":
    main()
