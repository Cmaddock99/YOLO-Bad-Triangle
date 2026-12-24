#!/usr/bin/env python3
"""Mutation check for ``BaseModel.scores``: every one-line breakage must fail tests/test_model_gradients.py.

Each breakage goes into its own temp copy of ``src`` (links to the weights and photos), run with
``python -B``; the working tree is never edited. Exits 1 if the unbroken copy fails, a breakage survives, or
its text isn't found exactly once.

    .venv/bin/python scripts/diagnostics/gradient_interface_mutants.py --workers 2
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST = "tests/test_model_gradients.py"
GRAD = "src/lab/models/gradients.py"
YOLO = "src/lab/plugins/core/models/yolo_adapter.py"
BASE = "src/lab/models/base_model.py"
HOOK = "src/lab/fortify/head_logits.py"

MUTANTS = {  # name: (file, exact old text, new text)
    "subclass heads accepted": (
        GRAD,
        "if type(head) is not self.head_class:",
        "if not isinstance(head, self.head_class):",
    ),
    "any head accepted": (GRAD, "if type(head) is not self.head_class:", "if False:"),
    "stock check off": (GRAD, "if not gap <= STOCK_TOL:", "if False:"),
    "stock check far too loose": (GRAD, "STOCK_TOL = 1e-3", "STOCK_TOL = 1e3"),
    "stock check reads the other branch": (GRAD, 'preds["one2one"] if', 'preds["one2many"] if'),
    "dead-gradient check off": (GRAD, "x.requires_grad and not logits.requires_grad", "False"),
    "dead-gradient check ignores no_grad": (GRAD, "if torch.is_grad_enabled() and x", "if x"),
    "train-mode check off": (
        GRAD,
        "if any(m.training for m in self.model.modules()):",
        "if False:",
    ),
    "train-mode check looks at the top only": (
        GRAD,
        "any(m.training for m in self.model.modules())",
        "self.model.training",
    ),
    "channel check off": (GRAD, "x.shape[1] != 3", "False"),
    "dtype check off": (GRAD, "not x.is_floating_point()", "False"),
    "batch-dimension check off": (GRAD, "x.ndim != 4", "False"),
    "height not checked": (GRAD, "if x.shape[2] % stride or", "if"),
    "width not checked": (GRAD, " or x.shape[3] % stride:", ":"),
    "stride of the finest level": (GRAD, "self.head.stride.max()", "self.head.stride.min()"),
    "0-255 pixels accepted": (GRAD, "high <= 1 + 1e-3", "high <= 256"),
    "negative pixels accepted": (GRAD, "low >= -1e-3", "low >= -1"),
    "logits detached": (GRAD, "ClassScores(logits=logits,", "ClassScores(logits=logits.detach(),"),
    "probabilities instead of logits": (
        GRAD,
        "ClassScores(logits=logits,",
        "ClassScores(logits=logits.sigmoid(),",
    ),
    "centres shifted": (GRAD, "centers=centers)", "centers=centers + 0.5)"),
    "world: probabilities instead of logits": (
        GRAD,
        'logits = side["scores"]',
        'logits = side["scores"].sigmoid()',
    ),
    "world: logits detached": (GRAD, 'side["scores"]', 'side["scores"].detach()'),
    "world: not compared with the report": (
        GRAD,
        "        _check_gap(logits.sigmoid(), reported[:, 4:])\n",
        "",
    ),
    "world: compared with the wrong rows": (GRAD, "reported[:, 4:]", "reported[:, 3:-1]"),
    "world: centres with height and width swapped": (
        GRAD,
        "int(x.shape[-2]), int(x.shape[-1])",
        "int(x.shape[-1]), int(x.shape[-2])",
    ),
    "world: read as a plain head": (
        GRAD,
        "WorldDetectScores(model) if world else",
        "DetectHeadScores(model) if world else",
    ),
    "stock comparison skipped": (GRAD, "        _check_gap(logits, self._stock)\n", ""),
    "batch norm guard does nothing": (
        GRAD,
        "output.register_hook(torch.Tensor.contiguous)",
        "pass",
    ),
    "batch norm guard off for scores": (GRAD, "        guard_batch_norms(model)\n", ""),
    "stock hook left on": (GRAD, "            handle.remove()", "            pass"),
    "gradient path on the shared model": (
        YOLO,
        "model: Any = YOLO(normalize_model_path(self.model)).model",
        "self._ensure_loaded(); model: Any = self._model.model",
    ),
    "copy left in train mode": (
        YOLO,
        "model.eval().requires_grad_(False)",
        "model.requires_grad_(False)",
    ),
    "copy's weights not frozen": (YOLO, "model.eval().requires_grad_(False)", "model.eval()"),
    "load() keeps the old copy": (YOLO, "        self._grad = None\n", ""),
    "copy built by load()": (
        YOLO,
        "        self._grad = None\n",
        "        self._grad = build_head_scores(network)\n",
    ),
    "default returns nothing": (BASE, "        raise GradientsUnavailable(", "        return ("),
    "hook takes the wrong branch": (
        HOOK,
        'self.head.one2one if getattr(self.head, "end2end", False) else self.head.one2many',
        "self.head.one2many",
    ),
    "hook detaches the features": (
        HOOK,
        "self._feats = list(inputs[0])",
        "self._feats = [f.detach() for f in inputs[0]]",
    ),
}


def run(name: str, change: tuple[str, str, str] | None, threads: int) -> tuple[str, bool, str]:
    with tempfile.TemporaryDirectory(prefix="grad_mutant_") as tmp:
        work = Path(tmp)
        shutil.copytree(ROOT / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__"))
        (work / "tests").mkdir()
        for rel in (TEST, "tests/conftest.py", "pyproject.toml"):
            shutil.copy(ROOT / rel, work / rel)
        for rel in (
            "yolo26n.pt",
            "yolov8n.pt",
            "yolov8s-worldv2.pt",
            "inria/val100",
            "coco/person_val150",
        ):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).symlink_to((ROOT / rel).resolve())
        if change:
            rel, old, new = change
            text = (work / rel).read_text()
            if text.count(old) != 1:
                return name, False, f"text found {text.count(old)} times in {rel}"
            (work / rel).write_text(text.replace(old, new))
        env = {**os.environ, "OMP_NUM_THREADS": str(threads), "PYTHONPATH": str(work / "src")}
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                TEST,
                "-q",
                "-x",
                "-rfs",
                "-p",
                "no:cacheprovider",
            ],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    failed = sorted(set(re.findall(r"^FAILED \S+::(\w+)", result.stdout, re.M)))
    summary = (result.stdout.strip().splitlines() or [result.stderr[-300:]])[-1]
    if change is None:  # everything must pass, and nothing may be skipped
        return name, result.returncode == 0 and "skipped" not in summary, summary
    # caught = a test failed (exit 1); a file that doesn't even import (exit 2) proves nothing
    return name, result.returncode == 1 and bool(failed), ", ".join(failed) or summary


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--threads", type=int, default=2, help="torch threads per worker")
    args = parser.parse_args()
    jobs: list[tuple[str, tuple[str, str, str] | None]] = [("(unbroken)", None), *MUTANTS.items()]
    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(lambda job: run(*job, args.threads), jobs))
    for name, good, detail in results:
        word = (
            ("PASSES" if good else "FAILS")
            if name == "(unbroken)"
            else ("CAUGHT" if good else "SURVIVED")
        )
        print(f"{word:9}{name}: {detail}")
    bad = [name for name, good, _ in results if not good]
    print(f"{len(MUTANTS)} breakages, not caught: {bad or 'none'}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
