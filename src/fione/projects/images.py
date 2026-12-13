"""A ZIP of images as a table: one row per image, with its path in the archive, its top folder
(none for a file at the root) and the features a pretrained network gives of it (DINOv2 ViT-S/14
as ONNX, run on the CPU).

The archive is untrusted and read with the bounds of a ZIP of documents (``documents.py``). Only
JPEG and PNG are decoded, and no picture over ``MAX_PIXELS``. ``onnxruntime`` and Pillow are
imported only where a picture is read.
"""

import hashlib
import io
import json
import zipfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from fione.projects import documents

SUFFIXES = (".jpg", ".jpeg", ".png")
# The one model file that is run: the same features for training and for prediction. Another
# model needs other column names, or models trained before would read its features as these.
MODEL_SHA256 = "f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a"
FEATURES = 384
MAX_FILE_BYTES = 30 * 2**20  # one picture, unpacked
MAX_PIXELS = 50_000_000  # of one picture: about 150 MB decoded
BATCH = 8  # pictures per run of the network
THREADS = 2  # of the network: other jobs run beside this one
_SIZE, _SHORTEST = 224, 256  # the input: the centre of the picture, its shortest edge 256
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_SCHEMA = pa.schema(
    [("path", pa.string()), ("folder", pa.string())]
    + [(f"image_{i:03d}", pa.float64()) for i in range(FEATURES)]
)


class ModelError(Exception):
    """The model file cannot be used; the message is meant for the user."""


def is_images(names: list[str]) -> bool:
    """Whether the files of a ZIP are pictures: some are, and none is a document."""
    suffixes = {PurePosixPath(name).suffix.lower() for name in names}
    read = (*documents._TEXT_SUFFIXES, ".pdf", ".docx")
    return bool(suffixes & set(SUFFIXES)) and not suffixes & set(read)


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load(data: bytes):
    """The picture of ``data``, upright and in RGB. A large JPEG is decoded at a lower scale."""
    from PIL import Image, ImageOps

    try:
        picture = Image.open(io.BytesIO(data), formats=["JPEG", "PNG"])
        if picture.width * picture.height > MAX_PIXELS:
            raise documents._Skip("too_large")
        picture.draft("RGB", (_SHORTEST, _SHORTEST))
        picture = ImageOps.exif_transpose(picture)
        if picture.mode.startswith("I"):  # 16 bits, which a conversion would clip to white
            picture = picture.point(lambda v: v / 256).convert("L")
        return picture.convert("RGB")
    except (documents._Skip, MemoryError):
        raise
    except Image.DecompressionBombError:
        raise documents._Skip("too_large") from None
    except Exception as e:  # a damaged picture raises many types
        raise documents._Skip("unreadable") from e


def prepare(picture) -> np.ndarray:
    """The input of the network: the centre of the picture, ``(3, 224, 224)``, normalised. The
    centre is cut from the source, so a long strip is never enlarged as a whole."""
    from PIL import Image

    if picture.mode.startswith("I"):
        picture = picture.point(lambda v: v / 256).convert("L")
    picture = picture.convert("RGB")
    side = min(picture.size) * _SIZE / _SHORTEST
    left, top = (picture.width - side) / 2, (picture.height - side) / 2
    picture = picture.resize(
        (_SIZE, _SIZE), Image.Resampling.BICUBIC, box=(left, top, left + side, top + side)
    )
    pixels = (np.asarray(picture, dtype=np.float32) / 255 - _MEAN) / _STD
    return pixels.transpose(2, 0, 1)


def _session(model: Path):
    if not model.is_file():
        raise ModelError("the image model file is missing")
    if sha256(model) != MODEL_SHA256:
        raise ModelError("the image model file is not the expected one (its SHA-256 differs)")
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = THREADS
    options.inter_op_num_threads = 1
    return onnxruntime.InferenceSession(model, options, providers=["CPUExecutionProvider"])


def convert(
    path: Path,
    out: Path,
    model: Path,
    max_bytes: int,
    *,
    progress: Callable[[int, int], None] = lambda done, total: None,
    should_stop: Callable[[], bool] = lambda: False,
) -> int | None:
    """Write the pictures of the ZIP at ``path`` as Parquet to ``out``, with what was not read
    in its metadata (as ``documents.convert``), and return the number of rows; None, with
    nothing written, once ``should_stop``. ``progress`` is told (files done, files in all)."""
    session = _session(model)
    not_read: Counter[str] = Counter()
    total_bytes = documents._Total(max_bytes)
    rows: list[tuple[str, np.ndarray]] = []
    batch: list[tuple[str, np.ndarray]] = []

    def run() -> None:
        if not batch:
            return
        pixels = np.stack([p for _, p in batch])
        hidden = session.run(None, {"pixel_values": pixels})[0]
        rows.extend((name, hidden[i, 0]) for i, (name, _) in enumerate(batch))  # its CLS token
        batch.clear()

    try:
        archive = zipfile.ZipFile(path)
    except Exception as e:
        message = "could not read the zip file: it is damaged or cut short"
        raise documents.DocumentsError(message) from e
    with archive:
        entries = documents._entries(archive)
        for done, (name, info) in enumerate(entries):
            if done % BATCH == 0:
                if should_stop():
                    return None
                if done:
                    progress(done, len(entries))
            try:
                if PurePosixPath(name).suffix.lower() not in SUFFIXES:
                    raise documents._Skip("unsupported")
                data = documents._unpack(archive, info, MAX_FILE_BYTES, total_bytes)
                batch.append((name, prepare(load(data))))
            except documents._Skip as skip:
                not_read[skip.reason] += 1
            if len(batch) == BATCH:
                run()
        run()
    if not rows:
        counts = ", ".join(f"{n} {documents.REASONS[r]}" for r, n in not_read.most_common())
        raise documents.DocumentsError(
            f"the zip file holds no image that can be read (not read: {counts or 'none'})"
        )
    features = np.stack([f for _, f in rows]).astype(np.float64)
    names = [name for name, _ in rows]
    columns = [
        pa.array(names, pa.string()),
        pa.array([n.split("/", 1)[0] if "/" in n else None for n in names], pa.string()),
        *(pa.array(features[:, i]) for i in range(FEATURES)),
    ]
    metadata = {documents._SKIPPED_KEY: json.dumps(dict(not_read))} if not_read else None
    pq.write_table(pa.Table.from_arrays(columns, schema=_SCHEMA.with_metadata(metadata)), out)
    progress(len(entries), len(entries))
    return len(rows)
