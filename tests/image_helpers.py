"""ZIPs of small pictures and a tiny ONNX model standing in for the real one."""

import io
import os
import sys
import zipfile

import numpy as np
from onnx import TensorProto, helper, numpy_helper
from PIL import Image

from fione.projects import images


def tiny_model(path) -> str:
    """An ONNX file of the shape of the real one, whose features are the picture's mean colour
    spread over ``images.FEATURES`` numbers. Returns its SHA-256."""
    weights = np.random.default_rng(0).normal(size=(3, images.FEATURES)).astype("float32")
    graph = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["pixel_values", "axes"], ["mean"], keepdims=0),
            helper.make_node("MatMul", ["mean", "weights"], ["features"]),
            helper.make_node("Unsqueeze", ["features", "one"], ["last_hidden_state"]),
        ],
        "tiny",
        [helper.make_tensor_value_info("pixel_values", TensorProto.FLOAT, ["n", 3, 224, 224])],
        [helper.make_tensor_value_info("last_hidden_state", TensorProto.FLOAT, None)],
        [
            numpy_helper.from_array(weights, "weights"),
            numpy_helper.from_array(np.array([2, 3]), "axes"),
            numpy_helper.from_array(np.array([1]), "one"),
        ],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 18)])
    model.ir_version = 10
    data = model.SerializeToString()
    path.write_bytes(data)
    return images.sha256(path)


def picture(colour=(200, 30, 30), size=(64, 48), fmt="PNG", mode="RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, colour).save(out, fmt)
    return out.getvalue()


def zipped(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def two_colours(n: int = 20) -> dict[str, bytes]:
    """``n`` reddish pictures under ``red/`` and ``n`` bluish ones under ``blue/``."""
    files = {}
    for i in range(n):
        files[f"red/{i}.png"] = picture((150 + i * 5, 20, 20))
        files[f"blue/{i}.jpg"] = picture((20, 20, 150 + i * 5), fmt="JPEG")
    return files


def use_tiny_model(monkeypatch, folder) -> str:
    """Put the tiny model in ``folder``, have this process and the job workers run it, and
    return its path."""
    path = folder / "tiny.onnx"
    digest = tiny_model(path)
    monkeypatch.setattr(images, "MODEL_SHA256", digest)
    monkeypatch.setenv("FIONE_TEST_IMAGE_SHA", digest)
    monkeypatch.setenv("FIONE_JOB_HANDLER_MODULES", "image_worker_patch")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    return str(path)
