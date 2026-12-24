"""Tests for scripts/reproduce_number.py (no network and no model: both are stood in for)."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "reproduce_number", ROOT / "scripts" / "reproduce_number.py"
)
rn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rn)
CHECK = ROOT / "configs/reproduce/w30_b80_coco150.json"


def published():
    return rn.load_check(CHECK)


def exact(check):
    return {r["key"]: r["published_ap50"] for r in check["runs"]}


# --- the shipped check -----------------------------------------------------


def test_shipped_check_adds_up_to_the_number_in_the_readme():
    check = published()
    left = rn.protection_left(exact(check))
    assert left == pytest.approx(check["published_left"], abs=1e-4)
    assert f"{100 * left:.0f}%" == "46%" and "46%" in check["claim"]
    assert len(check["photos"]) == 150
    assert sum(len(p["people"]) for p in check["photos"]) == check["people_total"] == 562


def test_shipped_check_names_every_file_with_a_checksum():
    check = published()
    names = {f["name"] for f in check["files"]}
    assert {r["model"] for r in check["runs"]} | {
        r["patch"] for r in check["runs"] if r["patch"]
    } == names
    assert all(len(x["sha256"]) == 64 for x in check["files"] + check["photos"])
    ours = [f["url"] for f in check["files"] if "ultralytics" not in f["url"]]
    assert len(ours) == 3 and all(f"/download/{check['release_tag']}/" in u for u in ours)


def test_photos_are_never_shipped_only_linked():
    check = published()
    assert check["photos_url"] == "http://images.cocodataset.org/val2017/"
    assert "CC BY 4.0" in check["labels_credit"]


# --- the verdict -----------------------------------------------------------


def test_protection_left():
    ap = {"stock_clean": 0.8, "stock_patch": 0.5, "hard_clean": 0.75, "hard_patch": 0.6}
    assert rn.protection_left(ap) == pytest.approx(0.5)


def test_same_numbers_pass_and_the_gap_is_reported():
    check = published()
    ap = exact(check)
    assert rn.compare(check, ap)["same"] is True
    ap["stock_clean"] += 0.0015
    out = rn.compare(check, ap)
    assert out["same"] is True and out["runs"][0]["difference"] == pytest.approx(0.0015)


@pytest.mark.parametrize("key", ["stock_clean", "stock_patch", "hard_clean", "hard_patch"])
@pytest.mark.parametrize("sign", [1, -1])
def test_one_score_off_by_more_than_the_tolerance_fails(key, sign):
    check = published()
    ap = exact(check)
    ap[key] += sign * 0.0021
    assert rn.compare(check, ap)["same"] is False


def test_protection_left_has_its_own_tolerance():
    check = published()
    ap = exact(check)
    # every score is inside 0.2 points, but they lean the same way: 1.2 points of protection
    ap["hard_clean"] += 0.0019
    ap["hard_patch"] -= 0.0011
    out = rn.compare(check, ap)
    assert all(r["ok"] for r in out["runs"]) and out["left_ok"] is False and out["same"] is False


def test_report_says_which_and_shows_no_paths(tmp_path):
    check = published()
    ap = exact(check)
    good = rn.report(check, rn.compare(check, ap), {"device": "cpu"})
    assert "SAME NUMBER" in good and "NOT THE SAME" not in good and "46.4%" in good
    ap["hard_patch"] -= 0.05
    bad = rn.report(check, rn.compare(check, ap), {"device": "cpu"})
    assert "NOT THE SAME NUMBER" in bad
    assert str(Path.home()) not in good + bad


# --- files -----------------------------------------------------------------


def item(data=b"weights", name="w.pt"):
    return {
        "name": name,
        "url": "https://example.invalid/" + name,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def test_fetch_takes_a_local_copy_and_checks_it(tmp_path):
    local = tmp_path / "local"
    local.mkdir()
    (local / "w.pt").write_bytes(b"weights")
    dest = tmp_path / "out/w.pt"
    rn.fetch(item(), dest, local)
    assert dest.read_bytes() == b"weights"
    (local / "w.pt").write_bytes(b"changed")
    with pytest.raises(SystemExit, match=r"w\.pt.*not the published file"):
        rn.fetch(item(), tmp_path / "again/w.pt", local)
    assert not (tmp_path / "again/w.pt").exists()


def test_fetch_downloads_retries_and_refuses_a_changed_file(tmp_path, monkeypatch):
    calls = []

    def flaky(url, timeout):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("reset")
        return b"weights"

    monkeypatch.setattr(rn, "read_url", flaky)
    monkeypatch.setattr(rn.time, "sleep", lambda s: None)
    rn.fetch(item(), tmp_path / "w.pt")
    assert len(calls) == 2 and (tmp_path / "w.pt").read_bytes() == b"weights"
    rn.fetch(item(), tmp_path / "w.pt")
    assert len(calls) == 2  # a good file is not downloaded again
    (tmp_path / "w.pt").write_bytes(b"cut off")
    rn.fetch(item(), tmp_path / "w.pt")
    assert len(calls) == 3 and (tmp_path / "w.pt").read_bytes() == b"weights"
    monkeypatch.setattr(rn, "read_url", lambda url, timeout: b"swapped")
    with pytest.raises(SystemExit, match="not the published file"):
        rn.fetch(item(), tmp_path / "new.pt")
    assert not (tmp_path / "new.pt").exists()


def test_fetch_gives_up_with_the_address(tmp_path, monkeypatch):
    def down(url, timeout):
        raise OSError("no route")

    monkeypatch.setattr(rn, "read_url", down)
    monkeypatch.setattr(rn.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit, match=r"example\.invalid/w\.pt.*no route"):
        rn.fetch(item(), tmp_path / "w.pt")


# --- the whole thing, with a stand-in for the lab's runner -------------------


@pytest.fixture
def small(tmp_path):
    """A two-photo check with local files, and a stand-in runner that writes what a run writes."""
    files, photos = tmp_path / "files", tmp_path / "photos"
    files.mkdir()
    photos.mkdir()
    check = published()
    for f in check["files"]:
        (files / f["name"]).write_bytes(f["name"].encode())
        f["sha256"] = hashlib.sha256(f["name"].encode()).hexdigest()
    check["photos"] = check["photos"][:2]
    for p in check["photos"]:
        (photos / p["file"]).write_bytes(p["file"].encode())
        p["sha256"] = hashlib.sha256(p["file"].encode()).hexdigest()
    check["people_total"], check["people_patched"] = 5, 4
    path = tmp_path / "check.json"
    path.write_text(json.dumps(check))
    seen = []

    def runner(cmd, **kw):
        sets = dict(x.split("=", 1) for x in cmd if "=" in x)
        key = sets["runner.run_name"]
        seen.append((key, sets, kw))
        d = Path(sets["runner.output_root"]) / key
        d.mkdir(parents=True, exist_ok=True)
        ap = exact(check)[key]
        meta = {"people_total": 5, "people_patched": 4} if "patch" in key else {}
        (d / "run_summary.json").write_text(
            json.dumps({"processed_image_count": 2, "attack": {"metadata": meta}})
        )
        (d / "metrics.json").write_text(
            json.dumps({"validation": {"mAP50": ap, "status": "complete"}})
        )

    args = [
        "--check",
        str(path),
        "--work",
        str(tmp_path / "work"),
        "--files",
        str(files),
        "--photos",
        str(photos),
    ]
    return check, args, seen, runner, tmp_path


def test_main_runs_the_four_scores_with_the_published_settings(small, monkeypatch, capsys):
    check, args, seen, runner, tmp = small
    monkeypatch.setattr(rn.subprocess, "run", runner)
    assert rn.main(args) == 0
    assert [k for k, _, _ in seen] == ["stock_clean", "stock_patch", "hard_clean", "hard_patch"]
    clean, patch = seen[0][1], seen[3][1]
    assert clean["attack.name"] == "none" and "attack.params.artifact_path" not in clean
    assert patch["attack.name"] == "pretrained_patch"
    assert patch["model.params.model"].endswith("/w30_b80.pt")
    assert patch["attack.params.artifact_path"].endswith("/ka1_r3_s15000.png")
    assert seen[1][1]["attack.params.artifact_path"].endswith("/r3_20k.png")
    for k, v in check["attack_params"].items():
        assert patch[f"attack.params.{k}"] == str(v)
    assert patch["defense.name"] == "none" and patch["runner.max_images"] == "2"
    data = rn.yaml.safe_load(Path(patch["validation.dataset"]).read_text())
    images = Path(data["path"]) / data["val"]
    assert images == Path(patch["data.source_dir"]) and data["names"][0] == "person"
    assert sorted(p.name for p in images.iterdir()) == [p["file"] for p in check["photos"]]
    stem = Path(check["photos"][0]["file"]).stem
    label = Path(data["path"]) / "labels" / f"{stem}.txt"
    assert label.read_text().split("\n")[:-1] == check["photos"][0]["people"]
    assert "SAME NUMBER" in capsys.readouterr().out
    result = json.loads((tmp / "work/result.json").read_text())
    assert result["same"] is True and set(result["versions"]) >= {"python", "torch", "ultralytics"}
    assert str(Path.home()) not in json.dumps(result) and str(tmp) not in json.dumps(result)


def test_main_keeps_finished_runs(small, monkeypatch):
    _, args, seen, runner, tmp = small
    monkeypatch.setattr(rn.subprocess, "run", runner)
    rn.main(args)
    (tmp / "work/runs/hard_clean/metrics.json").unlink()
    rn.main(args)
    assert [k for k, _, _ in seen[4:]] == ["hard_clean"]


def test_main_says_so_when_the_number_differs(small, monkeypatch, capsys):
    _, args, _, runner, tmp = small
    monkeypatch.setattr(rn.subprocess, "run", runner)
    rn.main(args)
    p = tmp / "work/runs/hard_patch/metrics.json"
    p.write_text(json.dumps({"validation": {"mAP50": 0.6, "status": "complete"}}))
    assert rn.main(args) == 1
    assert "NOT THE SAME NUMBER" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("where", "change", "words"),
    [
        ("metrics.json", {"validation": {"mAP50": 0.7, "status": "error"}}, "did not finish"),
        ("run_summary.json", {"processed_image_count": 1, "attack": {"metadata": {}}}, "1 of 2"),
        (
            "run_summary.json",
            {
                "processed_image_count": 2,
                "attack": {"metadata": {"people_total": 5, "people_patched": 3}},
            },
            "3 of 5",
        ),
    ],
)
def test_main_refuses_a_run_that_is_not_the_published_one(small, monkeypatch, where, change, words):
    _, args, _, runner, tmp = small
    monkeypatch.setattr(rn.subprocess, "run", runner)
    rn.main(args)
    (tmp / "work/runs/hard_patch" / where).write_text(json.dumps(change))
    with pytest.raises(SystemExit, match=words):
        rn.main(args)


def test_main_stops_when_a_run_leaves_no_score(small, monkeypatch):
    _, args, _, _, _ = small
    monkeypatch.setattr(rn.subprocess, "run", lambda cmd, **kw: None)
    with pytest.raises(SystemExit, match="stock_clean"):
        rn.main(args)


def test_main_refuses_a_changed_photo(small, monkeypatch):
    check, args, seen, runner, tmp = small
    monkeypatch.setattr(rn.subprocess, "run", runner)
    (tmp / "photos" / check["photos"][1]["file"]).write_bytes(b"re-saved")
    with pytest.raises(SystemExit, match="not the published file"):
        rn.main(args)
    assert not seen


# --- the notebook ------------------------------------------------------------


def test_notebook_is_pinned_and_carries_no_output():
    check = published()
    nb = json.loads((ROOT / "notebooks/reproduce_w30_b80_coco150.ipynb").read_text("utf-8"))
    code = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert all(c["outputs"] == [] and c["execution_count"] is None for c in code)
    text = "".join("".join(c["source"]) for c in code)
    assert f"--branch {check['release_tag']}" in text
    assert "ultralytics==8.4.23" in text and "scripts/reproduce_number.py" in text
    assert "drive" not in text.lower()  # a stranger's Google Drive is never touched
