"""Paired bootstrap of AP50, fast: the same draws and the same numbers as ``bootstrap_ap.py``.

``bootstrap_ap.paired_bootstrap`` rebuilds and re-sorts every detection for each draw. Here a run is
sorted once (``PackedRun``); a draw is then only a count per photo (how often it was picked), and
each detection is repeated that often, already in order. Repeating matters: jumping over the copies
with a weighted sum skips points of the precision-recall curve and moves AP50 on small sets.
Class and interpolation rules are ultralytics' ``ap_per_class``.

Only the order of different detections with exactly equal confidence can differ from the slow path
(it depends on the sort there).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

EPS = 1e-16  # ultralytics' ap_per_class: added to the number of labels in the recall
GRID = np.linspace(0, 1, 101)  # its 101-point interpolation


class _ClassRun:
    """One class of one run: detections by falling confidence, labels per photo."""

    def __init__(self, tp: np.ndarray, conf: np.ndarray, photo: np.ndarray, labels: np.ndarray):
        order = np.argsort(-conf, kind="stable")
        self.tp = tp[order].astype(float)
        self.conf = conf[order]
        self.photo = photo[order]
        self.labels = labels

    def mixed_ties(self) -> bool:
        """A hit and a miss share one confidence, so their order (and AP50) is not fixed."""
        if not len(self.conf):
            return False
        starts = np.flatnonzero(np.r_[True, np.diff(self.conf) != 0])
        lowest = np.minimum.reduceat(self.tp, starts)
        return bool((np.maximum.reduceat(self.tp, starts) != lowest).any())

    def ap50(self, counts: np.ndarray) -> float | None:
        """None when the draw has no label of this class (ultralytics leaves the class out)."""
        n_labels = int((counts * self.labels).sum())
        if n_labels == 0:
            return None
        tp = np.repeat(self.tp, counts[self.photo])
        if not len(tp):
            return 0.0
        hits = np.cumsum(tp)
        recall = hits / (n_labels + EPS)
        precision = hits / np.arange(1, len(tp) + 1)
        mrec = np.concatenate(([0.0], recall, [1.0]))
        mpre = np.concatenate(([1.0], precision, [0.0]))
        mpre = np.flip(np.maximum.accumulate(np.flip(mpre)))
        y = np.interp(GRID, mrec, mpre)
        return float(np.sum(np.diff(GRID) * (y[1:] + y[:-1]) / 2.0))


class PackedRun:
    """One run's per-photo matches (``bootstrap_ap``'s ``Image`` dicts, in the shared photo order)."""

    def __init__(self, images: Sequence[dict[str, np.ndarray]]):
        self.n = len(images)
        photo = np.repeat(np.arange(self.n), [len(im["conf"]) for im in images])
        label_photo = np.repeat(np.arange(self.n), [len(im["target_cls"]) for im in images])

        def joined(key: str) -> np.ndarray:
            return np.concatenate([im[key] for im in images], 0) if images else np.zeros(0)

        targets, conf, pred_cls = joined("target_cls"), joined("conf"), joined("pred_cls")
        tp50 = joined("tp").reshape(len(conf), -1)[:, 0] if len(conf) else np.zeros(0)
        self.classes = [
            _ClassRun(
                tp50[pred_cls == c],
                conf[pred_cls == c],
                photo[pred_cls == c],
                np.bincount(label_photo[targets == c], minlength=self.n),
            )
            for c in np.unique(targets)
        ]

    def mixed_ties(self) -> bool:
        return any(c.mixed_ties() for c in self.classes)

    def ap50(self, counts: np.ndarray | None = None) -> float:
        """Mean AP50 over the classes that have labels; NaN when a draw has no label at all."""
        w = np.ones(self.n, dtype=int) if counts is None else np.asarray(counts)
        if w.shape != (self.n,) or not np.issubdtype(w.dtype, np.integer):
            raise ValueError(f"want one whole count per photo ({self.n}), got {w.dtype} {w.shape}")
        scores = [s for c in self.classes if (s := c.ap50(w)) is not None]
        return float(np.mean(scores)) if scores else float("nan")


def paired_draws(runs: dict[str, PackedRun], n: int, seed: int) -> dict[str, np.ndarray]:
    """AP50 of every run on the same ``n`` resamples: the same draws as the slow path's ``seed``."""
    sizes = {run.n for run in runs.values()}
    if len(sizes) != 1:
        raise ValueError(f"runs must cover the same images, got sizes {sorted(sizes)}")
    m = sizes.pop()
    rng = np.random.default_rng(seed)
    out = {name: np.empty(n) for name in runs}
    for b in range(n):
        counts = np.bincount(rng.integers(0, m, size=m), minlength=m)
        for name, run in runs.items():
            out[name][b] = run.ap50(counts)
    return out


def protection_left(d_ref: np.ndarray | float, d_fresh: np.ndarray | float) -> np.ndarray:
    """R = (D_ref - D_fresh) / D_ref (protocol v2): the share of the reference patch's damage to the
    stock model that is gone. Paired draws in, draws out; NaN where the reference does no damage."""
    ref, fresh = np.broadcast_arrays(np.asarray(d_ref, float), np.asarray(d_fresh, float))
    return np.divide(ref - fresh, ref, out=np.full(ref.shape, np.nan), where=ref > 0)
