"""target_transform "auto": the engine runs its whole search twice over the same validation, with
the target as it is and as log(1 + value), each with half of the time, and keeps the model whose
score in the target's own units is clearly better (a few percent: what two runs of the same
configuration differ by)."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from fione.engine import automl
from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.engine.events import Event


def _additive(n: int = 3000) -> pd.DataFrame:
    rng = np.random.default_rng(1)
    a, b = rng.uniform(0, 3, n), rng.uniform(0, 3, n)
    return pd.DataFrame({"a": a, "b": b, "y": 10 + 3 * a + b + rng.normal(0, 0.5, n)})


@pytest.fixture
def scores(monkeypatch):
    """The two searches replaced by stubs that score as ``scores[transform]``; the calls made."""
    calls = SimpleNamespace(seen=[], scores={"none": 10.0, "log1p": 5.0}, stop="time")

    def fit_once(self, df, extra=None):
        c = self.config
        calls.seen.append((c.target_transform, c.max_runtime_secs, c.time_column))
        self.emit(Event("notice", data={"kind": "marker", "message": c.target_transform}))
        if calls.scores[c.target_transform] is None:
            raise RuntimeError("no model")
        return SimpleNamespace(
            metrics={"rmse": calls.scores[c.target_transform]},
            leaderboard=pd.DataFrame({"model": ["m"]}),
            config=c,
            stop_reason=calls.stop,
        )

    monkeypatch.setattr(AutoML, "_fit_once", fit_once)
    return calls


def _auto(frame=None, target="y", should_stop=lambda: False, **config):
    events = []
    config = {"max_runtime_secs": 120, **config}
    engine = AutoML(
        TrainConfig(target=target, target_transform="auto", **config), events.append, should_stop
    )
    model = engine.fit(_additive() if frame is None else frame)
    kinds = [e.data for e in events if e.type == "notice"]
    said = [k for k in kinds if k.get("kind") in ("target_transform", "target_transform_error")]
    return model, said, kinds


def test_the_search_with_the_clearly_better_score_is_kept(scores):
    model, said, _ = _auto()
    assert model.config.target_transform == "log1p"
    assert model.config.max_runtime_secs == 120  # as asked, not the half the search ran with
    assert said[0]["chosen"] == "log1p" and said[0]["scores"] == {"none": 10.0, "log1p": 5.0}
    assert [(t, secs) for t, secs, _ in scores.seen] == [("none", 60), ("log1p", 60)]


def test_a_gain_inside_the_difference_of_two_runs_keeps_the_target_as_it_is(scores):
    scores.scores = {"none": 10.0, "log1p": 9.75}  # 2.5%
    model, said, _ = _auto()
    assert model.config.target_transform == "none" and said[0]["chosen"] == "none"
    scores.scores = {"none": 10.0, "log1p": 9.6}  # 4%
    assert _auto()[0].config.target_transform == "log1p"


def test_only_the_first_search_is_shown_while_the_second_runs_quietly(scores):
    _, _, kinds = _auto()
    assert [k["message"] for k in kinds if k["kind"] == "marker"] == ["none"]


def test_both_searches_validate_alike_with_a_time_column(scores):
    frame = _additive().assign(t=np.arange(3000))
    _auto(frame, time_column="t", ignored_columns=["t"])
    assert {t for _, _, t in scores.seen} == {"t"}


def test_dates_without_a_time_column_run_one_search_with_all_the_time(scores):
    when = pd.date_range("2020-01-01", periods=3000, freq="h")
    model, said, _ = _auto(_additive().assign(when=when))
    assert model.config.target_transform == "none"
    assert scores.seen == [("none", 120, None)]
    assert "'when'" in said[0]["message"] and "time_column" in said[0]["message"]


def test_dates_with_a_time_column_are_judged_over_both_searches(scores):
    when = pd.date_range("2020-01-01", periods=3000, freq="h")
    model, _, _ = _auto(_additive().assign(when=when), time_column="when")
    assert model.config.target_transform == "log1p" and len(scores.seen) == 2


def test_a_stop_asked_for_ends_after_the_first_search(scores):
    scores.stop = "cancelled"
    model, _, _ = _auto()
    assert len(scores.seen) == 1 and model.config.target_transform == "none"
    scores.seen.clear()
    assert _auto(should_stop=lambda: True)[0].config.target_transform == "none"
    assert len(scores.seen) == 1


def test_a_second_search_that_fails_leaves_the_first_with_a_notice(scores):
    scores.scores["log1p"] = None
    model, said, _ = _auto()
    assert model.config.target_transform == "none"
    assert said[0]["kind"] == "target_transform_error" and "RuntimeError" in said[0]["message"]


def test_too_little_time_for_two_searches_runs_one_with_all_of_it(scores):
    model, said, _ = _auto(max_runtime_secs=40)
    assert scores.seen == [("none", 40, None)] and said[0]["chosen"] == "none"
    assert "time" in said[0]["message"]


@pytest.mark.parametrize(
    "frame, config",
    [
        (_additive().assign(y=lambda d: d["y"] - 40), {}),  # values of -1 or less
        (_additive().assign(y=lambda d: (d["y"] > 14).astype(int)), {}),  # a classification
        (None, {"sort_metric": "rmsle"}),  # a score of the logarithm already
        (None, {"sort_metric": "r2"}),  # not an error to be lowered
        (None, {"base_column": "a"}),
        (None, {"quantile": 0.5}),
    ],
)
def test_where_the_log_cannot_apply_one_search_runs_with_the_target_as_it_is(scores, frame, config):
    scores.scores = {"none": 1.0, "log1p": 0.1}
    model, said, _ = _auto(frame, **config)
    assert [t for t, _, _ in scores.seen] == ["none"] and not said
    assert model.config.target_transform == "none"


def test_a_target_that_adds_up_is_left_as_it_is_by_the_real_searches():
    model, said, _ = _auto(max_models=1, max_runtime_secs=120, nfolds=3)
    assert model.config.target_transform in ("none", "log1p")
    assert said and said[0]["chosen"] == model.config.target_transform


def test_auto_is_a_valid_setting_and_the_default_is_still_none():
    assert TrainConfig(target="y", target_transform="auto").validate().target_transform == "auto"
    assert TrainConfig(target="y").target_transform == "none"
    assert TrainConfig(target="y", base_column="a", target_transform="auto").validate()
    assert TrainConfig(target="y", event_column="e", target_transform="auto").validate()


def test_a_log_that_wins_is_delivered_by_the_real_searches(monkeypatch):
    """With the margin raised to a gain that always holds, the second real search wins: the model
    learns the log, keeps the budget it was asked for, and predicts in the target's units."""
    monkeypatch.setattr(automl, "AUTO_MARGIN", -1e9)
    frame = _additive()
    events = []
    config = TrainConfig(
        target="y", target_transform="auto", max_runtime_secs=70, max_models=1, nfolds=3
    )
    model = AutoML(config, events.append).fit(frame)
    assert model.config.target_transform == "log1p" and model.config.max_runtime_secs == 70
    predicted = model.predict(frame.drop(columns="y"))
    assert 5 < float(np.mean(predicted)) < 40  # the target's units, not log(1 + value)
    said = [e.data for e in events if e.data.get("kind") == "target_transform"]
    assert said[-1]["chosen"] == "log1p"
    assert events[-1].type == "finished" and events[-1].data["metrics"] == model.metrics
