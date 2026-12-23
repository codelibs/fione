"""Model families: their default parameters, search spaces and deadline-bounded fits.

Every ``fit`` checks ``deadline.expired()`` after each boosting iteration (ExtraTrees: between
rounds of trees sized from the measured throughput) and returns the model trained so far when it
fires, so a returned model always has at least one iteration. ``deadline`` needs ``expired()``
and ``remaining()``; the search passes an object that also reports cancellation as expiry.

The first *unit* of a fit (dataset construction plus the first iteration; for ExtraTrees the
first round of trees) cannot be interrupted, so ``fit`` refuses to start, raising
``DeadlineExceeded``, when less than ``UNIT_SAFETY`` times the family's unit time remains. The
unit time is the slowest one measured by this instance's earlier fits. Before the first fit on
more than ``PROBE_ROWS`` rows it is estimated from one unit on a ``PROBE_ROWS`` subsample,
scaled by n·log(n) (measured at 400k rows: right for ExtraTrees, 2-8x too high for boosting).

Still unprotected: that probe (about 0.1-0.3 s), the first fit on at most ``PROBE_ROWS`` rows,
and an iteration that runs slower than the measured ones. Callers should reserve headroom.

``fit_full`` trains the final model on all rows with a fixed number of rounds and no early
stopping. It refuses like ``fit``, with the unit scaled to the larger row count, and raises
``DeadlineExceeded`` instead of returning a model that is shorter than requested.

``size_bytes`` estimates a fitted model's pickled size from its tree and leaf counts (within
about 10% of the measured pickles; an upper bound for the boosting families).

Size caps (artifact target, spec 5.2): at most 2,000 boosting rounds with 50-round early
stopping, 256 leaves per tree, XGBoost depth 10, CatBoost depth 8; RandomForest and ExtraTrees
100 trees of at most 30 levels and 2,048 leaves; DeepLearning two layers of at most 256 units.

The families are LightGBM, XGBoost, CatBoost, RandomForest, ExtraTrees, Linear, DeepLearning
and TextLinear. Linear and DeepLearning read the ``linear`` view of Prep (one-hot,
standardised); their "rounds" are 1 and the epochs trained. TextLinear reads the ``text`` view
(the linear view and the prose columns as text) and learns the word weights on each training
fold, so its predictions out of fold are honest.

TextLinearWide, TextLinearChar and TextLinearPlain are variants of TextLinear for the late
phase of the search (``fione.engine.automl``): more words, word and character n-grams, and the
text view without the derived features. They differ from it only in what they read.

LinearBoost is a late family too: a linear model on the ``linear`` view and small trees boosted
from its margin. LinearOpen is the same on the ``linear_open`` view, which does not clip the
numbers, for a regression where a number has outliers that the target follows. LinearValues is the
same on the ``values`` view, whose linear part also has a column for each value of the numbers
whose values repeat. LightGBM, XGBoost and
CatBoost also start with a trial of very small trees (``starts``) and may choose them: trees of
two to four leaves can beat the defaults where the signal is mostly additive.

LightGBM_L1, XGBoost_L1 and CatBoost_L1 are the boosting families with an L1 objective: they
learn the median of the target, which a heavy-tailed target makes a better prediction for the
absolute error than the mean. They are late candidates too, for a regression ranked by MAE,
MEDAE or SMAPE.

LightGBM_Tweedie, XGBoost_Tweedie and CatBoost_Tweedie are the same families with a Tweedie
objective, late candidates for a target that is 0 or more and often exactly 0.
"""

import copy
import time
from typing import ClassVar

import joblib
import lightgbm as lgb
import numpy as np
import optuna
import pandas as pd
import xgboost as xgb
from catboost import CatBoostClassifier, CatBoostRegressor
from scipy import sparse
from scipy.special import softmax
from sklearn.ensemble import (
    ExtraTreesClassifier,
    ExtraTreesRegressor,
    RandomForestClassifier,
    RandomForestRegressor,
)
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.model_selection import train_test_split
from sklearn.neural_network import MLPClassifier, MLPRegressor
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from fione.engine.config import ConfigError, DeadlineExceeded
from fione.engine.embedding import EmbeddingSpec, embed_texts
from fione.engine.prep import LINEAR_LEVELS, MAX_LEVELS, Task, is_notation

MAX_ROUNDS = 2000
EARLY_STOPPING_ROUNDS = 50
MAX_LEAVES = 256
SMALL_DATA_ROWS = 20_000
SMALL_DATA_THREADS = 4
PROBE_ROWS = 20_000
UNIT_SAFETY = 1.2
# A text model's fold is refused on the probe's estimate only when that is more than this many
# times what the fold may take. The probe fits PROBE_ROWS rows and scales by n log n, but TF-IDF
# and a logistic regression grow slower than that: on 100,000 short texts it said 31 to 41 s a
# fold where a fold took 15 s (2.1 to 2.7 times), and the text model was refused a first trial
# that fitted with time to spare. Once a fold has run, its measured time decides, as for any family.
TEXT_PROBE_SLACK = 3.0
MEDIAN = 0.5  # the level of the L1 variants
TWEEDIE_POWER = 1.5  # the variance power of a first trial
# The strength of the penalty that suits a linear model falls with the number of columns (on a
# table of 5,000 columns the best ``C`` is near 1e-3, and the default 1 overfits badly): ``C`` is
# scaled by this many columns over the width of the table, on a table wider than that.
LINEAR_COLUMNS = 20
# A forest looks at ``max_features`` of the columns at every split. On a table wider than this the
# fraction is scaled down so that no more than about this many columns are looked at: a few
# hundred random columns find as good a split as thousands (on a table of thousands of sparse
# counts, better ones), and a trial takes a fraction of the time.
FOREST_COLUMNS = 300


def n_threads(n_rows: int) -> int:
    """Threads per fit: at most 4 below 20,000 rows, all physical cores otherwise.

    On small data, thread start-up and synchronisation cost more than the work they share (the
    spike's n_jobs=-1 managed one LightGBM trial in 8 s on 1.3k rows). ``joblib.cpu_count``
    honours container CPU limits.
    """
    cores = joblib.cpu_count(only_physical_cores=True)
    return min(cores, SMALL_DATA_THREADS) if n_rows < SMALL_DATA_ROWS else cores


class FamilySpec:
    """One model family for one task. ``fit``/``predict`` take the family's ``view`` of Prep."""

    name: ClassVar[str]
    view: ClassVar[
        str
    ]  # Prep method producing this family's input: tree, catboost, dense or linear
    defaults: ClassVar[dict]  # the first trial's parameters, keyed like ``space``
    # Trials that follow the defaults before the sampler chooses: points of ``space`` it would
    # reach late or never, such as trees far smaller than the defaults.
    starts: ClassVar[tuple[dict, ...]] = ()
    # False: the final model is the average of the fold models (with a time column it is refit)
    refit: ClassVar[bool] = True
    quantile_objective: ClassVar[bool] = False  # True: can learn a quantile of the target
    seeded: ClassVar[bool] = True  # False: the same fit gives the same model, whatever the seed
    median: ClassVar[bool] = False  # True: learns the median (level 0.5) unless a level is given
    log_link: ClassVar[bool] = False  # True: a regression whose margin is the log of the value
    # True: the first trees (a forest) or boosting rounds of a fitted model are a model too, made
    # by ``cut``; ``rounds`` counts them
    shrinkable: ClassVar[bool] = False
    opt_in: ClassVar[bool] = False  # True: searched only when the settings ask for it
    probe_slack: ClassVar[float] = 1.0  # the probe's estimate may exceed a fold's time this much
    # True: a late family whose first trial may take more than its share of the late time
    may_start_beyond_share: ClassVar[bool] = False
    # 1, -1 or 0 for each column of the view, set for a fit with monotone_constraints; only the
    # boosting families are searched then
    monotone: tuple[int, ...] | None = None
    # the view columns that may meet in a tree, set for an additive fit (LightGBM only)
    interactions: list[list[int]] | None = None

    def __init__(
        self,
        task: Task,
        n_classes: int,
        seed: int = 0,
        n_jobs: int = 1,
        quantile: float | None = None,
        embedding: EmbeddingSpec | None = None,
    ):
        quantile = MEDIAN if quantile is None and self.median else quantile
        self.embedding = embedding  # what TextEmbedding reads (the other families ignore it)
        if quantile is not None and not self.quantile_objective:
            raise ConfigError(f"{self.name} cannot learn a quantile")
        self.quantile = quantile  # the level of the regression's pinball loss; None: the mean
        self.task = task
        self.n_classes = n_classes
        self.seed = seed
        self.n_jobs = n_jobs
        self.unit_secs: float | None = None  # see the module docstring
        self._unit_rows = 0  # the training rows unit_secs applies to
        self._measured = False  # unit_secs comes from a real fit, not the probe
        self.fits = 0  # early-stopped fits so far, and how many of them the deadline cut short
        self.cut_fits = 0

    @property
    def classification(self) -> bool:
        return self.task == "classification"

    def space(self, trial: optuna.Trial) -> dict:
        raise NotImplementedError

    def fit(
        self,
        params: dict,
        X_tr: pd.DataFrame,
        y_tr: np.ndarray,
        X_va: pd.DataFrame,
        y_va: np.ndarray,
        deadline,
        sample_weight: np.ndarray | None = None,
    ):
        """A model early-stopped on the validation rows; ``sample_weight`` weights ``X_tr``."""
        if deadline.expired():
            raise DeadlineExceeded
        self.estimate_unit(params, X_tr, y_tr)
        need = self.fold_need()
        if need is not None and deadline.remaining() < need:
            raise DeadlineExceeded
        timer = _UnitTimer(deadline)
        model = self._fit(params, X_tr, y_tr, X_va, y_va, timer, sample_weight)
        self._note_unit(timer, len(X_tr))
        self.fits += 1
        self.cut_fits += timer.cut
        return model

    def fold_need(self) -> float | None:
        """The seconds a fold must have to start: the unit time with its margin, a text model's
        probed (not yet measured) one taken ``probe_slack`` times less."""
        if self.unit_secs is None:
            return None
        return UNIT_SAFETY * self.unit_secs / (1.0 if self._measured else self.probe_slack)

    def fit_full(
        self,
        params: dict,
        X: pd.DataFrame,
        y: np.ndarray,
        deadline,
        rounds: int,
        sample_weight: np.ndarray | None = None,
    ):
        """One model on all rows: ``rounds`` boosting rounds (ExtraTrees: the full forest)."""
        if deadline.expired():
            raise DeadlineExceeded
        if self.unit_secs is not None and self._unit_rows:
            n, m = max(len(X), 2), max(self._unit_rows, 2)
            unit = self.unit_secs * max(1.0, n * np.log(n) / (m * np.log(m)))
            if deadline.remaining() < UNIT_SAFETY * unit:
                raise DeadlineExceeded
        timer = _UnitTimer(deadline)
        model = self._fit(params, X, y, None, None, timer, sample_weight, rounds)
        self._note_unit(timer, len(X))
        if self.rounds(model) < self._full_rounds(rounds):
            raise DeadlineExceeded
        return model

    def release(self) -> None:
        """Free what the family keeps only for its search."""

    def estimate_unit(self, params: dict, X_tr: pd.DataFrame, y_tr: np.ndarray) -> None:
        """Probe the unit time before the first fit on more than ``PROBE_ROWS`` rows."""
        if self.unit_secs is None and len(X_tr) > PROBE_ROWS:
            self.unit_secs = self._probe(params, X_tr, y_tr)
            self._unit_rows = len(X_tr)

    def _note_unit(self, timer: "_UnitTimer", rows: int) -> None:
        if timer.unit is None:
            return
        if not self._measured or timer.unit > self.unit_secs:
            self.unit_secs, self._unit_rows = timer.unit, rows
        self._measured = True

    def _full_rounds(self, rounds: int) -> int:
        return rounds

    def rounds(self, model) -> int:
        """Boosting rounds the model predicts with (ExtraTrees: its trees)."""
        raise NotImplementedError

    def cut(self, model, keep: int):
        """A copy of ``model`` that predicts with its first ``keep`` rounds (or trees) only, as
        a model of that many would; ``model`` is not changed. For ``shrinkable`` families."""
        raise NotImplementedError

    def serving(self, model):
        """``model`` set up for the final artifact, where predictions must be reproducible."""
        return model

    def size_bytes(self, model) -> int:
        raise NotImplementedError

    def importance(self, model) -> np.ndarray:
        """Non-negative importance per feature, in view column order."""
        raise NotImplementedError

    @property
    def _outputs(self) -> int:
        """Values per leaf: one per class beyond binary, else one."""
        return self.n_classes if self.n_classes > 2 else 1

    def _probe(self, params: dict, X: pd.DataFrame, y: np.ndarray) -> float:
        """Estimated unit time on ``X``, from one unit on a subsample."""
        rows = np.random.default_rng(self.seed).choice(len(X), PROBE_ROWS, replace=False)
        if self.classification:  # keep every class: XGBoost needs the labels 0..k-1
            rows = np.union1d(rows, np.unique(y, return_index=True)[1])
        X_sub, y_sub = X.iloc[rows], y[rows]
        start = time.monotonic()
        self._fit(params, X_sub, y_sub, X_sub, y_sub, _Expired())
        n, m = len(X), len(rows)
        return (time.monotonic() - start) * n * np.log(n) / (m * np.log(m))

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        """Fit; training folds hold every class (stratified folds), as XGBoost requires.

        Without validation rows (``X_va is None``) there is no early stopping and boosting runs
        ``rounds`` rounds.
        """
        raise NotImplementedError

    def _predict_options(self) -> dict:
        """Keyword arguments for the library's predict calls."""
        return {}

    def predict(self, model, X: pd.DataFrame) -> np.ndarray:
        """Class probabilities of shape (n, n_classes), or values of shape (n,) for regression."""
        options = self._predict_options()
        if not self.classification:
            return np.asarray(model.predict(X, **options), dtype=float)
        proba = np.asarray(model.predict_proba(X, **options), dtype=float)
        if proba.shape[1] == self.n_classes:
            return proba
        full = np.zeros((len(X), self.n_classes))  # a class missing from the training fold
        full[:, np.asarray(model.classes_, dtype=int)] = proba
        return full


class _Expired:
    """A deadline that has passed: the fit stops after its first unit."""

    def expired(self) -> bool:
        return True

    def remaining(self) -> float:
        return 0.0


class _UnitTimer:
    """Passes a deadline through, noting when the fit first consults it: after its first unit."""

    def __init__(self, deadline):
        self.deadline = deadline
        self.start = time.monotonic()
        self.unit: float | None = None
        self.cut = False  # the fit asked whether the deadline had passed, and it had

    def _note(self) -> None:
        if self.unit is None:
            self.unit = time.monotonic() - self.start

    def expired(self) -> bool:
        self._note()
        self.cut = self.deadline.expired() or self.cut
        return self.cut

    def remaining(self) -> float:
        self._note()
        return self.deadline.remaining()


class _LightGBMDeadline:
    def __init__(self, deadline):
        self.deadline = deadline

    def __call__(self, env) -> None:
        if self.deadline.expired():
            raise lgb.callback.EarlyStopException(env.iteration, env.evaluation_result_list)


class LightGBM(FamilySpec):
    name = "LightGBM"
    view = "tree"
    quantile_objective = True
    shrinkable = True
    defaults = {
        "learning_rate": 0.05,
        "num_leaves": 31,
        "min_child_samples": 20,
        "colsample_bytree": 0.8,
        "subsample": 0.8,
        "reg_lambda": 1.0,
    }
    starts = (
        {
            "learning_rate": 0.1,
            "num_leaves": 4,
            "min_child_samples": 100,
            "colsample_bytree": 0.6,
            "subsample": 0.8,
            "reg_lambda": 10.0,
        },
    )

    def space(self, trial):
        return {
            "learning_rate": trial.suggest_float("learning_rate", 0.01, 0.3, log=True),
            "num_leaves": trial.suggest_int("num_leaves", 2, MAX_LEAVES, log=True),
            "min_child_samples": trial.suggest_int("min_child_samples", 5, 100),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.5, 1.0),
            "subsample": trial.suggest_float("subsample", 0.5, 1.0),
            "reg_lambda": trial.suggest_float("reg_lambda", 1e-3, 10.0, log=True),
        }

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        cls = lgb.LGBMClassifier if self.classification else lgb.LGBMRegressor
        objective = (
            {} if self.quantile is None else {"objective": "quantile", "alpha": self.quantile}
        )
        if self.monotone:
            objective["monotone_constraints"] = list(self.monotone)
        if self.interactions:
            objective["interaction_constraints"] = self.interactions
        model = cls(
            **objective,
            n_estimators=MAX_ROUNDS if X_va is not None else rounds,
            subsample_freq=1,
            n_jobs=self.n_jobs,
            random_state=self.seed,
            verbose=-1,
            **params,
        )
        callbacks = [_LightGBMDeadline(deadline)]
        evaluation = {}
        if X_va is not None:
            callbacks.insert(0, lgb.early_stopping(EARLY_STOPPING_ROUNDS, verbose=False))
            evaluation = {"eval_X": (X_va,), "eval_y": (y_va,)}
        model.fit(X_tr, y_tr, sample_weight=sample_weight, callbacks=callbacks, **evaluation)
        return model

    def rounds(self, model) -> int:
        # best_iteration_ is 0 without early stopping; a deadline stop sets it to the rounds done.
        return int(model.best_iteration_ or model.booster_.current_iteration())

    def cut(self, model, keep: int):
        # boosting adds each round to the ones before: its first rounds are the model it was then
        cut = copy.copy(model)
        booster = lgb.Booster(model_str=model.booster_.model_to_string(num_iteration=keep))
        booster.best_iteration = keep
        cut._Booster, cut._best_iteration = booster, keep
        return cut

    def size_bytes(self, model) -> int:
        return model.booster_.num_trees() * model.get_params()["num_leaves"] * 120

    def importance(self, model) -> np.ndarray:
        return np.asarray(model.booster_.feature_importance(importance_type="gain"), dtype=float)


class OffsetBoost:
    """A linear model and the small trees boosted from its margin: the prediction is the sum of
    the two in margin space (logits, or the value for regression). The trees read ``columns`` of
    the view (all of it if None)."""

    columns = None  # class default: models pickled before it existed read the whole view

    def __init__(self, linear, booster, classification: bool, columns=None):
        self.linear = linear
        self.booster = booster
        self.classification = classification
        self.columns = columns
        self.classes_ = getattr(booster, "classes_", None)
        self.baseline_ = linear.baseline_

    def margin(self, X: pd.DataFrame) -> np.ndarray:
        base = self.linear.decision_function(X) if self.classification else self.linear.predict(X)
        return base + self.booster.predict(self.trees_view(X), raw_score=True)

    def trees_view(self, X: pd.DataFrame) -> pd.DataFrame:
        return X if self.columns is None else X[self.columns]

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        margin = self.margin(X)
        if margin.ndim == 1:
            positive = 1.0 / (1.0 + np.exp(-margin))
            return np.column_stack([1.0 - positive, positive])
        return softmax(margin, axis=1)

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        return self.margin(X)


class LinearBoost(LightGBM):
    """Small trees boosted from a linear model's margin (LightGBM's ``init_score``), on the
    linear view. Where the signal is mostly additive (the rates of the values of a column, the
    levels of a category) the linear model carries most of it, and trees of a few leaves add the
    interactions it misses; large trees on the same inputs mostly fit noise. The linear model is
    fitted on the training rows themselves, as a regularised linear model with few parameters
    fits little noise. A late candidate."""

    name = "LinearBoost"
    view = "linear"
    quantile_objective = False
    cost = 2.0
    reference = "Linear"
    keeps_share = False  # a family of its own: Linear runs in the base time like the others
    defaults = {
        "C": 1.0,
        "learning_rate": 0.1,
        "num_leaves": 4,
        "min_child_samples": 100,
        "colsample_bytree": 0.7,
        "subsample": 0.8,
        "reg_lambda": 10.0,
    }
    starts = ()

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return True

    @classmethod
    def coef_bytes(cls, prep, outputs: int) -> int:
        return prep.linear_width * max(1, outputs) * 8 + 1024

    def space(self, trial):
        return {
            "C": trial.suggest_float("C", 1e-3, 1e2, log=True),
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.3, log=True),
            "num_leaves": trial.suggest_int("num_leaves", 2, 16, log=True),
            "min_child_samples": trial.suggest_int("min_child_samples", 20, 500, log=True),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.4, 1.0),
            "subsample": trial.suggest_float("subsample", 0.5, 1.0),
            "reg_lambda": trial.suggest_float("reg_lambda", 1e-3, 30.0, log=True),
        }

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        params = dict(params)
        c = params.pop("C")
        linear, columns = self._fit_linear(c, X_tr, y_tr, sample_weight)
        deadline.remaining()  # consulted once, so that the unit time is measured (see ``fit``)

        def offset(X):
            return linear.decision_function(X) if self.classification else linear.predict(X)

        def trees(X):
            return X if columns is None else X[columns]

        cls = lgb.LGBMClassifier if self.classification else lgb.LGBMRegressor
        booster = cls(
            n_estimators=MAX_ROUNDS if X_va is not None else rounds,
            subsample_freq=1,
            n_jobs=self.n_jobs,
            random_state=self.seed,
            verbose=-1,
            **params,
        )
        callbacks = [_LightGBMDeadline(deadline)]
        evaluation = {}
        if X_va is not None:
            callbacks.insert(0, lgb.early_stopping(EARLY_STOPPING_ROUNDS, verbose=False))
            evaluation = {
                "eval_X": (trees(X_va),),
                "eval_y": (y_va,),
                "eval_init_score": [offset(X_va)],
            }
        booster.fit(
            trees(X_tr),
            y_tr,
            sample_weight=sample_weight,
            init_score=offset(X_tr),
            callbacks=callbacks,
            **evaluation,
        )
        return OffsetBoost(linear, booster, self.classification, columns)

    def _linear_model(self, c: float):
        if self.classification:
            return LogisticRegression(C=c, max_iter=Linear.max_iter)
        return Ridge(alpha=1.0 / c)

    def _fit_linear(self, c: float, X, y, sample_weight):
        """The fitted linear model and the columns the trees read (None: all of the view)."""
        linear = self._linear_model(c)
        linear.fit(X, y, sample_weight=sample_weight)
        linear.baseline_ = X.to_numpy(np.float64).mean(axis=0)
        return linear, None

    def rounds(self, model) -> int:
        return super().rounds(model.booster)

    def cut(self, model, keep: int):
        cut = copy.copy(model)
        cut.booster = super().cut(model.booster, keep)
        return cut

    def size_bytes(self, model) -> int:
        return super().size_bytes(model.booster) + model.linear.coef_.size * 8 + 1024

    def importance(self, model) -> np.ndarray:
        trees = by_feature(super().importance(model.booster), list(model.booster.feature_name_))
        weight = by_feature(
            np.abs(np.atleast_2d(model.linear.coef_)).sum(axis=0), list(model.booster.feature_name_)
        )
        # Gains and coefficients are in different units: each part counts for half.
        return sum(
            (part / part.sum() for part in (trees, weight) if part.sum() > 0), np.zeros(len(trees))
        )


class _XGBoostDeadline(xgb.callback.TrainingCallback):
    def __init__(self, deadline):
        super().__init__()
        self.deadline = deadline

    def after_iteration(self, model, epoch, evals_log) -> bool:
        return self.deadline.expired()


class XGBoost(FamilySpec):
    name = "XGBoost"
    shrinkable = True
    view = "tree"
    quantile_objective = True
    defaults = {
        "learning_rate": 0.05,
        "max_depth": 6,
        "min_child_weight": 1.0,
        "colsample_bytree": 0.8,
        "subsample": 0.8,
        "reg_lambda": 1.0,
    }
    starts = (
        {
            "learning_rate": 0.1,
            "max_depth": 2,
            "min_child_weight": 5.0,
            "colsample_bytree": 0.6,
            "subsample": 0.8,
            "reg_lambda": 10.0,
        },
    )

    def space(self, trial):
        return {
            "learning_rate": trial.suggest_float("learning_rate", 0.01, 0.3, log=True),
            "max_depth": trial.suggest_int("max_depth", 2, 10),
            "min_child_weight": trial.suggest_float("min_child_weight", 0.5, 20.0, log=True),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.5, 1.0),
            "subsample": trial.suggest_float("subsample", 0.5, 1.0),
            "reg_lambda": trial.suggest_float("reg_lambda", 1e-3, 10.0, log=True),
        }

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        cls = xgb.XGBClassifier if self.classification else xgb.XGBRegressor
        stopping = X_va is not None
        objective = (
            {}
            if self.quantile is None
            else {"objective": "reg:quantileerror", "quantile_alpha": self.quantile}
        )
        if self.monotone:
            objective["monotone_constraints"] = self.monotone
        model = cls(
            **objective,
            n_estimators=MAX_ROUNDS if stopping else rounds,
            early_stopping_rounds=EARLY_STOPPING_ROUNDS if stopping else None,
            max_leaves=MAX_LEAVES,
            tree_method="hist",
            enable_categorical=True,
            n_jobs=self.n_jobs,
            random_state=self.seed,
            verbosity=0,
            callbacks=[_XGBoostDeadline(deadline)],
            **params,
        )
        evaluation = {"eval_set": [(X_va, y_va)]} if stopping else {}
        model.fit(X_tr, y_tr, sample_weight=sample_weight, verbose=False, **evaluation)
        # XGBoost keeps constructor callbacks; ours holds the deadline, which may not pickle.
        model.set_params(callbacks=None)
        return model

    def rounds(self, model) -> int:
        try:
            return int(model.best_iteration) + 1
        except AttributeError:  # trained without early stopping
            return int(model.get_booster().num_boosted_rounds())

    def cut(self, model, keep: int):
        cut = copy.copy(model)
        booster = model.get_booster()[:keep]  # a new booster of the first rounds
        booster.set_attr(best_iteration=str(keep - 1))  # what predict and ``rounds`` read
        cut._Booster = booster
        return cut

    def size_bytes(self, model) -> int:
        trees = model.get_booster().num_boosted_rounds() * self._outputs
        leaves = min(2 ** model.get_params()["max_depth"], MAX_LEAVES)
        return trees * leaves * 2 * 30

    def importance(self, model) -> np.ndarray:
        booster = model.get_booster()
        gains = booster.get_score(importance_type="total_gain")
        return np.array([gains.get(name, 0.0) for name in booster.feature_names], dtype=float)


class _CatBoostDeadline:
    def __init__(self, deadline):
        self.deadline = deadline

    def after_iteration(self, info) -> bool:
        return not self.deadline.expired()  # False stops training


class CatBoost(FamilySpec):
    name = "CatBoost"
    shrinkable = True
    view = "catboost"
    quantile_objective = True
    defaults = {"learning_rate": 0.05, "depth": 6, "l2_leaf_reg": 3.0}
    starts = ({"learning_rate": 0.1, "depth": 2, "l2_leaf_reg": 10.0},)

    def space(self, trial):
        return {
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.3, log=True),
            "depth": trial.suggest_int("depth", 2, 8),
            "l2_leaf_reg": trial.suggest_float("l2_leaf_reg", 1.0, 20.0, log=True),
        }

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        cls = CatBoostClassifier if self.classification else CatBoostRegressor
        stopping = X_va is not None
        objective = (
            {} if self.quantile is None else {"loss_function": f"Quantile:alpha={self.quantile}"}
        )
        if self.monotone:
            objective["monotone_constraints"] = list(self.monotone)
            # a category combined with another column puts that column's values into a feature
            # no constraint covers, and the predictions can then fall along it
            objective["max_ctr_complexity"] = 1
        model = cls(
            **objective,
            iterations=MAX_ROUNDS if stopping else rounds,
            early_stopping_rounds=EARLY_STOPPING_ROUNDS if stopping else None,
            thread_count=self.n_jobs,
            random_seed=self.seed,
            verbose=0,
            allow_writing_files=False,
            **params,
        )
        categorical = [i for i, dtype in enumerate(X_tr.dtypes) if dtype is np.dtype(object)]
        model.fit(
            X_tr,
            y_tr,
            cat_features=categorical,
            sample_weight=sample_weight,
            eval_set=(X_va, y_va) if stopping else None,
            callbacks=[_CatBoostDeadline(deadline)],
        )
        return model

    def _predict_options(self) -> dict:
        # CatBoost takes its threads per call; its default (-1) is every core.
        return {"thread_count": self.n_jobs}

    def rounds(self, model) -> int:
        return int(model.tree_count_)  # shrunk to the best iteration after early stopping

    def cut(self, model, keep: int):
        cut = model.copy()
        cut.shrink(ntree_end=keep)  # in place, on the copy
        return cut

    def size_bytes(self, model) -> int:
        leaves = 2 ** model.get_params()["depth"]
        return model.tree_count_ * leaves * (16 + 8 * self._outputs)

    def importance(self, model) -> np.ndarray:
        return np.asarray(model.get_feature_importance(), dtype=float)


class Forest(FamilySpec):
    """A scikit-learn forest grown in rounds of trees, within the deadline (``warm_start``)."""

    view = "dense"
    n_trees = 100
    max_depth = 30
    max_leaf_nodes = 2048
    classifier: ClassVar[type]
    regressor: ClassVar[type]
    extra: ClassVar[dict] = {}  # constructor arguments that make the family what it is
    shrinkable = True
    scale = 1.0  # of ``max_features``, on a wide table (``fit_width``)

    def fit_width(self, n_features: int) -> None:
        """Scale ``max_features`` down for a table of ``n_features`` columns (FOREST_COLUMNS)."""
        self.scale = min(1.0, FOREST_COLUMNS / max(n_features, 1))
        self.defaults = {
            **self.defaults,
            "max_features": type(self).defaults["max_features"] * self.scale,
        }

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        cls = self.classifier if self.classification else self.regressor
        chunk = self.n_jobs  # one tree per thread: measures throughput at the smallest granularity
        model = cls(
            n_estimators=min(chunk, self.n_trees),
            max_depth=self.max_depth,
            max_leaf_nodes=self.max_leaf_nodes,
            warm_start=True,
            n_jobs=self.n_jobs,
            random_state=self.seed,
            **self.extra,
            **params,
        )
        while True:
            start = time.monotonic()
            added = model.n_estimators - len(getattr(model, "estimators_", []))
            model.fit(X_tr, y_tr, sample_weight=sample_weight)
            steps = -(-added // chunk)  # a round grows one tree per thread
            per_round = max((time.monotonic() - start) / steps, 1e-3)
            affordable = int(deadline.remaining() / per_round) * chunk
            grow = min(self.n_trees - model.n_estimators, affordable, 4 * chunk)
            if grow < 1 or deadline.expired():
                return model
            model.set_params(n_estimators=model.n_estimators + grow)

    def _full_rounds(self, rounds: int) -> int:
        return self.n_trees

    def serving(self, model):
        # Threads add up the trees' outputs in varying order, which changes the last bits.
        return model.set_params(n_jobs=1)

    def rounds(self, model) -> int:
        return len(model.estimators_)

    def tree_sizes(self, model) -> list[int]:
        # sklearn stores 64 bytes per node plus a float64 value per output and class.
        trees = [estimator.tree_ for estimator in model.estimators_]
        return [tree.node_count * (64 + 8 * tree.value[0].size) for tree in trees]

    def size_bytes(self, model) -> int:
        return sum(self.tree_sizes(model))

    def cut(self, model, keep: int):
        """A copy of the forest with its first ``keep`` trees (a forest averages its trees, so
        any prefix predicts like a smaller forest); ``model`` and its trees are not changed."""
        cut = copy.copy(model)
        cut.estimators_ = model.estimators_[:keep]
        return cut.set_params(n_estimators=keep)

    def importance(self, model) -> np.ndarray:
        return np.asarray(model.feature_importances_, dtype=float)


class ExtraTrees(Forest):
    name = "ExtraTrees"
    defaults = {"max_features": 0.7, "min_samples_leaf": 2}
    classifier = ExtraTreesClassifier
    regressor = ExtraTreesRegressor

    def space(self, trial):
        return {
            "max_features": trial.suggest_float("max_features", 0.3 * self.scale, 1.0 * self.scale),
            "min_samples_leaf": trial.suggest_int("min_samples_leaf", 1, 10),
        }


class RandomForest(Forest):
    name = "RandomForest"
    defaults = {"max_features": 0.5, "min_samples_leaf": 2}
    classifier = RandomForestClassifier
    regressor = RandomForestRegressor

    def space(self, trial):
        return {
            "max_features": trial.suggest_float("max_features", 0.2 * self.scale, 1.0 * self.scale),
            "min_samples_leaf": trial.suggest_int("min_samples_leaf", 1, 10),
        }


def owners(columns) -> np.ndarray:
    """The feature (position in ``Prep.feature_names``) behind each column of the linear view."""
    return np.array([int(name[1:].split("_")[0]) for name in columns])


def by_feature(weights: np.ndarray, columns) -> np.ndarray:
    """``weights`` per column of the linear view, summed per feature (to its highest position)."""
    owner = owners(columns)
    return np.bincount(owner, weights=weights, minlength=owner.max() + 1)


def pad_features(values: np.ndarray, n_features: int) -> np.ndarray:
    """``values`` with zeros added on the last axis up to ``n_features``: a model whose view
    leaves out the last features (the derived ones) has nothing to say about them."""
    short = n_features - values.shape[-1]
    return np.pad(values, [(0, 0)] * (values.ndim - 1) + [(0, short)]) if short > 0 else values


class Linear(FamilySpec):
    """L2-regularised logistic (classification) or ridge (regression) regression on the linear
    view. ``C`` is the inverse regularisation strength; ridge uses ``alpha = 1/C``.
    """

    name = "Linear"
    view = "linear"
    seeded = False
    defaults = {"C": 1.0}
    max_iter = 300
    scale = 1.0  # of ``C``, on a wide table (``fit_width``)

    def fit_width(self, n_features: int) -> None:
        """Scale ``C``, its default and its range down for a table of ``n_features`` columns."""
        self.scale = min(1.0, LINEAR_COLUMNS / max(n_features, 1))
        self.defaults = {**self.defaults, "C": self.scale}

    def space(self, trial):
        return {"C": trial.suggest_float("C", 1e-3 * self.scale, 1e2 * self.scale, log=True)}

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        # One unit: the solver cannot be interrupted, so the deadline is only checked before it.
        if self.classification:
            model = LogisticRegression(C=params["C"], max_iter=self.max_iter)
        else:
            model = Ridge(alpha=1.0 / params["C"])
        model.fit(X_tr, y_tr, sample_weight=sample_weight)
        deadline.remaining()  # consulted once, so that the unit time is measured (see ``fit``)
        model.baseline_ = X_tr.to_numpy(np.float64).mean(axis=0)
        return model

    def _full_rounds(self, rounds: int) -> int:
        return 1

    def rounds(self, model) -> int:
        return 1

    def size_bytes(self, model) -> int:
        return model.coef_.size * 8 + 1024

    def importance(self, model) -> np.ndarray:
        weight = np.abs(np.atleast_2d(model.coef_)).sum(axis=0)
        return by_feature(weight, model.feature_names_in_)


SPLINE_MAX_CELLS = 100_000_000  # rows x columns of the splines view, at most


class LinearOpen(LinearBoost):
    """``LinearBoost`` on the ``linear_open`` view, the linear view with the numbers not
    clipped. Where the target follows a number that has outliers (a price on an earlier price),
    the clip flattens the line there and the linear part misses it by the size of the outliers;
    trees cannot follow the line past the values they have seen. A late candidate, run only for a
    regression on data with a number that the clip cuts."""

    name = "LinearOpen"
    view = "linear_open"

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return bool(prep._clipped)


class LinearValues(LinearBoost):
    """``LinearBoost`` whose linear model also has a 0/1 column for every value of the
    categorical columns and of the numbers whose values repeat (the ``values`` view); the trees
    read the linear columns of that view, which are LinearBoost's but for the rates of the target
    held constant (``Prep._rates_off_values``). Where the target follows the exact value of a
    number in no smooth way (a price point, a time given to one decimal), a line or a curve
    misses it and trees need many splits to single the values out. A late candidate."""

    name = "LinearValues"
    view = "values"
    cost = 1.5
    reference = "LinearBoost"
    defaults = {**LinearBoost.defaults, "C": 0.1, "num_leaves": 16}

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return bool(prep._value_at)

    @classmethod
    def coef_bytes(cls, prep, outputs: int) -> int:
        """The most the linear part can take (see ``size_bytes``): a weight per output for every
        column, and the value behind each column of values."""
        weights = max(1, outputs) * 8
        return (prep.linear_width + prep.value_width) * weights + prep.value_width * 100 + 1024

    def _fit_linear(self, c: float, X, y, sample_weight):
        dense = [name for name in X.columns if not is_text_column(name)]
        texts = [name for name in X.columns if is_text_column(name)]
        vectorizers = [Levels(X[name]) for name in texts]
        linear = TextModel(dense, texts, vectorizers, self._linear_model(c), None)
        M = linear.matrix(X)
        with threadpool_limits(limits=SMALL_DATA_THREADS, user_api="blas"):  # see TextLinear
            linear.model.fit(M, y, sample_weight=sample_weight)
        linear.baseline_ = np.asarray(M.mean(axis=0)).ravel()
        return linear, dense

    def size_bytes(self, model) -> int:
        levels = sum(len(v.vocabulary_) for v in model.linear.vectorizers)
        coef = model.linear.model.coef_.size
        return LightGBM.size_bytes(self, model.booster) + coef * 8 + levels * 100 + 1024

    def importance(self, model) -> np.ndarray:
        linear = model.linear
        names = list(linear.dense)
        for column, width in zip(linear.texts, linear.blocks()[1:], strict=True):
            names += [column] * width
        weight = by_feature(np.abs(np.atleast_2d(linear.model.coef_)).sum(axis=0), names)
        trees = by_feature(LightGBM.importance(self, model.booster), list(linear.dense))
        n = max(len(weight), len(trees))
        # Gains and coefficients are in different units: each part counts for half.
        return sum(
            (pad_features(p, n) / p.sum() for p in (trees, weight) if p.sum() > 0), np.zeros(n)
        )


class LinearSpline(Linear):
    """``Linear`` on the splines view: the linear view and a hinge at each knot of every number
    with many values, so that each number has its own piecewise linear curve (an additive model
    of curves). Where numbers act in smooth, non-linear ways and trees need many leaves to
    follow them, the curves give a better linear fit. A late candidate."""

    name = "LinearSpline"
    view = "splines"
    cost = 2.0
    reference = "Linear"
    keeps_share = False  # a family of its own: Linear runs in the base time like the others

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return bool(prep._knots) and len(X) * prep.spline_width <= SPLINE_MAX_CELLS

    @classmethod
    def coef_bytes(cls, prep, outputs: int) -> int:
        return prep.spline_width * max(1, outputs) * 8 + 1024


class DeepLearning(FamilySpec):
    """A feed-forward network with two ReLU layers of ``width`` units (scikit-learn's MLP).
    It trains epoch by epoch on the linear view, stops after
    ``patience`` epochs without a better loss and keeps the best epoch's weights; ``rounds``
    counts epochs. The best epoch is picked on ``STOPPING_SHARE`` of the training rows, set
    aside inside the fit, never on the validation rows: a network's loss is noisy from epoch
    to epoch, so picking the best epoch on the rows that also score the trial would flatter
    it, and the ensemble would over-trust it. Its final model is the average of the fold
    models (``refit = False``), as one network refit on all rows is as noisy as any other; with a
    time column it is refit like the rest, since no fold model has read the latest rows.

    Both linear-view families keep the training mean of each column as ``baseline_``, the
    reference point of their contributions (see ``fione.engine.explain``).
    """

    name = "DeepLearning"
    view = "linear"
    refit = False
    defaults = {"width": 64, "alpha": 1e-3, "learning_rate_init": 1e-3}
    max_epochs = 200
    patience = 10
    stopping_share = 0.15
    batch_size = 128

    def space(self, trial):
        return {
            "width": trial.suggest_int("width", 16, 256, log=True),
            "alpha": trial.suggest_float("alpha", 1e-6, 1e-1, log=True),
            "learning_rate_init": trial.suggest_float("learning_rate_init", 1e-4, 1e-2, log=True),
        }

    def _loss(self, model, X, y) -> float:
        if not self.classification:
            return float(np.sqrt(np.mean((y - model.predict(X)) ** 2)))
        proba = np.clip(model.predict_proba(X), 1e-15, 1.0)
        return float(-np.mean(np.log(proba[np.arange(len(y)), y])))

    def _set_aside(self, X, y, sample_weight):
        """``X, X_stop, y, y_stop, sample_weight`` with a share of the rows set aside (stratified
        when every class has two rows or more)."""
        rows = np.arange(len(X))
        classes = np.bincount(y) if self.classification else None
        stratify = None
        if (
            classes is not None
            and classes.min() >= 2
            and self.stopping_share * len(y) >= len(classes)
        ):
            stratify = y
        fit, stop = train_test_split(
            rows, test_size=self.stopping_share, random_state=self.seed, stratify=stratify
        )
        weight = None if sample_weight is None else sample_weight[fit]
        return X.iloc[fit], X.iloc[stop], y[fit], y[stop], weight

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        params = dict(params)
        width = params.pop("width")
        stopping = X_va is not None
        if stopping:  # the epoch is picked on rows of the training fold, not on X_va
            X_tr, X_va, y_tr, y_va, sample_weight = self._set_aside(X_tr, y_tr, sample_weight)

        cls = MLPClassifier if self.classification else MLPRegressor
        model = cls(
            hidden_layer_sizes=(width, width),
            batch_size=min(self.batch_size, len(X_tr)),
            random_state=self.seed,
            **params,
        )
        extra = {"classes": np.arange(self.n_classes)} if self.classification else {}
        if not self.classification:  # the network learns the target in standard units
            centre, scale = float(np.mean(y_tr)), float(np.std(y_tr)) or 1.0
            y_tr = (y_tr - centre) / scale
            y_va = None if y_va is None else (y_va - centre) / scale
        best, best_epoch, best_state = np.inf, 0, None
        for epoch in range(1, (self.max_epochs if stopping else rounds) + 1):
            model.partial_fit(X_tr, y_tr, sample_weight=sample_weight, **extra)
            if stopping:
                loss = self._loss(model, X_va, y_va)
                if loss < best:
                    best, best_epoch = loss, epoch
                    best_state = [w.copy() for w in model.coefs_ + model.intercepts_]
                elif epoch - best_epoch >= self.patience:
                    break
            if deadline.expired():
                break
        if stopping:
            layers = len(model.coefs_)
            model.coefs_, model.intercepts_ = best_state[:layers], best_state[layers:]
        if not self.classification:  # fold the scaling into the output layer
            model.coefs_[-1] = model.coefs_[-1] * scale
            model.intercepts_[-1] = model.intercepts_[-1] * scale + centre
        for state in (
            "_optimizer",
            "_best_coefs",
            "_best_intercepts",
        ):  # training only: 3x the size
            model.__dict__.pop(state, None)
        model.fione_rounds_ = best_epoch if stopping else epoch
        model.baseline_ = X_tr.to_numpy(np.float64).mean(axis=0)
        return model

    def rounds(self, model) -> int:
        return model.fione_rounds_

    def size_bytes(self, model) -> int:
        return sum(w.size for w in model.coefs_ + model.intercepts_) * 8 + 1024

    def importance(self, model) -> np.ndarray:
        return by_feature(np.abs(model.coefs_[0]).sum(axis=1), model.feature_names_in_)


TEXT_WORDS = 30_000  # words and word pairs kept per text column
TEXT_WORDS_WIDE = 100_000  # the same in TextLinearWide (more made the log loss worse)
TEXT_CHARS = 100_000  # character n-grams kept per text column in TextLinearChar
# What counts as a word of a text: a run of letters, digits and underscores of any length, or one
# punctuation mark or symbol alone. Commas, semicolons, dashes, quotes and one-letter words tell
# how a sentence is written (the author of a line, a shouting tweet); sklearn's own pattern
# (``(?u)\b\w\w+\b``) drops them. An apostrophe splits a word ("don't" is "don", "'", "t").
# Japanese and Chinese are written without spaces: a run of them would be one "word" up to the
# next punctuation mark (a whole clause, seen in one text only), so each kana or kanji is a word
# of its own, and the word pairs are pairs of characters.
_CJK = "\u3005-\u3007\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f"
TEXT_TOKEN = rf"(?u)[{_CJK}]|[^\W{_CJK}]+|[^\w\s]"
TEXT_CHAR_BUDGET = 5_000_000  # characters of text above which TextLinearChar is not tried
# Stored entries of the TF-IDF matrices a text family keeps during its search, at about 12 bytes
# each: up to about 1.2 GB more memory while the family is searched
TEXT_MATRIX_ENTRIES = 100_000_000
# Mean characters per space-separated token above which a column counts as written without
# spaces: a sentence is then one "word" and the character n-grams are far too many.
TEXT_CHAR_TOKEN = 30
TEXT_SUFFIX = "_t"  # ends the name of a text column of the text view
LEVEL_SUFFIX = "_l"  # ends the name of a column of values read as levels (the levels view)
MIN_LEVEL_ROWS = 2  # rows a value needs in training to get a column of its own (LinearWide)


def is_text_column(name: str) -> bool:
    """A column of the text or the levels view that a model reads as a whole (not a number)."""
    return name.endswith((TEXT_SUFFIX, LEVEL_SUFFIX))


class Levels:
    """The values of one column as 0/1 columns, one for each value seen in training at least
    ``MIN_LEVEL_ROWS`` times (the most frequent ``MAX_LEVELS``). A value not seen is all zeros.
    It has the parts of a TF-IDF vectorizer that ``TextModel`` and the explanations use."""

    def __init__(self, values: pd.Series):
        counts = values.value_counts()
        kept = counts[counts >= MIN_LEVEL_ROWS].index[:MAX_LEVELS]
        self.vocabulary_ = {level: i for i, level in enumerate(kept)}
        self._index = pd.Index(kept)

    def transform(self, values: pd.Series):
        found = self._index.get_indexer(values)
        rows = np.flatnonzero(found >= 0)
        return sparse.csr_matrix(
            (np.ones(len(rows), dtype=np.float32), (rows, found[rows])),
            shape=(len(values), len(self.vocabulary_)),
        )


def _transformed(vectorizer, texts: pd.Series, matrix=None):
    """``matrix``: the one that fitting ``vectorizer`` on ``texts`` gave, when at hand."""
    return (vectorizer.transform(texts) if matrix is None else matrix).astype(np.float64)


class _TextMatrices:
    """The matrices a text family has read in its search, so that a later trial does not read the
    same texts again: reading them takes far longer than fitting the linear model. Up to
    ``TEXT_MATRIX_ENTRIES`` stored entries; a matrix that does not fit is read each time."""

    def __init__(self):
        self.kept: dict[tuple, object] = {}
        self.entries = 0
        self.open = True

    def read(self, vectorizer, texts: pd.Series, matrix=None):
        # the family keeps every vectorizer (``_words``), so no other object takes its id;
        # the hashes of the texts in their order: the same texts reordered are other rows
        rows = pd.util.hash_pandas_object(texts, index=False).to_numpy()
        key = (id(vectorizer), len(texts), hash(rows.tobytes()))
        kept = self.kept.get(key)
        if kept is None:
            kept = _transformed(vectorizer, texts, matrix)
            if self.open and self.entries + kept.nnz <= TEXT_MATRIX_ENTRIES:
                self.kept[key] = kept
                self.entries += kept.nnz
        return kept

    def release(self) -> None:
        """Free the matrices, and keep no more."""
        self.kept.clear()
        self.entries, self.open = 0, False


class TextModel:
    """TF-IDF of the text columns beside the dense columns of the text view, and a linear model
    on both. The dense columns enter multiplied by ``scale`` (see ``TextLinear.dense_pow``).
    ``baseline_`` is the training mean of every input of the linear model."""

    scale = 1.0  # of the dense columns beside the words (models saved without it read 1)
    read = None  # set in the search: the matrices of the texts, kept from trial to trial

    def __init__(self, dense, texts, vectorizers, model, baseline, scale=1.0):
        self.dense, self.texts, self.vectorizers = dense, texts, vectorizers
        self.model, self.baseline_, self.scale = model, baseline, scale

    def __getstate__(self):
        return {name: value for name, value in self.__dict__.items() if name != "read"}

    @property
    def classes_(self):
        return self.model.classes_

    def matrix(self, X: pd.DataFrame, fitted=None):
        """``fitted``: per text column, the matrix that fitting its vectorizer on ``X`` gave
        (None: to be read). The list is emptied as it is used, so that each of those is freed
        once converted."""
        parts = [sparse.csr_matrix(X[self.dense].to_numpy(np.float64) * self.scale)]
        read = self.read or _transformed
        fitted = fitted or [None] * len(self.texts)
        parts += [
            read(v, X[c], fitted.pop(0)) for c, v in zip(self.texts, self.vectorizers, strict=True)
        ]
        return sparse.hstack(parts, format="csr")

    def predict_proba(self, X, **options):
        return self.model.predict_proba(self.matrix(X))

    def decision_function(self, X):
        return self.model.decision_function(self.matrix(X))

    def predict(self, X, **options):
        return self.model.predict(self.matrix(X))

    def blocks(self) -> list[int]:
        """Inputs of the linear model per part: the dense columns, then each text column."""
        return [len(self.dense), *(len(v.vocabulary_) for v in self.vectorizers)]


class TextLinear(FamilySpec):
    """Logistic (classification) or ridge (regression) regression on the TF-IDF word weights of
    the prose columns and the linear view. The words are learned on each training fold. ``C`` is
    the inverse regularisation strength; ridge uses ``alpha = 1/C``.

    The variants below change ``words``, ``chars`` (0: no character n-grams) or ``view``, and
    ``cost``, the time of one of their fits relative to this family's (the late phase starts a
    variant only when its first trial is expected to fit in the time left).
    """

    name = "TextLinear"
    view = "text"
    seeded = False
    defaults = {"C": 4.0, "dense_pow": 1.0}
    # A larger C, then the dense columns as they are
    starts = ({"C": 30.0, "dense_pow": 1.0}, {"C": 4.0, "dense_pow": 0.0})
    max_iter = 300
    words = TEXT_WORDS  # words and word pairs kept per text column
    chars = 0  # character n-grams kept per text column
    cost = 1.0
    reference = "TextLinear"  # the family ``cost`` is relative to
    keeps_share = True  # the reference family has its time as without the late families
    probe_slack = TEXT_PROBE_SLACK
    # The standardised dense columns enter multiplied by ``n ** (-dense_pow / 2)`` for ``n`` of
    # them: with 1, a row of them has about the length of a row of words (TF-IDF rows have length
    # 1) and C weighs the two alike; with 0, they enter as they are, which suits many columns that
    # each tell something. The first two trials balance them, the third does not, then the
    # search chooses.
    dense_pow = 1.0  # when the parameters name none
    _matrices = None  # of a saved family: it keeps none

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The words do not depend on C: each training set is read once, however many trials.
        self._words: dict[tuple, list[TfidfVectorizer]] = {}
        self._matrices = _TextMatrices()

    def __getstate__(self):
        # the caches are for the search, not for the model
        state = {name: value for name, value in self.__dict__.items() if name != "_matrices"}
        return {**state, "_words": {}}

    def release(self) -> None:
        if self._matrices is not None:
            self._matrices.release()

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        """Whether this family reads anything of ``prep``'s data: it needs a prose column."""
        return bool(prep.prose)

    @classmethod
    def coef_bytes(cls, prep, outputs: int) -> int:
        """The most a model can take (see ``size_bytes``): every word kept, ``outputs`` weights
        per word."""
        words = len(prep.prose) * (cls.words + cls.chars)
        return words * max(1, outputs) * 8 + words * 100 + 1024

    def _read(self, texts: pd.Series, matrices: dict) -> list[TfidfVectorizer]:
        key = (len(texts), int(pd.util.hash_pandas_object(texts, index=False).sum()))
        if key not in self._words:
            self._words[key] = self._vectorizers(texts, matrices)
        return self._words[key]

    def space(self, trial):
        return {
            "C": trial.suggest_float("C", 1e-2, 1e3, log=True),
            "dense_pow": trial.suggest_float("dense_pow", 0.0, 1.0),
        }

    def _vectorizers(self, texts: pd.Series, matrices: dict | None = None) -> list[TfidfVectorizer]:
        """Fitted on ``texts``. ``matrices`` receives the matrix of ``texts`` that fitting each
        one gave, by its id."""
        found = [
            _tfidf(texts, max_features=self.words, ngram_range=(1, 2), token_pattern=TEXT_TOKEN)
        ]
        if self.chars:
            found.append(
                _tfidf(texts, max_features=self.chars, analyzer="char_wb", ngram_range=(2, 5))
            )
        if matrices is not None:
            matrices.update((id(vectorizer), matrix) for vectorizer, matrix in found)
        return [vectorizer for vectorizer, _ in found]

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        dense = [c for c in X_tr.columns if not is_text_column(c)]
        columns = [c for c in X_tr.columns if is_text_column(c)]
        # A column read in several ways appears once per way.
        found, counted = [], []
        for c in columns:
            # of this column only: another with the same words has its texts in other rows
            matrices = {}
            for v in self._read(X_tr[c], matrices):
                found.append((c, v))
                counted.append(matrices.pop(id(v), None))
        texts, vectorizers = [c for c, _ in found], [v for _, v in found]
        scale = len(dense) ** (-params.get("dense_pow", self.dense_pow) / 2) if dense else 1.0
        shell = TextModel(dense, texts, vectorizers, None, None, scale)
        # a fold of the search: the next trial reads the same rows with the same words
        read = None if X_va is None or self._matrices is None else self._matrices.read
        shell.read = read
        M = shell.matrix(X_tr, counted)
        if self.classification:
            model = LogisticRegression(C=params["C"], max_iter=self.max_iter)
        else:
            model = Ridge(alpha=1.0 / params["C"])
        # The solver's many small sparse products slow down with every BLAS thread (6 s instead of
        # 0.05 s on 6,000 posts with 16), whatever the number of rows.
        with threadpool_limits(limits=SMALL_DATA_THREADS, user_api="blas"):
            model.fit(M, y_tr, sample_weight=sample_weight)
        deadline.remaining()  # consulted once, so that the unit time is measured (see ``fit``)
        fitted = TextModel(
            dense, texts, vectorizers, model, np.asarray(M.mean(axis=0)).ravel(), scale
        )
        fitted.read = read
        return fitted

    def _full_rounds(self, rounds: int) -> int:
        return 1

    def rounds(self, model) -> int:
        return 1

    def size_bytes(self, model) -> int:
        words = sum(len(v.vocabulary_) for v in model.vectorizers)
        return model.model.coef_.size * 8 + words * 100 + 1024

    def importance(self, model) -> np.ndarray:
        weight = np.abs(np.atleast_2d(model.model.coef_)).sum(axis=0)
        weight[: len(model.dense)] *= model.scale  # in units of the standardised columns
        names = list(model.dense)
        for column, width in zip(model.texts, model.blocks()[1:], strict=True):
            names += [column] * width
        return by_feature(weight, names)


def per_feature(values: np.ndarray, columns) -> np.ndarray:
    """``values``, whose last axis runs over the view ``columns``, summed onto the features: the
    column ``f3_w`` belongs to feature 3, as ``f3`` does."""
    at = owners(columns)
    out = np.zeros((*values.shape[:-1], at.max() + 1))
    for feature in range(out.shape[-1]):
        out[..., feature] = values[..., at == feature].sum(-1)
    return out


class LightGBMLevels(LightGBM):
    """LightGBM that also reads each column of a few whole numbers as a category, beside its
    number: trees then single out values in any order, which many splits on the number would
    take. It shares LightGBM's part of the search time."""

    name = "LightGBM_Levels"
    view = "tree_levels"
    quantile_objective = False

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return prep.copies_numbers

    def importance(self, model) -> np.ndarray:
        return per_feature(super().importance(model), model.booster_.feature_name())


class LinearWide(TextLinear):
    """Logistic (classification) or ridge (regression) regression on the standardised numbers and
    on a 0/1 column for every value of the categorical columns: the linear view keeps only
    ``LINEAR_LEVELS`` values per column and reads a column of many values (frequency encoded for
    the other families) as its frequency only. The values are learned on each training fold.
    ``C`` is the inverse regularisation strength; ridge uses ``alpha = 1/C``. A late candidate
    for data where those columns lose values."""

    name = "LinearWide"
    view = "levels"
    starts = ()
    dense_pow = 0.0  # its levels are 0/1 columns of the same kind as the dense ones
    probe_slack = 1.0  # reads no text: the probe's estimate holds as for the other families
    defaults = {"C": 0.1}
    cost = 3.0
    reference = "Linear"
    keeps_share = False  # a family of its own: Linear runs in the base time like the others

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        """Whether the linear view loses values: a column of more than ``LINEAR_LEVELS`` values
        or a frequency encoded one, or a number read as a code."""
        return any(
            column in prep.frequencies
            or column in prep.codes
            or len(prep.categories.get(column, ())) > LINEAR_LEVELS
            for column in prep._level_at.values()
        )

    @classmethod
    def coef_bytes(cls, prep, outputs: int) -> int:
        return (prep.level_width + prep.linear_width) * max(1, outputs) * 8 + 1024

    def space(self, trial):
        return {"C": trial.suggest_float("C", 1e-3, 1e2, log=True)}

    def _vectorizers(self, texts: pd.Series, matrices: dict | None = None) -> list[Levels]:
        return [Levels(texts)]

    def size_bytes(self, model) -> int:
        levels = sum(len(v.vocabulary_) for v in model.vectorizers)
        return model.model.coef_.size * 8 + levels * 100 + 1024


def _tfidf(texts: pd.Series, **options) -> tuple[TfidfVectorizer, object]:
    """TF-IDF fitted on ``texts`` (a vocabulary of one empty word when they hold no words), and
    the matrix of ``texts`` that fitting it gave (None: to be read)."""
    for min_df in (2, 1):
        vectorizer = TfidfVectorizer(sublinear_tf=True, min_df=min_df, dtype=np.float32, **options)
        try:
            # ``fit`` counts every text too and keeps nothing of it
            matrix = vectorizer.fit_transform(texts)
            return vectorizer, matrix
        except ValueError:  # no words at all
            continue
    return TfidfVectorizer(vocabulary={"": 0}, dtype=np.float32).fit([""]), None


class TextLinearWide(TextLinear):
    """TextLinear with up to ``TEXT_WORDS_WIDE`` words and word pairs per text column."""

    name = "TextLinearWide"
    words = TEXT_WORDS_WIDE
    cost = 1.5


class TextLinearChar(TextLinear):
    """TextLinear with the character n-grams (2 to 5, within words) of each text beside its
    words. Fitting takes several times as long and the matrix has many more entries, so it is
    left out when the text takes more than ``TEXT_CHAR_BUDGET`` characters (estimated on a
    sample of the rows) or a column has no spaces (``TEXT_CHAR_TOKEN``)."""

    name = "TextLinearChar"
    chars = TEXT_CHARS
    cost = 5.0
    # Of the late text models it adds the most on short texts, and its first trial takes more
    # than its share of the late time at the budgets proposed for them: it may start beyond
    # that share when the search time left holds it.
    may_start_beyond_share = True

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        if not super().applies(prep, X):
            return False
        sample = X[list(prep.prose)].sample(min(1000, len(X)), random_state=0)
        chars = 0.0
        for column in sample:
            text = sample[column].fillna("").astype(str)
            tokens = max(1.0, text.str.split().str.len().mean())
            if text.str.len().mean() / tokens > TEXT_CHAR_TOKEN and not is_notation(sample[column]):
                return False
            chars += text.str.len().mean() * len(X)
        return chars <= TEXT_CHAR_BUDGET


class TextLinearPlain(TextLinear):
    """TextLinear without the derived features: the text view of the input columns only. Without
    derived features it would repeat TextLinear, so it is not tried."""

    name = "TextLinearPlain"
    view = "text_plain"

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return super().applies(prep, X) and bool(prep.groups)


class EmbeddingModel:
    """The language-model vectors of the prose columns, standardised, and a linear model on them.
    It holds the fingerprint's spec, never the vectors: a prediction asks the cache or the
    backend (``fione.engine.embedding``) for the vectors of the rows it is given."""

    def __init__(self, spec: EmbeddingSpec, columns: list[str], scaler, model):
        self.spec, self.columns, self.scaler, self.model = spec, columns, scaler, model

    @property
    def classes_(self):
        return self.model.classes_

    def matrix(self, X: pd.DataFrame) -> np.ndarray:
        return self.scaler.transform(_vectors(self.spec, X, self.columns))

    def predict_proba(self, X, **options):
        return self.model.predict_proba(self.matrix(X))

    def predict(self, X, **options):
        return self.model.predict(self.matrix(X))


def _vectors(spec: EmbeddingSpec, X: pd.DataFrame, columns: list[str]) -> np.ndarray:
    """The vectors of each of ``columns``' texts, side by side, as float32."""
    return np.hstack([embed_texts(spec, X[c].tolist()) for c in columns])


class TextEmbedding(FamilySpec):
    """Logistic (classification) or ridge (regression) regression on the vectors a language model
    gives the prose columns (``EmbeddingSpec``: the mean of one hidden layer over a text's
    tokens), standardised. Where words say what a text is about, the vectors also carry how it is
    written. ``C`` is the inverse regularisation strength; ridge uses ``alpha = 1/C``. The
    vectors come from the cache once per fit (``AutoML`` fills it before the search), whatever
    the number of trials. Searched only with an ``embedding_backend``."""

    name = "TextEmbedding"
    view = "text_prose"
    opt_in = True
    seeded = False
    defaults = {"C": 0.003}
    max_iter = 200
    cost = 5.0
    reference = "TextLinear"  # the family ``cost`` is relative to
    keeps_share = True
    WIDTH = 4096  # what ``coef_bytes`` assumes of a vector, before any model has been read

    @classmethod
    def applies(cls, prep, X: pd.DataFrame) -> bool:
        return bool(prep.prose)

    @classmethod
    def coef_bytes(cls, prep, outputs: int) -> int:
        return len(prep.prose) * cls.WIDTH * max(1, outputs) * 8 + 1024

    def space(self, trial):
        return {"C": trial.suggest_float("C", 1e-4, 1e-1, log=True)}

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        if self.embedding is None:
            raise ConfigError("TextEmbedding needs an embedding_backend")
        columns = list(X_tr.columns)
        scaler = StandardScaler(copy=False)
        Z = scaler.fit_transform(_vectors(self.embedding, X_tr, columns))
        if self.classification:
            model = LogisticRegression(C=params["C"], max_iter=self.max_iter)
        else:
            model = Ridge(alpha=1.0 / params["C"])
        model.fit(Z, y_tr, sample_weight=sample_weight)
        deadline.remaining()  # consulted once, so that the unit time is measured (see ``fit``)
        return EmbeddingModel(self.embedding, columns, scaler, model)

    def _full_rounds(self, rounds: int) -> int:
        return 1

    def rounds(self, model) -> int:
        return 1

    def size_bytes(self, model) -> int:
        return model.model.coef_.size * 8 + model.scaler.scale_.size * 16 + 1024

    def importance(self, model) -> np.ndarray:
        weight = np.abs(np.atleast_2d(model.model.coef_)).sum(axis=0)
        width = len(weight) // len(model.columns)
        return by_feature(weight, [c for c in model.columns for _ in range(width)])


class TextEmbedding2(TextEmbedding):
    """``TextEmbedding`` on the vectors of the second model of ``embedding_extra``: a different
    model reads the texts differently, and the ensemble blends what each reads."""

    name = "TextEmbedding2"


class TextEmbedding3(TextEmbedding):
    """``TextEmbedding`` on the vectors of the third model (see ``TextEmbedding2``)."""

    name = "TextEmbedding3"


class TextEmbedding4(TextEmbedding):
    """``TextEmbedding`` on the vectors of the fourth model (see ``TextEmbedding2``)."""

    name = "TextEmbedding4"


class _MedianVariant:
    """A boosting family that learns the median (an L1 objective) instead of the mean. It is a
    late candidate for a regression ranked by MAE or MEDAE, and it runs after the family it
    varies, ``reference``, taking about as long."""

    median = True
    cost = 1.0
    keeps_share = False  # the family it varies runs in the base time, like the others


class LightGBML1(_MedianVariant, LightGBM):
    name = "LightGBM_L1"
    reference = "LightGBM"


class LightGBMExtra(LightGBM):
    """LightGBM whose trees cut at random thresholds (``extra_trees``): a different bias and
    more variance across the blend than the greedy cuts. An extra candidate: it runs after every
    other family, in search time they leave, and takes about as long as LightGBM."""

    name = "LightGBM_Extra"
    cost = 1.0
    reference = "LightGBM"
    keeps_share = False  # LightGBM runs in the base time, like the others

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        return super()._fit(
            {**params, "extra_trees": True}, X_tr, y_tr, X_va, y_va, deadline, sample_weight, rounds
        )


class XGBoostL1(_MedianVariant, XGBoost):
    name = "XGBoost_L1"
    reference = "XGBoost"


class CatBoostL1(_MedianVariant, CatBoost):
    name = "CatBoost_L1"
    reference = "CatBoost"


class _TweedieVariant:
    """A boosting family with a Tweedie objective, for a target that is 0 or more and often
    exactly 0, with a long tail above (a claim amount, a spend). Its trees add up to the log of
    the mean. The variance power runs from a count (1) to a positive amount (2) and is searched
    with the other settings. A late candidate, after the family it varies, ``reference``."""

    log_link = True
    quantile_objective = False
    cost = 1.0
    keeps_share = False  # the family it varies runs in the base time, like the others

    def space(self, trial):
        return {
            **super().space(trial),
            "tweedie_variance_power": trial.suggest_float("tweedie_variance_power", 1.1, 1.9),
        }

    def _fit(self, params, X_tr, y_tr, X_va, y_va, deadline, sample_weight=None, rounds=None):
        params = dict(params)
        power = params.pop("tweedie_variance_power", TWEEDIE_POWER)
        return super()._fit(
            {**params, **self._tweedie(power)},
            X_tr,
            y_tr,
            X_va,
            y_va,
            deadline,
            sample_weight,
            rounds,
        )


class LightGBMTweedie(_TweedieVariant, LightGBM):
    name = "LightGBM_Tweedie"
    reference = "LightGBM"

    def _tweedie(self, power: float) -> dict:
        return {"objective": "tweedie", "tweedie_variance_power": power}


class XGBoostTweedie(_TweedieVariant, XGBoost):
    name = "XGBoost_Tweedie"
    reference = "XGBoost"

    def _tweedie(self, power: float) -> dict:
        return {"objective": "reg:tweedie", "tweedie_variance_power": power}


class CatBoostTweedie(_TweedieVariant, CatBoost):
    name = "CatBoost_Tweedie"
    reference = "CatBoost"

    def _tweedie(self, power: float) -> dict:
        return {"loss_function": f"Tweedie:variance_power={power:g}"}


FAMILIES: dict[str, type[FamilySpec]] = {
    spec.name: spec
    for spec in (
        LightGBM,
        LightGBMLevels,
        LinearBoost,
        LinearOpen,
        LinearValues,
        XGBoost,
        CatBoost,
        RandomForest,
        ExtraTrees,
        DeepLearning,
        Linear,
        LinearSpline,
        TextLinear,
        TextLinearWide,
        TextLinearChar,
        TextLinearPlain,
        TextEmbedding,
        TextEmbedding2,
        TextEmbedding3,
        TextEmbedding4,
        LinearWide,
        LightGBML1,
        XGBoostL1,
        CatBoostL1,
        LightGBMTweedie,
        XGBoostTweedie,
        CatBoostTweedie,
        LightGBMExtra,
    )
}
