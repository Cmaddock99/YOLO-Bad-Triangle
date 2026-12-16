"""Build coco/person282: the images in coco/val2017_subset500 that contain at least one person.

Creates relative symlinks (images/ and labels/) so nothing is copied, and optionally writes a
manifest of absolute image paths for the Adversarial_Patch repo. The dataset YAML is
configs/coco_person282.yaml; score it with validation.params.classes=[0] to get person-only AP.

    PYTHONPATH=src ./.venv/bin/python scripts/make_person_subset.py \
        [--manifest ~/Adversarial_Patch/data/manifests/coco_person282.txt]
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

PERSON = "0"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", default="coco/val2017_subset500")
    ap.add_argument("--dest", default="coco/person282")
    ap.add_argument(
        "--manifest", default=None, help="optional path for an absolute-path image list"
    )
    args = ap.parse_args()

    src, dst = Path(args.source), Path(args.dest)
    (dst / "images").mkdir(parents=True, exist_ok=True)
    (dst / "labels").mkdir(parents=True, exist_ok=True)
    picked: list[Path] = []
    for label in sorted((src / "labels").glob("*.txt")):
        if not any(line.split()[:1] == [PERSON] for line in label.read_text().splitlines()):
            continue
        image = src / "images" / f"{label.stem}.jpg"
        if not image.exists():
            continue
        for kind, target in (("images", image), ("labels", label)):
            link = dst / kind / target.name
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(os.path.relpath(target.resolve(), link.parent.resolve()))
        picked.append(image.resolve())

    print(f"{len(picked)} images with a person -> {dst}")
    if args.manifest:
        manifest = Path(args.manifest).expanduser()
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("\n".join(str(p) for p in picked) + "\n")
        print(f"manifest: {manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
