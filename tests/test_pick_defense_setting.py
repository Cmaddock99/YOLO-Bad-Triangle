"""Tests for scripts/analysis/pick_defense_setting.py (the practice-set pick rule)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location(
        "pick_defense_setting", ROOT / "scripts" / "analysis" / "pick_defense_setting.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pick_defense_setting"] = mod
    spec.loader.exec_module(mod)
    return mod


def sweep(rows: dict[str, tuple], sets=("inria_val100", "person_val150")) -> dict:
    """rows[name] = (won back per set, clean cost per set or None) in the sweep's results layout."""
    datasets: dict[str, dict] = {ds: {} for ds in sets}
    for name, (won, cost) in rows.items():
        for i, ds in enumerate(sets):
            datasets[ds][name] = {
                "recovered": won[i],
                "clean_cost": None if cost is None else cost[i],
            }
    return {"datasets": datasets}


# (inria, coco) won back; (inria, coco) clean cost
MAIN = sweep(
    {
        "none": ((0.0, 0.0), (0.0, 0.0)),
        "cur": ((30.0, 2.0), (0.0, -1.0)),
        "ok_small": ((29.0, 3.5), (0.0, -1.5)),  # +1.5 on COCO, all guards fine
        "ok_big": ((28.5, 5.0), (-0.5, -2.0)),  # +3.0 on COCO; COCO clean cost right at the limit
        "inria_drop": ((25.0, 9.0), (0.0, -1.0)),  # INRIA -5.0
        "clean_cost": ((30.0, 8.0), (0.0, -2.5)),  # COCO clean cost too high
        "tiny_gain": ((30.0, 2.9), (0.0, -1.0)),  # COCO only +0.9
        "advcloak_drop": ((30.0, 7.0), (0.0, -1.0)),  # fails the extra attack's guard
        "missing": ((30.0, None), (0.0, -1.0)),
    }
)
EXTRA = sweep(
    {
        "none": ((0.0, 0.0), None),
        "cur": ((10.0, 6.0), None),  # mean 8.0
        "ok_small": ((10.0, 5.0), None),
        "ok_big": ((9.0, 5.0), None),  # mean 7.0: drop 1.0
        "inria_drop": ((10.0, 6.0), None),
        "clean_cost": ((10.0, 6.0), None),
        "tiny_gain": ((10.0, 6.0), None),
        "advcloak_drop": ((7.0, 4.6), None),  # mean 5.8: drop 2.2
        "missing": ((10.0, 6.0), None),
    }
)
CANDS = ["ok_small", "ok_big", "inria_drop", "clean_cost", "tiny_gain", "advcloak_drop", "missing"]


def test_picks_the_eligible_candidate_with_the_most_won_back_on_the_gain_set() -> None:
    m = load()
    s = m.pick({"r3": MAIN, "advcloak": EXTRA}, "cur", CANDS, "person_val150")
    assert s["pick"] == "ok_big" and s["changed"] is True
    assert s["eligible"] == ["ok_big", "ok_small"]
    rows = s["rows"]
    assert rows["cur"]["eligible"] is None
    assert rows["ok_big"]["eligible"] is True and rows["ok_big"]["reasons"] == []
    assert "inria_val100" in rows["inria_drop"]["reasons"][0]
    assert "clean cost -2.5" in rows["clean_cost"]["reasons"][0]
    assert "+0.9" in rows["tiny_gain"]["reasons"][0]
    assert rows["advcloak_drop"]["reasons"] == [
        "advcloak: mean won back -2.2 pts vs current (limit -2)"
    ]
    assert rows["missing"]["reasons"] == ["incomplete: some runs are missing"]
    assert rows["ok_big"]["extra_mean_won_back"] == {"advcloak": 7.0}


def test_keeps_the_current_setting_when_nothing_qualifies() -> None:
    m = load()
    s = m.pick({"r3": MAIN, "advcloak": EXTRA}, "cur", ["tiny_gain", "missing"], "person_val150")
    assert s["pick"] == "cur" and s["changed"] is False and s["eligible"] == []
    stricter = m.pick({"r3": MAIN}, "cur", ["ok_small", "ok_big"], "person_val150", min_gain=5.0)
    assert stricter["pick"] == "cur"


def test_ties_go_to_the_higher_mean_then_the_given_order() -> None:
    m = load()
    res = sweep(
        {
            "none": ((0.0, 0.0), (0.0, 0.0)),
            "cur": ((30.0, 2.0), (0.0, 0.0)),
            "a": ((29.0, 5.0), (0.0, 0.0)),
            "b": ((30.0, 5.0), (0.0, 0.0)),
            "c": ((30.0, 5.0), (0.0, 0.0)),
        }
    )
    assert m.pick({"r3": res}, "cur", ["a", "b", "c"], "person_val150")["pick"] == "b"
    assert m.pick({"r3": res}, "cur", ["c", "b", "a"], "person_val150")["pick"] == "c"


def test_refuses_test_sets_and_a_bad_current_row() -> None:
    m = load()
    test = sweep({"cur": ((1.0, 1.0), (0.0, 0.0))}, sets=("inria288", "person282"))
    with pytest.raises(SystemExit, match="test-set"):
        m.pick({"r3": test}, "cur", [], "person282")
    assert m.pick({"r3": test}, "cur", [], "person282", allow_test_sets=True)["pick"] == "cur"
    with pytest.raises(SystemExit, match="missing runs"):
        m.pick({"r3": MAIN}, "missing", ["cur"], "person_val150")
    with pytest.raises(SystemExit, match="gain-set"):
        m.pick({"r3": MAIN}, "cur", ["ok_big"], "coco_val")


def test_main_writes_selection_json_and_markdown(tmp_path: Path) -> None:
    m = load()
    (tmp_path / "r3.json").write_text(json.dumps(MAIN))
    (tmp_path / "adv.json").write_text(json.dumps(EXTRA))
    m.main(
        [
            "--results",
            f"r3={tmp_path / 'r3.json'}",
            "--results",
            f"advcloak={tmp_path / 'adv.json'}",
            "--current",
            "cur",
            "--candidates",
            *CANDS,
            "--gain-set",
            "person_val150",
            "--out",
            str(tmp_path / "o"),
        ]
    )
    s = json.loads((tmp_path / "o" / "selection.json").read_text())
    assert s["pick"] == "ok_big" and s["rule"]["min_gain"] == 1.0
    assert s["rule"]["extra_attacks"] == ["advcloak"]
    assert s["results_files"]["r3"] == str((tmp_path / "r3.json").resolve())
    md = (tmp_path / "o" / "selection.md").read_text()
    assert "| won back person_val150 | won back inria_val100 |" in md
    assert "| ok_big | 5.0 | 28.5 | -2.0 | -0.5 | 7.0 | yes |  |" in md
    assert "**Pick:** ok_big (changed)." in md
