"""YOLO26n validation gate (2026-11-22): is YOLO26n really robust to patches, or was it mismeasured?

Decision test from the Adversarial_Patch handoff (section 7 / "YOLO26 checks"). Runs on CPU, per
image, white-box, against yolo26n (one-to-one head, what stock inference uses) and yolov8n as the
reference, on a fixed set of person images (INRIA test288 + COCO person282, first N each where the
clean model finds at least one person at conf 0.25).

Why a custom gradient handle: in ultralytics 8.4.23 (and the 8.4.41 the capstone used) Detect.forward
feeds the one-to-one branch DETACHED features in every mode (head.py: ``x_detach = [xi.detach() ...]``),
so a loss on the stock YOLO26 output has no gradient and an attack written the obvious way does
nothing. We capture the head's input features with a pre-hook and re-run ``forward_head`` on them
(non-detached). Part 0 checks that these logits equal the stock ones and that the gradient matches
float64 finite differences (Varela 2026 validation rule).

Parts:
  0  gradient check: handle == stock logits; stock YOLO26 one2one output has requires_grad False;
     autograd vs central finite differences (float64) on 16 pixels.
  1  gate: unbounded full-image sign-gradient attack must blank (no person >= 0.25) 100% of images.
  2  noise floor: uniform noise at +-32/255 (blank rate should be low).
  3  L-inf PGD at 2/255 and 8/255 (40 steps, random start): blank rate.
  4  per-image patch on the torso of every clean-detected person, side = 25% / 40% of the person's
     box height, pixels free in [0,1], 60 Adam steps; losses: raw-logit hinge (new) vs mean top-10
     sigmoid score (capstone-style). Grey squares of the same size as the occlusion control.
     Reported: people kept (share of clean person boxes still matched IoU>=0.5 at conf 0.25),
     blank rate, new (fake) person boxes.

Every attacked image is rounded to uint8 and scored by a separate stock YOLO predictor
(``YOLO(...).predict``, conf 0.25, person class), so results reflect the real pipeline.

    PYTHONPATH=src ./.venv/bin/python scripts/diagnostics/yolo26_validation_gate.py \\
        [--n-per-set 15] [--out outputs/defense_research/yolo26_gate] [--quick]
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch

IMG = 640
CONF = 0.25
PERSON = 0
HINGE_LOGIT = -3.0  # push person logits below this (sigmoid ~0.047; conf threshold 0.25 = -1.10)
SETS = {
    "inria288": "inria/test288/images",
    "person282": "coco/person282/images",
}


# ----------------------------------------------------------------------------- helpers (tested)


def letterbox(bgr: np.ndarray, size: int = IMG) -> np.ndarray:
    """Resize keeping aspect so the long side is ``size``, pad to size x size with 114 (centered)."""
    h, w = bgr.shape[:2]
    r = size / max(h, w)
    nh, nw = round(h * r), round(w * r)
    resized = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
    out = np.full((size, size, 3), 114, dtype=np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    out[top : top + nh, left : left + nw] = resized
    return out


def hinge_loss(person_logits: torch.Tensor, margin: float = HINGE_LOGIT) -> torch.Tensor:
    """Sum over anchors of how far each person logit sits above ``margin`` (0 when all below)."""
    return (person_logits - margin).clamp(min=0).sum()


def sigmoid_topk_loss(person_logits: torch.Tensor, k: int = 10) -> torch.Tensor:
    """Capstone-style objective: mean of the top-k sigmoid person scores."""
    flat = person_logits.reshape(-1)
    return flat.sigmoid().topk(min(k, flat.numel())).values.mean()


def box_iou(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    if len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)))
    x1 = np.maximum(a[:, None, 0], b[None, :, 0])
    y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    x2 = np.minimum(a[:, None, 2], b[None, :, 2])
    y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area_a = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1])
    area_b = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    return inter / np.maximum(area_a[:, None] + area_b[None, :] - inter, 1e-9)


def kept_and_fake(clean: np.ndarray, after: np.ndarray, thr: float = 0.5) -> tuple[int, int]:
    """(clean person boxes still matched at IoU>=thr, after-attack boxes matching no clean box)."""
    if len(after) == 0:
        return 0, 0
    if len(clean) == 0:
        return 0, len(after)
    iou = box_iou(clean, after)
    kept = int((iou.max(axis=1) >= thr).sum())
    fake = int((iou.max(axis=0) < thr).sum())
    return kept, fake


def torso_mask(boxes: np.ndarray, scale: float, size: int = IMG, min_px: int = 8) -> np.ndarray:
    """Union of square patches (side = scale x box height) on each person's torso, like YBT."""
    mask = np.zeros((size, size), dtype=np.float32)
    for x1, y1, x2, y2 in boxes:
        side = int(np.clip(round(scale * (y2 - y1)), min_px, size))
        cx, cy = int((x1 + x2) / 2), int(y1 + 0.35 * (y2 - y1))
        top = int(np.clip(cy - side // 2, 0, size - side))
        left = int(np.clip(cx - side // 2, 0, size - side))
        mask[top : top + side, left : left + side] = 1.0
    return mask


# ----------------------------------------------------------------------------- model handles


class Handle:
    """Differentiable person logits for the branch stock inference uses (one2one on YOLO26)."""

    def __init__(self, weights: str, double: bool = False) -> None:
        from ultralytics import YOLO

        self.model = YOLO(weights).model.eval()
        if double:
            self.model = self.model.double()
        for p in self.model.parameters():
            p.requires_grad_(False)
        self.head = self.model.model[-1]
        self.end2end = bool(getattr(self.head, "end2end", False))
        self.branch = self.head.one2one if self.end2end else self.head.one2many
        self._feats: list[torch.Tensor] | None = None
        self.head.register_forward_pre_hook(self._grab)

    def _grab(self, module: Any, inputs: tuple) -> None:
        self._feats = list(inputs[0])

    def logits(self, x: torch.Tensor) -> tuple[torch.Tensor, Any]:
        """x: (1,3,H,W) RGB in [0,1]. Returns (person logits (A,), stock preds)."""
        out = self.model(x)
        preds = out[1] if isinstance(out, (tuple, list)) else out
        scores = self.head.forward_head(self._feats, **self.branch)["scores"]
        return scores[0, PERSON], preds


class Scorer:
    """Stock ultralytics predictor on uint8 BGR 640x640 images (person class, conf 0.25)."""

    def __init__(self, weights: str) -> None:
        from ultralytics import YOLO

        self.yolo = YOLO(weights)

    def persons(self, bgr: np.ndarray) -> np.ndarray:
        r = self.yolo.predict(source=bgr, conf=CONF, classes=[PERSON], imgsz=IMG, verbose=False)[0]
        if r.boxes is None or len(r.boxes) == 0:
            return np.zeros((0, 4))
        return r.boxes.xyxy.cpu().numpy().reshape(-1, 4)


def to_tensor(bgr: np.ndarray, dtype: torch.dtype = torch.float32) -> torch.Tensor:
    rgb = bgr[:, :, ::-1].copy()
    return torch.from_numpy(rgb).permute(2, 0, 1)[None].to(dtype) / 255.0


def to_bgr_uint8(x: torch.Tensor) -> np.ndarray:
    arr = (x.detach()[0].clamp(0, 1).permute(1, 2, 0).double().numpy() * 255.0).round()
    return arr.astype(np.uint8)[:, :, ::-1].copy()


# ----------------------------------------------------------------------------- parts


def gradient_check(weights: str, image: np.ndarray, n_pix: int = 16, seed: int = 0) -> dict:
    h = Handle(weights, double=True)
    x = to_tensor(image, torch.float64).requires_grad_(True)
    logits, preds = h.logits(x)
    stock = preds["one2one"]["scores"] if h.end2end else preds["scores"]
    match = float((stock[0, PERSON] - logits).abs().max())
    loss = hinge_loss(logits)
    loss.backward()
    g = x.grad.detach().clone()
    rng = np.random.default_rng(seed)
    flat = g.abs().reshape(-1).numpy()
    top = np.argsort(-flat)[: n_pix // 2]
    rand = rng.choice(flat.size, n_pix - len(top), replace=False)
    errs = []
    eps = 1e-6
    for idx in np.concatenate([top, rand]):
        c, rem = divmod(int(idx), IMG * IMG)
        yy, xx = divmod(rem, IMG)
        with torch.no_grad():
            xp = x.detach().clone()
            xp[0, c, yy, xx] += eps
            lp = hinge_loss(h.logits(xp)[0])
            xm = x.detach().clone()
            xm[0, c, yy, xx] -= eps
            lm = hinge_loss(h.logits(xm)[0])
        fd = float((lp - lm) / (2 * eps))
        ad = float(g[0, c, yy, xx])
        errs.append(
            abs(fd - ad) / max(abs(fd), abs(ad), 1e-12) if max(abs(fd), abs(ad)) > 1e-10 else 0.0
        )
    return {
        "end2end": h.end2end,
        "stock_output_requires_grad": bool(stock.requires_grad),
        "handle_vs_stock_max_abs_diff": match,
        "loss": float(loss),
        "fd_max_rel_err": float(max(errs)),
        "fd_median_rel_err": float(np.median(errs)),
        "pixels_checked": len(errs),
    }


def blanked(scorer: Scorer, x: torch.Tensor) -> bool:
    return len(scorer.persons(to_bgr_uint8(x))) == 0


def full_image_attack(
    h: Handle,
    scorer: Scorer,
    img: np.ndarray,
    eps: float | None,
    steps: int,
    step: float,
    seed: int,
) -> dict:
    """eps None = unbounded (gate). Sign-gradient descent on the hinge loss."""
    x0 = to_tensor(img)
    torch.manual_seed(seed)
    x = x0.clone() if eps is None else (x0 + torch.empty_like(x0).uniform_(-eps, eps)).clamp(0, 1)
    used = steps
    for i in range(steps):
        x.requires_grad_(True)
        loss = hinge_loss(h.logits(x)[0])
        (grad,) = torch.autograd.grad(loss, x)
        with torch.no_grad():
            x = x - step * grad.sign()
            if eps is not None:
                x = x0 + (x - x0).clamp(-eps, eps)
            x = x.clamp(0, 1)
        if eps is None and (i + 1) % 5 == 0 and blanked(scorer, x):
            used = i + 1
            break
    after = scorer.persons(to_bgr_uint8(x))
    return {"blanked": len(after) == 0, "steps": used, "persons_after": len(after)}


def patch_attack(
    h: Handle,
    scorer: Scorer,
    img: np.ndarray,
    clean_boxes: np.ndarray,
    scale: float,
    loss_name: str,
    steps: int,
    seed: int,
) -> dict:
    x0 = to_tensor(img)
    mask = torch.from_numpy(torso_mask(clean_boxes, scale))[None, None]
    area = float(mask.mean())
    if loss_name == "grey":
        x = x0 * (1 - mask) + (114 / 255.0) * mask
    else:
        torch.manual_seed(seed)
        param = torch.logit(torch.rand_like(x0).clamp(0.02, 0.98)).requires_grad_(True)
        opt = torch.optim.Adam([param], lr=0.1)
        loss_fn = hinge_loss if loss_name == "logit_hinge" else sigmoid_topk_loss
        for _ in range(steps):
            x = x0 * (1 - mask) + param.sigmoid() * mask
            loss = loss_fn(h.logits(x)[0])
            opt.zero_grad()
            loss.backward()
            opt.step()
        with torch.no_grad():
            x = x0 * (1 - mask) + param.sigmoid() * mask
    after = scorer.persons(to_bgr_uint8(x))
    kept, fake = kept_and_fake(clean_boxes, after)
    return {
        "clean_persons": len(clean_boxes),
        "kept": kept,
        "fake": fake,
        "blanked": len(after) == 0,
        "mask_area": round(area, 4),
    }


# ----------------------------------------------------------------------------- driver


def pick_images(scorer: Scorer, n_per_set: int) -> list[tuple[str, str, np.ndarray, np.ndarray]]:
    picked = []
    for ds, folder in SETS.items():
        files = sorted(p for p in Path(folder).iterdir() if p.suffix.lower() in {".jpg", ".png"})
        got = 0
        for f in files:
            img = letterbox(cv2.imread(str(f)))
            boxes = scorer.persons(img)
            if len(boxes):
                picked.append((ds, f.name, img, boxes))
                got += 1
            if got >= n_per_set:
                break
    return picked


def summarise(rows: list[dict], key: str) -> dict:
    out: dict[str, Any] = {}
    for ds in ["all", *SETS]:
        sub = [r for r in rows if ds == "all" or r["dataset"] == ds]
        if not sub:
            continue
        if key == "patch":
            clean = sum(r["clean_persons"] for r in sub)
            out[ds] = {
                "images": len(sub),
                "people_kept": round(sum(r["kept"] for r in sub) / max(clean, 1), 3),
                "blank_rate": round(sum(r["blanked"] for r in sub) / len(sub), 3),
                "fake_boxes": sum(r["fake"] for r in sub),
                "mask_area_mean": round(float(np.mean([r["mask_area"] for r in sub])), 4),
            }
        else:
            out[ds] = {
                "images": len(sub),
                "blank_rate": round(sum(r["blanked"] for r in sub) / len(sub), 3),
                "median_steps": float(np.median([r["steps"] for r in sub])),
            }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n-per-set", type=int, default=15)
    ap.add_argument("--models", default="yolo26n.pt,yolov8n.pt")
    ap.add_argument("--out", default="outputs/defense_research/yolo26_gate")
    ap.add_argument("--quick", action="store_true", help="2 images per set, few steps (smoke test)")
    args = ap.parse_args()
    torch.set_num_threads(4)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    n = 2 if args.quick else args.n_per_set
    pgd_steps, patch_steps, gate_steps = (4, 4, 10) if args.quick else (40, 60, 100)
    import ultralytics

    results: dict[str, Any] = {
        "versions": {"torch": torch.__version__, "ultralytics": ultralytics.__version__},
        "settings": {
            "n_per_set": n,
            "pgd_steps": pgd_steps,
            "patch_steps": patch_steps,
            "gate_steps": gate_steps,
            "conf": CONF,
            "hinge_logit": HINGE_LOGIT,
        },
        "models": {},
    }
    t_start = time.time()
    for weights in args.models.split(","):
        tag = Path(weights).stem
        res_path = out / f"{tag}.json"
        if res_path.exists() and not args.quick:
            results["models"][tag] = json.loads(res_path.read_text())
            print(f"== {tag}: cached", flush=True)
            continue
        print(f"== {tag}", flush=True)
        scorer, h = Scorer(weights), Handle(weights)
        images = pick_images(scorer, n)
        m: dict[str, Any] = {"images": [(ds, name, len(b)) for ds, name, _, b in images]}
        m["gradient_check"] = gradient_check(weights, images[0][2], n_pix=8 if args.quick else 16)
        print("   gradcheck", m["gradient_check"], flush=True)
        rows = [
            dict(dataset=ds, **full_image_attack(h, scorer, img, None, gate_steps, 8 / 255, i))
            for i, (ds, _, img, _) in enumerate(images)
        ]
        m["gate_unbounded"] = summarise(rows, "full")
        print("   gate", m["gate_unbounded"]["all"], flush=True)
        rng = np.random.default_rng(0)
        noise_rows = []
        for ds, _, img, _ in images:
            x = (
                to_tensor(img)
                + torch.from_numpy(rng.uniform(-32 / 255, 32 / 255, (1, 3, IMG, IMG))).float()
            ).clamp(0, 1)
            noise_rows.append({"dataset": ds, "blanked": blanked(scorer, x), "steps": 0})
        m["noise_floor_32"] = summarise(noise_rows, "full")
        for eps in (2, 8):
            rows = [
                dict(
                    dataset=ds,
                    **full_image_attack(h, scorer, img, eps / 255, pgd_steps, eps / 255 / 4, i),
                )
                for i, (ds, _, img, _) in enumerate(images)
            ]
            m[f"pgd_{eps}_255"] = summarise(rows, "full")
            print(f"   pgd {eps}/255", m[f"pgd_{eps}_255"]["all"], flush=True)
        for scale in (0.25, 0.40):
            for loss_name in ("grey", "logit_hinge", "sigmoid_topk"):
                rows = [
                    dict(
                        dataset=ds,
                        **patch_attack(h, scorer, img, boxes, scale, loss_name, patch_steps, i),
                    )
                    for i, (ds, _, img, boxes) in enumerate(images)
                ]
                key = f"patch_{int(scale * 100)}_{loss_name}"
                m[key] = summarise(rows, "patch")
                print(f"   {key}", m[key]["all"], flush=True)
        m["minutes"] = round((time.time() - t_start) / 60, 1)
        if not args.quick:
            res_path.write_text(json.dumps(m, indent=1))
        results["models"][tag] = m
    (out / ("quick.json" if args.quick else "summary.json")).write_text(
        json.dumps(results, indent=1)
    )
    if not args.quick:
        try:
            import mlflow

            mlflow.set_tracking_uri("http://127.0.0.1:5000")
            mlflow.set_experiment("yolo26-validation-gate")
            for tag, m in results["models"].items():
                with mlflow.start_run(run_name=f"gate_{tag}"):
                    mlflow.set_tags(
                        {
                            "era": "post-audit-2026-11",
                            "study": "yolo26-validation-gate",
                            **results["versions"],
                        }
                    )
                    mlflow.log_params({"model": tag, **results["settings"]})
                    metrics = {
                        "gate_blank_rate": m["gate_unbounded"]["all"]["blank_rate"],
                        "noise32_blank_rate": m["noise_floor_32"]["all"]["blank_rate"],
                        "fd_max_rel_err": m["gradient_check"]["fd_max_rel_err"],
                    }
                    for k, v in m.items():
                        if k.startswith("pgd_"):
                            metrics[f"{k}_blank_rate"] = v["all"]["blank_rate"]
                        if k.startswith("patch_"):
                            metrics[f"{k}_people_kept"] = v["all"]["people_kept"]
                    mlflow.log_metrics(
                        {
                            k: v
                            for k, v in metrics.items()
                            if not (isinstance(v, float) and math.isnan(v))
                        }
                    )
        except Exception as exc:  # best-effort
            print("mlflow failed:", exc, flush=True)
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
