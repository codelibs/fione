"""The range of a regression prediction (``fione.engine.intervals``)."""

import copy

import numpy as np
import pandas as pd
import pytest

from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.engine.intervals import half_width


def _frame(n: int = 240, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    a, b = rng.normal(size=n), rng.normal(size=n)
    return pd.DataFrame({"a": a, "b": b, "y": 3 * a + b + rng.normal(scale=0.5, size=n)})


def _fit(frame: pd.DataFrame, **over):
    settings = dict(target="y", max_runtime_secs=30, max_models=2, nfolds=3)
    settings.update(keep_cv_predictions=True, **over)
    return AutoML(TrainConfig(**settings), lambda event: None, families=["LightGBM"]).fit(frame)


def _ranked_error(truth, predicted) -> float:
    """The ceil((n + 1) * 0.9)-th smallest absolute error."""
    errors = np.sort(np.abs(np.asarray(truth) - predicted))
    return errors[int(np.ceil((len(errors) + 1) * 9 / 10)) - 1]


@pytest.mark.parametrize(("n", "rank"), [(9, 9), (19, 18), (99, 90), (100, 91)])
def test_the_half_width_is_the_finite_sample_rank_of_the_errors(n, rank):
    errors = np.arange(1, n + 1, dtype=float)
    sign = np.where(errors % 2 == 0, 1.0, -1.0)
    assert half_width(sign * errors, np.zeros(n)) == rank


def test_there_is_no_half_width_for_too_few_rows_or_groups():
    assert half_width(np.ones(8), np.zeros(8)) is None
    assert half_width(np.ones(0), np.zeros(0)) is None
    # 100 rows, but the rows of a group were validated together: 8 of them are too few
    assert half_width(np.ones(100), np.zeros(100), np.arange(100) % 8) is None
    assert half_width(np.ones(100), np.zeros(100), np.arange(100) % 9) == 1.0


def test_there_is_no_half_width_for_an_error_that_is_not_finite():
    predicted = np.zeros(20)
    predicted[3] = np.inf
    assert half_width(np.ones(20), predicted) is None


@pytest.fixture(scope="module")
def fitted():
    return _fit(_frame())


def test_a_regression_keeps_the_range_of_its_out_of_fold_errors(fitted):
    assert fitted.half_width == _ranked_error(_frame()["y"], fitted.cv_predictions)
    new = _frame(2000, seed=1)
    lower, upper = fitted.bounds(fitted.predict(new).to_numpy())
    inside = ((new["y"] >= lower) & (new["y"] <= upper)).mean()
    assert 0.82 < inside < 0.99  # a range as wide as the largest error would hold every row


def test_the_half_width_of_a_log_target_is_in_the_targets_units():
    frame = _frame()
    frame["y"] = np.expm1(5 + frame["y"] / 4)
    model = _fit(frame, target_transform="log1p")
    assert model.half_width == _ranked_error(frame["y"], model.cv_predictions)
    assert model.half_width > 5  # far above any error of the logarithms


def test_the_range_of_a_model_with_a_base_column_is_of_the_target():
    frame = _frame()
    frame["base"] = np.linspace(1000, 2000, len(frame))
    frame["y"] += frame["base"]
    model = _fit(frame, base_column="base")
    assert model.half_width == _ranked_error(frame["y"], model.cv_predictions)
    assert model.half_width < 5


def test_the_range_of_a_target_never_below_zero_does_not_go_below_zero():
    frame = _frame()
    frame["y"] = np.abs(frame["y"])
    model = _fit(frame)
    shown = np.maximum(model.cv_predictions, 0.0)
    assert model.half_width == _ranked_error(frame["y"], shown)
    lower, upper = model.bounds(np.array([0.0, 100.0]))
    assert lower.tolist() == [0.0, 100.0 - model.half_width]
    assert upper.tolist() == [model.half_width, 100.0 + model.half_width]


def test_a_row_repeated_by_its_weight_is_not_more_rows():
    frame = _frame().assign(w=0.0)
    frame.loc[::30, "w"] = 1.0  # 8 rows count: too few for a range, however often each is taken
    assert _fit(frame, weight_column="w").half_width is None


def test_a_model_saved_without_a_half_width_reads_as_one_without_a_range(fitted):
    old = copy.copy(fitted)
    del old.__dict__["half_width"]  # as unpickled from before the field
    assert old.half_width is None


def _labels(frame):
    return frame.assign(y=np.where(frame["y"] > 0, "yes", "no"))


@pytest.mark.parametrize(
    ("change", "over"),
    [
        (_labels, {}),
        (lambda f: f, {"quantile": 0.5}),
        (lambda f: f.assign(y=np.abs(f["y"]), seen=1), {"event_column": "seen"}),
        (
            lambda f: f.assign(y=np.clip(np.round(f["y"]), -2, 2)),
            {"sort_metric": "rounded_qwk", "task": "regression"},
        ),
        (lambda f: f.assign(t=np.arange(len(f))), {"time_column": "t"}),
        (lambda f: f.assign(g=np.arange(len(f)) % 5), {"cv_group_column": "g"}),
    ],
    ids=["classification", "quantile", "survival", "ratings", "time order", "few groups"],
)
def test_no_range_where_the_errors_do_not_describe_one(change, over):
    assert _fit(change(_frame()), **over).half_width is None
