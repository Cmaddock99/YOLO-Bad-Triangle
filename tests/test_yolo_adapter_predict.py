"""YOLOModelAdapter.predict on many photos: bounded batches, unchanged results, real image names.

Ultralytics turns a list source into in-memory PIL images and runs them as ONE batch
(``LoadPilAndNumpy``, ``bs = len(list)``). 288 test photos through yolo26m needed about 15 GB and
were OOM-killed on the 15 GB NUC, whatever ``validation.params.batch`` said; yolo26n/s fit.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image

from lab.plugins.core.models.yolo_adapter import YOLOModelAdapter


class FakeYOLO:
    """Stands in for ``ultralytics.YOLO``: records every predict call and names the results the
    way ultralytics does for a list source (``image0.jpg``, ``image1.jpg``, ... per call:
    ``exif_transpose`` hands back a copy without ``filename``)."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def predict(
        self, source: list[str], save: bool = False, **kwargs: Any
    ) -> list[SimpleNamespace]:
        self.calls.append((list(source), kwargs))
        return [
            SimpleNamespace(path=f"image{i}.jpg", boxes=None, orig_shape=(0, 0))
            for i, _ in enumerate(source)
        ]


def _adapter(fake: FakeYOLO) -> YOLOModelAdapter:
    adapter = YOLOModelAdapter(model="fake.pt")
    adapter._model = fake  # type: ignore[assignment]
    adapter._model_label = "fake"
    return adapter


def _photos(tmp_path: Path, sizes: list[tuple[int, int]]) -> list[Path]:
    paths = []
    for i, (width, height) in enumerate(sizes):
        path = tmp_path / f"photo_{i:02d}.png"
        Image.new("RGB", (width, height), (i * 20 % 256, 90, 160)).save(path)
        paths.append(path)
    return paths


def test_predict_sends_at_most_batch_photos_per_call(tmp_path: Path) -> None:
    fake = FakeYOLO()
    paths = _photos(tmp_path, [(64, 48)] * 5)
    _adapter(fake).predict(paths, batch=2)
    assert [len(source) for source, _ in fake.calls] == [2, 2, 1]
    assert [s for source, _ in fake.calls for s in source] == [str(p) for p in paths]


def test_predict_batches_16_photos_when_no_batch_is_set(tmp_path: Path) -> None:
    fake = FakeYOLO()
    _adapter(fake).predict(_photos(tmp_path, [(32, 32)] * 20))
    assert [len(source) for source, _ in fake.calls] == [16, 4]


def test_each_prediction_is_named_after_its_own_photo(tmp_path: Path) -> None:
    paths = _photos(tmp_path, [(64, 48)] * 5)
    records = _adapter(FakeYOLO()).predict(paths, batch=2)
    assert [r["image_id"] for r in records] == [p.name for p in paths]
    assert [r["metadata"]["source_path"] for r in records] == [str(p) for p in paths]


def test_mixed_sizes_keep_the_square_letterbox_one_batch_gave(tmp_path: Path) -> None:
    # In one batch of mixed sizes ultralytics letterboxes every photo to a square (auto=False);
    # a chunk whose photos share a size would get the tighter auto letterbox and different boxes.
    fake = FakeYOLO()
    _adapter(fake).predict(_photos(tmp_path, [(64, 48), (64, 48), (48, 64)]), batch=2)
    assert [kwargs.get("rect") for _, kwargs in fake.calls] == [False, False]


def test_one_size_keeps_the_default_letterbox(tmp_path: Path) -> None:
    fake = FakeYOLO()
    _adapter(fake).predict(_photos(tmp_path, [(64, 48)] * 3), batch=2)
    assert all("rect" not in kwargs for _, kwargs in fake.calls)


def test_an_exif_rotated_photo_counts_at_its_upright_size(tmp_path: Path) -> None:
    # ultralytics applies exif_transpose before comparing sizes: stored 64x48 + orientation 6
    # (rotate 90) is 48x64, the same as the plain 48x64 photo, so the list has one size.
    rotated = tmp_path / "rotated.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (64, 48), (200, 30, 30)).save(rotated, exif=exif)
    fake = FakeYOLO()
    _adapter(fake).predict([rotated, *_photos(tmp_path, [(48, 64)])], batch=1)
    assert all("rect" not in kwargs for _, kwargs in fake.calls)


def test_an_explicit_rect_is_left_alone(tmp_path: Path) -> None:
    fake = FakeYOLO()
    _adapter(fake).predict(_photos(tmp_path, [(64, 48), (48, 64)]), batch=1, rect=True)
    assert [kwargs["rect"] for _, kwargs in fake.calls] == [True, True]


ROOT = Path(__file__).resolve().parents[1]
YOLO26N = ROOT / "yolo26n.pt"
COCO_IMAGES = ROOT / "coco/val2017_subset500/images"


@pytest.mark.skipif(
    not (YOLO26N.is_file() and COCO_IMAGES.is_dir()),
    reason="needs yolo26n.pt and coco/val2017_subset500/images",
)
def test_chunked_predictions_match_the_old_single_batch() -> None:
    by_size: dict[tuple[int, int], list[Path]] = {}
    for path in sorted(COCO_IMAGES.glob("*.jpg")):
        with Image.open(path) as image:
            by_size.setdefault(image.size, []).append(path)
    sizes = sorted(by_size, key=lambda size: -len(by_size[size]))
    # The first chunk of 2 shares one size; the whole list doesn't.
    paths = by_size[sizes[0]][:2] + [by_size[size][0] for size in sizes[1:3]]
    adapter = YOLOModelAdapter(model=str(YOLO26N))
    adapter.load()
    kwargs: dict[str, Any] = {"conf": 0.25, "iou": 0.7, "imgsz": 640, "verbose": False}
    one_batch = adapter._model.predict(source=[str(p) for p in paths], save=False, **kwargs)

    def close(records: list[Any]) -> bool:
        return all(
            len(new["boxes"]) == len(old.boxes)
            and np.allclose(np.reshape(new["boxes"], (-1, 4)), old.boxes.xyxy.numpy(), atol=0.05)
            and np.allclose(new["scores"], old.boxes.conf.numpy(), atol=1e-4)
            for old, new in zip(one_batch, records, strict=True)
        )

    assert close(adapter.predict(paths, batch=2, **kwargs))
    # Without the square letterbox the same-size chunk comes out different, so the pin matters.
    assert not close(adapter.predict(paths, batch=2, rect=True, **kwargs))
