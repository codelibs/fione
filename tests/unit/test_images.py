"""A ZIP of images as a table of features (fione.projects.images)."""

import numpy as np
import pyarrow.parquet as pq
import pytest
from PIL import Image

from fione.projects import documents, images
from image_helpers import picture, tiny_model, two_colours, zipped


@pytest.fixture
def model(tmp_path, monkeypatch):
    path = tmp_path / "tiny.onnx"
    monkeypatch.setattr(images, "MODEL_SHA256", tiny_model(path))
    return path


def convert(tmp_path, files, model, **kwargs):
    archive, out = tmp_path / "a.zip", tmp_path / "out.parquet"
    archive.write_bytes(zipped(files))
    rows = images.convert(archive, out, model, kwargs.pop("max_bytes", 2**30), **kwargs)
    return rows, pq.read_table(out).to_pandas() if rows else None, out


def test_each_picture_is_a_row_with_its_folder_and_features(tmp_path, model):
    rows, frame, _ = convert(tmp_path, two_colours(6), model)
    assert rows == 12
    assert list(frame.columns[:3]) == ["path", "folder", "image_000"]
    assert frame.columns[-1] == "image_383" and len(frame.columns) == 2 + 384
    assert sorted(frame["folder"].unique()) == ["blue", "red"]
    red = frame[frame.folder == "red"].iloc[:, 2:].mean()
    blue = frame[frame.folder == "blue"].iloc[:, 2:].mean()
    assert not np.allclose(red, blue)


def test_what_cannot_be_read_is_counted_and_the_rest_is_read(tmp_path, model, monkeypatch):
    monkeypatch.setattr(images, "MAX_PIXELS", 10_000)
    files = {
        "a/ok.png": picture(),
        "a/broken.jpg": b"not a picture",
        "a/animation.gif": picture(fmt="GIF"),
        "a/gif_named.png": picture(fmt="GIF"),
        "a/huge.png": picture(size=(200, 200)),
        "__MACOSX/a/._ok.png": b"x",
    }
    rows, frame, out = convert(tmp_path, files, model)
    assert rows == 1 and list(frame["path"]) == ["ok.png"]
    with out.open("rb") as f:
        assert documents.skipped(f) == {"unsupported": 1, "unreadable": 2, "too_large": 1}


def test_a_zip_with_no_readable_picture_is_refused(tmp_path, model):
    with pytest.raises(documents.DocumentsError, match="no image that can be read"):
        convert(tmp_path, {"a.png": b"not a picture"}, model)


def test_no_more_than_the_limit_of_unpacked_bytes(tmp_path, model):
    with pytest.raises(documents.TooLarge):
        convert(tmp_path, two_colours(6), model, max_bytes=500)


def test_progress_is_told_and_a_cancel_stops_between_batches(tmp_path, model):
    seen = []
    rows, _, _ = convert(tmp_path, two_colours(10), model, progress=lambda *a: seen.append(a))
    assert rows == 20 and seen[-1] == (20, 20) and len(seen) > 1
    rows, _, out = convert(tmp_path, two_colours(10), model, should_stop=lambda: True)
    assert rows is None


def test_only_the_expected_model_is_run(tmp_path, model, monkeypatch):
    monkeypatch.setattr(images, "MODEL_SHA256", "0" * 64)
    with pytest.raises(images.ModelError, match="not the expected"):
        convert(tmp_path, two_colours(1), model)


@pytest.mark.parametrize(
    "image",
    [
        Image.new("RGB", (640, 480), (10, 20, 30)),
        Image.new("RGB", (20_000, 3), (10, 20, 30)),  # a strip: never enlarged as a whole
        Image.new("L", (30, 30), 100),
        Image.new("RGBA", (30, 30), (10, 20, 30, 0)),
        Image.new("P", (30, 30), 3),
    ],
)
def test_every_picture_becomes_the_input_of_the_model(image):
    out = images.prepare(image)
    assert out.shape == (3, 224, 224) and out.dtype == np.float32


def test_a_16_bit_picture_keeps_its_shades():
    grey = Image.fromarray(np.full((30, 30), 32_768, dtype="uint16"))
    # half of the range, not white
    assert images.prepare(grey)[0, 0, 0] == pytest.approx((128 / 255 - 0.485) / 0.229, abs=0.02)


def test_a_photo_is_turned_as_its_camera_says(tmp_path, model):
    half = Image.new("RGB", (40, 40), (255, 0, 0))
    half.paste((0, 0, 255), (0, 20, 40, 40))  # red above blue
    exif = Image.Exif()
    exif[0x0112] = 3  # upside down
    path = tmp_path / "a.jpg"
    half.save(path, "JPEG", exif=exif, quality=95)
    out = images.load(path.read_bytes())
    assert out.getpixel((20, 5))[2] > 200  # blue above
