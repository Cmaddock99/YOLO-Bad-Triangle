"""The picker refuses the locked Open Images exam set like the two test sets."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "pick", ROOT / "scripts" / "analysis" / "pick_defense_setting.py"
)
pick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pick)


def test_exam_set_is_refused_like_a_test_set():
    assert {"inria288", "person282", "oi_exam400"} <= pick.TEST_SETS
    assert "oi_val600" not in pick.TEST_SETS
