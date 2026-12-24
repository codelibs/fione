import json
import pickle
import time
import weakref

import joblib
import numpy as np
import pandas as pd
import pytest
from sklearn.datasets import load_breast_cancer, load_iris, make_classification, make_friedman1
from sklearn.metrics import log_loss, r2_score, roc_auc_score
from sklearn.model_selection import train_test_split

from fione.data import frames
from fione.engine import automl as automl_module
from fione.engine import metrics, search
from fione.engine.automl import FAMILY_ORDER, LATE_ORDER, AutoML
from fione.engine.config import ConfigError, Deadline, DeadlineExceeded, NoModelError, TrainConfig
from fione.engine.families import (
    FAMILIES,
    DeepLearning,
    ExtraTrees,
    FamilySpec,
    LightGBM,
    XGBoost,
)
from fione.engine.metrics import HIGHER_IS_BETTER, Cuts
from fione.engine.prep import Prep
from fione.engine.search import STARTUP_TRIALS

LEADERBOARD_COLUMNS = ["model", "family", "cv_score", "cv_std", "train_secs", "weight"]


def _fit(df, events=None, families=None, should_stop=None, **config):
    # A fit that sets max_models or stopping_rounds ends by itself, and a test that counts its
    # trials, members or stop reason must not run out of time first on a loaded machine: it gets
    # a generous budget, which only matters when time is short. The others use up their time.
    ends_itself = "max_models" in config or "stopping_rounds" in config
    config.setdefault("max_runtime_secs", 600 if ends_itself else 60)
    sink = events.append if events is not None else (lambda e: None)
    kwargs = {} if should_stop is None else {"should_stop": should_stop}
    return AutoML(TrainConfig(**config), sink, families=families, **kwargs).fit(df)


def _binary(n=600, seed=0, **kwargs):
    X, y = make_classification(n, 8, n_informative=5, random_state=seed, **kwargs)
    df = pd.DataFrame(X, columns=[f"x{i}" for i in range(8)])
    df["y"] = y
    return df


def _mixed(n=3_000, seed=0):
    """Numeric, low-cardinality, high-cardinality (frequency encoded) and datetime features."""
    rng = np.random.default_rng(seed)
    when = pd.Timestamp("2020-01-01") + pd.to_timedelta(rng.integers(0, 1_000, n), unit="D")
    df = pd.DataFrame(
        {
            "x": rng.normal(size=n),
            "color": rng.choice(["red", "green", "blue"], n),
            "ids": [f"id{v}" for v in rng.integers(0, 400, n)],
            "when": when,
        }
    )
    signal = df["x"] + (df["color"] == "red") + (df["when"].dt.month >= 7)
    df["label"] = np.where(signal + rng.normal(scale=0.5, size=n) > 1, "yes", "no")
    return df


# --- shared fits ----------------------------------------------------------------


@pytest.fixture(scope="module")
def iris():
    df = load_iris(as_frame=True).frame
    df["target"] = pd.Categorical.from_codes(df["target"], ["setosa", "versicolor", "virginica"])
    df["target"] = df["target"].astype(str)
    df["row_id"] = np.arange(len(df))
    train, test = train_test_split(df, test_size=0.3, stratify=df["target"], random_state=0)
    events = []
    model = _fit(
        train, events, target="target", max_models=len(FAMILY_ORDER), ignored_columns=["row_id"]
    )
    return model, train, test, events


@pytest.fixture(scope="module")
def mixed():
    df = _mixed()
    train, test = df.iloc[:2_500], df.iloc[2_500:]
    return _fit(train, target="label", max_models=4, max_runtime_secs=30), test


@pytest.mark.xdist_group("automl-shared-fits")
def test_iris_holdout_accuracy(iris):
    model, _, test, _ = iris
    pred = model.predict(test)
    assert (pred == test["target"]).mean() >= 0.9
    assert pred.index.equals(test.index)


def test_breast_cancer_holdout_auc():
    df = load_breast_cancer(as_frame=True).frame
    train, test = train_test_split(df, test_size=0.3, stratify=df["target"], random_state=0)
    model = _fit(train, target="target", max_models=4)
    proba = model.predict_proba(test)
    assert roc_auc_score(test["target"], proba[1]) >= 0.95
    assert {"logloss", "accuracy", "auc", "f1", "mcc"} <= set(model.metrics)


def test_friedman_regression_returns_floats_on_the_input_index():
    X, y = make_friedman1(3_000, noise=1.0, random_state=0)
    df = pd.DataFrame(X, columns=[f"x{i}" for i in range(10)])
    df["y"] = y
    df.index = np.arange(len(df))[::-1] * 3  # not a default RangeIndex
    train, test = df.iloc[:2_400], df.iloc[2_400:]
    model = _fit(train, target="y", max_models=4, max_runtime_secs=30)
    assert model.task == "regression" and model.classes_ is None
    pred = model.predict(test)
    assert pred.dtype == np.float64 and pred.index.equals(test.index)
    assert r2_score(test["y"], pred) >= 0.8
    assert {"rmse", "mae", "r2", "mse", "spearman"} <= set(model.metrics)
    with pytest.raises(ConfigError):
        model.predict_proba(test)


# --- the model's contents ---------------------------------------------------------


@pytest.mark.xdist_group("automl-shared-fits")
def test_classification_labels_keep_their_values(iris):
    model, _, test, _ = iris
    assert model.classes_ == ["setosa", "versicolor", "virginica"]
    proba = model.predict_proba(test)
    assert list(proba.columns) == model.classes_
    assert np.allclose(proba.sum(axis=1), 1)
    assert proba.index.equals(test.index)
    assert set(model.predict(test)) <= set(model.classes_)
    assert {"logloss", "accuracy", "f1", "kappa"} <= set(model.metrics)
    assert "auc" not in model.metrics


@pytest.mark.xdist_group("automl-shared-fits")
def test_leaderboard_has_a_row_per_candidate_plus_the_ensemble(iris):
    model, _, _, _ = iris
    board = model.leaderboard
    assert list(board.columns) == LEADERBOARD_COLUMNS
    left_out = {"TextLinear", "LightGBM_Levels"}  # no prose, no whole numbers
    assert set(board["family"]) == {*FAMILY_ORDER, "Ensemble"} - left_out
    assert board["family"].eq("Ensemble").sum() == 1 and board["model"].is_unique
    members = board[board["family"] != "Ensemble"]
    assert members["weight"].sum() == pytest.approx(1.0)
    assert (members["weight"] >= 0).all()
    assert board.loc[board["family"] == "Ensemble", "weight"].isna().all()
    assert board["cv_score"].iloc[0] == board["cv_score"].min()  # logloss: lower is better
    assert (board["cv_std"] >= 0).all() and (board["train_secs"] > 0).all()


@pytest.mark.xdist_group("automl-shared-fits")
def test_trials_table_lists_finished_trials(iris):
    model, _, _, _ = iris
    trials = model.trials
    assert list(trials.columns) == ["family", "trial", "state", "score", "elapsed", "params"]
    assert len(trials) == len(FAMILY_ORDER)  # max_models
    assert isinstance(json.loads(trials["params"].iloc[0]), dict)


def test_an_extra_family_runs_in_the_search_time_the_others_leave():
    # Linear and LightGBM end by themselves long before the search time does; LightGBM_Extra
    # then runs on what is left, as a family of its own, and is a candidate of the blend.
    events = []
    model = _fit(
        _binary(),
        events,
        families=["Linear", "LightGBM", "LightGBM_Extra"],
        target="y",
        stopping_rounds=2,
        nfolds=3,
        cv_repeats=1,
    )
    assert {"Linear", "LightGBM", "LightGBM_Extra"} == set(model.trials["family"])
    assert not [e for e in events if e.type == "notice" and "LightGBM_Extra" in e.data["message"]]
    assert "LightGBM_Extra" in set(model.leaderboard["family"])


def test_extra_families_wait_for_the_others_under_a_trial_limit():
    # max_models counts the base families first: a limit of one trial each leaves none for them.
    model = _fit(_binary(), target="y", max_models=len(FAMILY_ORDER), nfolds=3, cv_repeats=1)
    assert "LightGBM_Extra" not in set(model.trials["family"])
    assert AutoML(TrainConfig("y")).extra == list(automl_module.EXTRA_ORDER)


def test_every_family_is_listed_once():
    # FAMILIES, FAMILY_ORDER and FAMILY_WEIGHTS must agree.
    core = {"LightGBM", "XGBoost", "RandomForest", "ExtraTrees", "Linear", "DeepLearning"}
    assert core <= set(FAMILY_ORDER)
    opt_in = set(automl_module.OPT_IN_ORDER)
    extra = set(automl_module.EXTRA_ORDER)
    assert set(FAMILY_ORDER) | set(LATE_ORDER) | extra | opt_in == set(FAMILIES)
    assert not extra & (set(FAMILY_ORDER) | set(LATE_ORDER) | opt_in)
    assert extra == set(automl_module.EXTRA_WEIGHTS)
    assert {name for name in FAMILIES if FAMILIES[name].opt_in} == opt_in
    assert not set(FAMILY_ORDER) & set(LATE_ORDER) and not opt_in & set(FAMILY_ORDER)
    assert opt_in == set(automl_module.OPT_IN_WEIGHTS)
    assert set(FAMILY_ORDER) == set(automl_module.FAMILY_WEIGHTS)
    assert set(LATE_ORDER) == set(automl_module.LATE_WEIGHTS) | set(automl_module.TWEEDIE_WEIGHTS)
    assert sum(automl_module.FAMILY_WEIGHTS.values()) == pytest.approx(1.0)
    assert sum(automl_module.LATE_WEIGHTS.values()) == pytest.approx(1.0)


@pytest.mark.xdist_group("automl-shared-fits")
def test_ignored_columns_are_not_features(iris):
    model, _, _, _ = iris
    assert "row_id" not in model.columns and "target" not in model.columns
    assert "row_id" not in model.feature_importance.index
    assert model.target == "target" and model.config.ignored_columns == ["row_id"]


@pytest.mark.xdist_group("automl-shared-fits")
def test_refit_members_hold_one_model_per_seed_without_cv_data(iris, extra_seeds):
    model, _, _, _ = iris
    assert model.stop_reason == "max_models"
    # A refit member is one model per seed (none for Linear: one fit gives one model); one that
    # is never refit keeps its five fold models, which share one seed.
    for member in model.members:
        spec = member.spec
        expected = (1 + automl_module.BAG_EXTRA if spec.seeded else 1) if spec.refit else 5
        assert len(member.models) == expected, spec.name
        if spec.refit and spec.seeded:
            params = [m.get_params() for m in member.models]
            seeds = {p.get("random_state", p.get("random_seed")) for p in params}  # CatBoost: seed
            assert len(seeds) == len(member.models), spec.name  # bagged, not fold models
    assert model.cv_predictions is None and model.cv_models is None
    assert model.fold_assignment is None


@pytest.mark.xdist_group("automl-shared-fits")
def test_feature_importance_sums_to_one_over_input_columns(iris):
    model, _, _, _ = iris
    importance = model.feature_importance
    assert set(importance.index) <= set(model.columns)
    assert importance.sum() == pytest.approx(1.0)
    assert (importance >= 0).all()


@pytest.mark.xdist_group("automl-shared-fits")
def test_importance_of_expanded_columns_rolls_up_to_the_source(mixed):
    model, _ = mixed
    importance = model.feature_importance
    assert set(importance.index) == {"x", "color", "ids", "when"} == set(model.columns)
    assert importance.sum() == pytest.approx(1.0)
    assert importance["when"] > 0 and importance["x"] > 0


@pytest.mark.xdist_group("automl-shared-fits")
def test_events_are_ordered_and_json_serializable(iris):
    _, train, _, events = iris
    types = [e.type for e in events]
    assert types[0] == "started" and types[-1] == "finished"
    for e in events:
        json.dumps(e.data, allow_nan=False)
    started = events[0].data
    assert started["n_rows"] == len(train) and started["n_cols"] == 4
    assert started["task"] == "classification" and started["nfolds"] == 5
    assert started["config"]["target"] == "target"
    overall = [i for i, e in enumerate(events) if e.type == "stopped" and "family" not in e.data]
    ensemble = types.index("ensemble")
    assert len(overall) == 1 and overall[0] < ensemble
    assert events[overall[0]].data["reason"] == "max_models"
    assert sum(events[ensemble].data["weights"].values()) == pytest.approx(1.0)
    assert events[ensemble].data["best_single"] in events[ensemble].data["weights"]
    finished = events[-1].data
    assert set(finished) == {"stop_reason", "elapsed", "leaderboard_top", "metrics"}
    assert len(finished["leaderboard_top"]) == 3
    assert set(finished["leaderboard_top"][0]) == set(LEADERBOARD_COLUMNS)


# --- predicting -------------------------------------------------------------------


@pytest.mark.xdist_group("automl-shared-fits")
def test_predict_tolerates_unseen_categories_and_extra_columns(mixed):
    model, test = mixed
    odd = test.drop(columns=["label"]).assign(color="purple", ids="never-seen", extra=1.0)
    pred = model.predict(odd)
    assert pred.index.equals(odd.index) and set(pred) <= {"yes", "no"}
    plain = test.drop(columns=["label"])
    assert model.predict(plain.assign(extra="x")).equals(model.predict(plain))


@pytest.mark.xdist_group("automl-shared-fits")
def test_predict_lists_every_missing_column(mixed):
    model, test = mixed
    with pytest.raises(ConfigError, match=r"missing columns: \['x', 'when'\]"):
        model.predict(test.drop(columns=["x", "when"]))


@pytest.mark.xdist_group("automl-shared-fits")
def test_model_round_trips_through_joblib(iris, tmp_path):
    model, _, test, _ = iris
    joblib.dump(model, tmp_path / "model.joblib")
    loaded = joblib.load(tmp_path / "model.joblib")  # a file this test wrote itself
    assert loaded.predict_proba(test).equals(model.predict_proba(test))
    assert loaded.leaderboard.equals(model.leaderboard)


# --- parameters -----------------------------------------------------------------


@pytest.mark.parametrize(
    "task, metric",
    [
        ("classification", "logloss"),
        ("classification", "auc"),
        ("classification", "accuracy"),
        ("regression", "rmse"),
        ("regression", "mae"),
        ("regression", "r2"),
        ("classification", "f1"),
        ("classification", "aucpr"),
        ("classification", "balanced_accuracy"),
        ("classification", "mcc"),
        ("classification", "qwk"),
        ("classification", "brier"),
        ("regression", "rmsle"),
        ("regression", "mape"),
        ("regression", "spearman"),
        ("regression", "normalized_gini"),
        ("regression", "poisson"),
    ],
)
def test_leaderboard_is_sorted_by_the_sort_metric(task, metric):
    df = _binary(400)
    if task == "regression":
        noise = np.random.default_rng(0).normal(size=len(df))
        df["y"] = 30 + df["x0"] * 2 + df["x1"] + noise
    model = _fit(
        df,
        families=["LightGBM", "ExtraTrees"],
        target="y",
        task=task,
        sort_metric=metric,
        max_models=2,
        nfolds=3,
        cv_repeats=1,
    )
    scores = list(model.leaderboard["cv_score"])
    higher = metric in HIGHER_IS_BETTER
    assert scores == sorted(scores, reverse=higher)
    assert len(scores) == 3


@pytest.mark.parametrize(
    "task, field, metric",
    [
        ("classification", "sort_metric", "rmse"),
        ("regression", "sort_metric", "auc"),
        ("classification", "sort_metric", "rmsle"),
        ("regression", "stopping_metric", "logloss"),
    ],
)
def test_metric_that_does_not_fit_the_task_is_rejected(task, field, metric):
    df = _binary(200)
    with pytest.raises(ConfigError, match=field):
        _fit(df, target="y", task=task, **{field: metric})


def test_max_models_caps_the_completed_trials():
    events = []
    model = _fit(_binary(), events, target="y", max_models=2)
    assert model.stop_reason == "max_models"
    assert len(model.trials) == 2 == sum(e.type == "trial" for e in events)
    assert list(model.trials["family"]) == ["Linear", "LightGBM"]  # priority order


def test_no_improvement_ends_a_family_early():
    events = []
    model = _fit(
        _binary(),
        events,
        families=["LightGBM"],
        target="y",
        stopping_rounds=1,
        stopping_tolerance=0.5,  # nothing improves by half: stop after the second trial
    )
    assert model.stop_reason == "no_improvement"
    assert len(model.trials) == STARTUP_TRIALS + 2  # the random startup trials do not count
    done = [e for e in events if e.type == "stopped" and e.data.get("family") == "LightGBM"]
    assert done[0].data["reason"] == "no_improvement"


def test_balance_classes_weights_every_fit_and_lifts_minority_recall(monkeypatch):
    df = _binary(4_000, weights=[0.95], class_sep=0.6, flip_y=0.01)
    train, test = train_test_split(df, test_size=0.3, stratify=df["y"], random_state=0)
    weights = []
    original = LightGBM._fit

    def spy(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        weights.append((y_tr, sample_weight))
        return original(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight, rounds)

    monkeypatch.setattr(LightGBM, "_fit", spy)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    recall = {}
    for balance in (False, True):
        weights.clear()
        model = _fit(
            train,
            families=["LightGBM"],
            target="y",
            max_models=1,
            balance_classes=balance,
            seed=1,
            cv_repeats=1,
        )
        pred = model.predict(test)
        recall[balance] = (pred[test["y"] == 1] == 1).mean()
    assert recall[True] >= recall[False]
    assert len(weights) == 6  # five folds and the refit
    for y_tr, w in weights:
        assert w is not None and len(w) == len(y_tr)
        assert w[y_tr == 1].mean() > 5 * w[y_tr == 0].mean()


def _positive(n=1_500, seed=0):
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n)})
    df["y"] = np.exp(df["a"] + 0.2 * rng.normal(size=n)) * 0.004
    return df


@pytest.mark.parametrize("metric, weighted", [("rmspe", True), ("mape", True), ("rmse", False)])
def test_a_relative_error_weights_every_fit_and_the_other_metrics_do_not(
    monkeypatch, metric, weighted
):
    df = _positive()
    seen = []
    original = LightGBM._fit

    def spy(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        seen.append((y_tr, sample_weight))
        return original(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight, rounds)

    monkeypatch.setattr(LightGBM, "_fit", spy)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    events = []
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        sort_metric=metric,
        cv_repeats=1,
    )
    assert len(seen) == 6  # five folds and the refit
    notices = [e.data["message"] for e in events if e.type == "notice"]
    if not weighted:
        assert all(w is None for _, w in seen)
        assert not any("weighted" in n for n in notices)
        return
    assert any(f"weighted by their share of {metric}" in n for n in notices)
    for y_tr, w in seen:
        assert w is not None and len(w) == len(y_tr)
        small, large = y_tr < np.quantile(y_tr, 0.2), y_tr > np.quantile(y_tr, 0.8)
        assert w[small].mean() > 3 * w[large].mean()


def test_a_relative_error_picks_the_blend_by_that_error(monkeypatch):
    chosen = []
    original = automl_module.caruana

    def spy(oof, y, task, rounds=30, metric=None, quantile=None):
        chosen.append(metric)
        return original(oof, y, task, rounds, metric, quantile)

    monkeypatch.setattr(automl_module, "caruana", spy)
    for metric in ("rmspe", "rmse"):
        _fit(_positive(), families=["Linear"], target="y", max_models=1, sort_metric=metric)
    assert chosen[0] is not None and chosen[1] is None


@pytest.mark.parametrize(
    ("metric", "by_metric"),
    [("mae", True), ("smape", True), ("rmsle", True), ("r2", False), ("pearson", False)],
)
def test_a_regression_metric_that_differs_from_squared_error_picks_the_blend(
    monkeypatch, metric, by_metric
):
    chosen = []
    original = automl_module.caruana

    def spy(oof, y, task, rounds=30, metric=None, quantile=None):
        chosen.append(metric)
        return original(oof, y, task, rounds, metric, quantile)

    monkeypatch.setattr(automl_module, "caruana", spy)
    _fit(_positive(), families=["Linear"], target="y", max_models=1, sort_metric=metric)
    assert (chosen[0] is not None) is by_metric


@pytest.mark.parametrize(
    ("metric", "transform", "by_metric"),
    [
        ("rmse", "log1p", True),
        ("mse", "log1p", True),
        ("r2", "log1p", True),
        ("rmse", "none", False),
        ("pearson", "log1p", False),
    ],
)
def test_a_log_target_ranked_in_its_own_units_picks_the_blend_in_those_units(
    monkeypatch, metric, transform, by_metric
):
    chosen = []
    original = automl_module.caruana

    def spy(oof, y, task, rounds=30, metric=None, quantile=None):
        chosen.append(metric)
        return original(oof, y, task, rounds, metric, quantile)

    monkeypatch.setattr(automl_module, "caruana", spy)
    _fit(
        _skewed(),
        families=["Linear"],
        target="y",
        max_models=1,
        sort_metric=metric,
        target_transform=transform,
    )
    assert (chosen[0] is not None) is by_metric


def test_a_log_target_ranked_in_its_own_units_blends_no_worse_than_its_best_member(monkeypatch):
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    model = _fit(
        _skewed(),
        families=["LightGBM", "ExtraTrees", "Linear"],
        target="y",
        max_models=3,
        sort_metric="rmse",
        target_transform="log1p",
    )
    board = model.leaderboard.set_index("model")["cv_score"]
    members = board.drop("Ensemble")
    assert board["Ensemble"] <= members.min() + 1e-9


def test_the_squared_error_caveat_of_a_log_target_is_said_for_squared_errors_only():
    def notices(metric):
        events = []
        _fit(
            _skewed(),
            events,
            families=["LightGBM"],
            target="y",
            max_models=1,
            sort_metric=metric,
            target_transform="log1p",
        )
        return [e.data["message"] for e in events if e.data.get("kind") == "log_target_metric"]

    assert "squared error" in notices("rmse")[0]
    assert "squared error" not in notices("mae")[0]


def test_a_relative_error_needs_a_target_without_zeros():
    df = _positive()
    df.loc[0, "y"] = 0.0
    with pytest.raises(ConfigError, match="sort_metric"):
        _fit(df, target="y", sort_metric="rmspe")


def test_balanced_decision_predicts_rare_classes_more_and_keeps_the_probabilities(monkeypatch):
    df = _binary(4_000, weights=[0.95], class_sep=0.6, flip_y=0.01)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    model = _fit(df, families=["LightGBM"], target="y", max_models=1, decision="balanced")
    share = df["y"].value_counts(normalize=True).sort_index().to_numpy()
    np.testing.assert_allclose(model.class_prior, share)
    proba = model.predict_proba(df).to_numpy()
    balanced = model.predict(df)
    assert (balanced == np.argmax(proba / share, axis=1)).all()
    model.class_prior = None
    assert (model.predict(df) == np.argmax(proba, axis=1)).all()
    assert (balanced == 1).sum() > (model.predict(df) == 1).sum()
    np.testing.assert_allclose(model.predict_proba(df).to_numpy(), proba)


def test_balanced_decision_sets_the_stored_accuracy_and_confusion(monkeypatch):
    df = _binary(4_000, weights=[0.95], class_sep=0.6, flip_y=0.01)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        decision="balanced",
        keep_cv_predictions=True,
    )
    chosen = np.argmax(model.cv_predictions / model.class_prior, axis=1)
    assert model.metrics["accuracy"] == pytest.approx(float(np.mean(chosen == df["y"].to_numpy())))
    matrix = np.asarray(model.diagnostics["confusion"]["matrix"])
    assert matrix.sum(axis=0)[1] == (chosen == 1).sum()  # the predicted-rare column


def test_balanced_decision_scores_the_leaderboard_by_the_same_rule(monkeypatch):
    df = _binary(4_000, weights=[0.95], class_sep=0.6, flip_y=0.01)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        decision="balanced",
        sort_metric="accuracy",
    )
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(model.metrics["accuracy"])


def test_tuned_decision_fits_the_threshold_to_the_metric_and_keeps_the_probabilities(monkeypatch):
    df = _binary(4_000, weights=[0.95], class_sep=0.6, flip_y=0.01)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    fit = {"families": ["LightGBM"], "target": "y", "max_models": 1, "sort_metric": "f1"}
    plain = _fit(df, **fit)
    model = _fit(df, decision="tuned", keep_cv_predictions=True, **fit)
    t = model.class_prior[1]
    assert 0 < t < 1 and model.class_prior[0] == pytest.approx(1 - t)
    proba = model.predict_proba(df).to_numpy()
    assert (model.predict(df) == (proba[:, 1] > t).astype(int)).all()
    chosen = (model.cv_predictions[:, 1] > t).astype(int)
    truth = df["y"].to_numpy()
    f1 = 2 * (chosen & truth).sum() / (chosen.sum() + truth.sum())
    assert model.metrics["f1"] == pytest.approx(f1)
    assert model.metrics["f1"] > plain.metrics["f1"]  # the 0.5 threshold misses a rare class
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(model.metrics["f1"])
    np.testing.assert_allclose(proba, plain.predict_proba(df).to_numpy(), atol=0.1)


def test_tuned_decision_needs_two_classes_and_a_metric_that_counts_right_answers():
    with pytest.raises(ConfigError, match="sort_metric"):
        _fit(_binary(300), target="y", decision="tuned")  # the metric is log loss
    with pytest.raises(ConfigError, match="sort_metric"):
        _fit(_binary(300), target="y", decision="tuned", sort_metric="recall")
    three = _binary(600, n_classes=3, n_clusters_per_class=1)
    with pytest.raises(ConfigError, match="two classes"):
        _fit(three, target="y", decision="tuned", sort_metric="f1")


def _ordinal_frame(n=2_000, seed=0):
    rng = np.random.default_rng(seed)
    df = pd.DataFrame(rng.normal(size=(n, 4)), columns=list("abcd"))
    score = 1.2 * df["a"] + 0.8 * df["b"] + rng.normal(scale=1.5, size=n)
    df["y"] = np.digitize(score, [-2.0, -0.7, 0.7, 2.0])  # five ordered classes, rare at the ends
    return df


def test_tuned_decision_for_qwk_fits_cut_points_for_ordered_classes(monkeypatch):
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    df = _ordinal_frame()
    fit = {
        "families": ["LightGBM"],
        "target": "y",
        "max_models": 1,
        "cv_repeats": 1,
        "sort_metric": "qwk",
    }
    events = []
    plain = _fit(df, events, **fit)
    assert any(e.data.get("kind") == "ordinal_decision" for e in events if e.type == "notice")
    model = _fit(df, decision="tuned", keep_cv_predictions=True, **fit)
    cuts = model.class_prior
    assert isinstance(cuts, metrics.Cuts) and len(cuts) == 4 and (np.diff(cuts) > 0).all()
    proba = model.predict_proba(df).to_numpy()
    assert (model.predict(df) == np.searchsorted(np.asarray(cuts), proba @ np.arange(5))).all()
    assert model.metrics["qwk"] > plain.metrics["qwk"]
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(model.metrics["qwk"])


COSTS = {"decision": "cost", "cost_miss": 20.0, "cost_false_alarm": 1.0}


def test_cost_decision_predicts_at_the_threshold_of_the_lowest_cost(monkeypatch):
    df = _binary(4_000, weights=[0.95], class_sep=0.6, flip_y=0.01)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    fit = {"families": ["LightGBM"], "target": "y", "max_models": 1}  # the metric is log loss
    events = []
    plain = _fit(df, **fit)
    model = _fit(df, events, keep_cv_predictions=True, **COSTS, **fit)
    t = model.class_prior[1]
    assert 0 < t < 0.5 and model.class_prior[0] == pytest.approx(1 - t)  # a miss costs more
    proba = model.predict_proba(df).to_numpy()
    assert (model.predict(df) == (proba[:, 1] > t).astype(int)).all()
    np.testing.assert_allclose(proba, plain.predict_proba(df).to_numpy(), atol=0.1)
    # the threshold is the cheapest of all, on the validation predictions the scores are
    truth, p1 = df["y"].to_numpy(), model.cv_predictions[:, 1]

    def cost(at):
        return (20.0 * ((truth == 1) & (p1 <= at)) + 1.0 * ((truth == 0) & (p1 > at))).mean()

    cuts = np.concatenate([[1.0], np.unique(p1)[::-1], [0.0]])
    cheapest = min(cost(at) for at in (cuts[:-1] + cuts[1:]) / 2)
    assert cost(t) == pytest.approx(cheapest)
    assert cost(t) < cost(0.5)
    notice = [
        e.data for e in events if e.type == "notice" and e.data.get("kind") == "decision_cost"
    ]
    assert len(notice) == 1
    assert notice[0]["threshold"] == pytest.approx(t)
    assert notice[0]["cost_per_row"] == pytest.approx(cost(t))
    assert notice[0]["cost_per_row_argmax"] == pytest.approx(cost(0.5))
    # the rule is the model's: the accuracy and the confusion matrix follow it
    assert model.metrics["accuracy"] == pytest.approx(((p1 > t).astype(int) == truth).mean())
    assert plain.class_prior is None


def test_cost_decision_does_not_need_a_metric_that_counts_right_answers_and_leaves_the_ranking(
    monkeypatch,
):
    df = _binary(1_500, weights=[0.9], flip_y=0.02)
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    fit = {"families": ["LightGBM"], "target": "y", "max_models": 1, "keep_cv_predictions": True}
    plain = _fit(df, sort_metric="auc", **fit)
    model = _fit(df, sort_metric="auc", **COSTS, **fit)
    with pytest.raises(ConfigError, match="sort_metric"):  # tuned needs a metric of right answers
        _fit(df, sort_metric="auc", **{**fit, "decision": "tuned"})
    assert _fit(df, sort_metric="f1", **COSTS, **fit).class_prior is not None
    # the models are ranked by the metric, which does not depend on the threshold
    assert model.metrics["auc"] == pytest.approx(plain.metrics["auc"])
    board = model.leaderboard.set_index("model")["cv_score"]
    np.testing.assert_allclose(
        board.to_numpy(),
        plain.leaderboard.set_index("model")["cv_score"].reindex(board.index).to_numpy(),
    )


def test_cost_decision_follows_the_probabilities_delivered_when_they_are_shifted():
    df = _binary(1_500, weights=[0.9], flip_y=0.02)
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        sort_metric="balanced_logloss",
        **COSTS,
    )
    t = model.class_prior[1]
    assert model.proba_shift is not None
    proba = model.predict_proba(df).to_numpy()
    assert (model.predict(df) == (proba[:, 1] > t).astype(int)).all()


def test_cost_decision_misses_are_the_class_listed_last_and_the_notice_names_it():
    df = _binary(1_500, weights=[0.9], flip_y=0.02)  # 1 is the rarer class
    df["y"] = df["y"].map({0: "legit", 1: "fraud"})  # sorted: fraud, legit; legit is the miss
    events = []
    model = _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        keep_cv_predictions=True,
        **COSTS,
    )
    assert list(model.classes_) == ["fraud", "legit"]
    t = model.class_prior[1]  # the threshold on the probability of the class listed last
    proba = model.predict_proba(df)
    assert (model.predict(df) == np.where(proba["legit"] > t, "legit", "fraud")).all()
    notice = next(e.data for e in events if e.data.get("kind") == "decision_cost")
    assert notice["positive_class"] == "legit"
    assert "the class 'legit' is predicted above" in notice["message"]
    # a miss (cost 20) is a "legit" row given "fraud": t is the cheapest threshold for that
    legit, p1 = df["y"].to_numpy() == "legit", model.cv_predictions[:, 1]

    def cost(at):
        return (20.0 * (legit & (p1 <= at)) + 1.0 * (~legit & (p1 > at))).mean()

    cuts = np.concatenate([[1.0], np.unique(p1)[::-1], [0.0]])
    assert cost(t) == pytest.approx(min(cost(at) for at in (cuts[:-1] + cuts[1:]) / 2))


def test_cost_decision_needs_two_classes_and_is_ignored_for_regression():
    three = _binary(600, n_classes=3, n_clusters_per_class=1)
    with pytest.raises(ConfigError, match="decision 'cost' needs a target with two classes"):
        _fit(three, target="y", **COSTS)
    df = _binary(300)
    df["y"] = df["x0"] + 0.1
    events = []
    model = _fit(df, events, families=["LightGBM"], target="y", max_models=1, **COSTS)
    assert model.class_prior is None
    assert any("decision is ignored" in e.data["message"] for e in events if e.type == "notice")


def test_the_default_decision_leaves_no_prior():
    assert _fit(_binary(300), families=["LightGBM"], target="y", max_models=1).class_prior is None


def test_decision_is_ignored_for_regression_with_a_notice():
    df = _binary(300)
    df["y"] = df["x0"] + 0.1
    events = []
    model = _fit(df, events, families=["LightGBM"], target="y", max_models=1, decision="balanced")
    assert model.class_prior is None
    assert any("decision" in e.data["message"] for e in events if e.type == "notice")


def _skewed(n=800, seed=0):
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"x0": rng.normal(size=n), "x1": rng.normal(size=n)})
    df["y"] = np.exp(1.5 * df["x0"] + 0.3 * df["x1"] + rng.normal(scale=0.2, size=n))
    return df


def test_log1p_target_is_learned_on_the_log_scale_and_reported_in_its_own_units(monkeypatch):
    df = _skewed()
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=2,
        sort_metric="rmse",
        target_transform="log1p",
        keep_cv_predictions=True,
    )
    shown = model.cv_predictions
    assert (shown >= 0).all()  # expm1 of a log-scale prediction, in the target's units
    rmse = float(np.sqrt(np.mean((df["y"].to_numpy() - shown) ** 2)))
    assert model.metrics["rmse"] == pytest.approx(rmse)
    assert model.metrics["rmse"] > 1  # raw units: the log-scale error would be well below 1
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(rmse)
    assert model.predict(df).between(0, 1.5 * df["y"].max()).all()
    assert model.diagnostics["task"] == "regression"


def test_metrics_of_relative_error_are_scored_in_the_targets_own_units_with_log1p(monkeypatch):
    df = _skewed()
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=2,
        sort_metric="mape",
        stopping_metric="rmsle",
        target_transform="log1p",
        keep_cv_predictions=True,
    )
    shown, truth = model.cv_predictions, df["y"].to_numpy()
    mape = float(np.mean(np.abs(truth - shown) / truth))
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(mape)
    assert model.metrics["mape"] == pytest.approx(mape)


@pytest.mark.parametrize(
    "task, metric, make",
    [
        ("regression", "rmsle", lambda df: df.assign(y=df["x0"])),  # negative values
        ("regression", "mape", lambda df: df.assign(y=(df["x0"] > 0).astype(float))),  # zeros
        ("regression", "rounded_qwk", lambda df: df.assign(y=df["x0"])),  # fractions
        ("classification", "top3_accuracy", lambda df: df),  # two classes
    ],
)
def test_metric_the_target_does_not_fit_is_rejected_before_training(task, metric, make):
    df = make(_binary(200))
    with pytest.raises(ConfigError, match=metric):
        _fit(df, target="y", task=task, sort_metric=metric)
    with pytest.raises(ConfigError, match=metric):
        _fit(df, target="y", task=task, stopping_metric=metric)


def test_log1p_target_is_ignored_for_classification_with_a_notice():
    events = []
    model = _fit(
        _binary(300),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        target_transform="log1p",
    )
    assert any("target_transform" in e.data["message"] for e in events if e.type == "notice")
    assert model.predict(_binary(300)).isin([0, 1]).all()


def test_log1p_target_needs_values_above_minus_one():
    df = _skewed()
    df.loc[0, "y"] = -1.0
    with pytest.raises(ConfigError, match="above -1"):
        _fit(df, families=["LightGBM"], target="y", max_models=1, target_transform="log1p")


def test_balance_classes_is_ignored_for_regression_with_a_notice():
    df = _binary(300)
    df["y"] = df["x0"] + 0.1
    events = []
    _fit(df, events, families=["LightGBM"], target="y", max_models=1, balance_classes=True)
    notices = [e.data for e in events if e.type == "notice"]
    assert any("balance_classes" in n["message"] for n in notices)


def test_unknown_ignored_column_is_rejected():
    with pytest.raises(ConfigError, match=r"unknown columns in ignored_columns: \['nope'\]"):
        _fit(_binary(100), target="y", ignored_columns=["x0", "nope"])


def test_ignoring_the_target_is_rejected():
    with pytest.raises(ConfigError, match="target"):
        _fit(_binary(100), target="y", ignored_columns=["y"])


def test_missing_target_column_is_rejected():
    with pytest.raises(ConfigError, match="target"):
        _fit(_binary(100), target="label")


def test_unknown_family_is_rejected():
    with pytest.raises(ConfigError, match="unknown families"):
        _fit(_binary(100), families=["nope"], target="y")


def test_cv_data_is_kept_on_request():
    df = _binary(300)
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=3,
        keep_cv_predictions=True,
        keep_cv_models=True,
        keep_cv_fold_assignment=True,
    )
    assert model.cv_predictions.shape == (300, 2)
    assert np.allclose(model.cv_predictions.sum(axis=1), 1)
    assert sorted(set(model.fold_assignment)) == [0, 1, 2]
    assert len(model.cv_models["LightGBM"]) == 3


def test_same_seed_gives_identical_predictions(engine_threads):
    df = _binary(500)
    runs = [
        _fit(df, families=["LightGBM"], target="y", max_models=3, seed=3).predict_proba(df)
        for _ in range(2)
    ]
    assert runs[0].equals(runs[1])


# --- refit fallbacks --------------------------------------------------------------


def test_failed_refit_falls_back_to_the_fold_models(monkeypatch):
    def fail(self, *args, **kwargs):
        raise DeadlineExceeded

    monkeypatch.setattr(FamilySpec, "fit_full", fail)
    events = []
    df = _binary(300)
    model = _fit(df, events, families=["LightGBM"], target="y", max_models=1)
    assert len(model.members) == 1 and len(model.members[0].models) == 5
    assert any("fold models" in e.data["message"] for e in events if e.type == "notice")
    assert model.predict(df).isin([0, 1]).all()


def test_oversized_member_is_dropped_and_weights_renormalised(monkeypatch):
    monkeypatch.setattr(
        automl_module, "caruana", lambda oof, *a, **k: dict.fromkeys(oof, 1 / len(oof))
    )
    monkeypatch.setattr(ExtraTrees, "size_bytes", lambda self, model: 10**9)
    events = []
    model = _fit(
        _binary(300), events, families=["LightGBM", "ExtraTrees"], target="y", max_models=2
    )
    assert [m.spec.name for m in model.members] == ["LightGBM"]
    assert model.members[0].weight == pytest.approx(1.0)
    board = model.leaderboard.set_index("family")
    assert board.loc["ExtraTrees", "weight"] == 0 and board.loc["LightGBM", "weight"] == 1
    (note,) = [
        e.data["message"] for e in events if e.type == "notice" and "dropped" in e.data["message"]
    ]
    assert note.startswith("ExtraTrees dropped from the ensemble: its model would take about ")
    assert "(limit 40 MB); alone it scored " in note and ", the ensemble " in note  # the cost


def _cut_forest_data():
    return _binary(600, seed=3, flip_y=0.1)


def _forest_weights(monkeypatch, weights):
    monkeypatch.setattr(automl_module, "caruana", lambda oof, *a, **k: dict(weights))
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)


def test_a_forest_over_the_size_limit_is_cut_to_its_first_trees(monkeypatch):
    _forest_weights(monkeypatch, {"ExtraTrees": 1.0})
    df = _cut_forest_data()
    full = _fit(df, families=["ExtraTrees"], target="y", max_models=1)
    (forest,) = full.members
    (whole,) = forest.models
    size, trees = forest.spec.size_bytes(whole), len(whole.estimators_)
    monkeypatch.setattr(automl_module, "SIZE_CAP", int(size * 0.6))
    events = []
    model = _fit(df, events, families=["ExtraTrees"], target="y", max_models=1)
    (member,) = model.members
    (cut,) = member.models
    k = len(cut.estimators_)
    assert trees * 0.4 < k < trees * 0.6 + 1 and cut.n_estimators == k
    assert member.spec.size_bytes(cut) <= automl_module.SIZE_CAP
    assert member.weight == pytest.approx(1.0)
    proba = model.predict_proba(df).to_numpy()
    assert np.allclose(proba.sum(axis=1), 1) and np.isfinite(proba).all()
    (note,) = [
        e.data["message"] for e in events if e.type == "notice" and "trees" in e.data["message"]
    ]
    assert note.startswith(f"ExtraTrees was cut to {k} of {trees} trees to fit the size limit: ")
    assert not any("dropped" in e.data["message"] for e in events if e.type == "notice")


def test_a_cut_forest_predicts_like_the_forest_of_those_trees(monkeypatch):
    _forest_weights(monkeypatch, {"ExtraTrees": 1.0})
    df = _cut_forest_data()
    (whole,) = _fit(df, families=["ExtraTrees"], target="y", max_models=1).members
    expected = whole.models[0]
    monkeypatch.setattr(automl_module, "SIZE_CAP", int(whole.spec.size_bytes(expected) * 0.5))
    model = _fit(df, families=["ExtraTrees"], target="y", max_models=1)
    (cut,) = model.members[0].models
    view = model.prep.tree(df)
    X = view.to_numpy(np.float32)
    first = np.mean([t.predict_proba(X) for t in expected.estimators_[: len(cut.estimators_)]], 0)
    assert np.allclose(cut.predict_proba(view), first)


def test_forests_are_cut_to_fit_the_members_together(monkeypatch):
    _forest_weights(monkeypatch, {"LightGBM": 0.6, "ExtraTrees": 0.4})
    df = _cut_forest_data()
    model = _fit(df, families=["LightGBM", "ExtraTrees"], target="y", max_models=2)
    sizes = {m.spec.name: m.spec.size_bytes(m.models[0]) for m in model.members}
    total = int(sizes["LightGBM"] + sizes["ExtraTrees"] * 0.5)
    monkeypatch.setattr(automl_module, "TOTAL_SIZE_CAP", total)
    events = []
    model = _fit(df, events, families=["LightGBM", "ExtraTrees"], target="y", max_models=2)
    assert [m.spec.name for m in model.members] == ["LightGBM", "ExtraTrees"]
    assert [m.weight for m in model.members] == pytest.approx([0.6, 0.4])
    assert sum(m.spec.size_bytes(x) for m in model.members for x in m.models) <= total
    notes = [e.data["message"] for e in events if e.type == "notice"]
    assert any(n.startswith("ExtraTrees was cut to ") and "together" in n for n in notes)


def test_cutting_a_forest_leaves_the_forest_it_was_cut_from_whole():
    from sklearn.ensemble import ExtraTreesClassifier

    X, y = make_classification(200, 6, random_state=0)
    whole = ExtraTreesClassifier(20, random_state=0).fit(X, y)
    before = whole.predict_proba(X)
    cut = ExtraTrees("classification", 2).cut(whole, 5)
    assert len(cut.estimators_) == cut.n_estimators == 5
    assert len(whole.estimators_) == whole.n_estimators == 20
    assert np.array_equal(whole.predict_proba(X), before)
    assert cut.estimators_[0] is whole.estimators_[0]  # the trees are shared, not copied


def test_the_fold_models_the_members_were_cut_from_stay_whole(monkeypatch):
    _forest_weights(monkeypatch, {"ExtraTrees": 1.0})
    monkeypatch.setattr(ExtraTrees, "refit", False)  # the member is its five fold models
    df = _cut_forest_data()
    kwargs = {"families": ["ExtraTrees"], "target": "y", "max_models": 1, "keep_cv_models": True}
    full = _fit(df, **kwargs)
    (member,) = full.members
    size = sum(member.spec.size_bytes(m) for m in member.models)
    monkeypatch.setattr(automl_module, "SIZE_CAP", int(size * 0.6))
    model = _fit(df, **kwargs)
    (member,) = model.members
    assert len(member.models) == 5 and all(len(m.estimators_) < 100 for m in member.models)
    folds = model.cv_models["ExtraTrees"]
    assert all(len(m.estimators_) == m.n_estimators == 100 for m in folds)  # as scored in CV


def _classes(n=1500, k=6, seed=0):
    X, y = make_classification(n, 8, n_informative=6, n_classes=k, random_state=seed)
    df = pd.DataFrame(X, columns=[f"x{i}" for i in range(8)])
    df["y"] = [f"c{v}" for v in y]
    return df


@pytest.mark.parametrize("family", ["LightGBM", "LinearBoost", "XGBoost", "CatBoost", "ExtraTrees"])
def test_scoring_a_member_again_at_its_whole_share_gives_its_own_predictions(monkeypatch, family):
    """The OOF predictions made again from the fold models are the search's own: a member
    marked as cut at its whole share gets the same predictions back."""
    members, score = AutoML._members, AutoML._score_cut_members
    seen = {}

    def marked(self, results, *args, **kw):
        kept, secs = members(self, results, *args, **kw)
        self._cut_shares = {m.key: 1.0 for m in kept}
        return kept, secs

    def compared(self, results, kept, oof, *args):
        before = {name: np.array(results[name].oof, copy=True) for name in self._cut_shares}
        out = score(self, results, kept, oof, *args)
        seen.update({n: (b, results[n].oof) for n, b in before.items()})
        return out

    monkeypatch.setattr(AutoML, "_members", marked)
    monkeypatch.setattr(AutoML, "_score_cut_members", compared)
    options = {"max_models": 1, "nfolds": 3, "cv_repeats": 2}  # derived features on
    _fit(_classes(400, 3), families=[family], target="y", **options)
    assert seen and all(np.allclose(b, a) for b, a in seen.values())


def _rated_codes(n=6000, seed=0):
    """A binary target whose rate follows a repeated number (a decimal, so not read as codes of
    categories): the target rates of its values are kept as derived features (ordered, so a row's
    own target is not in its rate)."""
    rng = np.random.default_rng(seed)
    code = rng.integers(0, 300, n)
    df = pd.DataFrame({"code": code + 0.5, "x": rng.normal(size=n), "day": np.arange(n)})
    return df.assign(y=(rng.random(n) < rng.random(300)[code]).astype(int))


@pytest.mark.parametrize("config", [{}, {"time_column": "day"}])
def test_whole_share_predictions_hold_with_target_rates_and_time_ordered_folds(monkeypatch, config):
    members, score = AutoML._members, AutoML._score_cut_members
    seen = {}

    def marked(self, results, *args, **kw):
        kept, secs = members(self, results, *args, **kw)
        self._cut_shares = {m.key: 1.0 for m in kept}
        return kept, secs

    def compared(self, results, kept, oof, *args):
        before = {name: np.array(results[name].oof, copy=True) for name in self._cut_shares}
        out = score(self, results, kept, oof, *args)
        seen.update({n: (b, results[n].oof) for n, b in before.items()})
        return out

    monkeypatch.setattr(AutoML, "_members", marked)
    monkeypatch.setattr(AutoML, "_score_cut_members", compared)
    model = _fit(_rated_codes(), families=["LightGBM"], target="y", max_models=1, **config)
    if not config:  # (time-ordered folds search no derived features)
        kept = [f["group"] for f in model.features if f["adopted"]]
        assert "target rates of number values" in kept
    assert seen and all(np.allclose(b, a) for b, a in seen.values())


@pytest.mark.parametrize("family", ["LightGBM", "LinearBoost", "XGBoost", "CatBoost"])
@pytest.mark.parametrize("task", ["classes", "binary", "regression"])
def test_a_boosted_model_cut_to_its_first_rounds_predicts_as_those_rounds(family, task):
    df = {"classes": _classes(600, 4), "binary": _binary(), "regression": _friedman(600)}[task]
    model = _fit(
        df, families=[family], target="y", max_models=1, feature_engineering=False, cv_repeats=1
    )
    (member,) = model.members
    spec, (whole,) = member.spec, member.models
    view = getattr(model.prep, spec.view)(df.drop(columns="y"))
    rounds = spec.rounds(whole)
    keep = max(1, rounds // 2)
    cut = spec.cut(whole, keep)
    assert spec.rounds(cut) == keep and spec.rounds(whole) == rounds  # the whole one unchanged
    assert spec.size_bytes(cut) < spec.size_bytes(whole)
    again = pickle.loads(pickle.dumps(cut))  # as the artifact keeps it
    expected = _first_rounds(spec, whole, keep, view)
    assert np.allclose(spec.predict(cut, view), expected)
    assert np.allclose(spec.predict(again, view), expected)


def _friedman(n=1500):
    X, y = make_friedman1(n, noise=1.0, random_state=0)
    return pd.DataFrame(X, columns=[f"x{i}" for i in range(X.shape[1])]).assign(y=y)


def _first_rounds(spec, model, keep, view):
    """What ``model`` predicts with its first ``keep`` rounds, asked of the library itself."""
    if spec.name == "LinearBoost":
        base = spec.predict(spec.cut(model, keep), view)  # checked through the inner booster:
        inner = model.booster.predict(view, raw_score=True, num_iteration=keep)
        cut_inner = spec.cut(model, keep).booster.predict(view, raw_score=True)
        assert np.allclose(inner, cut_inner)
        return base
    if spec.name == "LightGBM":
        options = {"num_iteration": keep}
    elif spec.name == "XGBoost":
        options = {"iteration_range": (0, keep)}
    else:
        options = {"ntree_end": keep}
    if spec.classification:
        return model.predict_proba(view, **options)
    return model.predict(view, **options)


def test_a_boosted_member_over_the_size_limit_is_cut_to_its_first_rounds(monkeypatch):
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    df = _classes(800, 4)
    kwargs = {
        "families": ["LightGBM"],
        "target": "y",
        "max_models": 1,
        "cv_repeats": 1,
        "feature_engineering": False,
    }
    (full,) = _fit(df, **kwargs).members
    (whole,) = full.models
    size, rounds = full.spec.size_bytes(whole), full.spec.rounds(whole)
    monkeypatch.setattr(automl_module, "SIZE_CAP", int(size * 0.6))
    events = []
    model = _fit(df, events, **kwargs)
    (member,) = model.members
    (cut,) = member.models
    k = member.spec.rounds(cut)
    assert rounds * 0.4 < k < rounds * 0.6 + 1
    assert member.spec.size_bytes(cut) <= automl_module.SIZE_CAP
    notes = [e.data["message"] for e in events if e.type == "notice"]
    assert any(n.startswith(f"LightGBM was cut to {k} of {rounds} rounds to fit") for n in notes)
    assert not any("dropped" in n for n in notes)
    proba = model.predict_proba(df).to_numpy()
    assert np.allclose(proba.sum(axis=1), 1) and np.isfinite(proba).all()


def test_without_time_to_score_it_a_cut_member_ships_with_its_full_scores(monkeypatch):
    """When the run has no time left to score a cut member again, it still ships cut (a
    boosting model of fewer rounds beats none), with the weights and CV scores of the full
    models, and a notice says so."""
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    df = _classes(800, 4)
    kwargs = {
        "families": ["LightGBM"],
        "target": "y",
        "max_models": 1,
        "cv_repeats": 1,
        "feature_engineering": False,
    }
    full = _fit(df, **kwargs)
    (whole,) = full.members[0].models
    monkeypatch.setattr(
        automl_module, "SIZE_CAP", int(full.members[0].spec.size_bytes(whole) * 0.6)
    )
    score = AutoML._score_cut_members
    monkeypatch.setattr(
        AutoML, "_score_cut_members", lambda self, *a: score(self, *a[:-1], Deadline(0))
    )
    events = []
    model = _fit(df, events, **kwargs)
    (member,) = model.members
    assert member.spec.rounds(member.models[0]) < full.members[0].spec.rounds(whole)
    assert member.weight == pytest.approx(1.0)
    notes = [e.data["message"] for e in events if e.type == "notice"]
    assert any("no time left to score it as cut" in n for n in notes)


def test_a_cut_member_is_scored_as_it_ships(monkeypatch):
    """With a cap that leaves a fifth of the rounds, the CV scores are those of fold models of a
    fifth of their rounds: worse than the full model's, as the holdout of the cut model is."""
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    df = _classes(1600, 4)
    train, hold = df.iloc[:1200], df.iloc[1200:]
    kwargs = {
        "families": ["LightGBM"],
        "target": "y",
        "max_models": 1,
        "cv_repeats": 2,  # one repeat cannot tell the folds from their first run
        "sort_metric": "logloss",
        "feature_engineering": False,
    }
    full = _fit(train, **kwargs)
    (whole,) = full.members[0].models
    monkeypatch.setattr(
        automl_module, "SIZE_CAP", int(full.members[0].spec.size_bytes(whole) * 0.21)
    )
    cut = _fit(train, **kwargs)

    def loss(model):
        proba = model.predict_proba(hold.drop(columns="y"))
        return log_loss(hold["y"], proba.to_numpy(), labels=list(proba.columns))

    assert cut.metrics["logloss"] > full.metrics["logloss"]
    assert loss(cut) > loss(full)
    row = cut.leaderboard.set_index("family").loc["LightGBM"]
    assert row["cv_score"] == pytest.approx(cut.metrics["logloss"])


def test_a_forest_already_cut_is_dropped_rather_than_cut_again(monkeypatch):
    _forest_weights(monkeypatch, {"RandomForest": 0.6, "ExtraTrees": 0.4})
    df = _cut_forest_data()
    families = ["RandomForest", "ExtraTrees"]
    model = _fit(df, families=families, target="y", max_models=2)
    sizes = {m.spec.name: m.spec.size_bytes(m.models[0]) for m in model.members}
    monkeypatch.setattr(automl_module, "SIZE_CAP", int(sizes["ExtraTrees"] * 0.9))
    monkeypatch.setattr(automl_module, "TOTAL_SIZE_CAP", int(sum(sizes.values()) * 0.5))
    events = []
    model = _fit(df, events, families=families, target="y", max_models=2)
    notes = [e.data["message"] for e in events if e.type == "notice"]
    cuts = [n for n in notes if n.startswith("ExtraTrees was cut")]
    assert len(cuts) == 1
    assert "ExtraTrees" not in [m.spec.name for m in model.members]
    assert any(n.startswith("ExtraTrees dropped") and "together" in n for n in notes)


def test_a_forest_that_cannot_be_cut_enough_is_dropped_with_what_it_scored(monkeypatch):
    _forest_weights(monkeypatch, {"LightGBM": 0.5, "ExtraTrees": 0.5})
    df = _cut_forest_data()
    model = _fit(df, families=["LightGBM", "ExtraTrees"], target="y", max_models=2)
    sizes = {m.spec.name: m.spec.size_bytes(m.models[0]) for m in model.members}
    # the forest would have to lose more than 80% of its trees to fit the total
    monkeypatch.setattr(automl_module, "TOTAL_SIZE_CAP", int(sizes["LightGBM"] * 1.01))
    events = []
    model = _fit(df, events, families=["LightGBM", "ExtraTrees"], target="y", max_models=2)
    assert [m.spec.name for m in model.members] == ["LightGBM"]
    notes = [e.data["message"] for e in events if e.type == "notice"]
    (dropped,) = [n for n in notes if n.startswith("ExtraTrees dropped")]
    assert "together" in dropped and "alone it scored logloss " in dropped
    assert not any("was cut" in n for n in notes)


def test_a_member_that_is_not_a_forest_is_never_cut(monkeypatch):
    _forest_weights(monkeypatch, {"LightGBM": 0.5, "XGBoost": 0.5})
    monkeypatch.setattr(automl_module, "SIZE_CAP", 1)
    events = []
    model = _fit(
        _cut_forest_data(), events, families=["LightGBM", "XGBoost"], target="y", max_models=2
    )
    assert len(model.members) == 1  # the heaviest is kept although it is over
    notes = [e.data["message"] for e in events if e.type == "notice"]
    assert any("dropped" in n for n in notes) and not any("was cut" in n for n in notes)


def test_members_are_dropped_lightest_first_until_they_fit_together(monkeypatch):
    weights = {"LightGBM": 0.5, "XGBoost": 0.3, "CatBoost": 0.2}
    monkeypatch.setattr(automl_module, "caruana", lambda oof, *a, **k: weights)
    for family in FAMILIES.values():
        monkeypatch.setattr(family, "size_bytes", lambda self, model: 35 * 1024**2)
    events = []
    model = _fit(_binary(300), events, families=list(weights), target="y", max_models=3)
    assert [m.spec.name for m in model.members] == ["LightGBM", "XGBoost"]  # 70 MB together
    assert [m.weight for m in model.members] == pytest.approx([0.625, 0.375])
    notices = [e.data["message"] for e in events if e.type == "notice"]
    assert any(n.startswith("CatBoost dropped") and "together" in n for n in notices)


def test_when_every_member_is_oversized_the_heaviest_is_kept(monkeypatch):
    monkeypatch.setattr(
        automl_module, "caruana", lambda oof, *a, **k: {"LightGBM": 0.4, "ExtraTrees": 0.6}
    )
    for family in FAMILIES.values():
        monkeypatch.setattr(family, "size_bytes", lambda self, model: 10**9)
    events = []
    model = _fit(
        _binary(300), events, families=["LightGBM", "ExtraTrees"], target="y", max_models=2
    )
    assert [(m.spec.name, m.weight) for m in model.members] == [("ExtraTrees", 1.0)]
    assert any("kept although" in e.data["message"] for e in events if e.type == "notice")


# --- family failures --------------------------------------------------------------


def _errors(events, kind):
    return [e.data for e in events if e.type == "notice" and e.data.get("kind") == kind]


def _boom(self, *args, **kwargs):
    raise ValueError("library failure")


def test_a_crashing_family_is_skipped_with_a_notice(monkeypatch):
    monkeypatch.setattr(XGBoost, "_fit", _boom)
    events = []
    model = _fit(_binary(300), events, target="y", max_models=5)
    assert "XGBoost" not in set(model.leaderboard["family"])
    assert {"LightGBM", "CatBoost", "ExtraTrees"} <= set(model.leaderboard["family"])
    errors = _errors(events, "family_error")
    assert errors == [
        {
            "kind": "family_error",
            "family": "XGBoost",
            "exception": "ValueError",
            "message": "library failure",
        }
    ]
    for e in events:
        json.dumps(e.data, allow_nan=False)


def test_a_crash_outside_any_trial_is_caught_per_family(monkeypatch):
    monkeypatch.setattr(XGBoost, "estimate_unit", _boom)  # runs before the first trial
    events = []
    model = _fit(_binary(300), events, target="y", max_models=4, max_runtime_secs_per_model=10)
    assert "XGBoost" not in set(model.leaderboard["family"])
    assert [e["family"] for e in _errors(events, "family_error")] == ["XGBoost"]


def test_a_crash_after_a_good_trial_keeps_that_trial(monkeypatch):
    calls = []
    original = LightGBM._fit

    def second_trial_fails(self, *args, **kwargs):
        calls.append(1)
        if len(calls) > 5:  # the first trial's five folds succeed
            raise ValueError("late failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(LightGBM, "_fit", second_trial_fails)
    monkeypatch.setattr(FamilySpec, "fit_full", _boom)  # keep the fold models to inspect
    events = []
    model = _fit(
        _binary(300), events, families=["LightGBM"], target="y", max_models=3, cv_repeats=1
    )
    assert len(model.trials) == 1
    assert [len(m.models) for m in model.members] == [5]
    assert _errors(events, "family_error")[0]["message"] == "late failure"
    assert model.stop_reason not in {"no_improvement", "time"}


def test_an_errored_family_never_counts_as_stagnation(monkeypatch):
    monkeypatch.setattr(XGBoost, "_fit", _boom)
    model = _fit(
        _binary(300),
        families=["LightGBM", "XGBoost"],
        target="y",
        stopping_rounds=1,
        stopping_tolerance=0.5,  # LightGBM stagnates after two trials
        cv_repeats=1,
    )
    assert model.stop_reason == "error"


def test_a_crashing_refit_falls_back_to_the_fold_models(monkeypatch):
    def refit_fails(self, *args, **kwargs):
        raise RuntimeError("refit failure")

    monkeypatch.setattr(FamilySpec, "fit_full", refit_fails)
    events = []
    df = _binary(300)
    model = _fit(df, events, families=["LightGBM"], target="y", max_models=1)
    assert [len(m.models) for m in model.members] == [5]
    assert _errors(events, "refit_error") == [
        {
            "kind": "refit_error",
            "family": "LightGBM",
            "exception": "RuntimeError",
            "message": "refit failure",
        }
    ]
    assert model.predict(df).isin([0, 1]).all()


def test_every_family_crashing_raises_no_model_error_with_the_cause(monkeypatch):
    monkeypatch.setattr(FamilySpec, "fit", _boom)
    with pytest.raises(NoModelError) as caught:
        _fit(_binary(300), target="y")
    assert isinstance(caught.value.__cause__, ValueError)
    for name in ("LightGBM", "CatBoost", "XGBoost", "ExtraTrees"):
        assert f"{name}: ValueError: library failure" in str(caught.value)


def test_keyboard_interrupt_is_not_swallowed(monkeypatch):
    def interrupt(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(LightGBM, "_fit", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _fit(_binary(300), families=["LightGBM"], target="y")


# --- empty frames -------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        name
        for name in FAMILIES
        if not (FAMILIES[name].median or FAMILIES[name].log_link or FAMILIES[name].opt_in)
    ],
)
@pytest.mark.parametrize("task", ["classification", "regression"])
def test_predicting_no_rows_returns_empty_results_quietly(name, task, capfd):
    df = _binary(200)
    if task == "regression":
        df["y"] = df["x0"] * 2 + df["x1"]
    model = _fit(df, families=[name], target="y", task=task, max_models=1, nfolds=2, cv_repeats=1)
    capfd.readouterr()
    empty = df.drop(columns=["y"]).iloc[:0]
    pred = model.predict(empty)
    assert len(pred) == 0 and pred.index.equals(empty.index)
    if task == "classification":
        proba = model.predict_proba(empty)
        assert proba.shape == (0, 2) and list(proba.columns) == model.classes_
        assert (proba.dtypes == np.float64).all()
        assert pred.dtype == df["y"].dtype
    else:
        assert pred.dtype == np.float64
    with pytest.raises(ConfigError, match="missing columns"):
        model.predict(empty.drop(columns=["x0"]))
    assert capfd.readouterr() == ("", "")


# --- cancellation -------------------------------------------------------------------


def test_cancelling_after_the_first_family_returns_its_fold_models(monkeypatch):
    monkeypatch.setattr(search, "TOP_TRIALS", 1)
    events = []
    model = _fit(
        _binary(),
        events,
        target="y",
        should_stop=lambda: any(e.type == "family_done" for e in events),
    )
    assert model.stop_reason == "cancelled"
    assert [m.spec.name for m in model.members] == ["Linear"]
    assert len(model.members[0].models) == 5  # no refit
    assert events[-1].type == "finished"


def test_cancelling_before_any_trial_raises():
    start = time.monotonic()
    with pytest.raises(NoModelError, match="cancelled before any model was trained"):
        _fit(_binary(), target="y", should_stop=lambda: True)
    assert time.monotonic() - start < 2


# --- time budget, size and latency (wall clock) ------------------------------------


def _adult_like(n=36_000, seed=0):
    """14 features like the Adult census data: 6 numeric, 8 categorical."""
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({f"num{i}": rng.normal(size=n) * (i + 1) for i in range(6)})
    for i, k in enumerate((2, 5, 7, 9, 16, 15, 6, 41)):
        df[f"cat{i}"] = rng.choice([f"v{j}" for j in range(k)], n)
    logit = df["num0"] + 0.5 * df["num1"] - 0.3 * df["num2"] + (df["cat1"] == "v1") - 1.2
    df["income"] = np.where(rng.random(n) < 1 / (1 + np.exp(-logit)), ">50K", "<=50K")
    return df


@pytest.mark.timing
def test_adult_scale_model_is_small_and_predicts_fast(tmp_path):
    df = _adult_like()
    start = time.monotonic()
    model = _fit(df, target="income", max_runtime_secs=60)
    assert time.monotonic() - start <= 63
    path = tmp_path / "model.joblib"
    joblib.dump(model, path)
    assert path.stat().st_size <= 100 * 1024**2
    loaded = joblib.load(path)  # a file this test wrote itself
    rows = df.drop(columns=["income"]).iloc[:1_000]
    start = time.monotonic()
    loaded.predict(rows)  # the first call after loading: the serving path
    assert time.monotonic() - start <= 0.5


@pytest.mark.timing
def test_adult_scale_model_with_extra_trees_is_small_and_predicts_fast(tmp_path, monkeypatch):
    # The search rarely picks ExtraTrees, the largest and (single-threaded) slowest member.
    monkeypatch.setattr(
        automl_module,
        "caruana",
        lambda oof, *a, **k: {key: 0.5 if "#" not in key else 0.0 for key in oof},
    )
    df = _adult_like()
    model = _fit(df, families=["LightGBM", "ExtraTrees"], target="income", max_runtime_secs=30)
    # Each is refit once, and again with other seeds when the time and size limits allow.
    assert [m.spec.name for m in model.members] == ["LightGBM", "ExtraTrees"]
    assert all(1 <= len(m.models) <= 1 + automl_module.BAG_EXTRA for m in model.members)
    path = tmp_path / "model.joblib"
    joblib.dump(model, path)
    assert path.stat().st_size <= 100 * 1024**2
    loaded = joblib.load(path)  # a file this test wrote itself
    rows = df.drop(columns=["income"]).iloc[:1_000]
    start = time.monotonic()
    loaded.predict(rows)
    assert time.monotonic() - start <= 0.5


@pytest.mark.timing
def test_thirty_second_budget_is_kept():
    X, y = make_classification(20_000, 20, n_informative=10, random_state=0)
    df = pd.DataFrame(X, columns=[f"x{i}" for i in range(20)])
    df["y"] = y
    start = time.monotonic()
    model = _fit(df, target="y", max_runtime_secs=30, stopping_rounds=0)
    assert time.monotonic() - start <= 31.5
    assert model.stop_reason == "time"


@pytest.mark.timing
def test_too_small_budget_raises_promptly():
    rng = np.random.default_rng(0)
    df = pd.DataFrame(rng.normal(size=(400_000, 50)), columns=[f"c{i}" for i in range(50)])
    df["y"] = (df["c0"] + df["c1"] > 0).astype(int)
    start = time.monotonic()
    with pytest.raises(NoModelError):
        _fit(df, target="y", max_runtime_secs=1)
    assert time.monotonic() - start <= 2.0


def test_deep_learning_is_not_refit_but_averages_its_fold_models(monkeypatch):
    monkeypatch.setattr(search, "TOP_TRIALS", 1)
    model = _fit(_binary(400), target="y", families=["DeepLearning"], nfolds=3, max_models=2)
    (member,) = model.members
    assert member.spec.name == "DeepLearning" and len(member.models) == 3  # the fold models
    assert model.leaderboard.set_index("family").loc["DeepLearning", "train_secs"] > 0


def test_a_too_wide_linear_view_leaves_those_families_out(monkeypatch):
    monkeypatch.setattr(automl_module, "LINEAR_MAX_CELLS", 100)
    monkeypatch.setattr(search, "TOP_TRIALS", 1)
    events = []
    model = _fit(
        _binary(300),
        events,
        families=["LightGBM", "DeepLearning", "Linear"],
        target="y",
        max_models=3,
    )
    assert [m.spec.name for m in model.members] == ["LightGBM"]
    notices = [e.data for e in events if e.type == "notice"]
    (left_out,) = [n for n in notices if n.get("kind") == "families_left_out"]
    assert "cells) would take too much memory; the limit is 100 cells" in left_out["message"]
    only = _fit(_binary(300), families=["Linear"], target="y", max_models=1)  # nothing else to run
    assert [m.spec.name for m in only.members] == ["Linear"]


def test_a_too_wide_linear_view_says_that_a_late_family_was_left_out(monkeypatch):
    monkeypatch.setattr(automl_module, "LINEAR_MAX_CELLS", 100)
    monkeypatch.setattr(search, "TOP_TRIALS", 1)
    df = _binary(600)
    df["code"] = [f"k{i % 250}" for i in range(len(df))]  # many values: frequency encoded
    events = []
    model = _fit(df, events, families=["LightGBM", "LinearWide"], target="y", max_models=2)
    assert [m.spec.name for m in model.members] == ["LightGBM"]
    notices = [e.data for e in events if e.type == "notice"]
    left_out = [n for n in notices if n.get("kind") == "families_left_out"]
    assert [n["families"] for n in left_out] == [["LinearWide"]]
    assert "too much memory" in left_out[0]["message"]


def test_rounded_qwk_on_a_regression_of_ratings_fits_the_cut_points_and_predicts_with_them():
    df = _binary(400)
    df["y"] = df["y"] + (df["x0"] > 0)  # a rating 0..2
    events = []
    model = _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        task="regression",
        sort_metric="rounded_qwk",
        keep_cv_predictions=True,
        max_models=1,
    )
    assert isinstance(model.class_prior, Cuts) and len(model.class_prior) == 3  # low + 2 cuts
    predicted = model.predict(df)
    assert set(predicted) <= {0.0, 1.0, 2.0}  # a rating, not a fraction
    # the rating predict gives needs no cut points again; the fractions need them
    y = df["y"].to_numpy(float)
    assert metrics.value("rounded_qwk", y, predicted.to_numpy()) == pytest.approx(
        metrics.value("rounded_qwk", y, model._predict(df), model.class_prior)
    )
    plain = metrics.value("rounded_qwk", df["y"].to_numpy(float), model.cv_predictions)
    assert model.metrics["rounded_qwk"] >= plain - 1e-9  # the cut points start at the middles
    assert not [
        e for e in events if e.type == "notice" and e.data.get("kind") == "ordinal_decision"
    ]
    # a plain regression, and a rating range too wide for cut points, keep the fractions
    for extra, frame in (
        ({}, df),
        ({"sort_metric": "rounded_qwk"}, df.assign(y=(df["x1"] * 40).round())),
    ):
        other = _fit(
            frame, families=["LightGBM"], target="y", task="regression", max_models=1, **extra
        )
        assert other.class_prior is None
        assert len(set(other.predict(frame))) > 20  # fractions


def _bagging_data():
    return _binary(400, seed=3)


def test_extra_seeds_are_averaged_into_a_refit_member(monkeypatch, extra_seeds):
    monkeypatch.setattr(search, "TOP_TRIALS", 1)  # one candidate, so one member
    df = _bagging_data()
    model = _fit(df, families=["LightGBM"], target="y", max_models=3)
    (member,) = model.members
    assert len(member.models) == 1 + automl_module.BAG_EXTRA
    seeds = {m.get_params()["random_state"] for m in member.models}
    assert len(seeds) == len(member.models)  # a different seed for each
    probas = [member.spec.predict(m, model.prep.tree(df)) for m in member.models]
    assert not np.allclose(probas[0], probas[1])
    assert np.allclose(model.predict_proba(df).to_numpy()[:, 1], np.mean(probas, axis=0)[:, 1])
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    (single,) = _fit(df, families=["LightGBM"], target="y", max_models=3).members
    assert len(single.models) == 1


def test_extra_seeds_wait_for_enough_time_left(monkeypatch, extra_seeds):
    monkeypatch.setattr(search, "TOP_TRIALS", 1)  # one candidate, so one member
    monkeypatch.setattr(automl_module, "BAG_TIME_FACTOR", 1e12)
    (member,) = _fit(_bagging_data(), families=["LightGBM"], target="y", max_models=3).members
    assert len(member.models) == 1


def test_extra_seeds_respect_the_size_limits(monkeypatch, extra_seeds):
    monkeypatch.setattr(search, "TOP_TRIALS", 1)  # one candidate, so one member
    df = _bagging_data()
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 0)
    (member,) = _fit(df, families=["LightGBM"], target="y", max_models=3).members
    one = member.spec.size_bytes(member.models[0])
    monkeypatch.setattr(automl_module, "BAG_EXTRA", 4)
    monkeypatch.setattr(automl_module, "SIZE_CAP", int(one * 2.5))
    (capped,) = _fit(df, families=["LightGBM"], target="y", max_models=3).members
    assert len(capped.models) == 2
    monkeypatch.setattr(automl_module, "SIZE_CAP", 40 * 1024**2)
    monkeypatch.setattr(automl_module, "TOTAL_SIZE_CAP", int(one * 3.5))
    (together,) = _fit(df, families=["LightGBM"], target="y", max_models=3).members
    assert len(together.models) == 3


def test_a_member_without_randomness_is_not_refit_with_other_seeds(extra_seeds):
    model = _fit(_bagging_data(), families=["Linear"], target="y", max_models=3)
    assert [len(member.models) for member in model.members] == [1]


def test_runners_up_of_a_family_join_the_ensemble_candidates(monkeypatch):
    monkeypatch.setattr(search, "TOP_TRIALS", 3)
    events = []
    model = _fit(_bagging_data(), events, families=["LightGBM"], target="y", max_models=6)
    board = model.leaderboard
    candidates = board[board["family"] == "LightGBM"]
    assert len(candidates) == 3 and len(set(candidates["model"])) == 3
    assert board.loc[board["family"] == "Ensemble"].shape[0] == 1
    assert board["weight"].dropna().sum() == pytest.approx(1.0)
    weights = [e.data["weights"] for e in events if e.type == "ensemble"][0]
    assert set(weights) == {"LightGBM", "LightGBM#2", "LightGBM#3"}
    keys = [m.key for m in model.members]
    assert len(set(keys)) == len(keys) and set(keys) <= set(weights)
    assert sum(m.weight for m in model.members) == pytest.approx(1.0)
    assert model.predict_proba(_bagging_data()).shape == (400, 2)


def test_an_extra_seed_that_is_bigger_than_estimated_is_not_kept(monkeypatch, extra_seeds):
    """A forest's size varies with its seed: the extra model is measured after it is fitted."""
    monkeypatch.setattr(search, "TOP_TRIALS", 1)  # one candidate, so one member
    first = []

    def size(self, model):
        if not first:
            first.append(model)
        return 100 if model is first[0] else 1000

    monkeypatch.setattr(LightGBM, "size_bytes", size)
    monkeypatch.setattr(automl_module, "SIZE_CAP", 1500)
    (member,) = _fit(_bagging_data(), families=["LightGBM"], target="y", max_models=3).members
    assert len(member.models) == 2  # the first (100) and one extra (1000) fit, not a second


def test_a_failing_extra_seed_is_reported_and_the_member_keeps_its_models(monkeypatch, extra_seeds):
    monkeypatch.setattr(search, "TOP_TRIALS", 1)  # one candidate, so one member
    original = LightGBM._fit
    calls = []

    def flaky(self, *args, **kwargs):
        if self.seed != 0 and kwargs.get("rounds") is None and args[3] is None:  # a bagged refit
            calls.append(self.seed)
            raise RuntimeError("extra seed failed")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(LightGBM, "_fit", flaky)
    events = []
    (member,) = _fit(
        _bagging_data(), events, families=["LightGBM"], target="y", max_models=3
    ).members
    assert len(member.models) == 1 and calls
    notices = [e.data for e in events if e.type == "notice"]
    assert any(n.get("kind") == "refit_error" and n["family"] == "LightGBM" for n in notices)


def _posts(n=300, seed=0):
    """Short texts on three subjects, and a number that says nothing."""
    rng = np.random.default_rng(seed)
    subjects = {
        "space": "rocket orbit launch moon crew planet".split(),
        "food": "bread cheese soup butter sauce flour".split(),
        "law": "court judge appeal verdict trial clause".split(),
    }
    labels = rng.choice(list(subjects), n)
    texts = [" ".join(rng.choice(subjects[label], 8)) for label in labels]
    return pd.DataFrame({"post": texts, "noise": rng.normal(size=n), "topic": labels})


def test_text_linear_runs_only_for_data_with_prose_and_reads_the_words():
    df = _posts()
    events = []
    model = _fit(
        df,
        events,
        families=["LightGBM", "TextLinear"],
        target="topic",
        max_models=2,
        nfolds=3,
        cv_repeats=1,
    )
    assert "TextLinear" in set(model.leaderboard["family"])
    pred = model.predict(df.drop(columns=["topic"]))
    assert (pred.to_numpy() == df["topic"].to_numpy()).mean() > 0.9
    plain = df.assign(post=df["post"].str.split().str[0])  # one word: not prose
    model = _fit(
        plain,
        families=["LightGBM", "TextLinear"],
        target="topic",
        max_models=2,
        nfolds=3,
        cv_repeats=1,
    )
    assert "TextLinear" not in set(model.leaderboard["family"])


def test_text_linear_fits_the_words_once_per_training_set():
    from fione.engine.families import TextLinear
    from fione.engine.prep import Prep

    df = _posts()
    X = df.drop(columns=["topic"])
    y = pd.factorize(df["topic"])[0]
    view = Prep().fit(X).text(X)
    spec = TextLinear("classification", 3)
    for C in (1.0, 10.0):
        spec.fit({"C": C}, view.iloc[:200], y[:200], view.iloc[200:], y[200:], search.Deadline(60))
    assert len(spec._words) == 1
    import pickle

    assert pickle.loads(pickle.dumps(spec))._words == {}  # the cache stays out of the model file
    model = spec.fit(spec.defaults, view.iloc[:200], y[:200], None, None, search.Deadline(60))
    proba = spec.predict(model, view.iloc[200:])
    assert proba.shape == (100, 3) and np.allclose(proba.sum(axis=1), 1)
    assert spec.importance(model).argmax() == 0 and spec.size_bytes(model) > 0


def test_text_linear_reads_the_texts_of_a_fold_once(monkeypatch):
    from sklearn.feature_extraction.text import TfidfVectorizer

    from fione.engine import families
    from fione.engine.families import TextLinear
    from fione.engine.prep import Prep

    df = _posts()
    X = df.drop(columns=["topic"])
    y = pd.factorize(df["topic"])[0]
    view = Prep().fit(X).text(X)
    read = []
    transform = TfidfVectorizer.transform

    def counting(vectorizer, texts):
        read.append(len(texts))
        return transform(vectorizer, texts)

    monkeypatch.setattr(TfidfVectorizer, "transform", counting)

    def trial(spec, C):
        model = spec.fit(
            {"C": C}, view.iloc[:200], y[:200], view.iloc[200:], y[200:], search.Deadline(60)
        )
        return model, spec.predict(model, view.iloc[200:])

    spec = TextLinear("classification", 3)
    trial(spec, 1.0)
    first = list(read)
    assert first == [100]  # fitting the words gave the matrix of the training texts
    model, proba = trial(spec, 10.0)
    assert read == first  # the second trial read none of the texts again
    # the same texts in another order are other rows: they are read, not taken from the cache
    backwards = spec.predict(model, view.iloc[200:][::-1])
    np.testing.assert_allclose(backwards, proba[::-1])
    np.testing.assert_array_equal(proba, trial(TextLinear("classification", 3), 10.0)[1])
    assert pickle.loads(pickle.dumps(model)).read is None  # no cache in the model file
    assert pickle.loads(pickle.dumps(spec))._matrices is None
    np.testing.assert_array_equal(
        spec.predict(pickle.loads(pickle.dumps(model)), view), spec.predict(model, view)
    )
    spec.release()
    del read[:]
    np.testing.assert_array_equal(spec.predict(model, view.iloc[200:]), proba)
    np.testing.assert_array_equal(spec.predict(model, view.iloc[200:]), proba)
    assert read == [100, 100]  # released: read again, and not kept

    monkeypatch.setattr(families, "TEXT_MATRIX_ENTRIES", 0)  # no room: as without the cache
    bounded = TextLinear("classification", 3)
    trial(bounded, 1.0)
    del read[:]
    np.testing.assert_array_equal(trial(bounded, 10.0)[1], proba)
    assert read == [200, 100]


@pytest.mark.parametrize("family", ["TextLinear", "TextLinearChar"])
def test_text_linear_fits_on_the_matrices_that_fitting_the_words_gave(monkeypatch, family):
    from fione.engine import families
    from fione.engine.prep import Prep

    df = _posts()
    X = df.drop(columns=["topic"])
    X["reply"] = X["post"].to_numpy()[::-1]  # the same texts in other rows: the same words
    y = pd.factorize(df["topic"])[0]
    view = Prep().fit(X).text(X)
    assert sum(families.is_text_column(c) for c in view.columns) == 2

    def predicted():
        spec = families.FAMILIES[family]("classification", 3)
        model = spec.fit({"C": 1.0}, view, y, None, None, search.Deadline(60))
        return spec.predict(model, view)

    proba = predicted()
    tfidf = families._tfidf
    # without the matrices of the fit, every one is read from the fitted words
    monkeypatch.setattr(families, "_tfidf", lambda *a, **kw: (tfidf(*a, **kw)[0], None))
    np.testing.assert_array_equal(predicted(), proba)


def test_text_linear_lets_each_counted_matrix_go_once_converted(monkeypatch):
    from fione.engine import families
    from fione.engine.prep import Prep

    counted, alive = [], []
    tfidf, fit = families._tfidf, families.LogisticRegression.fit
    hstack = families.sparse.hstack

    def recorded(*args, **kwargs):
        vectorizer, matrix = tfidf(*args, **kwargs)
        counted.append(weakref.ref(matrix))
        return vectorizer, matrix

    def count():
        alive.append(sum(ref() is not None for ref in counted))

    def stacked(*args, **kwargs):
        count()
        return hstack(*args, **kwargs)

    def spy(self, *args, **kwargs):
        count()
        return fit(self, *args, **kwargs)

    monkeypatch.setattr(families, "_tfidf", recorded)
    monkeypatch.setattr(families.sparse, "hstack", stacked)
    monkeypatch.setattr(families.LogisticRegression, "fit", spy)
    df = _posts()
    X = df.drop(columns=["topic"])
    y = pd.factorize(df["topic"])[0]
    view = Prep().fit(X).text(X)
    spec = families.TextLinearChar("classification", 3)
    spec.fit({"C": 1.0}, view, y, None, None, search.Deadline(60))
    assert len(counted) == 2  # the words and the characters of the one column
    assert alive == [0, 0]  # when the input of the linear model is stacked, and when it is fitted


def test_a_search_lets_go_of_the_texts_it_has_read():
    model = _fit(_posts(), families=["TextLinear"], target="topic", max_models=2)
    (member, *_) = model.members
    assert member.spec._matrices.entries == 0 and not member.spec._matrices.kept


@pytest.mark.parametrize(
    ("late", "first", "runs"),
    [
        # about 385 s of search are left when the late families come; the character model's
        # first trial is expected to take 5 times TextLinear's, and its share is half
        (["TextLinearChar", "TextLinearPlain", "TextLinearWide"], 45.0, True),  # 225 s
        # 300 s is less than what is left, but not with the margin a fold gets
        (["TextLinearChar", "TextLinearPlain", "TextLinearWide"], 60.0, False),
        # 250 s: the other variants keep to their share, here half of what is left
        (["TextLinearPlain", "TextLinearWide"], 250.0, False),
    ],
)
def test_only_the_character_model_may_start_beyond_its_share_of_the_late_time(
    monkeypatch, late, first, runs
):
    run_family = automl_module.run_family

    def slow_words(name, *args, **kwargs):
        result = run_family(name, *args, **kwargs)
        if name == "TextLinear":
            result.log[0]["elapsed"] = first  # as if its first trial had taken this long
        return result

    monkeypatch.setattr(automl_module, "run_family", slow_words)
    model = _fit(_posts(), families=["TextLinear", *late], target="topic", max_runtime_secs=600)
    assert (late[0] in set(model.trials["family"])) is runs


def test_text_linear_words_keep_each_punctuation_mark_and_one_letter_words():
    from fione.engine.families import TextLinear, TextLinearChar

    texts = pd.Series(["I am, a fool; 2 cats - don't ($5)!"] * 2)
    (words,) = TextLinear("classification", 3)._vectorizers(texts)
    vocabulary = {w for w in words.vocabulary_ if " " not in w}  # the single tokens
    # Punctuation marks and symbols are words of their own, as are one-letter words and numbers.
    assert {"i", "a", "2", "5", ",", ";", "-", "(", ")", "$", "!", "'"} <= vocabulary
    assert {"am", "fool", "cats", "don"} <= vocabulary
    assert "t" in vocabulary  # an apostrophe splits a word: "don't" is "don", "'", "t"
    assert "i am" in words.vocabulary_ and "fool ;" in words.vocabulary_  # pairs span the marks
    chars = TextLinearChar("classification", 3)._vectorizers(texts)[1]
    assert chars.analyzer == "char_wb"  # the character n-grams read the text as it is


def test_text_linear_reads_japanese_by_its_characters():
    from fione.engine.families import TextLinear

    texts = pd.Series(["iPhone5の新機能は、人々を驚かせた。ｶﾀｶﾅの記事"] * 2)
    (words,) = TextLinear("classification", 3)._vectorizers(texts)
    vocabulary = {w for w in words.vocabulary_ if " " not in w}
    # Each kana or kanji is a word, and the word pairs are pairs of characters; a Latin word
    # beside them stays whole.
    assert {"iphone5", "の", "新", "機", "能", "人", "々", "ｶ", "記", "、", "。"} <= vocabulary
    assert "新 機" in words.vocabulary_ and "iphone5 の" in words.vocabulary_
    assert not any(len(w) > 1 and "の" in w and " " not in w for w in words.vocabulary_)


def test_text_without_kana_or_kanji_is_read_as_runs_of_word_characters_and_single_marks():
    import re

    from fione.engine.families import TEXT_TOKEN

    runs = r"(?u)\b\w+\b|[^\w\s]"
    texts = [
        "I am, a fool; 2 cats - don't ($5)!",
        "Ünïcödé naïve café_au_lait 3.14 x²",
        "Привет, мир",
    ]
    for text in texts:
        assert re.findall(TEXT_TOKEN, text) == re.findall(runs, text)


def test_text_linear_separates_texts_that_differ_only_in_punctuation():
    from fione.engine.families import TextLinear
    from fione.engine.prep import Prep

    texts = ["a b c d"] * 30 + ["a, b; c - d!"] * 30
    X = pd.DataFrame({"post": [t + " one two three four five" for t in texts]})
    y = np.array([0] * 30 + [1] * 30)
    view = Prep().fit(X).text(X)
    spec = TextLinear("classification", 2)
    model = spec.fit({"C": 10.0}, view, y, None, None, search.Deadline(60))
    assert (spec.predict(model, view).argmax(axis=1) == y).all()


def _words_and_noise_numbers(n: int, seed: int) -> tuple[pd.DataFrame, np.ndarray]:
    """A text whose first words tell the class, beside 60 numbers that tell nothing."""
    rng = np.random.default_rng(seed)
    words = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu".split()
    y = rng.integers(0, 2, n)
    texts = [
        " ".join(
            rng.choice(words[:6] if c else words[6:], 3).tolist() + rng.choice(words, 3).tolist()
        )
        for c in y
    ]
    numbers = {f"n{i}": rng.normal(size=n) for i in range(60)}
    return pd.DataFrame({"post": texts, **numbers}), y


def test_text_linear_weighs_many_dense_columns_as_one_block_beside_the_words(monkeypatch):
    from fione.engine import families
    from fione.engine.prep import Prep

    train, y = _words_and_noise_numbers(150, seed=1)
    test, y_test = _words_and_noise_numbers(600, seed=2)
    prep = Prep().fit(train)
    spec = families.TextLinear("classification", 2)

    def accuracy() -> tuple[float, float]:
        model = spec.fit({"C": 10.0}, prep.text(train), y, None, None, search.Deadline(60))
        hits = spec.predict(model, prep.text(test)).argmax(axis=1) == y_test
        return float(hits.mean()), model.scale

    balanced, scale = accuracy()
    assert scale == pytest.approx(1 / np.sqrt(60), rel=0.2)  # the number columns, a few more
    assert families.TextLinear.defaults["dense_pow"] == 1.0
    assert {"C": 4.0, "dense_pow": 0.0} in families.TextLinear.starts  # the old way is tried too
    assert balanced > 0.85
    monkeypatch.setattr(families.TextLinear, "dense_pow", 0.0)
    unscaled, scale = accuracy()
    assert scale == 1.0
    assert unscaled < balanced - 0.1


def test_text_linear_keeps_the_scale_of_its_dense_columns_for_prediction():
    from fione.engine import families
    from fione.engine.prep import Prep

    train, y = _words_and_noise_numbers(150, seed=1)
    prep = Prep().fit(train)
    spec = families.TextLinear("classification", 2)
    model = spec.fit({"C": 10.0}, prep.text(train), y, None, None, search.Deadline(60))
    restored = pickle.loads(pickle.dumps(model))
    view = prep.text(train)
    assert restored.scale == model.scale < 1.0
    assert np.allclose(spec.predict(restored, view), spec.predict(model, view))


def test_text_linear_reports_the_importance_of_its_dense_columns_in_standardised_units():
    from fione.engine import families
    from fione.engine.prep import Prep

    train, y = _words_and_noise_numbers(150, seed=1)
    prep = Prep().fit(train)
    spec = families.TextLinear("classification", 2)
    model = spec.fit({"C": 10.0}, prep.text(train), y, None, None, search.Deadline(60))
    assert model.scale < 1.0
    weight = np.abs(np.atleast_2d(model.model.coef_)).sum(axis=0)
    width = len(model.dense)
    expected = weight[:width].sum() * model.scale + weight[width:].sum()
    assert spec.importance(model).sum() == pytest.approx(expected)


def test_a_text_model_saved_without_a_scale_reads_its_dense_columns_as_they_are():
    from fione.engine import families
    from fione.engine.prep import Prep

    train, y = _words_and_noise_numbers(150, seed=1)
    prep = Prep().fit(train)
    view = prep.text(train)
    spec = families.TextLinear("classification", 2)
    model = spec.fit({"C": 10.0}, view, y, None, None, search.Deadline(60))
    assert model.scale < 1.0
    model.__dict__.pop("scale")  # as a model pickled before the scale existed
    assert model.scale == 1.0
    dense = model.matrix(view)[:, : len(model.dense)].toarray()
    assert np.allclose(dense, view[model.dense].to_numpy(float))


def test_text_linear_fits_with_few_blas_threads(monkeypatch, engine_threads):
    from contextlib import contextmanager

    from fione.engine import families
    from fione.engine.prep import Prep

    limits = []
    fits = []
    real = families.threadpool_limits

    @contextmanager
    def record(**kwargs):
        limits.append(kwargs)
        with real(**kwargs):
            yield

    fit = families.LogisticRegression.fit

    def spy(self, *args, **kwargs):
        fits.append(len(limits))  # the limit is already in force when the solver starts
        return fit(self, *args, **kwargs)

    monkeypatch.setattr(families, "threadpool_limits", record)
    monkeypatch.setattr(families.LogisticRegression, "fit", spy)
    df = _posts()
    X = df.drop(columns=["topic"])
    y = pd.factorize(df["topic"])[0]
    view = Prep().fit(X).text(X)
    families.TextLinear("classification", 3).fit(
        {"C": 1.0}, view.iloc[:200], y[:200], view.iloc[200:], y[200:], search.Deadline(60)
    )
    assert fits == [1]
    assert limits == [{"limits": families.SMALL_DATA_THREADS, "user_api": "blas"}]


def test_text_linear_predicts_texts_it_has_never_seen():
    df = _posts(300, seed=3)
    train, new = df.iloc[:200], df.iloc[200:]
    model = _fit(
        train,
        families=["TextLinear"],
        target="topic",
        max_runtime_secs=30,
        feature_engineering=False,
    )
    pred = model.predict(new.drop(columns=["topic"]))
    assert (pred.to_numpy() == new["topic"].to_numpy()).mean() > 0.9


def test_a_fit_without_high_cardinality_strings_does_not_depend_on_their_unseen_share(
    monkeypatch,
):
    class NoUnseenShare(automl_module.Prep):
        def fit(self, X, groups=(), y=None, trend=None, deadline=None):
            super().fit(X, groups, y, trend, deadline)
            self.__dict__.pop("_unseen", None)  # as a Prep pickled without the field
            return self

    df = _mixed(1_000).drop(columns=["ids"])

    def run():
        board = _fit(
            df, families=["LightGBM", "ExtraTrees"], target="label", max_models=2, seed=3
        ).leaderboard
        return board[["model", "weight"]].reset_index(drop=True)

    expected = run()
    monkeypatch.setattr(automl_module, "Prep", NoUnseenShare)
    pd.testing.assert_frame_equal(run(), expected)


# --- group folds ----------------------------------------------------------------


def _grouped(n_groups=30, per_group=10, seed=0):
    df = _binary(n_groups * per_group, seed)
    df["user"] = np.repeat([f"u{i}" for i in range(n_groups)], per_group)
    return df


def test_a_group_column_keeps_each_group_in_one_fold():
    df = _grouped()
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=3,
        cv_group_column="user",
        feature_engineering=False,
        keep_cv_fold_assignment=True,
    )
    folds_of = pd.Series(model.fold_assignment).groupby(df["user"].to_numpy()).nunique()
    assert (folds_of == 1).all()


def test_the_group_column_is_not_a_feature_when_ignored():
    df = _grouped()
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        cv_group_column="user",
        ignored_columns=["user"],
        feature_engineering=False,
    )
    assert "user" not in model.columns


def test_unknown_group_column_is_rejected():
    with pytest.raises(ConfigError, match="cv_group_column 'nope'"):
        _fit(_binary(100), target="y", cv_group_column="nope")


def test_a_single_group_is_rejected():
    df = _binary(100)
    df["user"] = "same"
    with pytest.raises(ConfigError, match="at least 2 groups"):
        _fit(df, target="y", cv_group_column="user")


def test_fewer_groups_than_folds_reduce_the_folds_with_a_notice():
    df = _grouped(n_groups=3)
    events = []
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=5,
        cv_group_column="user",
        feature_engineering=False,
    )
    notices = [e.data for e in events if e.type == "notice"]
    assert any(n.get("nfolds_reduced_to") == 3 for n in notices)


def test_missing_group_values_form_one_group():
    df = _grouped()
    df.loc[df.index[:20], "user"] = None
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=3,
        cv_group_column="user",
        feature_engineering=False,
        keep_cv_fold_assignment=True,
    )
    assert len(set(model.fold_assignment[:20])) == 1


def test_a_class_living_in_one_group_is_refused_for_group_folds():
    df = _grouped()
    df["y"] = (df["user"] == "u0").astype(int)
    with pytest.raises(ConfigError, match="occurs in too few groups"):
        _fit(df, families=["LightGBM"], target="y", max_models=1, cv_group_column="user")


# --- repeated folds -------------------------------------------------------------


def _started(events):
    return next(e.data for e in events if e.type == "started")


def _trend(n=800, seed=0):
    """A target that grows with the day: shuffled folds interpolate it, later days cannot."""
    rng = np.random.default_rng(seed)
    day = np.arange(n) // 4
    df = pd.DataFrame({"x": rng.normal(size=n), "day": day})
    df["y"] = day * 1.0 + df["x"] * 0.1 + rng.normal(scale=0.1, size=n)
    return df.sample(frac=1, random_state=seed).reset_index(drop=True)  # not in order of day


def _ensemble_score(model):
    board = model.leaderboard
    return float(board.loc[board["family"] == "Ensemble", "cv_score"].iloc[0])


def test_a_time_column_validates_on_later_rows_and_is_stricter_than_shuffled_folds():
    df = _trend()
    options = dict(target="y", task="regression", families=["LightGBM"], max_models=1)
    shuffled = _fit(df, feature_engineering=False, **options)
    events = []
    ordered = _fit(
        df,
        events,
        time_column="day",
        keep_cv_predictions=True,
        keep_cv_fold_assignment=True,
        **options,
    )
    assert _ensemble_score(ordered) > 3 * _ensemble_score(shuffled)  # later days were never seen
    notice = next(e for e in events if e.data.get("kind") == "time_validation")
    assert notice.data["folds"] == 5
    # the first part of the days is only learned from: no prediction, no fold
    first = (df["day"] <= 33).to_numpy()  # 800 rows in 6 parts: days 0 to 33
    assert (ordered.fold_assignment[first] == -1).all()
    assert (ordered.fold_assignment[~first] >= 0).all()
    assert np.isnan(ordered.cv_predictions[first]).all()
    assert np.isfinite(ordered.cv_predictions[~first]).all()
    assert ordered.cv_predictions.shape == (len(df),)
    assert ordered.predict(df).shape == (len(df),)  # a model is still fitted on every row


def _daily(days):
    rng = np.random.default_rng(0)
    df = pd.DataFrame({"x": rng.normal(size=days)})
    df["day"] = pd.Timestamp("2020-01-01") + pd.to_timedelta(np.arange(days), unit="D")
    df["y"] = df["x"] + np.sin(np.arange(days) / 58) + rng.normal(scale=0.1, size=days)
    return df


def _time_notices(df, **config):
    events = []
    options = dict(target="y", task="regression", families=["LightGBM"], max_models=1)
    _fit(df, events, time_column="day", **options, **config)
    kinds = ("time_validation", "time_short_history")
    return {k: [e for e in events if e.data.get("kind") == k] for k in kinds}


def test_the_time_validation_notice_gives_the_rows_and_days_of_each_part():
    (notice,) = _time_notices(_daily(1095))["time_validation"]
    assert notice.data["part_rows"] == [183, 182, 183, 182, 183, 182]
    assert notice.data["part_days"][0] == 183
    message = notice.data["message"]
    assert "183 rows" in message and "182 to 183 rows" in message and "6 months" in message
    numbered = _daily(600).assign(day=np.arange(600))  # not a date: rows only
    (notice,) = _time_notices(numbered)["time_validation"]
    assert notice.data["part_days"] is None
    assert notice.data["part_rows"] == [100] * 6
    assert "days" not in notice.data["message"] and "months" not in notice.data["message"]


def test_a_text_time_column_is_read_as_dates():
    df = _daily(1095).assign(day=lambda d: d["day"].dt.strftime("%Y-%m-%d"))
    notices = _time_notices(df)
    assert notices["time_validation"][0].data["part_days"][0] == 183
    assert notices["time_short_history"]


def test_a_text_time_column_reads_a_two_digit_year_as_a_year_of_the_past(monkeypatch):
    monkeypatch.setattr(frames, "_now", lambda: pd.Timestamp("2026-06-15"))
    df = pd.DataFrame({"when": ["2/20/15", "5/1/68", "3/3/71", "1/1/00"]})
    assert automl_module._order_codes(df, "when").tolist() == [3, 0, 1, 2]


def test_a_first_part_of_less_than_a_year_of_a_long_series_warns_of_a_pessimistic_start():
    (warning,) = _time_notices(_daily(1095))["time_short_history"]  # 6 parts of half a year
    assert warning.data["first_part_days"] == 183
    assert warning.data["days"] == 1095
    assert warning.data["folds"] == 5
    assert "nfolds" in warning.data["message"]


def test_the_short_history_warning_is_quiet_when_it_does_not_apply():
    assert not _time_notices(_daily(365))["time_short_history"]  # no year to learn from at all
    numbered = _daily(1095).assign(day=np.arange(1095))
    assert not _time_notices(numbered)["time_short_history"]  # not a date
    # with 2 folds the first part is a third of the rows and nothing smaller than nfolds exists
    assert not _time_notices(_daily(1000), nfolds=2)["time_short_history"]
    assert not _time_notices(_daily(1461), nfolds=2)["time_short_history"]


def test_the_short_history_warning_has_its_thresholds_at_two_years_and_one_year():
    # the dates must span more than 730 days
    assert not _time_notices(_daily(730))["time_short_history"]
    assert _time_notices(_daily(731))["time_short_history"]
    # the first part (of 4, with 3 folds) must span less than 365 days
    assert not _time_notices(_daily(1460), nfolds=3)["time_short_history"]  # 365 days
    (warning,) = _time_notices(_daily(1456), nfolds=3)["time_short_history"]  # 364 days
    assert warning.data["first_part_days"] == 364


def test_the_time_parts_of_groups_are_told_by_the_folds_that_come_out():
    df = _daily(1100).assign(g=lambda d: np.arange(len(d)) // 55)  # 20 groups, 55 days each
    notices = _time_notices(df, cv_group_column="g")
    (parts,) = notices["time_validation"]
    assert parts.data["folds"] == 5 and parts.data["part_rows"][0] == 220
    assert "nan" not in parts.data["message"].lower() and "NaT" not in parts.data["message"]
    (warning,) = notices["time_short_history"]
    assert warning.data["folds"] == 5
    # three groups of 300 days: 2 folds come out of nfolds=5, and no smaller nfolds exists
    df = _daily(900).assign(g=lambda d: np.arange(len(d)) // 300)
    notices = _time_notices(df, cv_group_column="g")
    assert notices["time_validation"][0].data["folds"] == 2
    assert not notices["time_short_history"]


def test_a_date_column_without_a_time_column_is_pointed_out_once_and_not_with_one():
    df = _trend(400)
    df["when"] = (pd.Timestamp("2021-01-01") + pd.to_timedelta(df["day"], unit="D")).dt.strftime(
        "%Y-%m-%d"
    )
    options = dict(target="y", task="regression", families=["Linear"], max_models=1)
    events = []
    _fit(df, events, feature_engineering=False, **options)
    (hint,) = [e for e in events if e.data.get("kind") == "time_hint"]
    assert hint.data["columns"] == ["when"]
    assert "time_column" in hint.data["message"]
    events = []
    _fit(df, events, time_column="when", **options)
    assert not [e for e in events if e.data.get("kind") == "time_hint"]
    events = []  # a group column does not stand in for the order: the hint stays
    _fit(df.assign(user=df["day"] % 40), events, cv_group_column="user", **options)
    assert len([e for e in events if e.data.get("kind") == "time_hint"]) == 1
    events = []  # the dates as the group column: the validation holds out whole dates already
    _fit(df.assign(when=df["when"].str[:7]), events, cv_group_column="when", **options)
    assert not [e for e in events if e.data.get("kind") == "time_hint"]


def _walk(n=400, seed=0):
    """A target that drifts down the rows: the row before it is nearly the same."""
    rng = np.random.default_rng(seed)
    x = rng.normal(size=n)
    y = np.cumsum(rng.normal(size=n))  # a random walk: neither sorted nor independent
    return pd.DataFrame({"x": x, "y": y})


def _ordered_hints(df, **config):
    events = []
    options = dict(target="y", task="regression", families=["LightGBM"], max_models=1)
    _fit(df, events, feature_engineering=False, **options, **config)
    return [e for e in events if e.data.get("kind") == "ordered_target"]


def test_a_target_that_follows_the_row_order_is_pointed_out_unless_the_order_is_given():
    (hint,) = _ordered_hints(_walk())
    assert hint.data["correlation"] > 0.8
    assert "time_column" in hint.data["message"]
    assert "cv_group_column" in hint.data["message"]
    assert not _ordered_hints(_walk().assign(when=np.arange(400)), time_column="when")


def test_a_target_of_independent_rows_is_not_pointed_out_and_a_trend_in_row_order_is():
    rng = np.random.default_rng(1)
    independent = pd.DataFrame({"x": rng.normal(size=400), "y": rng.normal(size=400)})
    assert not _ordered_hints(independent)
    trend = _trend(800).sort_values("day", kind="stable").reset_index(drop=True).drop(columns="day")
    assert _ordered_hints(trend)  # in the order of its days, a trend is alike beside it


def test_the_ordered_target_notice_waits_for_the_other_hints_and_for_a_group_column():
    walk = _walk(800)
    walk["group"] = np.arange(800) // 20
    assert not _ordered_hints(walk, cv_group_column="group")
    days = pd.Series(pd.Timestamp("2021-01-01") + pd.to_timedelta(np.arange(800), unit="D"))
    walk["when"] = days.dt.strftime("%Y-%m-%d")
    assert not _ordered_hints(walk.drop(columns="group"))  # the date column has its own notice


def _sorted_hints(df, **config):
    events = []
    options = dict(target="y", task="regression", families=["Linear"], max_models=1)
    _fit(df, events, feature_engineering=False, **options, **config)
    return [e for e in events if e.data.get("kind") == "sorted_column"]


def _panel(n=1_200, seed=0):
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        {"x": rng.normal(size=n), "day": np.arange(n) // 30, "y": rng.normal(size=n)}
    )


def test_a_whole_number_column_the_rows_are_sorted_by_is_pointed_out():
    (hint,) = _sorted_hints(_panel())
    assert hint.data["columns"] == ["day"]
    assert "time_column" in hint.data["message"]
    assert "cv_group_column" in hint.data["message"]
    assert not _sorted_hints(_panel(), time_column="day")


def test_a_column_that_is_not_sorted_or_has_few_or_unique_values_is_not_pointed_out():
    df = _panel()
    assert not _sorted_hints(df.assign(day=df["day"].sample(frac=1, random_state=0).to_numpy()))
    assert not _sorted_hints(df.assign(day=np.arange(len(df)) // 100))  # 12 values
    assert not _sorted_hints(df.assign(day=np.arange(len(df))))  # every row on its own
    assert not _sorted_hints(df.assign(day=df["day"].astype(float)))
    dated = df.assign(when=(pd.Timestamp("2021-01-01") + pd.to_timedelta(df["day"], unit="D")))
    assert not _sorted_hints(dated.assign(when=dated["when"].dt.strftime("%Y-%m-%d")))


def _history_hints(df, **config):
    events = []
    options = dict(target="y", task="regression", families=["Linear"], max_models=1)
    _fit(df, events, feature_engineering=False, **options, **config)
    return [e for e in events if e.data.get("kind") == "missing_history"]


def _things_over_time(n_things=60, months=30, rho=0.95, seed=0):
    """Things (a county, a store) each seen once a month: a level of its own and a drift."""
    rng = np.random.default_rng(seed)
    drift = np.zeros((n_things, months))
    for month in range(1, months):
        drift[:, month] = rho * drift[:, month - 1] + rng.normal(size=n_things)
    level = rng.normal(0, 5, size=(n_things, 1))
    seasonal = 3 * np.sin(2 * np.pi * np.arange(months) / 12)  # the same for every thing
    months_of = pd.date_range("2020-01-01", periods=months, freq="MS")
    return pd.DataFrame(
        {
            "county": np.repeat(np.arange(n_things), months),
            "first_day": np.tile(months_of.strftime("%Y-%m-%d"), n_things),
            "month": np.tile(np.arange(months), n_things),
            "x": rng.normal(size=n_things * months),
            "y": (level + drift + seasonal).ravel(),
        }
    )


def test_things_followed_over_time_with_no_earlier_values_are_pointed_out():
    df = _things_over_time()
    (hint,) = _history_hints(df.drop(columns="month"))
    assert hint.data["columns"] == ["county"]
    assert hint.data["correlation"] > 0.7
    assert "Add values from earlier times" in hint.data["message"]
    (hint,) = _history_hints(df.drop(columns="first_day"), time_column="month")  # a given order
    assert hint.data["columns"] == ["county"]
    # the order of the rows does not matter, and a column that is the same for a thing does not help
    shuffled = df.drop(columns="month").sample(frac=1, random_state=0)
    assert len(_history_hints(shuffled.assign(size=shuffled["county"] % 7 * 100.0))) == 1
    assert not _history_hints(df.drop(columns=["first_day", "month"]))  # no order to follow


def test_a_column_of_earlier_values_or_a_target_that_does_not_follow_gets_no_such_notice():
    df = _things_over_time().drop(columns="month")
    ordered = df.sort_values(["county", "first_day"])
    last = ordered.groupby("county")["y"].shift(1)
    assert not _history_hints(ordered.assign(y_lag1=last).sample(frac=1, random_state=0))
    mean = ordered.groupby("county")["y"].transform(lambda v: v.shift(1).rolling(3).mean())
    assert not _history_hints(ordered.assign(y_mean3=mean))
    rng = np.random.default_rng(0)
    assert not _history_hints(_things_over_time(rho=0.0))  # a level of its own and noise
    # sales of 50 zip codes on dates: a category with a date, not a thing followed over time
    houses = pd.DataFrame(
        {
            "zip": rng.integers(0, 50, 1_500),
            "sold": (
                pd.Timestamp("2020-01-01") + pd.to_timedelta(rng.integers(0, 900, 1_500), "D")
            ),
            "x": rng.normal(size=1_500),
        }
    )
    houses["y"] = houses["zip"] * 1.0 + rng.normal(size=1_500)
    assert not _history_hints(houses.assign(sold=houses["sold"].dt.strftime("%Y-%m-%d")))
    # a store type seen on every date: few values
    typed = _things_over_time().drop(columns="month").assign(kind=lambda d: d["county"] % 4)
    assert not _history_hints(typed.drop(columns="county"))


def _index_hints(df, **config):
    events = []
    _fit(
        df,
        events,
        target="y",
        task="regression",
        families=["Linear"],
        max_models=1,
        feature_engineering=False,
        **config,
    )
    return [e for e in events if e.data.get("kind") == "time_index"]


def test_a_day_counter_named_like_a_time_is_pointed_out():
    df = _panel().rename(columns={"day": "date_id"}).assign(date_id=np.arange(1_200))
    (hint,) = _index_hints(df)
    assert hint.data["columns"] == ["date_id"]
    assert "time_column" in hint.data["message"]
    assert not _index_hints(df, time_column="date_id")


def test_a_day_counter_with_a_few_missing_days_is_pointed_out():
    days = np.delete(np.arange(1_250), [10, 400, 800, 1_000, 1_100])[:1_200]
    (hint,) = _index_hints(_panel().assign(date_id=days).drop(columns="day"))
    assert hint.data["columns"] == ["date_id"]


def test_a_day_of_each_row_named_like_a_time_is_pointed_out_sorted_or_shuffled():
    for name in ("date_id", "DayIdx"):
        df = _panel(2_000).assign(day=np.arange(2_000) // 50).rename(columns={"day": name})
        shuffled = df.sample(frac=1, random_state=0).reset_index(drop=True)
        for frame in (df, shuffled):
            hints = _index_hints(frame) or _sorted_hints(frame)
            assert [h.data["columns"] for h in hints] == [[name]]
        (hint,) = _index_hints(shuffled)
        assert "may be the day or period of each row" in hint.data["message"]
        assert "If the rows are ordered in time" in hint.data["message"]
        assert not _index_hints(shuffled, time_column=name)


def test_a_time_named_column_with_gaps_or_few_values_is_not_pointed_out_as_a_day_of_each_row():
    df = _panel(2_000).assign(date_id=np.arange(2_000) // 50 * 5)  # every fifth number
    assert not _index_hints(df.drop(columns="day"))
    assert not _index_hints(
        _panel(2_000).assign(date_id=np.arange(2_000) // 200).drop(columns="day")
    )


def test_a_day_of_each_row_with_missing_values_is_not_pointed_out():
    df = _panel(2_000).assign(date_id=pd.array(np.arange(2_000) // 50, dtype="Int64"))
    df.loc[::100, "date_id"] = pd.NA
    shuffled = df.drop(columns="day").sample(frac=1, random_state=0).reset_index(drop=True)
    assert not _index_hints(shuffled)


def test_a_year_an_age_or_a_calendar_day_that_repeats_over_rows_is_not_pointed_out():
    for name in ("year_built", "age_in_days", "Year", "day", "days_since_signup"):
        df = _panel(2_000).assign(day=np.arange(2_000) // 50).rename(columns={"day": name})
        shuffled = df.sample(frac=1, random_state=0).reset_index(drop=True)
        assert not _index_hints(shuffled)  # the sorted notice does not stand in for it


def test_a_row_number_a_float_or_a_duration_is_not_pointed_out():
    df = _panel().assign(day=np.arange(1_200))
    for name in ("id", "index", "row_id", "Id"):
        assert not _index_hints(df.rename(columns={"day": name}))
    assert not _index_hints(df.assign(day=df["day"].astype(float)))
    rng = np.random.default_rng(1)
    for rows in (30, 2_000):  # a duration: a different whole number on each row, spread wide
        spread = rng.choice(np.arange(10 * rows), rows, replace=False)
        for name in ("response_time", "date_id"):
            assert not _index_hints(
                _panel(rows).rename(columns={"day": name}).assign(**{name: spread})
            )


def test_a_short_table_is_not_checked_for_an_ordered_target():
    assert not _ordered_hints(_walk(100))


def test_dates_written_as_whole_numbers_are_pointed_out_too():
    df = _trend(400)
    df["hour"] = (
        (pd.Timestamp("2014-10-21") + pd.to_timedelta(df["day"] * 6, unit="h"))
        .dt.strftime("%y%m%d%H")
        .astype("int64")
    )
    options = dict(target="y", task="regression", families=["LightGBM"], max_models=1, cv_repeats=1)
    events = []
    _fit(df, events, feature_engineering=False, **options)
    (hint,) = [e for e in events if e.data.get("kind") == "time_hint"]
    assert hint.data["columns"] == ["hour"]
    events = []
    model = _fit(df, events, time_column="hour", **options)
    assert not [e for e in events if e.data.get("kind") == "time_hint"]
    assert model.prep.integer_dates == {"hour": "%y%m%d%H"}  # also a feature, with its parts
    predicted = model.predict(df)
    assert predicted.notna().all() and np.corrcoef(predicted, df["y"])[0, 1] > 0.9


def test_unix_seconds_in_a_column_are_pointed_out_as_dates_and_a_plain_number_is_not():
    df = _trend(400)
    df["timestamp"] = 1_600_000_000 + df["day"] * 60
    options = dict(target="y", task="regression", families=["LightGBM"], max_models=1)
    events = []
    _fit(df, events, feature_engineering=False, **options)
    (hint,) = [e for e in events if e.data.get("kind") == "time_hint"]
    assert hint.data["columns"] == ["timestamp"]
    events = []
    _fit(
        df.assign(timestamp=df["day"] * 60 + 100_000_000),
        events,
        feature_engineering=False,
        **options,
    )
    assert not [e for e in events if e.data.get("kind") == "time_hint"]


def test_the_time_column_may_be_ignored_as_a_feature_and_may_hold_dates():
    df = _trend(400)
    df["when"] = (pd.Timestamp("2021-01-01") + pd.to_timedelta(df["day"], unit="D")).dt.strftime(
        "%Y-%m-%d"
    )
    model = _fit(
        df,
        target="y",
        task="regression",
        families=["LightGBM"],
        max_models=1,
        time_column="when",
        ignored_columns=["when", "day"],
        keep_cv_fold_assignment=True,
    )
    assert "when" not in model.columns and (model.fold_assignment >= 0).sum() > 0


def test_a_time_window_validates_on_the_last_windows_of_days_of_a_date_column():
    df = _trend(400)
    df["when"] = pd.Timestamp("2021-01-01") + pd.to_timedelta(df["day"], unit="D")
    model = _fit(
        df,
        target="y",
        task="regression",
        families=["LightGBM"],
        max_models=1,
        nfolds=3,
        time_column="when",
        time_window=10,
        ignored_columns=["when"],
        keep_cv_fold_assignment=True,
    )
    fold = model.fold_assignment
    days = df["day"].to_numpy()
    assert set(days[fold >= 0]) == set(range(70, 100))  # the last 3 windows of 10 days
    for j, first in enumerate((70, 80, 90)):
        assert set(days[fold == j]) == set(range(first, first + 10))


def test_a_time_window_that_leaves_too_few_earlier_rows_is_refused():
    df = _trend(100)
    with pytest.raises(ConfigError, match="leave fewer earlier rows"):
        _fit(
            df,
            target="y",
            task="regression",
            families=["LightGBM"],
            max_models=1,
            nfolds=4,
            time_column="day",
            time_window=25,
        )


def test_a_time_window_counts_whole_number_dates_in_days():
    df = _trend(400)
    df["when"] = (
        (pd.Timestamp("2021-01-01") + pd.to_timedelta(df["day"], unit="D"))
        .dt.strftime("%Y%m%d")
        .astype("int64")
    )  # 20210101 ...: the month changes jump the number
    model = _fit(
        df,
        target="y",
        task="regression",
        families=["LightGBM"],
        max_models=1,
        nfolds=3,
        time_column="when",
        time_window=10,
        ignored_columns=["when"],
        keep_cv_fold_assignment=True,
    )
    assert set(df["day"].to_numpy()[model.fold_assignment >= 0]) == set(range(70, 100))


def test_time_numbers_read_dates_of_a_time_zone_and_of_text_as_days():
    stamps = [pd.Timestamp("2021-01-01 12:00"), pd.Timestamp("2021-01-03 00:00")]
    days = automl_module._time_numbers(pd.Series(stamps).dt.tz_localize("Asia/Tokyo"), "t")
    assert np.allclose(days - days[0], [0, 1.5])
    text = automl_module._time_values(pd.DataFrame({"t": ["2021-01-01", "2021-01-11"]}), "t")
    assert np.allclose(np.diff(automl_module._time_numbers(text, "t")), [10])
    days = pd.date_range("2015-01-01", periods=1000).strftime("%Y%m%d").astype("int64")
    dates = pd.Series(np.tile(days, 30))
    dates.iloc[-1] = 20991399  # one value is no date, outside the sample the format is read from
    with pytest.raises(ConfigError, match="1 of its values are not dates"):
        automl_module._time_numbers(dates, "when")


def test_a_time_window_of_groups_gives_no_lopsided_parts_notice_and_a_window_may_hold_one_class():
    rng = np.random.default_rng(0)
    n = 600
    df = pd.DataFrame(
        {"day": np.arange(n) // 4, "user": np.arange(n) // 2, "x": rng.normal(size=n)}
    )
    df["y"] = (df["x"] > 0).astype(int)
    df.loc[df["day"] >= 148, "y"] = 1  # the last window holds one class
    events = []
    model = _fit(
        df,
        events,
        target="y",
        task="classification",
        families=["LightGBM"],
        max_models=1,
        nfolds=2,
        time_column="day",
        time_window=2,
        cv_group_column="user",
        ignored_columns=["day", "user"],
    )
    kinds = {e.data.get("kind") for e in events if e.type == "notice"}
    assert "time_groups_one_part" not in kinds and "time_validation" in kinds
    assert np.isfinite(model.leaderboard["cv_score"].iloc[0])


def test_a_time_column_that_cannot_order_the_rows_is_refused():
    df = _trend(200)
    options = dict(target="y", task="regression", families=["LightGBM"], max_models=1)
    with pytest.raises(ConfigError, match="not in the data"):
        _fit(df, time_column="nope", **options)
    with pytest.raises(ConfigError, match="missing values"):
        _fit(df.assign(day=df["day"].mask(df.index == 3)), time_column="day", **options)
    with pytest.raises(ConfigError, match="numbers or dates"):
        _fit(df.assign(day="soon"), time_column="day", **options)


def test_the_refit_of_time_ordered_folds_takes_its_rounds_from_the_last_fold():
    """The folds that look ahead train on 1/6 to 5/6 of the rows: the last has the most rows, so
    its rounds are nearest to those of a fit on all of them; the others are not averaged in."""
    from types import SimpleNamespace

    from fione.engine.search import Clock

    asked = []
    spec = SimpleNamespace(
        view="v",
        seed=0,
        rounds=lambda model: model,
        fit_full=lambda params, X, y, clock, rounds, weight: asked.append(rounds) or "full",
    )
    result = SimpleNamespace(
        spec=spec, models=[10, 20, 30, 40, 100], best_secs=1.0, best_params={}, repeats=1
    )
    prep = SimpleNamespace(v=lambda X: X)
    clock = Clock(Deadline(60), lambda: False)
    for ahead, rounds in ((False, 44), (True, 110)):  # the mean of all, or the last, times 1.1
        model, problem = automl_module._refit(
            result, None, None, prep, {}, clock, None, ahead=ahead
        )
        assert (model, problem) == ("full", None) and asked[-1] == rounds


def test_fold_std_leaves_out_a_fold_where_the_metric_is_undefined():
    from fione.engine import metrics

    y = np.array([0, 1, 0, 1, 0, 0])
    one = np.array([0.2, 0.8, 0.3, 0.7, 0.1, 0.4])
    p = np.column_stack([1 - one, one])
    folds = [
        (np.array([4, 5]), np.array([0, 1])),
        (np.array([0, 1]), np.array([2, 3])),
        (np.array([0, 1]), np.array([4, 5])),
    ]
    assert np.isfinite(metrics.fold_std("auc", y, p, folds))  # the last part has one class
    assert np.isnan(metrics.fold_std("auc", y, p, folds[2:]))


def test_the_network_is_refit_on_every_row_with_a_time_column(monkeypatch):
    sizes = []
    fit_full = DeepLearning.fit_full

    def spy(self, params, X, *args, **kwargs):
        model = fit_full(self, params, X, *args, **kwargs)
        sizes.append(len(X))
        return model

    monkeypatch.setattr(DeepLearning, "fit_full", spy)
    model = _fit(
        _trend(600),
        target="y",
        task="regression",
        families=["DeepLearning"],
        max_models=1,
        time_column="day",
    )
    member = next(m for m in model.members if m.spec.name == "DeepLearning")
    assert sizes and set(sizes) == {600}  # no fold model has read the latest rows
    assert len(member.models) == len(sizes)  # the refits, with other seeds, and no fold model


def test_the_last_time_ordered_network_stands_in_alone_without_its_refit(monkeypatch):
    def out_of_time(self, *args, **kwargs):
        raise DeadlineExceeded

    monkeypatch.setattr(DeepLearning, "fit_full", out_of_time)
    events = []
    model = _fit(
        _trend(600),
        events,
        target="y",
        task="regression",
        families=["DeepLearning"],
        max_models=1,
        time_column="day",
    )
    member = next(m for m in model.members if m.spec.name == "DeepLearning")
    assert len(member.models) == 1  # not five models, four of them learned from older rows only
    assert any("the final refit did not fit" in e.data.get("message", "") for e in events)


def test_a_group_column_and_a_time_column_validate_forward_without_splitting_a_group():
    rng = np.random.default_rng(0)
    users = np.repeat(np.arange(60), 8)
    start = np.repeat(rng.integers(0, 100, 60), 8)
    df = pd.DataFrame({"user": [f"u{u}" for u in users], "when": start + np.tile(np.arange(8), 60)})
    df["x"] = rng.normal(size=len(df))
    df["y"] = df["x"] + np.repeat(rng.normal(size=60), 8)
    model = _fit(
        df,
        target="y",
        task="regression",
        families=["LightGBM"],
        max_models=1,
        nfolds=3,
        cv_group_column="user",
        time_column="when",
        keep_cv_fold_assignment=True,
    )
    assert len(model.leaderboard) >= 1
    fold = model.fold_assignment
    assert (fold < 0).any() and (fold >= 0).any()  # the first part is only learned from
    for rows in pd.Series(np.arange(len(df))).groupby(users):
        assert len(set(fold[rows[1].to_numpy()])) == 1  # a user is in one part


def _stacked(present):
    """One row per user and origin (the time value) the user is present at."""
    rng = np.random.default_rng(0)
    users = [
        (u, origin) for u, origins in enumerate(present) for origin in origins for _ in range(4)
    ]
    df = pd.DataFrame(users, columns=["u", "origin"])
    df["user"] = "u" + df["u"].astype(str)
    df["x"] = rng.normal(size=len(df))
    df["y"] = df["x"] + rng.normal(scale=0.3, size=len(df))
    return df.drop(columns="u")


def test_users_present_at_every_origin_of_a_stacked_table_are_refused_naming_the_group_column():
    df = _stacked([(0, 1, 2)] * 60)  # every user ends at the last origin: one time to order by
    with pytest.raises(ConfigError, match="groups of 'user' end at too few different values"):
        _fit(df, target="y", task="regression", cv_group_column="user", time_column="origin")


def test_groups_that_mostly_end_together_run_and_say_that_one_part_holds_most_rows():
    df = _stacked([(0, 1, 2)] * 30 + [(0,)] * 15 + [(0, 1)] * 15)
    events = []
    model = _fit(
        df,
        events,
        target="y",
        task="regression",
        families=["LightGBM"],
        max_models=1,
        nfolds=4,
        cv_group_column="user",
        time_column="origin",
    )
    assert len(model.leaderboard) >= 1
    (notice,) = [e for e in events if e.data.get("kind") == "time_groups_one_part"]
    assert notice.data["part_rows"] == [180, 360]  # a part of 180 rows, a part of 360
    assert "group column alone" in notice.data["message"]


def test_a_time_ordered_group_validation_with_fewer_groups_than_parts_has_fewer_folds():
    df = _binary(120)
    df["user"] = np.repeat(["a", "b", "c"], 40)
    df["when"] = np.repeat([0, 100, 200], 40) + np.tile(np.arange(40), 3)
    events = []
    _fit(
        df,
        events,
        target="y",
        families=["LightGBM"],
        max_models=1,
        nfolds=5,
        cv_group_column="user",
        time_column="when",
    )
    (notice,) = [e for e in events if e.data.get("kind") == "time_validation"]
    assert notice.data["folds"] == 2  # three groups: one learned from, two predicted
    assert not [e for e in events if "nfolds_reduced_to" in e.data]
    assert not [e for e in events if e.data.get("kind") == "time_groups_one_part"]


def test_few_rows_repeat_the_folds_and_the_ensemble_sees_every_repeat(monkeypatch):
    seen = {}
    real = automl_module.caruana

    def spy(oof, y, task, *args, **kwargs):
        seen["rows"] = {len(p) for p in oof.values()}
        seen["y"] = len(y)
        return real(oof, y, task, *args, **kwargs)

    monkeypatch.setattr(automl_module, "caruana", spy)
    df = _binary(300)
    events = []
    model = _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=3,
        feature_engineering=False,
        keep_cv_predictions=True,
        keep_cv_models=True,
        keep_cv_fold_assignment=True,
    )
    assert _started(events)["cv_repeats"] == 3
    assert seen == {"rows": {900}, "y": 900}
    # what is reported comes from the first repeat alone
    assert model.cv_predictions.shape == (300, 2)
    assert sorted(set(model.fold_assignment)) == [0, 1, 2]
    assert len(model.cv_models["LightGBM"]) == 3


def test_cv_repeats_one_turns_the_repetition_off_and_more_forces_it():
    df = _binary(300)
    for repeats, expected in ((1, 1), (2, 2)):
        events = []
        _fit(
            df,
            events,
            families=["LightGBM"],
            target="y",
            max_models=1,
            feature_engineering=False,
            cv_repeats=repeats,
        )
        assert _started(events)["cv_repeats"] == expected


def test_as_few_groups_as_folds_are_not_repeated():
    events = []
    _fit(
        _grouped(n_groups=5),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=5,
        cv_group_column="user",
        feature_engineering=False,
    )
    assert _started(events)["cv_repeats"] == 1


def test_folds_in_time_order_are_not_repeated():
    events = []
    _fit(
        _trend(600),
        events,
        target="y",
        task="regression",
        families=["LightGBM"],
        max_models=1,
        time_column="day",
        cv_repeats=3,
    )
    assert _started(events)["cv_repeats"] == 1


def test_derived_features_are_not_tried_on_a_table_wider_than_the_limit(monkeypatch):
    monkeypatch.setattr(automl_module, "FEATURE_MAX_COLUMNS", 5)
    chosen = []
    monkeypatch.setattr(
        automl_module, "select_groups", lambda *a, **k: chosen.append(1) or ([], [])
    )
    events = []
    _fit(_binary(300), events, target="y", families=["LightGBM"], max_models=1)  # 8 columns
    assert not chosen
    assert any(
        e.type == "notice" and "derived features are not tried" in e.data["message"] for e in events
    )
    monkeypatch.setattr(automl_module, "FEATURE_MAX_COLUMNS", 50)
    _fit(_binary(300), target="y", families=["LightGBM"], max_models=1)
    assert chosen


def test_derived_features_are_not_tried_when_their_time_cannot_read_the_table(monkeypatch):
    chosen = []
    monkeypatch.setattr(
        automl_module, "select_groups", lambda *a, **k: chosen.append(1) or ([], [])
    )
    # 2,400 cells at 1,000 a second: 2.4 s, more than the 0.3 x 6 s = 1.8 s the choice gets
    monkeypatch.setattr(automl_module, "FEATURE_CELLS_PER_SEC", 1_000)
    events = []
    _fit(_binary(300), events, target="y", families=["Linear"], max_runtime_secs=6, max_models=1)
    assert not chosen
    assert any(
        "derived features are not tried: their time (1.8 s) is shorter than reading the 300 rows "
        "x 8 columns takes (about 2.4 s)" in e.data.get("message", "")
        for e in events
    )
    monkeypatch.setattr(automl_module, "FEATURE_CELLS_PER_SEC", 2_000)  # 1.2 s: tried
    _fit(_binary(300), target="y", families=["Linear"], max_runtime_secs=6, max_models=1)
    assert chosen


def test_a_budget_that_runs_out_while_the_data_is_prepared_raises_at_once(monkeypatch):
    def expired(self, X, groups=(), y=None, trend=None, deadline=None):
        assert deadline is not None  # the run's own deadline is polled
        raise DeadlineExceeded

    monkeypatch.setattr(automl_module.Prep, "fit", expired)
    searched = []
    monkeypatch.setattr(AutoML, "_search", lambda *a, **k: searched.append(1))
    with pytest.raises(NoModelError, match="it ran out while the data was prepared"):
        _fit(_binary(300), target="y", max_models=1)
    assert not searched


def test_the_column_limit_for_derived_features_counts_only_the_columns_the_run_keeps(monkeypatch):
    monkeypatch.setattr(automl_module, "FEATURE_MAX_COLUMNS", 12)
    chosen = []
    monkeypatch.setattr(
        automl_module, "select_groups", lambda *a, **k: chosen.append(1) or ([], [])
    )
    df = _binary(300)  # 8 inputs
    for i in range(20):
        df[f"constant{i}"] = 7.0 if i % 2 else np.nan  # a value or none on every row
    assert automl_module.kept_columns(df.drop(columns="y")) == 8
    events = []
    _fit(df, events, target="y", families=["LightGBM"], max_models=1)  # 28 columns, 8 kept
    assert chosen
    assert not any("derived features are not tried" in e.data.get("message", "") for e in events)
    for i in range(8):  # now 16 columns that vary
        df[f"varying{i}"] = np.arange(len(df)) % (i + 2)
    chosen.clear()
    _fit(df, events, target="y", families=["LightGBM"], max_models=1)
    assert not chosen
    assert any("derived features are not tried" in e.data.get("message", "") for e in events)


@pytest.mark.parametrize(
    ("transform", "metric", "kind"),
    [
        ("none", "rmse", "skewed_target"),
        ("none", "rmsle", "skewed_target"),
        ("none", "smape", "skewed_target"),
        ("none", "mape", None),  # weighted by its rows instead
        ("none", "rmspe", None),
        ("log1p", "rmse", "log_target_metric"),
        ("log1p", "mae", "log_target_metric"),
        ("log1p", "rmsle", None),
        ("log1p", "smape", None),
    ],
)
def test_a_skewed_target_and_a_log_target_are_pointed_at_the_metric_that_fits(
    transform, metric, kind
):
    events = []
    _fit(
        _positive().assign(y=lambda d: d["y"] * 1000),  # on a scale where log1p changes it
        events,
        families=["Linear"],
        target="y",
        max_models=1,
        target_transform=transform,
        sort_metric=metric,
    )
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    scale = [k for k in kinds if k in ("skewed_target", "log_target_metric")]
    assert scale == ([kind] if kind else [])


def _zero_kinds(zero_share, task="regression", shift=0.0, **config):
    rng = np.random.default_rng(0)
    df = _positive(n=400)
    df["y"] = np.where(rng.random(len(df)) < zero_share, 0.0, 1.0 + df["y"] * 100) + shift
    if task == "classification":
        df["y"] = (df["y"] > 0).astype(int)
    events = []
    _fit(df, events, families=["LightGBM"], target="y", max_models=1, task=task, **config)
    return [e.data.get("kind") for e in events if e.type == "notice"]


def test_a_target_that_is_almost_all_zero_is_pointed_at_a_classification():
    assert "zero_inflated" in _zero_kinds(0.98)


@pytest.mark.parametrize(
    ("share", "options"),
    [
        (0.80, {}),  # not enough zeros
        (0.98, {"task": "classification"}),  # a classification is not a score on the amounts
        (0.98, {"shift": -0.5}),  # negative values: the zeros are not the floor
        (0.98, {"quantile": 0.9}),  # a quantile has its own level
    ],
)
def test_a_target_that_is_not_almost_all_zero_gets_no_zero_notice(share, options):
    assert "zero_inflated" not in _zero_kinds(share, **options)


def test_a_target_that_is_already_a_logarithm_gets_no_skewed_notice():
    # log1p of a revenue that is 0 on most rows: still skewed, and log1p would not change that
    rng = np.random.default_rng(1)
    df = _positive()
    revenue = np.where(rng.random(len(df)) < 0.05, rng.lognormal(8, 1.5, len(df)), 0.0)
    events = []
    _fit(df.assign(y=np.log1p(revenue)), events, families=["LightGBM"], target="y", max_models=1)
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "skewed_target" not in kinds
    events = []  # the same revenue as it is: the logarithm does help
    _fit(df.assign(y=revenue), events, families=["LightGBM"], target="y", max_models=1)
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "skewed_target" in kinds


def test_a_target_that_is_not_skewed_gets_no_scale_notice():
    events = []
    df = _positive().assign(y=lambda d: d["a"] + 0.1 * d["b"])
    _fit(df, events, families=["Linear"], target="y", max_models=1)
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "skewed_target" not in kinds


@pytest.mark.parametrize("metric", ["smape", "rmsle"])
def test_a_relative_metric_on_a_skewed_target_learned_as_it_is_says_to_use_log1p(metric):
    events = []
    df = _positive().assign(y=lambda d: d["y"] * 1000)  # on a scale where log1p changes it
    _fit(df, events, families=["Linear"], target="y", max_models=1, sort_metric=metric)
    found = [e.data for e in events if e.data.get("kind") == "skewed_target"]
    assert len(found) == 1
    assert f"target_transform to 'log1p' to learn it as the '{metric}' error" in found[0]["message"]


@pytest.mark.parametrize("metric", ["smape", "rmsle"])
def test_a_relative_metric_on_a_target_that_is_not_skewed_gets_no_scale_notice(metric):
    events = []
    df = _positive().assign(y=lambda d: d["a"] + 0.1 * d["b"] + 10)
    _fit(df, events, families=["Linear"], target="y", max_models=1, sort_metric=metric)
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "skewed_target" not in kinds


def test_rmsle_on_a_mildly_skewed_target_learned_as_it_is_says_to_use_log1p_and_smape_does_not():
    mild = pd.DataFrame({"a": np.random.default_rng(0).normal(size=1_500)})
    mild["y"] = np.random.default_rng(1).gamma(10, 10, 1_500)  # skewness about 0.6
    for metric, noticed in (("rmsle", True), ("smape", False)):
        events = []
        _fit(mild, events, families=["LightGBM"], target="y", max_models=1, sort_metric=metric)
        kinds = [e.data.get("kind") for e in events if e.type == "notice"]
        assert ("skewed_target" in kinds) is noticed


def _codes(n=2_000, kind="codes", seed=0):
    """A whole-number target on many rows per value: codes with uneven counts, or counts of
    something (a Poisson), whose counts rise and fall smoothly with the value."""
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n)})
    if kind == "codes":
        share = rng.lognormal(sigma=0.8, size=25)
        df["y"] = rng.choice(np.arange(25) * 3 + 3, n, p=share / share.sum())
    elif kind == "poisson":
        df["y"] = rng.poisson(15, n)
    else:
        df["y"] = rng.integers(0, 10, n)
    return df


def _class_code_notices(df, **config):
    events = []
    _fit(df, events, families=["Linear"], target="y", max_models=1, **config)
    started = next(e for e in events if e.type == "started")
    notices = [e.data for e in events if e.data.get("kind") == "class_codes"]
    return started.data["task"], notices


def test_class_codes_fitted_as_a_regression_are_pointed_out_unless_the_task_was_chosen():
    task, notices = _class_code_notices(_codes())
    assert task == "regression"
    (notice,) = notices
    assert notice["values"] == 25 and "task to 'classification'" in notice["message"]
    assert _class_code_notices(_codes(), task="regression")[1] == []


def test_a_whole_number_time_with_an_event_column_is_not_called_class_codes():
    df = _codes()
    df["ev"] = np.random.default_rng(1).integers(0, 2, len(df))
    assert _class_code_notices(df, event_column="ev") == ("regression", [])


def test_counts_of_something_and_few_values_get_no_class_code_notice():
    assert _class_code_notices(_codes(kind="poisson")) == ("regression", [])
    assert _class_code_notices(_codes(kind="few")) == ("classification", [])


def test_a_model_on_durations_written_as_text_predicts_explains_and_profiles_them():
    from fione.engine import explain

    rng = np.random.default_rng(0)
    n = 600
    units = {"week": 7, "month": 30, "year": 365}
    unit = rng.choice(list(units), n)
    count = rng.integers(1, 6, n)
    df = pd.DataFrame(
        {"age": [f"{c} {u}{'s' if c > 1 else ''}" for c, u in zip(count, unit, strict=True)]}
    )
    df["y"] = np.log(count * np.array([units[u] for u in unit])) + rng.normal(scale=0.1, size=n)
    model = _fit(df, families=["LightGBM"], target="y", max_models=1)
    assert dict(model.prep._plan)["age"] == "duration"
    new = pd.DataFrame({"age": ["1 week", "3 years"]})
    low, high = model.predict(new).to_numpy()
    assert high > low + 2  # years of life are more than a week, though no row says so in the text
    c = explain.contributions(model, new)
    assert c.values.shape == (2, 1, 1)
    curve = explain.partial_dependence(model, df, "age")
    assert len(curve.grid) >= 3


def test_balanced_logloss_makes_the_model_deliver_probabilities_shifted_to_equal_priors():
    df = _binary(600, weights=[0.9, 0.1])
    plain = _fit(df, families=["LightGBM"], target="y", max_models=1)
    shifted = _fit(
        df, families=["LightGBM"], target="y", max_models=1, sort_metric="balanced_logloss"
    )
    assert plain.proba_shift is None
    assert shifted.proba_shift == pytest.approx(np.bincount(df["y"]) / len(df))
    p_plain = plain.predict_proba(df)[1]
    p_shifted = shifted.predict_proba(df)[1]
    assert p_shifted.mean() > 1.5 * p_plain.mean()  # the rare class is no longer the unlikely one
    assert np.allclose(shifted.predict_proba(df).sum(axis=1), 1.0)
    labels = shifted.predict(df)
    assert (labels == (p_shifted > 0.5).astype(int)).all()
    assert "balanced_logloss" in shifted.metrics


def test_everything_reported_for_balanced_logloss_is_of_the_delivered_probabilities():
    df = _binary(600, weights=[0.9, 0.1])
    model = _fit(
        df,
        families=["LightGBM"],
        target="y",
        max_models=1,
        sort_metric="balanced_logloss",
        keep_cv_predictions=True,
    )
    oof = model.cv_predictions
    assert np.allclose(oof.sum(axis=1), 1.0)
    own = metrics.value("balanced_logloss", df["y"].to_numpy(), oof)
    assert model.metrics["balanced_logloss"] == pytest.approx(own)
    board = model.leaderboard.set_index("model")["cv_score"]
    assert board["Ensemble"] == pytest.approx(own)


def test_balanced_logloss_ignores_a_balanced_decision_and_says_so():
    events = []
    model = _fit(
        _binary(400, weights=[0.9, 0.1]),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        sort_metric="balanced_logloss",
        decision="balanced",
    )
    assert model.class_prior is None and model.proba_shift is not None
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "decision_ignored" in kinds


def _repeating(n_groups=250, per_group=25, seed=0):
    """Rows of one game share the game's attributes and differ in the agent's."""
    rng = np.random.default_rng(seed)
    game = np.repeat([f"g{i}" for i in range(n_groups)], per_group)
    attributes = rng.normal(size=(n_groups, 10)).repeat(per_group, axis=0)
    df = pd.DataFrame(attributes, columns=[f"rule{i}" for i in range(10)])
    df.insert(0, "game", game)
    df["x"] = rng.normal(size=len(df))
    df["y"] = attributes[:, 0] + 0.1 * df["x"] + 0.05 * rng.normal(size=len(df))
    return df


def _kinds(events):
    return [e.data.get("kind") for e in events if e.type == "notice"]


def test_a_text_column_whose_many_values_repeat_is_offered_as_the_validation_group():
    events = []
    _fit(_repeating(), events, families=["Linear"], target="y", max_models=1)
    notice = next(e.data for e in events if e.data.get("kind") == "repeated_values")
    assert notice["columns"] == ["game"] and "cv_group_column" in notice["message"]


def test_no_repeated_values_notice_with_a_group_column_or_for_values_that_do_not_repeat():
    events = []
    _fit(
        _repeating(),
        events,
        families=["Linear"],
        target="y",
        max_models=1,
        cv_group_column="game",
    )
    assert "repeated_values" not in _kinds(events)
    events = []
    _fit(_repeating(per_group=3), events, families=["Linear"], target="y", max_models=1)
    assert "repeated_values" not in _kinds(events)
    events = []  # many rows per value, but the rows of one value do not look alike
    alike = _repeating().assign(
        **{f"rule{i}": np.random.default_rng(i).normal(size=6250) for i in range(10)}
    )
    _fit(alike, events, families=["Linear"], target="y", max_models=1)
    assert "repeated_values" not in _kinds(events)


def test_number_columns_repeating_together_are_offered_as_the_validation_group():
    events = []
    _fit(
        _repeating().drop(columns="game"),
        events,
        families=["Linear"],
        target="y",
        max_models=1,
    )
    notice = next(e.data for e in events if e.data.get("kind") == "repeated_rows")
    assert "rule0" in notice["columns"] and "cv_group_column" in notice["message"]
    assert notice["rows_per_group"] == pytest.approx(25, rel=0.1)
    assert "repeated_values" not in _kinds(events)


def test_the_size_of_the_repeating_groups_is_counted_over_the_whole_table(monkeypatch):
    from fione.engine import features

    monkeypatch.setattr(features, "BLOCK_ROWS", 4000)  # fewer rows than the table has
    shuffled = _repeating().drop(columns="game").sample(frac=1, random_state=0)
    events = []
    _fit(shuffled.reset_index(drop=True), events, families=["Linear"], target="y", max_models=1)
    notice = next(e.data for e in events if e.data.get("kind") == "repeated_rows")
    assert notice["rows_per_group"] == pytest.approx(25, rel=0.1)


def test_no_repeated_rows_notice_for_independent_columns_copies_or_a_named_group():
    rng = np.random.default_rng(0)
    independent = pd.DataFrame(rng.normal(size=(3000, 6)), columns=list("abcdef"))
    independent["y"] = independent["a"] + 0.1 * rng.normal(size=3000)
    events = []
    _fit(independent, events, families=["Linear"], target="y", max_models=1)
    assert "repeated_rows" not in _kinds(events)
    # amounts that repeat, with their logarithm and square: one column in three forms
    price = pd.DataFrame({"price": np.round(rng.lognormal(3, 1, 3000), 1)})
    price["log_price"], price["price2"] = np.log(price["price"]), price["price"] ** 2
    price["y"] = price["price"] + rng.normal(size=3000)
    events = []
    _fit(price, events, families=["Linear"], target="y", max_models=1)
    assert "repeated_rows" not in _kinds(events)
    games = _repeating().assign(team=lambda d: d["game"])
    events = []
    _fit(
        games.drop(columns="game"),
        events,
        families=["Linear"],
        target="y",
        max_models=1,
        cv_group_column="team",
    )
    assert "repeated_rows" not in _kinds(events)


def _sized_groups(n_groups=250, seed=0, values=None):
    """Rows of groups of 2 to 30 rows: the id says nothing, but the size of the group sets y."""
    rng = np.random.default_rng(seed)
    sizes = rng.integers(2, 30, n_groups)
    names = values if values is not None else [f"id-{i:05d}" for i in range(n_groups)]
    df = pd.DataFrame({"group": np.repeat(names, sizes), "x": rng.normal(size=sizes.sum())})
    df["y"] = np.repeat(sizes, sizes) / 30 + 0.05 * df["x"]
    return df


@pytest.mark.parametrize("group", [None, "group"])
def test_a_model_that_reads_how_often_an_id_occurs_says_new_values_look_rare(group):
    events = []
    _fit(
        _sized_groups(),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        cv_repeats=1,
        cv_group_column=group,
    )
    notice = next(e.data for e in events if e.data.get("kind") == "frequency_encoded_values")
    assert notice["columns"] == ["group"] and notice["values"] == 250
    assert notice["importance"] > 0.5
    assert "rarest" in notice["message"] and "ignored_columns" in notice["message"]


def test_no_frequency_notice_for_an_ignored_id_a_unique_id_words_or_few_values():
    events = []
    _fit(
        _sized_groups(),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        cv_repeats=1,
        ignored_columns=["group"],
    )
    assert "frequency_encoded_values" not in _kinds(events)
    unique = _sized_groups().assign(group=lambda d: [f"row{i}" for i in range(len(d))])
    events = []
    _fit(unique, events, families=["LightGBM"], target="y", max_models=1, cv_repeats=1)
    assert "frequency_encoded_values" not in _kinds(events)
    events = []  # many values that are words, not codes: how common a brand is says something
    words = ["".join(chr(97 + int(d)) for d in f"{i:03d}") + "name" for i in range(250)]
    _fit(
        _sized_groups(values=words),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        cv_repeats=1,
    )
    assert "frequency_encoded_values" not in _kinds(events)
    events = []  # 30 values, below the point where a text column is read by its frequency
    few = _sized_groups(values=[f"c{i % 30}" for i in range(250)])
    _fit(few, events, families=["LightGBM"], target="y", max_models=1, cv_repeats=1)
    assert "frequency_encoded_values" not in _kinds(events)


def _skill_frame(kind, n=600, seed=0):
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n)})
    if kind == "noise":
        df["y"] = rng.normal(size=n)
    elif kind == "leak":
        df["y"] = 3 * df["a"] + 0.001 * rng.normal(size=n)
    else:
        df["y"] = df["a"] + df["b"] ** 2 + 0.5 * rng.normal(size=n)
    return df


@pytest.mark.parametrize(
    ("kind", "expected"), [("noise", "no_skill"), ("leak", "leak_suspects"), ("good", None)]
)
def test_a_fit_that_is_near_perfect_or_no_better_than_the_average_says_so(kind, expected):
    events = []
    _fit(
        _skill_frame(kind),
        events,
        families=["LightGBM", "Linear"],
        target="y",
        max_models=2,
        cv_repeats=1,
    )
    found = [e.data for e in events if e.type == "notice" and e.data.get("kind") in KIND_QUALITY]
    assert [n["kind"] for n in found] == ([expected] if expected else [])
    if expected == "leak_suspects":  # the column is named once, before the training: not again
        assert found[0]["columns"] == ["a"]


def test_a_near_perfect_fit_from_columns_that_none_predicts_alone_names_the_most_used():
    rng = np.random.default_rng(0)
    df = pd.DataFrame({"a": rng.normal(size=600), "b": rng.normal(size=600)})
    df["y"] = df["a"] + df["b"] + 0.001 * rng.normal(size=600)
    events = []
    _fit(df, events, families=["LightGBM", "Linear"], target="y", max_models=2, cv_repeats=1)
    found = [e.data for e in events if e.type == "notice" and e.data.get("kind") in KIND_QUALITY]
    assert [n["kind"] for n in found] == ["near_perfect_fit"]


def test_a_binary_fit_with_no_ranking_skill_says_so():
    events = []
    rng = np.random.default_rng(1)
    df = pd.DataFrame({"a": rng.normal(size=600), "b": rng.normal(size=600)})
    df["y"] = rng.integers(0, 2, 600)
    _fit(df, events, families=["LightGBM"], target="y", max_models=1)
    assert "no_skill" in [e.data.get("kind") for e in events if e.type == "notice"]


def test_a_fit_of_many_classes_that_learned_nothing_says_so_and_a_good_one_does_not():
    rng = np.random.default_rng(2)
    df = pd.DataFrame({"a": rng.normal(size=600), "b": rng.normal(size=600)})
    df["y"] = rng.choice(["p", "q", "r", "s"], 600, p=[0.4, 0.3, 0.2, 0.1])
    events = []
    _fit(df, events, families=["LightGBM", "Linear"], target="y", max_models=2, cv_repeats=1)
    found = [e.data for e in events if e.type == "notice" and e.data.get("kind") == "no_skill"]
    assert len(found) == 1
    assert found[0]["logloss"] >= (1 - automl_module.NO_SKILL_LOGLOSS) * found[0]["prior_logloss"]
    df["y"] = np.select([df.a < -0.5, df.a < 0.5, df.b < 0], ["p", "q", "r"], "s")
    events = []
    _fit(df, events, families=["LightGBM", "Linear"], target="y", max_models=2, cv_repeats=1)
    assert "no_skill" not in _kinds(events)


KIND_QUALITY = ("no_skill", "near_perfect_fit", "leak_suspects")


@pytest.mark.parametrize("options", [{"target_transform": "log1p"}, {"sort_metric": "rmsle"}])
def test_no_skill_notice_is_not_sent_for_a_target_ranked_off_its_own_scale(options):
    events = []
    df = _skill_frame("noise").assign(y=lambda d: np.exp(d["y"]))
    _fit(df, events, families=["LightGBM"], target="y", max_models=1, **options)
    assert "no_skill" not in [e.data.get("kind") for e in events if e.type == "notice"]


@pytest.mark.parametrize("sort_metric", ["rmse", "pearson", "spearman"])
@pytest.mark.parametrize(("kind", "expected"), [("noise", True), ("good", False)])
def test_no_skill_notice_is_sent_for_a_correlation_sort_metric_as_for_an_error(
    sort_metric, kind, expected
):
    events = []
    _fit(
        _skill_frame(kind),
        events,
        families=["LightGBM", "Linear"],
        target="y",
        max_models=2,
        cv_repeats=1,
        sort_metric=sort_metric,
    )
    assert ("no_skill" in _kinds(events)) is expected


def _heavy_tailed(n=1500, seed=0):
    """A target that rises with ``a`` but is dominated by a few huge values: its R-squared is
    near 0 and its rank correlation with the predictions is about 0.4."""
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n)})
    df["y"] = np.exp(2.5 * (0.5 * df["a"] + rng.normal(size=n)))
    return df


@pytest.mark.parametrize(("sort_metric", "expected"), [("spearman", False), ("rmse", True)])
def test_no_skill_notice_is_not_sent_when_the_ranking_correlation_is_clearly_above_zero(
    sort_metric, expected
):
    events = []
    model = _fit(
        _heavy_tailed(),
        events,
        families=["LightGBM", "Linear"],
        target="y",
        max_models=2,
        sort_metric=sort_metric,
    )
    assert model.metrics["r2"] <= automl_module.NO_SKILL_R2
    assert model.metrics["spearman"] > 0.3
    assert ("no_skill" in _kinds(events)) is expected


def test_no_skill_notice_is_sent_for_a_weak_pearson_correlation():
    events = []
    model = _fit(
        _heavy_tailed(),
        events,
        families=["LightGBM", "Linear"],
        target="y",
        max_models=2,
        sort_metric="pearson",
    )
    assert model.metrics["pearson"] ** 2 <= automl_module.NO_SKILL_R2
    assert "no_skill" in _kinds(events)


def test_no_skill_notice_is_still_not_sent_for_a_log_target_ranked_by_a_correlation():
    events = []
    df = _skill_frame("noise").assign(y=lambda d: np.exp(d["y"]))
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        target_transform="log1p",
        sort_metric="pearson",
    )
    assert "no_skill" not in _kinds(events)


def test_the_derived_features_notice_counts_the_groups_that_ran_out_of_time(monkeypatch):
    from fione.engine.features import Verdict

    def fake(X, y, task, nfolds, seed, deadline, should_stop, row_groups=None, **_):
        return [], [
            Verdict("pairs", 3, False, 0.0001, "too small a gain"),
            Verdict("topics", 0, False, 0.0, "time"),
            Verdict("tokens", 0, False, 0.0, "time"),
        ]

    monkeypatch.setattr(automl_module, "select_groups", fake)
    events = []
    _fit(_binary(300), events, families=["LightGBM"], target="y", max_models=1)
    notice = next(e.data for e in events if e.data.get("kind") == "features")
    assert "none added" in notice["message"]
    assert "2 of 3 groups were not judged for lack of time: topics, tokens (" in notice["message"]
    assert notice["unjudged"] == 2 and notice["unjudged_groups"] == ["topics", "tokens"]


def test_the_derived_features_notice_names_at_most_five_unjudged_groups(monkeypatch):
    from fione.engine.features import Verdict

    def fake(X, y, task, nfolds, seed, deadline, should_stop, row_groups=None, **_):
        return [], [Verdict(f"group {i}", 0, False, 0.0, "time") for i in range(7)]

    monkeypatch.setattr(automl_module, "select_groups", fake)
    events = []
    _fit(_binary(300), events, families=["LightGBM"], target="y", max_models=1)
    notice = next(e.data for e in events if e.data.get("kind") == "features")
    assert "7 of 7 groups were not judged for lack of time: group 0, " in notice["message"]
    assert "group 4 and 2 more (" in notice["message"]
    assert len(notice["unjudged_groups"]) == 7


def test_columns_with_one_value_or_none_are_named_when_they_are_left_out():
    events = []
    df = _binary(300).assign(const=5.0, empty=np.nan, flag="a")
    _fit(df, events, families=["LightGBM"], target="y", max_models=1)
    notice = next(e.data for e in events if e.data.get("kind") == "columns_left_out")
    assert set(notice["columns"]) == {"const", "empty", "flag"} and notice["empty"] == 1
    assert "3 columns" in notice["message"]
    events = []
    _fit(_binary(300), events, families=["LightGBM"], target="y", max_models=1)
    assert "columns_left_out" not in [e.data.get("kind") for e in events if e.type == "notice"]


def test_a_target_without_negative_values_gets_no_negative_prediction():
    rng = np.random.default_rng(3)
    x = rng.uniform(0, 10, 400)
    df = pd.DataFrame(
        {"x": x, "y": np.maximum(x - 4, 0) * 3 + rng.normal(0, 0.5, 400).clip(0, None)}
    )
    model = _fit(df, families=["Linear"], target="y", max_models=1)
    assert model.target_floor == 0.0
    out = model.predict(pd.DataFrame({"x": [-50.0, 0.0, 9.0]}))
    assert (out >= 0).all() and out.iloc[2] > out.iloc[0]
    signed = _fit(df.assign(y=df["y"] - 5), families=["Linear"], target="y", max_models=1)
    assert signed.target_floor is None
    assert (signed.predict(pd.DataFrame({"x": [-50.0]})) < 0).all()


def _quantile_frame(n=4_000, seed=0):
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"a": rng.uniform(size=n), "b": rng.uniform(size=n)})
    df["y"] = 4 * df["a"] + rng.exponential(1.0, n) * (1 + df["b"])
    return df


@pytest.mark.parametrize("quantile", [0.1, 0.9])
def test_a_quantile_fit_has_that_share_of_new_rows_below_its_predictions(quantile):
    test = _quantile_frame(4_000, seed=1)
    model = _fit(_quantile_frame(), target="y", quantile=quantile, max_models=3)
    assert abs((test["y"] <= model.predict(test)).mean() - quantile) < 0.05


def test_only_the_families_that_can_fit_a_quantile_are_searched_and_a_notice_says_so():
    events = []
    model = _fit(_quantile_frame(1_500), events, target="y", quantile=0.5, max_models=3)
    assert automl_module.QUANTILE_FAMILIES == ("LightGBM", "CatBoost", "XGBoost")
    assert set(model.trials["family"]) == set(automl_module.QUANTILE_FAMILIES)
    notices = {e.data["kind"]: e.data for e in events if e.type == "notice" and "kind" in e.data}
    assert notices["quantile_families"]["families"] == ["LightGBM", "CatBoost", "XGBoost"]
    assert "derived features are not tried with a quantile" in [
        e.data["message"] for e in events if e.type == "notice"
    ]


@pytest.mark.parametrize(
    "families", [["ExtraTrees"], ["LightGBM", "Linear"], ["RandomForest"], ["LinearWide"]]
)
def test_naming_a_family_that_cannot_fit_a_quantile_is_refused(families):
    with pytest.raises(ConfigError, match="cannot learn a quantile"):
        _fit(_quantile_frame(300), families=families, target="y", quantile=0.5)
    assert FAMILIES["LightGBM"]("regression", 0, quantile=0.5).quantile == 0.5
    with pytest.raises(ConfigError, match="cannot learn a quantile"):
        FAMILIES[families[-1]]("regression", 0, quantile=0.5)


def test_a_quantile_of_a_classification_target_is_refused():
    with pytest.raises(ConfigError, match="quantile needs a regression"):
        _fit(_binary(200), target="y", quantile=0.5)


def test_each_boosting_family_learns_and_stops_on_the_pinball_loss():
    df = _quantile_frame(3_000)
    X, y = df[["a", "b"]], df["y"].to_numpy()
    for name in automl_module.QUANTILE_FAMILIES:
        spec = FAMILIES[name]("regression", 0, quantile=0.9)
        model = spec.fit(spec.defaults, X[:2_000], y[:2_000], X[2_000:], y[2_000:], Deadline(60))
        assert 0.8 < (y[2_000:] <= spec.predict(model, X[2_000:])).mean() < 0.97
        if name == "LightGBM":
            assert list(model.evals_result_["valid_0"]) == ["quantile"]
        elif name == "XGBoost":
            assert list(model.evals_result()["validation_0"]) == ["quantile"]
        else:
            assert list(model.get_evals_result()["validation"]) == ["Quantile:alpha=0.9"]


def test_the_blend_and_the_leaderboard_of_a_quantile_are_on_the_pinball_loss(monkeypatch):
    chosen = []
    original = automl_module.caruana

    def spy(oof, y, task, rounds=30, metric=None, quantile=None):
        chosen.append((metric, quantile))
        return original(oof, y, task, rounds, metric, quantile)

    monkeypatch.setattr(automl_module, "caruana", spy)
    df = _quantile_frame(2_000)
    model = _fit(df, target="y", quantile=0.9, max_models=3, keep_cv_predictions=True)
    assert chosen[0][0] is not None and chosen[0][1] == 0.9
    expected = metrics.value("pinball", df["y"].to_numpy(), model.cv_predictions, quantile=0.9)
    board = model.leaderboard
    assert board["cv_score"].is_monotonic_increasing
    assert board.set_index("model").loc["Ensemble", "cv_score"] == pytest.approx(expected)
    assert model.metrics["pinball"] == pytest.approx(expected)
    assert model.config.quantile == 0.9


def test_a_quantile_of_a_log_target_is_scored_in_the_targets_own_units():
    df = _quantile_frame(2_000)
    test = _quantile_frame(4_000, seed=1)
    model = _fit(
        df,
        target="y",
        quantile=0.9,
        max_models=3,
        keep_cv_predictions=True,
        target_transform="log1p",
    )
    assert model.metrics["pinball"] == pytest.approx(
        metrics.value("pinball", df["y"].to_numpy(), model.cv_predictions, quantile=0.9)
    )
    assert abs((test["y"] <= model.predict(test)).mean() - 0.9) < 0.05


def test_a_quantile_fit_with_no_skill_does_not_say_so_in_r_squared():
    events = []
    _fit(_skill_frame("noise"), events, target="y", quantile=0.5, max_models=3)
    assert not [e for e in events if e.data.get("kind") in KIND_QUALITY]


@pytest.mark.parametrize(
    "options",
    [{"sort_metric": "mae"}, {"sort_metric": "medae"}, {"quantile": 0.5}, {"quantile": 0.9}],
)
def test_a_fit_no_better_than_a_constant_in_its_ranking_metric_says_so(options):
    events = []
    df = _skill_frame("noise", n=2000)
    _fit(df, events, families=["LightGBM"], target="y", max_models=1, **options)
    found = [e.data for e in events if e.type == "notice" and e.data.get("kind") in KIND_CONSTANT]
    assert [n["kind"] for n in found] == ["no_better_than_constant"]
    assert found[0]["model_score"] >= 0.99 * found[0]["constant_score"]
    assert found[0]["metric"] == ("pinball" if "quantile" in options else options["sort_metric"])


def test_a_skewed_target_with_skill_in_squared_error_loses_to_the_median_in_mae_and_says_why():
    rng = np.random.default_rng(0)
    n = 3_000
    df = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n)})
    chance = 1 / (1 + np.exp(-(2 * df["a"] - 3.2)))  # mostly zeros; the odds of a value follow a
    df["y"] = np.where(rng.random(n) < chance, rng.gamma(2, 5, n), 0.0)
    events = []
    _fit(df, events, families=["LightGBM"], target="y", max_models=1, sort_metric="mae")
    found = [e.data for e in events if e.type == "notice" and e.data.get("kind") in KIND_CONSTANT]
    assert [n["kind"] for n in found] == ["no_better_than_constant"]  # not the R-squared notice
    assert "quantile setting of the API at 0.5" in found[0]["message"]


def test_a_fit_ranked_by_mae_that_beats_the_median_gets_no_r_squared_notice():
    rng = np.random.default_rng(0)
    n = 4_000
    df = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n)})
    df["y"] = 1.5 * df["a"] + rng.standard_t(1.3, n)  # a tiny R-squared, a real gain in MAE
    events = []
    _fit(df, events, families=["LightGBM"], target="y", max_models=1, sort_metric="mae")
    assert not [e for e in events if e.data.get("kind") in KIND_CONSTANT]


def test_a_quantile_fit_ranked_by_mae_is_not_compared_to_the_median():
    events = []
    _fit(
        _skill_frame("noise", n=2000),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        quantile=0.9,
        sort_metric="mae",
    )
    assert "no_better_than_constant" not in _kinds(events)


@pytest.mark.parametrize(
    "options", [{"sort_metric": "mae"}, {"quantile": 0.5}, {"sort_metric": "rmse"}]
)
def test_a_fit_that_beats_the_constant_gets_no_notice_of_it(options):
    events = []
    _fit(
        _skill_frame("good"),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        cv_repeats=1,
        **options,
    )
    assert "no_better_than_constant" not in _kinds(events)


def test_the_constant_notice_replaces_the_no_skill_notice_and_rmse_keeps_that_one():
    said = {}
    for metric in ("mae", "rmse"):
        events = []
        model = _fit(
            _skill_frame("noise", n=2000),
            events,
            families=["LightGBM"],
            target="y",
            max_models=1,
            sort_metric=metric,
        )
        assert model.metrics["r2"] <= automl_module.NO_SKILL_R2  # no_skill would say it
        said[metric] = [k for k in _kinds(events) if k in KIND_CONSTANT]
    assert said == {"mae": ["no_better_than_constant"], "rmse": ["no_skill"]}


def test_a_target_that_is_mostly_one_value_is_not_said_to_be_no_better_than_that_constant():
    rng = np.random.default_rng(0)
    df = pd.DataFrame({"a": rng.normal(size=1500), "b": rng.normal(size=1500)})
    df["y"] = np.where(df["a"] < 0.26, 0.0, 1.0 + df["a"])  # the median is 0, and "a" says when
    for metric in ("medae", "mae"):
        events = []
        _fit(
            df,
            events,
            families=["LightGBM"],
            target="y",
            max_models=1,
            cv_repeats=1,
            sort_metric=metric,
        )
        assert "no_better_than_constant" not in _kinds(events)


KIND_CONSTANT = ("no_skill", "no_better_than_constant")


def _survival_frame(n=1_500, seed=0):
    """Exponential times whose rate grows with x0 (and a little with x1), cut short at a random
    time: about a third of the rows are censored. ``ev`` is the event flag."""
    rng = np.random.default_rng(seed)
    df = pd.DataFrame(
        {"x0": rng.normal(size=n), "x1": rng.normal(size=n), "x2": rng.normal(size=n)}
    )
    lasts = rng.exponential(np.exp(-df["x0"] - 0.5 * df["x1"]))
    seen = rng.exponential(2.0, n)
    df["t"] = np.minimum(lasts, seen)
    df["ev"] = (lasts <= seen).astype(int)
    return df


def test_an_event_column_fit_scores_the_order_of_the_times_and_predicts_a_longer_time_higher():
    train, test = _survival_frame(), _survival_frame(1_500, seed=1)
    assert 0.2 < train["ev"].mean() < 0.9  # some rows are censored
    model = _fit(train, target="t", event_column="ev", max_models=3)
    assert "ev" not in model.columns  # the event flag is not a feature
    assert model.config.event_column == "ev"
    assert list(model.metrics) == ["concordance"]  # the other metrics compare with the time
    assert (model.leaderboard["cv_score"].diff().dropna() <= 0).all()  # best (highest) first
    assert model.leaderboard["cv_score"].iloc[0] > 0.65
    held_out = metrics.value(
        "concordance",
        test[["t", "ev"]].to_numpy(),
        model.predict(test.drop(columns=["ev"])).to_numpy(),
    )
    assert held_out > 0.65  # a larger prediction is a longer time
    assert model.target_floor is None and model.diagnostics is None


def test_an_event_column_fit_stops_on_the_concordance_and_ranks_by_it_by_default(monkeypatch):
    stopping = []
    search = automl_module.AutoML._search

    def spy(self, families, X, y, folds, task, prep, deadline, stopping_score, *args):
        stopping.append(stopping_score)
        return search(self, families, X, y, folds, task, prep, deadline, stopping_score, *args)

    monkeypatch.setattr(automl_module.AutoML, "_search", spy)
    events = []
    model = _fit(
        _survival_frame(800),
        events,
        target="t",
        event_column="ev",
        max_models=2,
        stopping_metric="concordance",
        sort_metric="concordance",
    )
    assert callable(stopping[0])  # the search is stopped by the concordance of the OOF scores
    ensemble = [e for e in events if e.type == "ensemble"][0]
    assert ensemble.data["sort_metric"] == "concordance"
    assert model.leaderboard["cv_score"].between(0.5, 1).all()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda df: df.drop(columns=["ev"]), "event column 'ev' is not in the data"),
        (lambda df: df.assign(ev=df["ev"] * 2), r"must hold only 0 \(censored\) or 1"),
        (lambda df: df.assign(ev=0), "has no event"),
        (lambda df: df.assign(ev=df["ev"].astype(float).where(df.index > 0)), "must hold only 0"),
        (lambda df: df.assign(t=df["t"] - 1), "must be 0 or more"),
    ],
)
def test_an_event_column_that_is_not_zeros_and_ones_is_refused(change, message):
    with pytest.raises(ConfigError, match=message):
        _fit(change(_survival_frame(200)), target="t", event_column="ev", max_models=1)


def test_a_fit_without_an_event_column_has_no_concordance():
    df = _survival_frame(300)
    model = _fit(df, target="t", max_models=1, families=["Linear"])
    assert "concordance" not in model.metrics and "rmse" in model.metrics
    assert "ev" in model.columns  # without the setting it is an ordinary column


def test_an_event_column_fit_says_the_prediction_is_a_score_and_not_a_time():
    events = []
    _fit(_survival_frame(400), events, target="t", event_column="ev", max_models=1)
    (notice,) = [e.data for e in events if e.data.get("kind") == "survival_score"]
    assert "not a time" in notice["message"] and notice["target"] == "t"
    other = []
    _fit(_survival_frame(400), other, target="t", max_models=1, families=["Linear"])
    assert not [e for e in other if e.data.get("kind") == "survival_score"]
    assert not [e for e in events if e.data.get("kind") in KIND_QUALITY]


def test_an_event_column_fit_validates_on_groups():
    df = _survival_frame(900)
    df["g"] = np.arange(900) % 30
    model = _fit(df, target="t", event_column="ev", cv_group_column="g", max_models=2)
    assert model.leaderboard["cv_score"].iloc[0] > 0.6
    assert "ev" not in model.columns


def test_an_event_column_fit_validates_on_later_parts_of_the_time():
    df = _survival_frame(1_200)
    df["day"] = np.arange(1_200)
    model = _fit(df, target="t", event_column="ev", time_column="day", max_models=2)
    assert model.leaderboard["cv_score"].iloc[0] > 0.6
    assert "ev" not in model.columns


def _leak_notices(df, **config):
    events = []
    _fit(df, events, families=["Linear"], max_models=1, **config)
    return [e.data for e in events if e.type == "notice" and e.data.get("kind") == "leak_suspects"]


def test_a_column_that_predicts_the_target_alone_is_named_and_does_not_stop_the_fit():
    rng = np.random.default_rng(0)
    n = 2_000
    df = pd.DataFrame({"x": rng.normal(size=n), "z": rng.normal(size=n)})
    df["event"] = (df["x"] + rng.normal(size=n) > 0).astype(int)
    df["after"] = df["event"] * 3.0 + rng.normal(0, 0.01, n)
    df["noise"] = rng.normal(size=n)
    events = []
    model = _fit(df, events, families=["LightGBM"], target="event", max_models=1, cv_repeats=1)
    (found,) = [
        e.data for e in events if e.type == "notice" and e.data.get("kind") == "leak_suspects"
    ]
    assert found["columns"] == ["after"] and "'after'" in found["message"]
    assert model.leaderboard["cv_score"].notna().all()
    # named once: the near-perfect score does not name the column again
    assert "near_perfect_fit" not in [e.data.get("kind") for e in events if e.type == "notice"]


def _baselines(df, **config):
    events = []
    _fit(df, events, families=["LightGBM"], max_models=1, cv_repeats=1, **config)
    leaks = [e.data for e in events if e.type == "notice" and e.data.get("kind") == "leak_suspects"]
    found = [e.data for e in events if e.type == "notice" and e.data.get("kind") == "baseline"]
    return found, leaks


def test_a_copy_of_the_target_at_an_earlier_time_is_scored_as_the_prediction_beside_the_model():
    rng = np.random.default_rng(0)
    walk = 100 + np.cumsum(rng.normal(size=800))
    df = pd.DataFrame({"y_lag1": np.r_[np.nan, walk[:-1]], "x": rng.normal(size=800), "y": walk})
    (found,), (leak,) = _baselines(df, target="y", feature_engineering=False)
    assert leak["columns"] == ["y_lag1"]  # a near copy is still named as a leak suspect
    assert found["column"] == "y_lag1" and found["metric"] == "rmse"
    # the rows where the column has a value: the first has none
    assert found["baseline_score"] == pytest.approx(np.sqrt(np.mean(np.diff(walk) ** 2)))
    assert "799 validated rows" in found["message"] and "scores rmse" in found["message"]
    assert np.isfinite(found["model_score"])
    assert ("does not beat 'y_lag1'" in found["message"]) == (
        found["model_score"] >= found["baseline_score"]
    )


def test_a_target_learned_as_log1p_is_scored_in_its_own_units_like_the_column():
    rng = np.random.default_rng(0)
    walk = 100 + np.cumsum(rng.normal(size=800))
    df = pd.DataFrame({"y_lag1": np.r_[np.nan, walk[:-1]], "x": rng.normal(size=800), "y": walk})
    (found,), _ = _baselines(df, target="y", feature_engineering=False, target_transform="log1p")
    assert found["baseline_score"] == pytest.approx(np.sqrt(np.mean(np.diff(walk) ** 2)))
    assert 0.5 < found["model_score"] < 5  # rmse in the units of y, not of log1p(y)


def test_a_column_is_scored_when_it_is_not_a_suspect_only_if_the_model_does_not_beat_it():
    rng = np.random.default_rng(0)
    a, b = rng.normal(size=1_000), rng.normal(size=1_000)
    beaten = pd.DataFrame({"a": a, "b": b, "y": a + 0.5 * b})  # the model learns both columns
    assert _baselines(beaten, target="y") == ([], [])
    # the best guess is the column itself: a model's estimate of it is noisier
    noisy = pd.DataFrame({"a": 2 * a, "b": b, "y": 2 * a + rng.normal(size=1_000)})
    (found,), leaks = _baselines(noisy, target="y")
    assert leaks == [] and found["column"] == "a"
    assert "does not beat 'a'" in found["message"]


def test_a_column_off_the_scale_of_the_target_or_a_classification_gets_no_baseline():
    rng = np.random.default_rng(0)
    a = rng.normal(size=1_000)
    scaled = pd.DataFrame({"a": a, "b": rng.normal(size=1_000), "y": 10 * a})
    assert _baselines(scaled, target="y")[0] == []
    flag = pd.DataFrame({"a": a, "y": (a > 0).astype(int)})
    assert _baselines(flag, target="y")[0] == []
    assert _baselines(scaled, target="y", quantile=0.5)[0] == []


def test_a_table_without_a_leak_gets_no_leak_notice():
    assert _leak_notices(_binary(600), target="y") == []


def test_a_column_left_out_of_the_inputs_is_not_named():
    df = _skill_frame("leak")
    assert _leak_notices(df, target="y", ignored_columns=["a"]) == []


def test_the_leak_notice_names_a_bounded_number_of_columns():
    rng = np.random.default_rng(0)
    n = 1_000
    df = pd.DataFrame({"y": rng.normal(size=n)})
    for i in range(automl_module.LEAK_SHOWN + 3):
        df[f"copy{i}"] = df["y"] * (i + 1) + rng.normal(0, 1e-4, n)
    (found,) = _leak_notices(df, target="y")
    assert len(found["columns"]) == automl_module.LEAK_SHOWN
    assert found["count"] == automl_module.LEAK_SHOWN + 3
    assert "and 3 more" in found["message"]


def _trips(n=2_000, noise=0.0, seed=0):
    """A start and an end date, and the length between them as the target (plus ``noise``)."""
    rng = np.random.default_rng(seed)
    start = pd.Timestamp("2024-01-01") + pd.to_timedelta(rng.integers(0, 10**7, n), unit="s")
    secs = rng.integers(60, 3_600, n).astype(float)
    return pd.DataFrame(
        {
            "start": start,
            "finish": start + pd.to_timedelta(secs, unit="s"),
            "count": rng.integers(1, 5, n),
            "distance": rng.gamma(2.0, 2.0, n),
            "length": secs + rng.normal(0, noise, n) if noise else secs,
        }
    )


def _derived_leaks(df, **config):
    return [n for n in _leak_notices(df, target="length", **config) if "features" in n]


def test_two_dates_whose_difference_is_the_target_are_named_together():
    events = []
    _fit(_trips(), events, families=["LightGBM"], target="length", max_models=1, cv_repeats=1)
    notices = [e.data for e in events if e.type == "notice"]
    (found,) = [n for n in notices if "features" in n and n["kind"] == "leak_suspects"]
    # named once: the near-perfect score does not name one of the two again
    assert "near_perfect_fit" not in [n["kind"] for n in notices]
    assert sorted(found["columns"]) == ["finish", "start"]
    assert found["features"] == ["start - finish"]
    assert (
        "'start' and 'finish'" in found["message"]
        and "differences between dates" in (found["message"])
    )


def test_dates_written_as_text_are_named_too():
    df = _trips()
    df["start"] = df["start"].dt.strftime("%Y-%m-%d %H:%M:%S")
    df["finish"] = df["finish"].dt.strftime("%Y-%m-%d %H:%M:%S")
    (found,) = _derived_leaks(df)
    assert sorted(found["columns"]) == ["finish", "start"]


def test_an_adopted_date_difference_that_does_not_give_the_target_is_not_named():
    df = _trips()
    rng = np.random.default_rng(1)
    # helped by the length between the dates, but far from a copy of it
    df["length"] = 0.3 * df["length"] + rng.normal(0, 300, len(df)) + 50 * df["distance"]
    events = []
    _fit(df, events, families=["LightGBM"], target="length", max_models=1)
    notices = [e.data for e in events if e.type == "notice"]
    adopted = [n for n in notices if n["kind"] == "features"]
    assert adopted and "differences between dates" in adopted[0]["message"]  # it was checked
    assert not [n for n in notices if "features" in n and n["kind"] == "leak_suspects"]


def test_a_table_without_derived_features_does_not_pay_for_the_derived_leak_check(monkeypatch):
    calls = []
    real = automl_module.training_leak_suspects
    monkeypatch.setattr(
        automl_module,
        "training_leak_suspects",
        lambda *a, **k: calls.append(1) or real(*a, **k),
    )
    _leak_notices(_binary(600), target="y", feature_engineering=False)
    assert len(calls) == 1  # the columns' own check only


def test_a_leak_check_that_raises_does_not_stop_the_fit(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(automl_module, "training_leak_suspects", broken)
    events = []
    model = _fit(_skill_frame("leak"), events, families=["LightGBM"], target="y", max_models=1)
    assert model.stop_reason
    assert "leak_suspects" not in [e.data.get("kind") for e in events if e.type == "notice"]


def test_a_table_with_empty_and_constant_columns_is_checked_without_error():
    df = _skill_frame("leak").assign(empty=np.nan, const=1.0, text=None)
    (found,) = _leak_notices(df, target="y")
    assert found["columns"] == ["a"]


def _noisy(task, n):
    rng = np.random.default_rng(3)
    df = pd.DataFrame(rng.normal(size=(n, 10)), columns=[f"x{i}" for i in range(10)])
    df["y"] = rng.integers(0, 2, n) if task == "classification" else rng.normal(size=n)
    return df


def _small_data(events):
    return [
        e.data for e in events if e.type == "notice" and e.data.get("kind") == "small_data_optimism"
    ]


@pytest.mark.parametrize(
    ("task", "wording"),
    [
        ("classification", "AUC can be 0.05 to 0.15 too high"),
        ("regression", "error can be too low"),
    ],
)
def test_a_fit_on_a_few_hundred_rows_among_many_trials_says_the_score_is_too_good(task, wording):
    events = []
    _fit(_noisy(task, 200), events, families=["LightGBM", "Linear"], target="y", max_models=25)
    (found,) = _small_data(events)
    assert found["rows"] == 200 and found["trials"] >= automl_module.SMALL_DATA_TRIALS
    assert "validated on only 200 rows" in found["message"] and wording in found["message"]


def test_a_multiclass_fit_on_a_few_rows_says_the_score_is_too_high_without_a_number():
    df = _noisy("classification", 240).assign(y=lambda d: np.arange(len(d)) % 3)
    events = []
    _fit(df, events, families=["LightGBM", "Linear"], target="y", max_models=25)
    (found,) = _small_data(events)
    assert "the validation score can be too high" in found["message"]


def test_a_fit_on_many_rows_or_with_few_trials_says_nothing_of_small_data():
    events = []
    _fit(_noisy("classification", 5_000), events, families=["LightGBM"], target="y", max_models=25)
    assert not _small_data(events)
    events = []
    _fit(_noisy("classification", 200), events, families=["LightGBM"], target="y", max_models=5)
    assert not _small_data(events)


def test_the_small_data_notice_comes_with_no_skill_and_gives_way_to_a_near_perfect_fit(monkeypatch):
    monkeypatch.setattr(automl_module, "SMALL_DATA_TRIALS", 1)  # one trial is enough here
    events = []
    _fit(_skill_frame("noise", n=280), events, families=["LightGBM"], target="y", max_models=1)
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "no_skill" in kinds and "small_data_optimism" in kinds
    rng = np.random.default_rng(0)
    df = pd.DataFrame({"a": rng.normal(size=300), "b": rng.normal(size=300)})
    df["y"] = df["a"] + df["b"] + 0.001 * rng.normal(size=300)
    events = []
    _fit(df, events, families=["LightGBM", "Linear"], target="y", max_models=2)
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "near_perfect_fit" in kinds and "small_data_optimism" not in kinds


def test_a_quantile_fit_on_a_few_rows_gets_no_small_data_notice():
    events = []
    model = _fit(
        _noisy("regression", 200),
        events,
        families=["LightGBM"],
        target="y",
        quantile=0.5,
        max_models=25,
    )
    assert len(model.trials) >= automl_module.SMALL_DATA_TRIALS and not _small_data(events)


def _neighbouring_groups(n_groups=60, per_group=40, seed=0):
    """Groups numbered 0, 1, 2...: the label of a group is that of the group before it."""
    rng = np.random.default_rng(seed)
    labels = np.repeat((np.arange(n_groups) // 10) % 2, per_group)
    df = pd.DataFrame({"trial": np.repeat(np.arange(n_groups), per_group)})
    df["x"] = rng.normal(size=len(df))
    df["y"] = labels
    return df


def test_a_group_column_that_is_also_an_input_the_model_relies_on_is_named():
    events = []
    _fit(
        _neighbouring_groups(),
        events,
        families=["LightGBM"],
        target="y",
        max_models=1,
        nfolds=3,
        cv_group_column="trial",
    )
    notice = next(e.data for e in events if e.data.get("kind") == "group_column_input")
    assert notice["columns"] == ["trial"] and notice["importance"] > 0.5
    assert "ignored_columns" in notice["message"]


def test_a_group_that_counts_rows_is_named_when_the_validation_keeps_groups_apart(monkeypatch):
    from fione.engine import automl
    from fione.engine.config import Deadline
    from fione.engine.features import CategoryFrequency

    monkeypatch.setattr(
        automl, "select_groups", lambda *args, **kwargs: ([CategoryFrequency(["code"])], [])
    )
    df = _neighbouring_groups()
    df["code"] = np.random.default_rng(1).choice(list("abcde"), len(df))
    X, y = df.drop(columns="y"), df["y"].to_numpy()
    groups = pd.factorize(df["trial"])[0]
    grouped, shuffled = [], []
    for events, row_groups in ((grouped, groups), (shuffled, None)):
        config = TrainConfig(
            target="y", cv_group_column="trial" if row_groups is not None else None
        )
        AutoML(config, events.append)._engineer(X, y, "classification", 3, Deadline(60), row_groups)
    notice = next(e.data for e in grouped if e.data.get("kind") == "counts_in_validation")
    assert notice["groups"] == ["frequencies of categories"]
    assert "all the training rows" in notice["message"]
    assert "counts_in_validation" not in _kinds(shuffled)


def test_no_group_input_notice_when_the_group_column_is_left_out_or_not_relied_on():
    left_out, no_group = [], []
    options = dict(families=["LightGBM"], target="y", max_models=1, nfolds=3)
    _fit(
        _neighbouring_groups(),
        left_out,
        cv_group_column="trial",
        ignored_columns=["trial"],
        **options,
    )
    _fit(_neighbouring_groups(), no_group, **options)
    assert "group_column_input" not in _kinds(left_out)
    assert "group_column_input" not in _kinds(no_group)


def _trend_table(n=900, copy=True):
    rng = np.random.default_rng(0)
    df = pd.DataFrame({"day": np.arange(n), "x": rng.normal(size=n)})
    df["y"] = 0.05 * df["day"] + df["x"] + rng.normal(0, 0.3, n)
    return df.assign(week_no=df["day"] // 7) if copy else df


def test_a_time_counter_is_not_an_input_when_another_input_moves_with_time():
    events = []
    df = _trend_table()
    model = _fit(
        df,
        events,
        target="y",
        families=["LightGBM"],
        max_models=1,
        nfolds=3,
        time_column="day",
    )
    assert "day" not in model.prep.columns and "week_no" in model.prep.columns
    (notice,) = [e.data for e in events if e.data.get("kind") == "time_trend_left_out"]
    assert notice["columns"] == ["day"] and notice["carriers"] == ["week_no"]
    later = df.drop(columns=["day", "y"]).head(20)
    assert len(model.predict(later)) == 20  # the counter is not needed to predict


def test_the_notice_of_a_whole_number_date_time_column_names_the_linear_models():
    events = []
    df = _trend_table(copy=False)
    days = pd.Timestamp("2015-07-01") + pd.to_timedelta(df["day"], unit="D")
    df["week_no"] = df["day"] // 7
    df["day"] = days.dt.strftime("%Y%m%d").astype("int64")
    _fit(
        df,
        events,
        target="y",
        families=["LightGBM"],
        max_models=1,
        nfolds=3,
        time_column="day",
    )
    (notice,) = [e.data for e in events if e.data.get("kind") == "time_trend_left_out"]
    assert "'day'" in notice["message"] and "by the linear models" in notice["message"]


def test_a_time_counter_is_an_input_when_nothing_else_moves_with_time():
    events = []
    model = _fit(
        _trend_table(copy=False),
        events,
        target="y",
        families=["LightGBM"],
        max_models=1,
        nfolds=3,
        time_column="day",
    )
    assert "day" in model.prep.columns
    assert not [e for e in events if e.data.get("kind") == "time_trend_left_out"]


def _runs(n=1_200, run=100, seed=0):
    """A class that holds for a run of rows and then flips: the row before has its class."""
    rng = np.random.default_rng(seed)
    labels = np.arange(n) // run % 2
    df = pd.DataFrame({"x": rng.normal(size=n) + labels, "z": rng.normal(size=n)})
    df["y"] = labels
    return df


def _class_runs_hints(df, **config):
    events = []
    options = dict(target="y", families=["LightGBM"], max_models=1, nfolds=3)
    _fit(df, events, feature_engineering=False, **options, **config)
    return [e for e in events if e.data.get("kind") == "ordered_target"]


def test_a_class_that_holds_for_runs_of_rows_is_pointed_out_unless_the_order_is_given():
    (hint,) = _class_runs_hints(_runs())
    assert hint.data["correlation"] > 0.8 and "agreement" in hint.data["message"]
    assert "cv_group_column" in hint.data["message"]
    assert not _class_runs_hints(_runs().assign(when=np.arange(1_200)), time_column="when")
    shuffled = _runs().sample(frac=1, random_state=0).reset_index(drop=True)
    assert not _class_runs_hints(shuffled)


def _reviews(n=1500, copies=0.2, seed=0):
    """Rows of a text of 30 words and a label that follows the text, a share of them posted twice
    with a label that differs a little."""
    rng = np.random.default_rng(seed)
    words = np.array([f"word{i}" for i in range(400)])
    texts = [" ".join(rng.choice(words, 30)) for _ in range(n)]
    score = np.array([sum(int(w[4:]) for w in t.split()) / 30 for t in texts])
    df = pd.DataFrame({"review": texts, "score": score + rng.normal(0, 5, n)})
    again = df.sample(int(n * copies), random_state=1).assign(score=lambda d: d.score + 1.0)
    return pd.concat([df, again]).sample(frac=1, random_state=2).reset_index(drop=True)


def _repeated_texts_events(df, **config):
    events = []
    prep = Prep().fit(df.drop(columns="score"))
    AutoML(TrainConfig(target="score", **config), events.append)._notice_repeated_texts(
        prep, df.drop(columns="score")
    )
    return [e.data for e in events if e.data.get("kind") == "repeated_texts"]


def test_a_text_on_several_rows_is_named_when_the_validation_shuffles_the_rows():
    (notice,) = _repeated_texts_events(_reviews())
    assert notice["columns"] == ["review"] and 0.3 < notice["share"] < 0.4  # both rows of a pair
    assert "'review'" in notice["message"] and "cv_group_column" in notice["message"]


def test_no_repeated_texts_notice_for_new_texts_a_few_copies_or_labels_that_repeat():
    assert not _repeated_texts_events(_reviews(copies=0.0))
    assert not _repeated_texts_events(_reviews(copies=0.01))  # 2 % of the rows
    labels = pd.DataFrame(
        {"kind": np.random.default_rng(0).choice(["red", "white", "rosé"], 1500), "score": 0.0}
    )
    assert not _repeated_texts_events(labels)  # a label repeats by nature, it is not prose


def test_no_repeated_texts_notice_for_a_sparse_column_or_phrases_that_every_row_repeats():
    rng = np.random.default_rng(0)
    words = np.array([f"word{i}" for i in range(400)])
    # 1,000 filled rows of 20,000, 60 of them copies: 0.3 % of the rows
    texts = [" ".join(rng.choice(words, 30)) for _ in range(940)]
    filled = texts + texts[:60]
    sparse = pd.DataFrame({"review": filled + [None] * 19_000, "score": 0.0})
    assert not _repeated_texts_events(sparse)
    # 1,040 phrases of a few words, 4 rows each: a label, not a copy
    phrases = [" ".join(rng.choice(words, 5)) for _ in range(1_040)]
    titles = pd.DataFrame({"title": np.repeat(phrases, 4), "score": 0.0})
    assert not _repeated_texts_events(titles)


def test_the_repeated_texts_notice_is_made_by_a_run_and_not_beside_the_notices_for_groups():
    events = []
    _fit(
        _reviews(),
        events,
        families=["LightGBM"],
        target="score",
        max_models=1,
        feature_engineering=False,
    )
    assert "repeated_texts" in _kinds(events)
    grouped = []
    df = _reviews().assign(g=lambda d: np.arange(len(d)) % 50)
    _fit(
        df,
        grouped,
        families=["LightGBM"],
        target="score",
        max_models=1,
        feature_engineering=False,
        cv_group_column="g",
    )
    assert "repeated_texts" not in _kinds(grouped)


def test_no_repeated_texts_notice_when_the_rows_are_already_named_as_belonging_together(
    monkeypatch,
):
    monkeypatch.setattr(AutoML, "_notice_repeated_values", lambda self, prep, X: True)
    events = []
    _fit(
        _reviews(),
        events,
        families=["LightGBM"],
        target="score",
        max_models=1,
        feature_engineering=False,
    )
    assert "repeated_texts" not in _kinds(events)


def test_no_repeated_texts_notice_beside_the_notice_for_number_columns_that_repeat_together(
    monkeypatch,
):
    monkeypatch.setattr(AutoML, "_notice_repeated_rows", lambda self, prep, X: True)
    events = []
    _fit(
        _reviews(),
        events,
        families=["LightGBM"],
        target="score",
        max_models=1,
        feature_engineering=False,
    )
    assert "repeated_texts" not in _kinds(events)


def _stores(closed=True, seed=0):
    """30 stores over 120 days; store 3 sells nothing from day 40 to day 79 when ``closed``."""
    rng = np.random.default_rng(seed)
    df = pd.DataFrame([(s, d) for s in range(30) for d in range(120)], columns=["store", "day"])
    df["date"] = pd.Timestamp("2021-01-01") + pd.to_timedelta(df["day"], unit="D")
    df["x"] = rng.normal(size=len(df))
    df["y"] = rng.poisson(5 + df["store"] % 4, len(df)).astype(float)
    if closed:
        df.loc[(df["store"] == 3) & df["day"].between(40, 79), "y"] = 0.0
    return df.drop(columns="day")


def test_a_stretch_of_zero_targets_of_a_value_is_pointed_out_with_its_dates():
    events = []
    df = _stores()
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        task="regression",
        max_models=1,
        time_column="date",
        ignored_columns=["date"],
    )
    found = [
        e.data for e in events if e.type == "notice" and e.data.get("kind") == "zero_stretches"
    ]
    assert len(found) == 1 and found[0]["columns"] == ["store"] and found[0]["rows"] == [40]
    assert "such as 3 from 2021-02-10 to 2021-03-21" in found[0]["message"]


def test_zeros_at_the_start_or_end_of_a_value_or_usual_for_it_are_not_pointed_out():
    df = _stores(closed=False)
    df.loc[(df["store"] == 4) & (df["date"] < "2021-02-10"), "y"] = 0.0  # opened later
    df.loc[(df["store"] == 5) & (df["date"] > "2021-03-21"), "y"] = 0.0  # closed for good
    # store 6 sells only one week in four: zero is usual for it, a long stretch included
    weeks = (df["date"] - df["date"].min()).dt.days // 7
    df.loc[(df["store"] == 6) & ((weeks % 4 != 0) | weeks.between(4, 7)), "y"] = 0.0
    events = []
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        task="regression",
        max_models=1,
        time_column="date",
        ignored_columns=["date"],
    )
    assert not [e for e in events if e.type == "notice" and e.data.get("kind") == "zero_stretches"]


def test_a_target_that_is_mostly_zero_is_not_pointed_out():
    df = _stores(closed=True)
    df.loc[df.sample(frac=0.9, random_state=0).index, "y"] = 0.0
    events = []
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        task="regression",
        max_models=1,
        time_column="date",
        ignored_columns=["date"],
    )
    assert not [e for e in events if e.type == "notice" and e.data.get("kind") == "zero_stretches"]


def test_scattered_zero_targets_and_a_value_that_never_sells_are_not_pointed_out():
    df = _stores(closed=False)
    df.loc[df.sample(frac=0.3, random_state=0).index, "y"] = 0.0  # zeros here and there
    df.loc[df["store"] == 7, "y"] = 0.0  # one store that never sells: nothing to compare with
    events = []
    _fit(
        df,
        events,
        families=["LightGBM"],
        target="y",
        task="regression",
        max_models=1,
        time_column="date",
        ignored_columns=["date"],
    )
    assert not [e for e in events if e.type == "notice" and e.data.get("kind") == "zero_stretches"]


def test_a_closed_day_of_an_hourly_table_is_not_a_stretch_and_a_store_is_told_once():
    rng = np.random.default_rng(0)
    hours = pd.date_range("2021-01-01", periods=24 * 60, freq="h")
    df = pd.DataFrame([(s, h) for s in range(6) for h in hours], columns=["store", "when"])
    df["city"] = df["store"].map({0: "a", 1: "a", 2: "b", 3: "b", 4: "c", 5: "d"})
    df["y"] = rng.poisson(20, len(df)).astype(float)
    day = (df["when"] >= "2021-01-20") & (df["when"] < "2021-01-21")
    df.loc[(df["store"] == 1) & day, "y"] = 0.0  # 24 hours: one closed day
    events = []
    model = automl_module.AutoML(TrainConfig(target="y", task="regression"), events.append)
    model._notice_zero_stretches(df, df.drop(columns="y"), df["y"].to_numpy(), "when")
    assert not events
    weeks = (df["when"] >= "2021-02-01") & (df["when"] < "2021-02-20")
    df.loc[(df["store"] == 5) & weeks, "y"] = 0.0  # 19 days; store 5 is the only one of city d
    model._notice_zero_stretches(df, df.drop(columns="y"), df["y"].to_numpy(), "when")
    assert len(events) == 1 and events[0].data["columns"] == ["store"]
    assert events[0].data["stretches"] == [1]


def _zero_notice(df, column="when"):
    events = []
    model = automl_module.AutoML(TrainConfig(target="y", task="regression"), events.append)
    model._notice_zero_stretches(df, df.drop(columns="y"), df["y"].to_numpy(), column)
    return [e.data for e in events if e.data.get("kind") == "zero_stretches"]


def _store_days(stores=4, items=4, days=365, seed=0):
    rng = np.random.default_rng(seed)
    when = pd.date_range("2021-01-01", periods=days)
    df = pd.DataFrame(
        [(s, i, d) for s in range(stores) for i in range(items) for d in when],
        columns=["store", "item", "when"],
    )
    df["y"] = rng.poisson(20, len(df)).astype(float)
    return df


def test_unrelated_stretches_on_the_same_dates_are_each_told():
    df = _store_days()
    stretch = df["when"].between("2021-04-11", "2021-06-09")
    df.loc[(df["store"] == 0) & stretch, "y"] = 0.0
    df.loc[(df["item"] == 2) & stretch, "y"] = 0.0
    found = _zero_notice(df)
    assert len(found) == 1 and sorted(found[0]["columns"]) == ["item", "store"]


def test_stores_closed_together_are_not_told_again_under_their_cities():
    df = _store_days(stores=30, items=1, days=200)
    df["city"] = df["store"] // 2
    df.loc[df["when"].between("2021-04-11", "2021-05-10"), "y"] = 0.0
    found = _zero_notice(df)
    assert len(found) == 1 and found[0]["columns"] == ["store"] and found[0]["stretches"] == [30]


def test_a_closure_is_told_beside_a_weekly_closing_day_and_two_closures_are_both_told():
    df = _store_days(stores=4, items=1)
    df.loc[df["when"].dt.day_of_week == 6, "y"] = 0.0  # every store closes on Sundays
    df.loc[(df["store"] == 3) & df["when"].between("2021-04-11", "2021-06-09"), "y"] = 0.0
    found = _zero_notice(df)
    assert len(found) == 1 and found[0]["stretches"] == [1]
    df = _store_days(stores=4, items=1)
    for first, last in (("2021-02-20", "2021-03-31"), ("2021-07-20", "2021-08-28")):
        df.loc[(df["store"] == 3) & df["when"].between(first, last), "y"] = 0.0
    found = _zero_notice(df)
    assert len(found) == 1 and found[0]["stretches"] == [2]
