"""Build person-only YOLO sets from Open Images V7 validation for a fresh, never-used exam (roadmap 1a).

Why Open Images: every COCO val2017 photo with a person big enough for a 0.25 x height torso patch is already in
a lab set (coco/person_pool and coco/val2017_subset500), and COCO train2017 is out because YOLO26 was trained on it.
Open Images validation is CC BY 2.0 (per-photo author in the image list) and YOLO26 never saw it.

Selection (each choice is a printed count, so the build log is the record):
- the photo carries a human-verified positive "Person" image-level label (boxes on validation are exhaustive for
  verified positive labels);
- person = Person, Man, Woman, Boy, Girl boxes (not "Human body"). Open Images often boxes one human twice ("Person"
  and "Man", or "Girl" and "Woman"; 2026-12-18 look: most such pairs at IoU 0.5-0.7 were one person), so boxes with
  different labels merge at IoU >= 0.5 and same-label boxes at IoU >= 0.7; the specific label (Man/Woman/Boy/Girl)
  is kept over "Person";
- photos with any person box marked IsGroupOf (crowds) or IsDepiction (posters, statues, screens) are dropped,
  since YOLO scoring can't ignore those regions;
- photos whose Flickr photo id is also in COCO 2017 (train or val, from the COCO image lists) are dropped;
- photos needing a rotation are dropped;
- at least one person box >= --min-person-frac of the image height (default 0.10, as make_coco_person_pool.py);
- a seeded random sample of --n photos, split into --qa-n photos for label checks (may be looked at and scored)
  and the rest as the locked exam set;
- images are downscaled so the long side is --max-side px (640, like COCO) and saved as JPEG quality 95; labels
  are YOLO format, class 0 only.

    PYTHONPATH=src ./.venv/bin/python scripts/make_openimages_person_set.py --oi-dir ~/datasets/openimages \\
        --coco-ann ~/datasets/coco2017/annotations --dest openimages --n 500 --qa-n 100 --seed 0
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import random
import re
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PERSON_LABELS = {
    "/m/01g317": "Person",
    "/m/04yx4": "Man",
    "/m/03bt1vf": "Woman",
    "/m/01bl7v": "Boy",
    "/m/05r655": "Girl",
}
PERSON_IMAGE_LABEL = "/m/01g317"
S3 = "https://open-images-dataset.s3.amazonaws.com/validation/{}.jpg"
FLICKR_ID = re.compile(r"/(\d+)_[0-9a-f]+(?:_[a-z])?\.jpg", re.I)


def flickr_id(url: str) -> str | None:
    """Flickr photo id from a static.flickr.com URL (COCO flickr_url or Open Images OriginalURL)."""
    m = FLICKR_ID.search(url or "")
    return m.group(1) if m else None


def iou(a, b) -> float:
    ix = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[2], b[2]))
    inter = ix * iy
    union = (a[1] - a[0]) * (a[3] - a[2]) + (b[1] - b[0]) * (b[3] - b[2]) - inter
    return inter / union if union > 0 else 0.0


def merge_boxes(boxes, same_thr: float = 0.7, cross_thr: float = 0.5):
    """Merge duplicate person boxes. boxes = [(label, (xmin, xmax, ymin, ymax))] in 0..1; specific labels are kept
    over "Person" (stable order otherwise). A box is dropped when it overlaps a kept box at IoU >= same_thr (same
    label) or >= cross_thr (different labels). Returns the kept boxes (coordinates only)."""
    order = sorted(range(len(boxes)), key=lambda i: (boxes[i][0] == "Person", i))
    kept = []
    for i in order:
        lab, b = boxes[i]
        if all(iou(b, kb) < (same_thr if lab == kl else cross_thr) for kl, kb in kept):
            kept.append((lab, b))
    return [b for _, b in kept]


def yolo_line(b) -> str:
    xmin, xmax, ymin, ymax = b
    return f"0 {(xmin + xmax) / 2:.6f} {(ymin + ymax) / 2:.6f} {xmax - xmin:.6f} {ymax - ymin:.6f}"


def select(
    bbox_rows, verified_person: set, coco_flickr: set, image_rows: dict, min_person_frac: float
):
    """Return ({image_id: [boxes]}, counts) for the photos that pass every rule in the docstring."""
    per = defaultdict(list)
    bad = set()
    for r in bbox_rows:
        if r["LabelName"] not in PERSON_LABELS:
            continue
        if r["IsGroupOf"] == "1" or r["IsDepiction"] == "1":
            bad.add(r["ImageID"])
            continue
        per[r["ImageID"]].append(
            (
                PERSON_LABELS[r["LabelName"]],
                (float(r["XMin"]), float(r["XMax"]), float(r["YMin"]), float(r["YMax"])),
            )
        )
    counts = {
        "with_person_box": len(set(per) | bad),
        "group_or_depiction": 0,
        "not_verified": 0,
        "in_coco": 0,
        "rotated": 0,
        "too_small": 0,
    }
    out = {}
    for iid in sorted(set(per) | bad):
        if iid in bad:
            counts["group_or_depiction"] += 1
            continue
        if iid not in verified_person:
            counts["not_verified"] += 1
            continue
        info = image_rows.get(iid, {})
        if flickr_id(info.get("OriginalURL", "")) in coco_flickr:
            counts["in_coco"] += 1
            continue
        if (info.get("Rotation") or "0").strip() not in ("", "0", "0.0"):
            counts["rotated"] += 1
            continue
        boxes = merge_boxes(per[iid])
        if not any(b[3] - b[2] >= min_person_frac for b in boxes):
            counts["too_small"] += 1
            continue
        out[iid] = boxes
    counts["kept"] = len(out)
    return out, counts


def plan_splits(ids: list, qa_n: int, split_name: str | None = None) -> dict:
    """{split name: photo ids}; qa_n > 0 gives a QA split then an exam split, qa_n == 0 one named split."""
    if qa_n > 0:
        return {f"person_qa{qa_n}": ids[:qa_n], f"person_exam{len(ids) - qa_n}": ids[qa_n:]}
    return {split_name or f"person_exam{len(ids)}": list(ids)}


def existing_ids(dest: Path) -> set:
    """Every photo id listed by a MANIFEST*.json under dest (earlier builds)."""
    out = set()
    for m in Path(dest).glob("MANIFEST*.json"):
        for rows in json.loads(m.read_text())["splits"].values():
            out.update(r["id"] for r in rows)
    return out


def read_csv(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        yield from csv.DictReader(f)


def coco_flickr_ids(ann_dir: Path) -> set:
    ids = set()
    for name in ("instances_train2017.json", "instances_val2017.json"):
        data = json.loads((ann_dir / name).read_text())
        for im in data["images"]:
            fid = flickr_id(im.get("flickr_url", ""))
            if fid:
                ids.add(fid)
    return ids


def fetch(iid: str, dest_img: Path, max_side: int) -> str:
    from PIL import Image

    if dest_img.exists():
        return hashlib.sha256(dest_img.read_bytes()).hexdigest()
    with urllib.request.urlopen(S3.format(iid), timeout=60) as r:
        data = r.read()
    im = Image.open(io.BytesIO(data)).convert("RGB")
    s = max_side / max(im.size)
    if s < 1:
        im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    dest_img.parent.mkdir(parents=True, exist_ok=True)
    im.save(dest_img, "JPEG", quality=95)
    return hashlib.sha256(dest_img.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--oi-dir", type=Path, required=True)
    ap.add_argument(
        "--coco-ann", type=Path, required=True, help="folder with instances_{train,val}2017.json"
    )
    ap.add_argument("--dest", type=Path, default=Path("openimages"))
    ap.add_argument("--n", type=int, default=500)
    ap.add_argument("--qa-n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument(
        "--skip",
        type=int,
        default=0,
        help="skip the first K photos of the seeded order (a later set that can't overlap an earlier one)",
    )
    ap.add_argument(
        "--split-name",
        default=None,
        help="with --qa-n 0: name of the single split (e.g. person_val600); default person_exam<n>",
    )
    ap.add_argument("--min-person-frac", type=float, default=0.10)
    ap.add_argument("--max-side", type=int, default=640)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument(
        "--dry-run", action="store_true", help="select and print counts; download nothing"
    )
    args = ap.parse_args()
    oi = args.oi_dir.expanduser()
    verified = {
        r["ImageID"]
        for r in read_csv(oi / "validation-annotations-human-imagelabels-boxable.csv")
        if r["LabelName"] == PERSON_IMAGE_LABEL and r["Confidence"] == "1"
    }
    images = {r["ImageID"]: r for r in read_csv(oi / "validation-images-with-rotation.csv")}
    coco = coco_flickr_ids(args.coco_ann.expanduser())
    sel, counts = select(
        read_csv(oi / "validation-annotations-bbox.csv"),
        verified,
        coco,
        images,
        args.min_person_frac,
    )
    counts.update({"verified_person_images": len(verified), "coco_flickr_ids": len(coco)})
    print(json.dumps(counts))
    ids = sorted(sel)
    random.Random(args.seed).shuffle(ids)
    ids = ids[args.skip : args.skip + args.n]
    if len(ids) < args.n:
        raise SystemExit(f"only {len(ids)} photos qualify after --skip, asked for {args.n}")
    splits = plan_splits(ids, args.qa_n, args.split_name)
    taken = existing_ids(args.dest)
    clash = taken & set(ids)
    if clash:
        raise SystemExit(
            f"{len(clash)} photos already in a set under {args.dest}; refusing (use --skip)"
        )
    if args.dry_run:
        print({k: len(v) for k, v in splits.items()})
        return 0
    manifest = {
        "source": "Open Images V7 validation",
        "rules": __doc__,
        "args": {k: str(v) for k, v in vars(args).items()},
        "counts": counts,
        "splits": {},
    }
    for name, sids in splits.items():
        root = args.dest / name
        (root / "labels").mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(args.workers) as ex:
            shas = list(
                ex.map(lambda i, r=root: fetch(i, r / "images" / f"{i}.jpg", args.max_side), sids)
            )
        rows = []
        for iid, sha in zip(sids, shas, strict=True):
            (root / "labels" / f"{iid}.txt").write_text(
                "\n".join(yolo_line(b) for b in sel[iid]) + "\n"
            )
            info = images[iid]
            rows.append(
                {
                    "id": iid,
                    "sha256": sha,
                    "boxes": len(sel[iid]),
                    "author": info["Author"],
                    "url": info["OriginalLandingURL"],
                    "license": info["License"],
                }
            )
        manifest["splits"][name] = rows
        print(f"{name}: {len(rows)} photos, {sum(r['boxes'] for r in rows)} person boxes -> {root}")
    mname = (
        "MANIFEST.json"
        if not (args.dest / "MANIFEST.json").exists()
        else f"MANIFEST_{'_'.join(splits)}.json"
    )
    (args.dest / mname).write_text(json.dumps(manifest, indent=1))
    print("manifest:", args.dest / mname)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
