"""Loading the model of an exported MLflow model directory (``fione.models.mlflow_export``).

The directory's ``MLmodel`` file names this module as its ``loader_module``. It runs where the
server is not installed, so it imports only what predicting needs: keep the server's settings,
database and storage out of it.
"""

import hashlib
import io
import json
from pathlib import Path

import joblib
import pandas as pd

from fione.predict.batch import batch_predict


class Predictor:
    def __init__(self, data: Path) -> None:
        """Load ``model.joblib`` of ``data`` once it matches the sha256 in ``manifest.json``.

        This checks integrity only, not who made the file: loading a model runs code from it,
        so load only directories you made or trust.
        """
        manifest = json.loads((data / "manifest.json").read_text(encoding="utf-8"))
        content = (data / "model.joblib").read_bytes()
        if hashlib.sha256(content).hexdigest() != manifest["files"]["model.joblib"]:
            raise ValueError("model.joblib does not match its hash in manifest.json")
        self.model = joblib.load(io.BytesIO(content))

    def predict(self, model_input: pd.DataFrame, params: dict | None = None) -> pd.DataFrame:
        """``predict`` and, for classification, ``p_<class>`` per class, or ``predict_lower`` and
        ``predict_upper`` for a regression with a range; one row per row."""
        return batch_predict(self.model, model_input, [])


def _load_pyfunc(path: str) -> Predictor:
    return Predictor(Path(path))
