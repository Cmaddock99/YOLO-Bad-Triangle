#!/usr/bin/env python3
"""How much of each pasted patch an erase-style defense removed, read from saved run images.

Works for any defense that changes pixels (grey masks, inpainting, ...), with no access to the defense
itself: a pixel counts as erased where the defended run's image differs from the undefended patched
run's image (``patch__<row>`` vs ``patch__none``). Patch positions come from the patched run's
``predictions.jsonl`` (``metadata.attack.placements``), and the counting is
``lab.defenses.patch_finder``'s, so "found" (at least half of a patch's visible pixels erased), the
size bins and the extra area outside the patches match ``patch_finder_eval.py``. Clean photos:
``--clean-defended ROW=DIR`` against ``--clean`` gives the share of photos touched and of photo area
changed. Caveat: a pixel the defense rewrites to its old value doesn't count (e.g. grey on grey).

  python scripts/analysis/erase_overlap_eval.py --patched SWEEP/inria_val100/patch__none \
      --defended varela_multi=SWEEP/inria_val100/patch__varela_multi ... \
      --clean SWEEP/inria_val100/clean__none --clean-defended varela_multi=SWEEP/inria_val100/clean__varela_multi \
      --out DIR
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from lab.defenses import patch_finder


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--patched", type=Path, required=True, help="undefended patched run dir (patch__none)"
    )
    p.add_argument(
        "--defended",
        action="append",
        default=[],
        help="ROW=run dir of the patched photos under a defense",
    )
    p.add_argument(
        "--clean", type=Path, default=None, help="undefended clean run dir (clean__none)"
    )
    p.add_argument(
        "--clean-defended",
        action="append",
        default=[],
        help="ROW=run dir of the clean photos under a defense",
    )
    p.add_argument("--out", type=Path, required=True)
    return p.parse_args(argv)


def named(items: list[str]) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for item in items:
        name, sep, path = item.partition("=")
        if not sep or not name:
            raise SystemExit(f"expected ROW=DIR, got {item}")
        out[name] = Path(path)
    return out


def images(run: Path) -> dict[str, Path]:
    files = {f.name: f for f in (run / "images").iterdir() if f.is_file()}
    if not files:
        raise SystemExit(f"no images in {run}/images")
    return files


def placements(run: Path) -> dict[str, list[dict[str, Any]]]:
    """Image name (and stem) -> the attack's placements, from the run's predictions.jsonl."""
    out: dict[str, list[dict[str, Any]]] = {}
    with (run / "predictions.jsonl").open() as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            attack = (record.get("metadata") or {}).get("attack") or {}
            image_id = str(record.get("image_id", ""))
            out[image_id] = list(attack.get("placements") or [])
            out[Path(image_id).stem] = out[image_id]
    return out


def changed(a_path: Path, b_path: Path) -> np.ndarray | None:
    a = cv2.imread(str(a_path), cv2.IMREAD_UNCHANGED)
    b = cv2.imread(str(b_path), cv2.IMREAD_UNCHANGED)
    if a is None or b is None or a.shape != b.shape:
        return None
    diff = a != b
    return diff.any(axis=2) if diff.ndim == 3 else diff


def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    patched = images(args.patched)
    where = placements(args.patched)
    result: dict[str, Any] = {"patched_run": str(args.patched), "rows": {}, "clean": {}}
    for row, run in named(args.defended).items():
        defended = images(run)
        tally = patch_finder.new_patched_tally()
        skipped = 0
        touched = 0
        for name, path in sorted(patched.items()):
            places = where.get(name, where.get(Path(name).stem))
            mask = changed(path, defended[name]) if name in defended else None
            if mask is None or places is None:
                skipped += 1
                continue
            touched += bool(mask.any())
            patch_finder.tally_mask(tally, mask, places, clean=False)
        summary = patch_finder.summarize_patched(tally)
        summary["photos_changed"] = round(touched / tally["images"], 3) if tally["images"] else None
        summary["skipped_images"] = skipped
        result["rows"][row] = summary
    if args.clean is not None:
        clean = images(args.clean)
        for row, run in named(args.clean_defended).items():
            defended = images(run)
            tally_c = patch_finder.new_clean_tally()
            skipped = 0
            for name, path in sorted(clean.items()):
                mask = changed(path, defended[name]) if name in defended else None
                if mask is None:
                    skipped += 1
                    continue
                patch_finder.tally_mask(tally_c, mask, [], clean=True)
            summary_c = patch_finder.summarize_clean(tally_c)
            summary_c["skipped_images"] = skipped
            result["clean"][row] = summary_c
    return result


def markdown(result: dict[str, Any]) -> str:
    bins = [label for label, _, _ in patch_finder.SIZE_BINS]
    lines = [
        f"# Erase overlap: {result['patched_run']}",
        "",
        "Found = at least half of a patch's visible pixels changed by the defense (patch__row vs patch__none).",
        "",
        "| row | images | photos changed | patches | found | coverage | extra area | "
        + " | ".join(f"found {b}" for b in bins)
        + " |",
        "|---|---|---|---|---|---|---|" + "---|" * len(bins),
    ]
    for row, s in result["rows"].items():
        by = " | ".join(
            f"{s['by_size'][b]['found']} (n={s['by_size'][b]['patches']})" for b in bins
        )
        lines.append(
            f"| {row} | {s['images']} | {s['photos_changed']} | {s['patches']} | {s['found']} | {s['coverage']} | {s['extra_area']} | {by} |"
        )
    if result["clean"]:
        lines += [
            "",
            "| row (clean photos) | images | any changed | mean area changed |",
            "|---|---|---|---|",
        ]
        for row, s in result["clean"].items():
            lines.append(f"| {row} | {s['images']} | {s['any_marked']} | {s['marked_area']} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.defended and not args.clean_defended:
        print("nothing to compare: give --defended and/or --clean-defended", file=sys.stderr)
        return 2
    result = evaluate(args)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(json.dumps(result, indent=1))
    (args.out / "results.md").write_text(markdown(result))
    print(markdown(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
