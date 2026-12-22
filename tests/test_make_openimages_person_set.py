"""Tests for scripts/make_openimages_person_set.py (selection rules only; no network)."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "mops", ROOT / "scripts" / "make_openimages_person_set.py"
)
mops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mops)


def row(iid, label="/m/04yx4", box=(0.1, 0.3, 0.1, 0.5), group="0", depiction="0"):
    return {
        "ImageID": iid,
        "LabelName": label,
        "XMin": str(box[0]),
        "XMax": str(box[1]),
        "YMin": str(box[2]),
        "YMax": str(box[3]),
        "IsGroupOf": group,
        "IsDepiction": depiction,
    }


IMAGES = {
    i: {"OriginalURL": f"https://farm1.staticflickr.com/1/{n}_abcdef0123.jpg", "Rotation": ""}
    for n, i in enumerate(["a", "b", "c", "d", "e", "f", "g", "h"], start=100)
}


def test_flickr_id_from_both_url_styles():
    assert (
        mops.flickr_id("https://farm2.staticflickr.com/5612/15340259497_dd0f22ebf2_o.jpg")
        == "15340259497"
    )
    assert (
        mops.flickr_id("http://farm4.staticflickr.com/3153/2970773875_164f0c0b83_z.jpg")
        == "2970773875"
    )
    assert mops.flickr_id("http://farm1.staticflickr.com/1/123_abc.jpg") == "123"
    assert mops.flickr_id("") is None


def test_merge_drops_duplicates_only():
    a = (0.1, 0.3, 0.1, 0.5)
    near = (0.11, 0.3, 0.1, 0.5)  # IoU 0.95
    far = (0.6, 0.8, 0.1, 0.5)
    assert mops.merge_boxes([("Man", a), ("Man", near), ("Man", far)]) == [a, far]


def test_merge_cross_label_at_half_same_label_at_0p7():
    a = (0.0, 0.4, 0.0, 1.0)
    mid = (0.1, 0.5, 0.0, 1.0)  # IoU with a = 0.6
    # different labels at 0.6 -> one person; the specific label's box is kept even when listed second
    assert mops.merge_boxes([("Person", a), ("Man", mid)]) == [mid]
    assert mops.merge_boxes([("Girl", a), ("Woman", mid)]) == [a]
    # same label at 0.6 -> two people standing close
    assert mops.merge_boxes([("Person", a), ("Person", mid)]) == [a, mid]
    low = (0.2, 0.6, 0.0, 1.0)  # IoU with a = 0.333
    assert mops.merge_boxes([("Person", a), ("Man", low)]) == [low, a]


def test_yolo_line():
    assert mops.yolo_line((0.1, 0.3, 0.2, 0.6)) == "0 0.200000 0.400000 0.200000 0.400000"


def test_select_rules():
    rows = [
        row("a"),  # kept
        row("b", group="1"),
        row("b", box=(0.5, 0.7, 0.1, 0.9)),  # crowd box -> whole photo dropped
        row("c", depiction="1"),  # depiction -> dropped
        row("d"),  # not verified -> dropped
        row("e"),  # in COCO -> dropped
        row("f", box=(0.1, 0.2, 0.1, 0.15)),  # only a small person -> dropped
        row("g", label="/m/02p0tk3"),  # Human body only: not a person box
        row("h", label="/m/01g317"),
        row("h", label="/m/04yx4", box=(0.6, 0.9, 0.0, 1.0)),  # Person + Man kept
    ]
    images = dict(IMAGES)
    images["e"] = {"OriginalURL": "https://farm1.staticflickr.com/1/999_abc.jpg", "Rotation": ""}
    verified = {"a", "b", "c", "e", "f", "g", "h"}
    out, counts = mops.select(rows, verified, {"999"}, images, 0.10)
    assert sorted(out) == ["a", "h"]
    assert len(out["h"]) == 2  # Person (0.1-0.3) and Man (0.6-0.9) don't overlap: two people
    assert counts == {
        "with_person_box": 7,
        "group_or_depiction": 2,
        "not_verified": 1,
        "in_coco": 1,
        "rotated": 0,
        "too_small": 1,
        "kept": 2,
    }


def test_select_drops_rotated():
    images = dict(IMAGES)
    images["a"] = {"OriginalURL": IMAGES["a"]["OriginalURL"], "Rotation": "90.0"}
    out, counts = mops.select([row("a")], {"a"}, set(), images, 0.10)
    assert out == {} and counts["rotated"] == 1


def test_plan_splits():
    ids = list("abcdef")
    assert mops.plan_splits(ids, 2) == {
        "person_qa2": ["a", "b"],
        "person_exam4": ["c", "d", "e", "f"],
    }
    assert mops.plan_splits(ids, 0, "person_val6") == {"person_val6": ids}
    assert mops.plan_splits(ids, 0) == {"person_exam6": ids}


def test_existing_ids_reads_every_manifest(tmp_path):
    import json

    (tmp_path / "MANIFEST.json").write_text(
        json.dumps({"splits": {"x": [{"id": "a"}], "y": [{"id": "b"}]}})
    )
    (tmp_path / "MANIFEST_z.json").write_text(json.dumps({"splits": {"z": [{"id": "c"}]}}))
    assert mops.existing_ids(tmp_path) == {"a", "b", "c"}
    assert mops.existing_ids(tmp_path / "missing") == set()
