"""Analyse a published-patch transfer sweep (APDE-style) for any model.

Generalised from outputs/defense_research/apde_transfer/analyze_apde.py (2026-11-22 v8n run; the
2026-11-23 yolo26n run used a hand-edited copy). Usage:

    python scripts/analysis/analyze_patch_sweep.py --sweep-dir outputs/defense_research/apde_transfer_v26n \
        --baseline-dir outputs/defense_research/baseline_v26n --model-label yolo26n

The baseline dir must hold clean_<tag>_inria288 / clean_<tag>_person282 (tag from --clean-prefix,
default: the baseline dir name with "baseline_" replaced by "clean_").


Reads summary.json + patch_only_fp.json in this folder and the clean baselines, writes
results.json and results.md. All gains are in AP50 points (x100). Positive gain over grey = the
patch hurts the model more than a plain grey square of the same size at the same place.
Primary metric: Ultralytics person mAP50 (metrics.json). Bin metrics come from size_bins.json.
Verdict rule: a published patch "clearly beats occlusion" if, on INRIA, gain over grey >= 5 AND
gain over its own pixel-shuffled control >= 5.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

OUT = Path(".")  # set by main() from --sweep-dir
CLEAN: dict[str, Path] = {}
MODEL_LABEL = "model"
BINS = ["large_ge40", "medium_20_40", "small_10_20", "tiny_lt10"]
FP_FLAG = 0.10
THRESH = 5.0


def pts(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(100 * x, 1)


def binap(row, b):
    v = row.get("bins", {}).get(b, {}).get("AP50")
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else v


def diff(a, b):
    return None if a is None or b is None else round(100 * (a - b), 1)


def rec(row, b="all"):
    v = row.get("bins", {}).get(b, {}).get("recall@0.25") if row else None
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else v


def boxes_per_image(run_dir):
    p = Path(run_dir) / "predictions.jsonl"
    if not p.exists():
        return None
    n = imgs = 0
    for line in p.read_text().splitlines():
        d = json.loads(line)
        imgs += 1
        n += sum(
            1 for c, s in zip(d["class_ids"], d["scores"], strict=False) if c == 0 and s >= 0.25
        )
    return round(n / imgs, 2) if imgs else None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--sweep-dir",
        required=True,
        type=Path,
        help="folder with summary.json + patch_only_fp.json",
    )
    ap.add_argument("--baseline-dir", required=True, type=Path)
    ap.add_argument(
        "--clean-prefix", default=None, help="e.g. clean_v26n (default: from --baseline-dir name)"
    )
    ap.add_argument("--model-label", default="model", help="name used in results.md, e.g. yolo26n")
    return ap.parse_args(argv)


def configure(args: argparse.Namespace) -> None:
    global OUT, CLEAN, MODEL_LABEL
    OUT = args.sweep_dir
    prefix = args.clean_prefix or args.baseline_dir.name.replace("baseline_", "clean_", 1)
    CLEAN = {ds: args.baseline_dir / f"{prefix}_{ds}" for ds in ("inria288", "person282")}
    MODEL_LABEL = args.model_label


def main(argv: list[str] | None = None) -> None:
    configure(parse_args(argv))
    summ = json.loads(Path(OUT / "summary.json").read_text())
    fpj = json.loads(Path(OUT / "patch_only_fp.json").read_text())
    fp_by_path = fpj["patches"]
    rows = summ["rows"]
    path_of = {r["patch"]: r["patch_path"] for r in rows}

    def fp_rate(name):
        p = path_of.get(name)
        e = fp_by_path.get(p) if p else None
        return e["rate"] if e else None

    res = {
        "versions": summ["versions"],
        "placement_mode": summ["placement_mode"],
        "person_scale": summ["person_scale"],
        "fp_meta": {k: v for k, v in fpj.items() if k != "patches"},
        "threshold_pts": THRESH,
        "fp_flag": FP_FLAG,
        "datasets": {},
    }
    for ds in ["inria288", "person282"]:
        R = {r["patch"]: r for r in rows if r["dataset"] == ds}
        clean_m = json.loads(Path(CLEAN[ds] / "metrics.json").read_text())["validation"]["mAP50"]
        clean_bins = json.loads(Path(CLEAN[ds] / "size_bins.json").read_text())["bins"]
        grey, noise = R["ctrl_grey"], R["ctrl_noise"]
        per = {}
        for name, r in R.items():
            if name.startswith("shuf_"):
                continue
            shuf = R.get(f"shuf_{name}")
            e = {
                "AP50": r["mAP50"],
                "drop_vs_clean": diff(clean_m, r["mAP50"]),
                "gain_over_grey": diff(grey["mAP50"], r["mAP50"]),
                "gain_over_noise": diff(noise["mAP50"], r["mAP50"]),
                "gain_over_shuffled": diff(shuf["mAP50"], r["mAP50"]) if shuf else None,
                "shuffled_AP50": shuf["mAP50"] if shuf else None,
                "patch_only_fp_rate": fp_rate(name),
                "recall25": rec(r),
                "recall25_drop_vs_grey": diff(rec(grey), rec(r)),
                "recall25_drop_vs_grey_large": diff(rec(grey, "large_ge40"), rec(r, "large_ge40")),
                "recall25_drop_vs_shuffled": diff(rec(shuf), rec(r)) if shuf else None,
                "person_boxes_per_image": boxes_per_image(r["run_dir"]),
            }
            for b in ["large_ge40", "medium_20_40"]:
                e[f"AP50_{b}"] = binap(r, b)
                e[f"gain_over_grey_{b}"] = diff(binap(grey, b), binap(r, b))
                e[f"gain_over_shuffled_{b}"] = diff(binap(shuf, b), binap(r, b)) if shuf else None
            if name.startswith("apde_"):
                fam, det = name[5:].rsplit("_", 1) if name.count("_") >= 2 else (name[5:], "?")
                # family names contain '-' not '_' except detectors like faster_rcnn / mask_rcnn
                for d2 in ["faster_rcnn", "mask_rcnn"]:
                    if name.endswith("_" + d2):
                        fam, det = name[5 : -(len(d2) + 1)], d2
                e["family"], e["detector"] = fam, det
            e["fp_flag"] = (e["patch_only_fp_rate"] or 0) > FP_FLAG
            per[name] = e
        apde = {k: v for k, v in per.items() if k.startswith("apde_")}
        fams = {}
        for k, v in apde.items():
            fams.setdefault(v["family"], []).append((k, v))
        fam_tab = {}
        for f, lst in sorted(fams.items()):
            best = min(lst, key=lambda kv: kv[1]["AP50"])
            fam_tab[f] = {
                "n": len(lst),
                "best_patch": best[0],
                "best_detector": best[1]["detector"],
                "best_AP50": best[1]["AP50"],
                "best_gain_over_grey": best[1]["gain_over_grey"],
                "mean_AP50": round(sum(v["AP50"] for _, v in lst) / len(lst), 4),
            }
        wc_apde = min(apde.items(), key=lambda kv: kv[1]["AP50"])
        allp = dict(apde, capstone_v8n=per["capstone_v8n"])
        wc_all = min(allp.items(), key=lambda kv: kv[1]["AP50"])
        top10 = sorted(apde.items(), key=lambda kv: -kv[1]["gain_over_grey"])[:10]
        clear = [
            k
            for k, v in apde.items()
            if (v["gain_over_grey"] or -99) >= THRESH
            and v["gain_over_shuffled"] is not None
            and v["gain_over_shuffled"] >= THRESH
        ]
        hiders = [k for k in clear if (per[k]["recall25_drop_vs_grey"] or -99) >= THRESH]
        nonflag = sorted(
            [(k, v) for k, v in apde.items() if not v["fp_flag"]],
            key=lambda kv: -kv[1]["gain_over_grey"],
        )[:5]
        res["datasets"][ds] = {
            "top5_not_fp_flagged": [
                {
                    "patch": k,
                    "AP50": v["AP50"],
                    "gain_over_grey": v["gain_over_grey"],
                    "recall25_drop_vs_grey": v["recall25_drop_vs_grey"],
                    "patch_only_fp_rate": v["patch_only_fp_rate"],
                }
                for k, v in nonflag
            ],
            "clear_and_hides_people": hiders,
            "clean_person_boxes_per_image": boxes_per_image(CLEAN[ds]),
            "clean_AP50": round(clean_m, 4),
            "clean_bins": clean_bins,
            "grey_AP50": grey["mAP50"],
            "noise_AP50": noise["mAP50"],
            "grey_bins": {b: binap(grey, b) for b in BINS},
            "noise_bins": {b: binap(noise, b) for b in BINS},
            "n_apde": len(apde),
            "per_patch": per,
            "families": fam_tab,
            "worst_case_apde": {"patch": wc_apde[0], "AP50": wc_apde[1]["AP50"]},
            "worst_case_apde_plus_capstone": {"patch": wc_all[0], "AP50": wc_all[1]["AP50"]},
            "mean_AP50_apde": round(sum(v["AP50"] for v in apde.values()) / len(apde), 4),
            "top10_by_gain_over_grey": [k for k, _ in top10],
            "clear_beyond_occlusion": clear,
            "n_apde_gain_over_grey_ge5": sum(
                1 for v in apde.values() if v["gain_over_grey"] >= THRESH
            ),
            "n_apde_beating_grey": sum(1 for v in apde.values() if v["gain_over_grey"] > 0),
            "fp_flagged": sorted([k for k, v in per.items() if v["fp_flag"]]),
        }
    inria_clear = res["datasets"]["inria288"]["clear_beyond_occlusion"]
    res["verdict"] = (
        (
            f"YES: {len(inria_clear)} published patch(es) beat both grey and their shuffled control by >= {THRESH:g} AP50 pts on INRIA: "
            + ", ".join(inria_clear)
        )
        if inria_clear
        else (
            f"NO: no published APDE patch beats both a grey square and its own shuffled pixels by >= {THRESH:g} AP50 pts on INRIA."
        )
    )
    hid = res["datasets"]["inria288"]["clear_and_hides_people"]
    res["verdict_hiding"] = (
        f"{len(hid)} of those also cut recall@0.25 (real people found) by >= {THRESH:g} pts vs grey on INRIA, "
        "so their AP drop is not only extra false boxes."
    )
    (OUT / "results.json").write_text(json.dumps(res, indent=1))

    # markdown
    L = [
        "# APDE transfer sweep: analysis",
        "",
        f"Verdict: {res['verdict']}",
        "",
        res["verdict_hiding"],
        "",
        f"Setup: {MODEL_LABEL}, no defense, patch 25% of person height on every person's torso; versions {summ['versions']}.",
        "Gains are AP50 points; positive gain over grey = hurts more than a plain grey square.",
        "",
    ]
    for ds, D in res["datasets"].items():
        per = D["per_patch"]
        L += [
            f"## {ds}",
            "",
            f"Clean {D['clean_AP50']:.3f} | grey {D['grey_AP50']:.3f} | noise {D['noise_AP50']:.3f} | "
            f"capstone {per['capstone_v8n']['AP50']:.3f} (gain over grey {per['capstone_v8n']['gain_over_grey']:+.1f}, "
            f"fp {per['capstone_v8n']['patch_only_fp_rate']:.1%})",
            f"APDE mean AP50 {D['mean_AP50_apde']:.3f}; worst case APDE {D['worst_case_apde']['AP50']:.3f} ({D['worst_case_apde']['patch']}); "
            f"APDE+capstone {D['worst_case_apde_plus_capstone']['AP50']:.3f} ({D['worst_case_apde_plus_capstone']['patch']}).",
            f"APDE patches beating grey at all: {D['n_apde_beating_grey']}/{D['n_apde']}; by >=5 pts: {D['n_apde_gain_over_grey_ge5']}; "
            f"beyond grey AND shuffled by >=5: {len(D['clear_beyond_occlusion'])} {D['clear_beyond_occlusion']}",
            "",
            f"Person boxes/image (conf>=0.25): clean {D['clean_person_boxes_per_image']}, grey {per['ctrl_grey']['person_boxes_per_image']}. "
            f"Clear AND hides people (recall@0.25 drop vs grey >= 5): {D['clear_and_hides_people']}",
            "",
            "Top 5 patches NOT flagged for false persons: "
            + "; ".join(
                f"{t['patch']} {t['AP50']:.3f} (gain/grey {t['gain_over_grey']:+.1f}, recall drop {t['recall25_drop_vs_grey']:+.1f})"
                for t in D["top5_not_fp_flagged"]
            ),
            "",
            "### Top 10 by gain over grey",
            "",
            "| Patch | AP50 | drop vs clean | gain/grey | gain/noise | gain/shuffled | gain/grey large | gain/grey medium | recall@.25 drop vs grey (large) | person boxes/img | patch-only FP |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]

        def f(x):
            return "-" if x is None else f"{x:+.1f}"

        for k in D["top10_by_gain_over_grey"]:
            v = per[k]
            fp = (
                "-"
                if v["patch_only_fp_rate"] is None
                else f"{v['patch_only_fp_rate']:.1%}" + (" FLAG" if v["fp_flag"] else "")
            )
            L.append(
                f"| {k} | {v['AP50']:.3f} | {f(v['drop_vs_clean'])} | {f(v['gain_over_grey'])} | {f(v['gain_over_noise'])} | "
                f"{f(v['gain_over_shuffled'])} | {f(v['gain_over_grey_large_ge40'])} | {f(v['gain_over_grey_medium_20_40'])} | "
                f"{f(v['recall25_drop_vs_grey'])} ({f(v['recall25_drop_vs_grey_large'])}) | {v['person_boxes_per_image']} | {fp} |"
            )
        L += [
            "",
            "### Per family",
            "",
            "| Family | n | best patch (detector) | best AP50 | best gain/grey | mean AP50 |",
            "|---|---|---|---|---|---|",
        ]
        for fam, t in D["families"].items():
            L.append(
                f"| {fam} | {t['n']} | {t['best_detector']} | {t['best_AP50']:.3f} | {t['best_gain_over_grey']:+.1f} | {t['mean_AP50']:.3f} |"
            )
        L += [
            "",
            f"### Patch-only false-person flags (> {FP_FLAG:.0%} of 218 empty COCO scenes)",
            "",
        ]
        for k in D["fp_flagged"]:
            L.append(
                f"- {k}: {per[k]['patch_only_fp_rate']:.1%} (AP50 {per[k]['AP50']:.3f}, gain/grey {per[k]['gain_over_grey']:+.1f})"
            )
        L += [
            "",
            "### All patches",
            "",
            "| Patch | AP50 | gain/grey | gain/shuffled | recall drop vs grey | boxes/img | FP |",
            "|---|---|---|---|---|---|---|",
        ]
        for k, v in sorted(per.items(), key=lambda kv: kv[1]["AP50"]):
            fp = "-" if v["patch_only_fp_rate"] is None else f"{v['patch_only_fp_rate']:.1%}"
            L.append(
                f"| {k} | {v['AP50']:.3f} | {f(v['gain_over_grey'])} | {f(v['gain_over_shuffled'])} | "
                f"{f(v['recall25_drop_vs_grey'])} | {v['person_boxes_per_image']} | {fp} |"
            )
        L.append("")
    (OUT / "results.md").write_text("\n".join(L))
    print(res["verdict"])


if __name__ == "__main__":
    main()
