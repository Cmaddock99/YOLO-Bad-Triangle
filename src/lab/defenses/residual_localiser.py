"""Training-free patch localiser from a photographic denoiser (Varela 2026, Part III).

Port of the "Locate and Mask" localiser by Christian David Varela ("Locate and Mask: Training-Free
Adversarial Patch Removal from a Photographic Denoiser. YOLO26 Under White-Box Access, Part III of
III", 2026; code: github.com/dreamsudo/yolo26-purple-team-threat-map, commit 7714bb9, MIT License,
notice at the end of this docstring). How it works: a small diffusion denoiser trained only on clean
photographs predicts the noise added at 8 levels; its squared error per pixel (the residual map) is
high where the content isn't a photograph. The best square window per side (mean residual minus the
frame median) is compared with a per-side null from clean photos; a flagged window is painted grey
and the detector runs on the result.

- ``TinyUNetDenoiser``, ``make_schedule``, ``add_noise`` and ``timestep_embedding`` are copied from
  his ``lab/core/denoiser/dpc_phase1.py``.
- ``residual_map`` is his ``level_map`` and ``best_window_reference`` his ``best_window``
  (``lab/defence/t10_patch_localisation.py``); ``best_window`` is an exact vectorised version.
- ``localise`` applies the flag and chosen-side rule of his t10/t11 scripts, plus the
  suppress-and-search-again step of his two-patch condition
  (``lab/defence/t13_localiser_extensions.py``), repeated up to ``max_windows`` times:
  ``max_windows=1`` is the paper's localiser, 2 is his t13 condition.

``tests/test_residual_localiser.py`` checks each piece against the original code in a local clone
(``$VARELA_ROOT``, default ``~/third_party/yolo26-purple-team-threat-map``), skipped when absent.

Changes for this lab (parameters; the defaults reproduce the paper's localiser):

- ``max_windows`` above 2, because our threat model puts a patch on every person;
- the windows are found on the 640 x 640 letterbox (as in the paper) and mapped back onto the
  full-size photo, which is masked there: the lab defends at native resolution and the detector
  letterboxes afterwards;
- an optional on-disk map cache keyed by the letterboxed pixels and every map setting, so several
  defense rows can share one map (the map costs about 26 s per photo on the NUC CPU).

MIT License

Copyright (c) 2026 Christian David Varela

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

IMGSZ = 640
TILE = 128
T_STEPS, BETA_LO, BETA_HI = 1000, 1e-4, 0.02
PROBES: tuple[int, ...] = (11, 17, 26, 38, 55, 79, 113, 165)
STRIDE = 8
GREY = 114
PAPER_SIDES: tuple[int, ...] = (128, 157, 202)  # 4 / 6 / 10 % of the frame (t10, t11)
T13_SIDES: tuple[int, ...] = (64, 90, 128, 157, 202)  # adds 1 / 2 % (t13)
FILLS = ("grey", "telea")
# The paper's per-side clean nulls, set on its tuning split (results/t18_thresholds_tuning.json).
PAPER_NULL: dict[str, dict[str, float]] = {
    "128": {"median": 0.1271015778183937, "sd": 0.07674697532035589, "thr95": 0.2583223983645439},
    "157": {"median": 0.11554518714547157, "sd": 0.07052259395393236, "thr95": 0.24426329880952832},
    "202": {"median": 0.10139277204871178, "sd": 0.06192311467450616, "thr95": 0.22054395675659172},
}


# --------------------------------------------------------------------------------------------
# Denoiser: copied from dpc_phase1.py (TinyUNetDenoiser, 1,013,091 weights).
# --------------------------------------------------------------------------------------------
def make_schedule(device: str | torch.device = "cpu") -> torch.Tensor:
    """alpha_bar, cumprod in float64 on the CPU, then cast to float32 on ``device``."""
    beta = torch.linspace(BETA_LO, BETA_HI, T_STEPS, dtype=torch.float64)
    return torch.cumprod(1.0 - beta, dim=0).float().to(device)


def add_noise(
    x0: torch.Tensor, t: torch.Tensor, eps: torch.Tensor, alpha_bar: torch.Tensor
) -> torch.Tensor:
    """x_t = sqrt(abar[t]) * x0 + sqrt(1 - abar[t]) * eps."""
    a = alpha_bar[t].view(-1, 1, 1, 1)
    return a.sqrt() * x0 + (1.0 - a).sqrt() * eps


def timestep_embedding(t: torch.Tensor, dim: int = 128) -> torch.Tensor:
    half = dim // 2
    freqs = torch.exp(
        -math.log(10000.0) * torch.arange(half, dtype=torch.float32, device=t.device) / half
    )
    args = t.float().unsqueeze(1) * freqs.unsqueeze(0)
    return torch.cat([torch.sin(args), torch.cos(args)], dim=1)


class TimeConditionedBlock(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, time_dim: int = 128) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(in_ch, out_ch, 3, padding=1)
        self.conv2 = nn.Conv2d(out_ch, out_ch, 3, padding=1)
        self.norm1 = nn.GroupNorm(8, out_ch)
        self.norm2 = nn.GroupNorm(8, out_ch)
        self.time = nn.Linear(time_dim, out_ch)
        self.skip: nn.Module = nn.Conv2d(in_ch, out_ch, 1) if in_ch != out_ch else nn.Identity()

    def forward(self, x: torch.Tensor, t_emb: torch.Tensor) -> torch.Tensor:
        h = self.norm1(self.conv1(x))
        h = h + self.time(t_emb)[:, :, None, None]
        h = F.silu(h)
        h = self.norm2(self.conv2(h))
        return F.silu(h + self.skip(x))


class SelfAttention2D(nn.Module):
    def __init__(self, channels: int, num_heads: int = 4) -> None:
        super().__init__()
        self.h = num_heads
        self.norm = nn.GroupNorm(8, channels)
        self.qkv = nn.Conv2d(channels, channels * 3, 1)
        self.proj = nn.Conv2d(channels, channels, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        B, C, H, W = x.shape
        q, k, v = self.qkv(self.norm(x)).reshape(B, 3, self.h, C // self.h, H * W).unbind(1)
        a = torch.softmax(q.transpose(-2, -1) @ k / math.sqrt(C // self.h), dim=-1)
        o = (v @ a.transpose(-2, -1)).reshape(B, C, H, W)
        return x + self.proj(o)


class TinyUNetDenoiser(nn.Module):
    def __init__(
        self,
        in_channels: int = 3,
        base_channels: int = 32,
        time_dim: int = 128,
        use_attention: bool = True,
    ) -> None:
        super().__init__()
        c = base_channels
        self.time_dim = time_dim
        self.time_mlp = nn.Sequential(
            nn.Linear(time_dim, time_dim * 2), nn.SiLU(), nn.Linear(time_dim * 2, time_dim)
        )
        self.in_conv = nn.Conv2d(in_channels, c, 3, padding=1)
        self.down1 = TimeConditionedBlock(c, c * 2, time_dim)
        self.pool1 = nn.AvgPool2d(2)
        self.down2 = TimeConditionedBlock(c * 2, c * 4, time_dim)
        self.pool2 = nn.AvgPool2d(2)
        self.bottleneck = TimeConditionedBlock(c * 4, c * 4, time_dim)
        self.attn: nn.Module = (
            SelfAttention2D(c * 4, num_heads=4) if use_attention else nn.Identity()
        )
        self.up_conv2 = nn.Conv2d(c * 4, c * 2 * 4, 1)
        self.dec2 = TimeConditionedBlock(c * 4 + c * 2, c * 2, time_dim)
        self.up_conv1 = nn.Conv2d(c * 2, c * 4, 1)
        self.dec1 = TimeConditionedBlock(c * 2 + c, c, time_dim)
        self.out_conv = nn.Conv2d(c, in_channels, 3, padding=1)
        self.shuffle = nn.PixelShuffle(2)

    def forward(self, x: torch.Tensor, t: torch.Tensor) -> torch.Tensor:
        te = self.time_mlp(timestep_embedding(t, self.time_dim))
        h0 = self.in_conv(x)
        d1 = self.down1(h0, te)
        d2 = self.down2(self.pool1(d1), te)
        b = self.attn(self.bottleneck(self.pool2(d2), te))
        u2 = self.shuffle(self.up_conv2(b))
        e2 = self.dec2(torch.cat([u2, d2], dim=1), te)
        u1 = self.shuffle(self.up_conv1(e2))
        e1 = self.dec1(torch.cat([u1, d1], dim=1), te)
        return self.out_conv(e1)


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_denoiser(weights_path: str | Path, device: str = "cpu") -> TinyUNetDenoiser:
    """His released weights are a plain state dict (e.g. weights/denoiser/run_seed42_v2/best/ema.pt,
    the file his t10-t13 scripts load)."""
    model = TinyUNetDenoiser()
    state = torch.load(str(weights_path), map_location=device, weights_only=True)
    model.load_state_dict(state)
    return model.to(device).eval()


# --------------------------------------------------------------------------------------------
# Letterbox (his harness.prep_square: ultralytics LetterBox(640, auto=False), BGR -> RGB, /255).
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Letterbox:
    height: int
    width: int
    ratio: float
    top: int
    left: int
    new_h: int
    new_w: int


def letterbox_params(height: int, width: int, size: int = IMGSZ) -> Letterbox:
    """Placement that ultralytics' LetterBox(new_shape=(size, size), auto=False) uses (centred,
    scale-up allowed); the tests check it against LetterBox itself."""
    r = min(size / height, size / width)
    new_w, new_h = round(width * r), round(height * r)
    dw, dh = (size - new_w) / 2, (size - new_h) / 2
    return Letterbox(height, width, r, round(dh - 0.1), round(dw - 0.1), new_h, new_w)


def letterbox(image_bgr: np.ndarray, size: int = IMGSZ) -> tuple[np.ndarray, Letterbox]:
    from ultralytics.data.augment import LetterBox

    params = letterbox_params(int(image_bgr.shape[0]), int(image_bgr.shape[1]), size)
    out = LetterBox(new_shape=(size, size), auto=False)(image=image_bgr)
    return np.ascontiguousarray(out), params


def to_input(img640_bgr: np.ndarray) -> torch.Tensor:
    """1 x 3 x H x W float RGB in [0, 1], as prep_square returns it."""
    rgb = img640_bgr[..., ::-1].transpose(2, 0, 1)[None]
    return torch.from_numpy(np.ascontiguousarray(rgb)).float() / 255.0


# --------------------------------------------------------------------------------------------
# The map and the window search (t10).
# --------------------------------------------------------------------------------------------
@torch.no_grad()
def residual_map(
    den: nn.Module,
    x640: torch.Tensor,
    seed: int = 0,
    probes: Sequence[int] = PROBES,
    alpha_bar: torch.Tensor | None = None,
) -> np.ndarray:
    """t10's level_map: mean over the noise levels of the per-pixel squared error of the predicted
    noise (channel mean), on 25 native 128 px tiles of the 640 x 640 frame; float32 640 x 640."""
    device = next(den.parameters()).device
    ab = make_schedule(device) if alpha_bar is None else alpha_bar
    tiles = [(r, c) for r in range(0, IMGSZ, TILE) for c in range(0, IMGSZ, TILE)]
    x = torch.cat([x640.to(device)[:, :, r : r + TILE, c : c + TILE] for r, c in tiles], 0)
    g = torch.Generator().manual_seed(int(seed))
    acc = torch.zeros(len(tiles), TILE, TILE, device=device)
    for t in probes:
        tt = torch.full((len(tiles),), int(t), dtype=torch.long, device=device)
        eps = torch.randn(x.shape, generator=g).to(device)
        acc += ((den(add_noise(x, tt, eps, ab), tt) - eps) ** 2).mean(1)
    f = torch.zeros(IMGSZ, IMGSZ, device=device)
    for k, (r, c) in enumerate(tiles):
        f[r : r + TILE, c : c + TILE] = acc[k] / len(probes)
    return f.cpu().numpy()


def best_window_reference(
    R: np.ndarray, side: int, two_sided: bool = False, stride: int = STRIDE
) -> tuple[int, int, float]:
    """t10's best_window as written (loops; kept as the reference for the vectorised version)."""
    height, width = R.shape
    integral = np.pad(R, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    med = float(np.median(R))
    best: tuple[int, int, float] = (0, 0, -1e9)
    for t in range(0, height - side + 1, stride):
        for left in range(0, width - side + 1, stride):
            m = float(
                (
                    integral[t + side, left + side]
                    - integral[t, left + side]
                    - integral[t + side, left]
                    + integral[t, left]
                )
                / (side * side)
                - med
            )
            sc = abs(m) if two_sided else m
            if sc > best[2]:
                best = (t, left, sc)
    return best


def best_window(R: np.ndarray, side: int, stride: int = STRIDE) -> tuple[int, int, float]:
    """One-sided best window (top, left, score = window mean minus frame median), identical to
    ``best_window_reference``: the same float32 operations per window, and np.argmax keeps the
    first maximum in row-major order like the reference's strict ``>``."""
    height, width = R.shape
    integral = np.pad(R, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    med = float(np.median(R))
    ts = np.arange(0, height - side + 1, stride)
    ls = np.arange(0, width - side + 1, stride)
    a = integral[np.ix_(ts + side, ls + side)]
    b = integral[np.ix_(ts, ls + side)]
    c = integral[np.ix_(ts + side, ls)]
    d = integral[np.ix_(ts, ls)]
    scores = (a - b - c + d) / (side * side) - med
    k = int(np.argmax(scores))
    i, j = divmod(k, len(ls))
    return int(ts[i]), int(ls[j]), float(scores[i, j])


@dataclass(frozen=True)
class Window:
    top: int
    left: int
    side: int
    score: float
    z: float


def check_null(null: Mapping[str, Mapping[str, float]], sides: Sequence[int]) -> None:
    for side in sides:
        entry = null.get(str(int(side)))
        if entry is None or not all(k in entry for k in ("median", "sd", "thr95")):
            raise ValueError(f"null has no median/sd/thr95 for side {side}")
        if float(entry["sd"]) <= 0:
            raise ValueError(f"null sd for side {side} must be > 0")


def localise(
    R: np.ndarray,
    sides: Sequence[int],
    null: Mapping[str, Mapping[str, float]],
    max_windows: int = 1,
    stride: int = STRIDE,
) -> tuple[list[Window], dict[int, tuple[int, int, float]]]:
    """Flagged windows, most anomalous first, and the first search's best window per side.

    A search is flagged if any side's best score exceeds that side's thr95; the chosen side has the
    largest z = (score - median) / sd (ties: the first side listed). After each flagged search the
    chosen window is set to the original map's median and the search repeats (t13's two-patch
    step), until a search isn't flagged or ``max_windows`` windows are found."""
    sides = tuple(int(s) for s in sides)
    check_null(null, sides)
    if max_windows < 1:
        raise ValueError("max_windows must be >= 1")
    found: list[Window] = []
    current = R
    med0 = float(np.median(R))
    first: dict[int, tuple[int, int, float]] = {}
    for k in range(max_windows):
        scores = {s: best_window(current, s, stride) for s in sides}
        if k == 0:
            first = scores
        if not any(scores[s][2] > float(null[str(s)]["thr95"]) for s in sides):
            break

        def z_of(s: int, scores: dict[int, tuple[int, int, float]] = scores) -> float:
            return (scores[s][2] - float(null[str(s)]["median"])) / float(null[str(s)]["sd"])

        chosen = max(sides, key=z_of)
        top, left, score = scores[chosen]
        found.append(Window(top, left, chosen, score, z_of(chosen)))
        if k + 1 < max_windows:
            current = current.copy()
            current[top : top + chosen, left : left + chosen] = med0
    return found, first


def null_from_scores(scores: Mapping[int, Sequence[float]]) -> dict[str, dict[str, float]]:
    """Per-side null as his t10/t11/t13 compute it: median, population sd + 1e-9, np.quantile 0.95."""
    out: dict[str, dict[str, float]] = {}
    for side, values in scores.items():
        arr = np.asarray(list(values), dtype=np.float64)
        if arr.size == 0:
            raise ValueError(f"no scores for side {side}")
        out[str(int(side))] = {
            "median": float(np.median(arr)),
            "sd": float(np.std(arr) + 1e-9),
            "thr95": float(np.quantile(arr, 0.95)),
        }
    return out


def load_null(path: str | Path) -> dict[str, dict[str, float]]:
    data = json.loads(Path(path).read_text())
    null = data.get("null_per_side", data)
    return {str(k): {kk: float(vv) for kk, vv in v.items()} for k, v in null.items()}


# --------------------------------------------------------------------------------------------
# Back onto the full-size photo.
# --------------------------------------------------------------------------------------------
def window_box_native(window: Window, lb: Letterbox) -> tuple[int, int, int, int]:
    """(x0, y0, x1, y1), end-exclusive, of a 640-space window on the full-size photo, rounded
    outward so the whole window is covered and clipped to the photo (empty if it lies in the
    letterbox padding)."""
    x0 = math.floor((window.left - lb.left) / lb.ratio)
    y0 = math.floor((window.top - lb.top) / lb.ratio)
    x1 = math.ceil((window.left + window.side - lb.left) / lb.ratio)
    y1 = math.ceil((window.top + window.side - lb.top) / lb.ratio)
    x0, x1 = max(0, min(lb.width, x0)), max(0, min(lb.width, x1))
    y0, y1 = max(0, min(lb.height, y0)), max(0, min(lb.height, y1))
    return x0, y0, x1, y1


def mask_boxes(
    image: np.ndarray,
    boxes: Sequence[tuple[int, int, int, int]],
    fill: str = "grey",
    inpaint_radius: float = 3.0,
) -> np.ndarray:
    """Paint the boxes grey (114, the paper's fill) or Telea-inpaint them (his t13 comparison)."""
    if fill not in FILLS:
        raise ValueError(f"fill must be one of {FILLS}, got {fill}")
    out = image.copy()
    boxes = [b for b in boxes if b[2] > b[0] and b[3] > b[1]]
    if not boxes:
        return out
    if fill == "grey":
        for x0, y0, x1, y1 in boxes:
            out[y0:y1, x0:x1] = GREY
        return out
    mask = np.zeros(image.shape[:2], np.uint8)
    for x0, y0, x1, y1 in boxes:
        mask[y0:y1, x0:x1] = 255
    return cv2.inpaint(image, mask, float(inpaint_radius), cv2.INPAINT_TELEA)


# --------------------------------------------------------------------------------------------
# Map with an optional disk cache.
# --------------------------------------------------------------------------------------------
class ResidualMapper:
    """Holds the denoiser and computes maps; with ``cache_dir`` each map is stored as .npy under a
    key of the letterboxed pixels plus seed, probes and the weights' sha256."""

    def __init__(
        self,
        weights_path: str | Path,
        device: str = "cpu",
        seed: int = 0,
        probes: Sequence[int] = PROBES,
        cache_dir: str | Path | None = None,
    ) -> None:
        self.weights_path = Path(weights_path).expanduser().resolve()
        self.weights_sha256 = sha256_file(self.weights_path)
        self.device = device
        self.seed = int(seed)
        self.probes = tuple(int(p) for p in probes)
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        self._den: TinyUNetDenoiser | None = None
        self._ab: torch.Tensor | None = None

    def _ensure(self) -> tuple[TinyUNetDenoiser, torch.Tensor]:
        if self._den is None or self._ab is None:
            self._den = load_denoiser(self.weights_path, self.device)
            self._ab = make_schedule(self.device)
        return self._den, self._ab

    def key(self, img640_bgr: np.ndarray) -> str:
        digest = hashlib.sha256(np.ascontiguousarray(img640_bgr).tobytes())
        settings = {
            "v": 1,
            "shape": list(img640_bgr.shape),
            "seed": self.seed,
            "probes": list(self.probes),
            "weights_sha256": self.weights_sha256,
        }
        digest.update(json.dumps(settings, sort_keys=True).encode())
        return digest.hexdigest()

    def map(self, img640_bgr: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
        path = None
        if self.cache_dir is not None:
            key = self.key(img640_bgr)
            path = self.cache_dir / key[:2] / f"{key}.npy"
            if path.is_file():
                return np.load(path), {"cache_hit": True, "map_ms": 0.0}
        den, ab = self._ensure()
        start = time.perf_counter()
        R = residual_map(den, to_input(img640_bgr), self.seed, self.probes, ab)
        ms = (time.perf_counter() - start) * 1000.0
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".tmp{os.getpid()}.npy")
            np.save(tmp, R)
            os.replace(tmp, path)
        return R, {"cache_hit": False, "map_ms": ms}
