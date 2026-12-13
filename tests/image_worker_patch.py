"""Loaded by the job workers of the image tests (FIONE_JOB_HANDLER_MODULES), so that they run
the tiny stand-in model: a worker is its own process, which a monkeypatch does not reach."""

import os

from fione.projects import images

images.MODEL_SHA256 = os.environ["FIONE_TEST_IMAGE_SHA"]
