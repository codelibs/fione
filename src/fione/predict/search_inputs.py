"""A search for the inputs that make a model's prediction high, low or close to a value.

Optuna's TPE sampler (fixed seed) proposes rows, which are predicted a batch at a time as a
batch prediction would. The columns to vary come from the caller. Every other column of the
model holds one value on all rows: the caller's ``fixed`` value, else that of the base row,
else the typical one of the training rows (``Prep.typical``). The same request gives the same
answer, unless the time limit cuts it short.
"""

import math
import time
from dataclasses import dataclass

import numpy as np
import optuna
import pandas as pd

from fione.engine import explain
from fione.engine.events import jsonable
from fione.engine.model import TrainedModel
from fione.predict.batch import (
    PredictInputError,
    batch_predict,
    blank_as_missing,
    unreadable_numbers,
)
from fione.projects.ingest import read_dataset_rows
from fione.projects.service import Dataset
from fione.storage import Storage

optuna.logging.set_verbosity(optuna.logging.WARNING)

GOALS = ("maximize", "minimize", "closest")
DEFAULT_TRIALS = 200
MAX_TRIALS = 1000
DEFAULT_CANDIDATES = 5
MAX_CANDIDATES = 20
MAX_VARIED = 50
MAX_CHOICES = 100
TIME_LIMIT_SECS = 10.0  # well under the wait of the requests that queue for the model
_BATCH = 20  # rows of one prediction
_SEED = 0
_LARGEST = 1e18  # of a bound or a choice
# two candidates are the same unless a choice differs, or a number by this share of its range
_DISTINCT = 0.05


@dataclass(frozen=True)
class _Variable:
    column: str
    choices: list | None = None
    low: float = 0.0
    high: float = 0.0
    integer: bool = False

    def suggest(self, trial: optuna.Trial):
        if self.choices is not None:
            return self.choices[
                trial.suggest_categorical(self.column, list(range(len(self.choices))))
            ]
        if self.integer:
            return trial.suggest_int(self.column, int(self.low), int(self.high))
        return trial.suggest_float(self.column, self.low, self.high)

    def differs(self, a, b) -> bool:
        if self.choices is not None:
            return a != b
        return abs(a - b) > _DISTINCT * (self.high - self.low)


def _is_number(value) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and -_LARGEST <= value <= _LARGEST  # false for NaN
    )


def _variable(column: str, spec, numeric: bool) -> _Variable:
    if not isinstance(spec, dict) or not spec:
        raise PredictInputError(f"vary {column!r}: give min and max, or choices")
    if "choices" in spec:
        choices = spec["choices"]
        if set(spec) != {"choices"} or not isinstance(choices, list) or not choices:
            raise PredictInputError(f"vary {column!r}: choices must be a list, given alone")
        if len(choices) > MAX_CHOICES:
            raise PredictInputError(f"vary {column!r}: at most {MAX_CHOICES} choices")
        if numeric and not all(_is_number(c) for c in choices):
            raise PredictInputError(f"vary {column!r}: the model reads numbers, so give numbers")
        if not all(isinstance(c, str | bool) or _is_number(c) for c in choices):
            raise PredictInputError(f"vary {column!r}: choices must be numbers, text or booleans")
        return _Variable(column, choices=choices)
    if not set(spec) <= {"min", "max", "integer"} or not {"min", "max"} <= set(spec):
        raise PredictInputError(f"vary {column!r}: give min and max (and integer), or choices")
    if not numeric:
        raise PredictInputError(f"vary {column!r}: the model does not read numbers, give choices")
    low, high, integer = spec["min"], spec["max"], spec.get("integer", False)
    if not (_is_number(low) and _is_number(high)) or not isinstance(integer, bool):
        raise PredictInputError(f"vary {column!r}: min and max are numbers, integer is a boolean")
    if integer:
        low, high = math.ceil(low), math.floor(high)
    if low > high:
        raise PredictInputError(f"vary {column!r}: there is no value from min to max")
    return _Variable(column, low=low, high=high, integer=integer)


def _variables(model: TrainedModel, vary: dict) -> list[_Variable]:
    if not vary:
        raise PredictInputError("vary at least one column")
    if len(vary) > MAX_VARIED:
        raise PredictInputError(f"vary at most {MAX_VARIED} columns")
    unknown = [c for c in vary if c not in model.columns]
    if unknown:
        raise PredictInputError(f"the model does not read the columns to vary: {unknown}")
    numeric = set(model.prep.numeric_columns)
    return [_variable(column, spec, column in numeric) for column, spec in vary.items()]


def _output(model: TrainedModel, goal: str, value, class_name) -> str:
    """The column of the predictions that the goal is about, after checking the goal."""
    if goal not in GOALS:
        raise PredictInputError(f"goal must be one of {list(GOALS)}")
    if (value is None) == (goal == "closest"):
        raise PredictInputError("give value with the goal closest, and only with it")
    if value is not None and not _is_number(value):
        raise PredictInputError("value must be a number")
    if model.classes_ is None:
        if class_name is not None:
            raise PredictInputError("class_name is for a classification; this model is not one")
        return "predict"
    if class_name is None:
        raise PredictInputError("a classification needs class_name: the class whose probability")
    label = next((c for c in model.classes_ if str(c) == str(class_name)), None)
    if label is None:  # the classes are values of the data: not listed
        raise PredictInputError(
            "the model has no such class; predict returns p_<class> for each of its classes"
        )
    if value is not None and not 0 <= value <= 1:
        raise PredictInputError("value is a probability here, from 0 to 1")
    return f"p_{label}"


def read_base_row(storage: Storage, dataset: Dataset, row: int, model: TrainedModel):
    """Row ``row`` (from 0) of ``dataset``, with the model's columns that the dataset has."""
    present = {name for name, _ in dataset.schema}
    columns = [c for c in model.columns if c in present]
    try:
        found = read_dataset_rows(storage, dataset, row, 1, columns)
    except KeyError:  # the file is gone from storage
        raise PredictInputError("the file of the dataset is gone") from None
    if not len(found):
        raise PredictInputError(f"the dataset has no row {row}")
    return found


def _held(
    model: TrainedModel, varied: set, fixed: dict, base: pd.DataFrame | None
) -> tuple[dict[str, pd.Series], list[str]]:
    """The one value (a series of one row) of each column that is not varied, and the columns
    that hold the typical value of the training rows."""
    unknown = [c for c in fixed if c not in model.columns]
    if unknown:
        raise PredictInputError(f"the model does not read the fixed columns: {unknown}")
    both = [c for c in fixed if c in varied]
    if both:
        raise PredictInputError(f"columns both varied and fixed: {both}")
    numeric = set(model.prep.numeric_columns)
    held, typical, lost = {}, [], []
    for column in model.columns:
        if column in varied:
            continue
        if column in fixed:
            value = fixed[column]
            if not (value is None or isinstance(value, str | int | float)):
                raise PredictInputError(f"the fixed value of {column!r} must be a single value")
            if column in numeric:
                if isinstance(value, bool):
                    raise PredictInputError(f"numbers expected, not true or false: {column!r}")
                held[column] = pd.Series([np.nan if value is None else value])
            else:
                one = pd.DataFrame({column: pd.Series([value], dtype=object)})
                held[column] = blank_as_missing(model, one)[column]
        elif base is not None and column in base.columns:
            held[column] = base[column].reset_index(drop=True)
            # checked here, since the check of a prediction quotes the value
            if column in numeric and unreadable_numbers(held[column]).any():
                raise PredictInputError(f"column {column!r} of the base row holds no number")
        else:
            value = model.prep.typical(column)
            if value is None:
                lost.append(column)
                continue
            text = isinstance(value, str)
            held[column] = pd.Series([value], dtype=object if text else None)
            typical.append(column)
    if lost:
        raise PredictInputError(
            f"the model keeps no typical value of {lost}: fix or vary them, or give a base row"
        )
    return held, typical


def _frame(model: TrainedModel, held: dict, variables: list, picks: list[dict]) -> pd.DataFrame:
    numeric = set(model.prep.numeric_columns)
    rows = np.zeros(len(picks), dtype=int)
    data = {column: series.iloc[rows].reset_index(drop=True) for column, series in held.items()}
    for variable in variables:
        column = variable.column
        # as objects, so that each choice reads as it would alone (2 as "2", not "2.0")
        dtype = None if column in numeric else object
        data[column] = pd.Series([pick[column] for pick in picks], dtype=dtype)
    return pd.DataFrame({c: data[c] for c in model.columns})


def _batch(held: dict, variables: list) -> int:
    """The rows of one prediction: fewer where the texts are long, since every row carries them
    and the time limit is only looked at between predictions."""
    longest = {column: series.iloc[0] for column, series in held.items()}
    for variable in variables:
        if variable.choices is not None:
            longest[variable.column] = max(variable.choices, key=lambda c: len(str(c)))
    return explain.text_rows(pd.DataFrame(longest, index=range(_BATCH)), waiting=False)


def _warning(kind: str, column: str, message: str) -> dict:
    return {"kind": kind, "column": column, "message": message}


def _check_values(model: TrainedModel, column: str, values: list, what: str) -> dict | None:
    """A warning when one of ``values`` is not among those of the training rows. ``what`` names
    them; they are not quoted."""
    values = pd.Series(values, dtype=object).dropna()
    if column in model.prep.ranges:
        low, high = model.prep.ranges[column]
        numbers = pd.to_numeric(values, errors="coerce").dropna()
        if ((numbers < low) | (numbers > high)).any():
            return _warning(
                "outside_training",
                column,
                f"{column}: {what} goes outside the training rows ({low:g} to {high:g}), where "
                "the model could not be validated",
            )
        return None
    learned = model.prep.categories.get(column, model.prep.frequencies.get(column))
    # as a prediction warns: only where the values repeat, not in names
    repeats = column in model.prep.repeating
    if repeats and learned is not None and not set(values.astype(str)) <= set(learned):
        return _warning(
            "unseen_value",
            column,
            f"{column}: {what} holds a value that the training rows did not have",
        )
    return None


def _warnings(model: TrainedModel, variables: list, held: dict, typical: list) -> list[dict]:
    found = []
    for v in variables:
        column = v.column
        recorded = column in model.prep.ranges or column in {
            *model.prep.categories,
            *model.prep.frequencies,
        }
        if not recorded:
            found.append(
                _warning(
                    "range_unknown",
                    column,
                    f"{column}: the model keeps no training range of this column (a date, a "
                    "duration or a time), so what you gave could not be checked against it",
                )
            )
        elif v.choices is not None:
            found.append(_check_values(model, column, v.choices, "a choice"))
        else:
            found.append(_check_values(model, column, [v.low, v.high], "the range to search"))
    for column, series in held.items():
        if column not in typical:
            found.append(_check_values(model, column, [series.iloc[0]], "the held value"))
    return [w for w in found if w is not None]


def _json(value):
    """A held value as plain JSON data."""
    if pd.isna(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return jsonable(value)


def search_inputs(
    model: TrainedModel,
    vary: dict,
    *,
    goal: str,
    value: float | None = None,
    class_name: str | None = None,
    fixed: dict | None = None,
    base: pd.DataFrame | None = None,
    trials: int = DEFAULT_TRIALS,
    candidates: int = DEFAULT_CANDIDATES,
    time_limit: float = TIME_LIMIT_SECS,
) -> dict:
    """The best ``candidates`` distinct inputs of at most ``trials`` tried.

    ``vary`` maps a column to ``{"min", "max", "integer"}`` or ``{"choices"}``. Returns the
    candidates (the varied columns and the prediction, the best first), the values ``held`` by
    the other columns and which of those are typical ones, how many rows were tried and why the
    search stopped (``trials`` or ``time``), and warnings. ``PredictInputError`` for a request
    the model cannot take.
    """
    if not 1 <= trials <= MAX_TRIALS:
        raise PredictInputError(f"trials must be from 1 to {MAX_TRIALS}")
    if not 1 <= candidates <= MAX_CANDIDATES:
        raise PredictInputError(f"candidates must be from 1 to {MAX_CANDIDATES}")
    output = _output(model, goal, value, class_name)
    variables = _variables(model, vary)
    held, typical = _held(model, {v.column for v in variables}, fixed or {}, base)
    study = optuna.create_study(
        direction="minimize",
        sampler=optuna.samplers.TPESampler(seed=_SEED, multivariate=True, constant_liar=True),
    )
    deadline = time.monotonic() + time_limit
    tried: list[tuple[float, int, dict, float]] = []  # loss, order, pick, prediction
    done, stopped = 0, "trials"
    batch = _batch(held, variables)
    while done < trials:
        if done and time.monotonic() >= deadline:
            stopped = "time"
            break
        asked, picks = [], []
        for _ in range(min(batch, trials - done)):
            trial = study.ask()
            asked.append(trial)
            picks.append({v.column: v.suggest(trial) for v in variables})
        predicted = batch_predict(model, _frame(model, held, variables, picks), [])[output]
        for trial, pick, prediction in zip(
            asked, picks, predicted.to_numpy(dtype=float), strict=True
        ):
            done += 1
            if not math.isfinite(prediction):
                study.tell(trial, state=optuna.trial.TrialState.FAIL)
                continue
            if goal == "closest":
                loss = abs(prediction - value)
            else:
                loss = -prediction if goal == "maximize" else prediction
            study.tell(trial, loss)
            tried.append((loss, done, pick, float(prediction)))
    best: list[tuple[dict, float]] = []
    for _, _, pick, prediction in sorted(tried, key=lambda t: t[:2]):
        if all(any(v.differs(pick[v.column], p[v.column]) for v in variables) for p, _ in best):
            best.append((pick, prediction))
            if len(best) == candidates:
                break
    return {
        "target": model.target,
        "goal": goal,
        "candidates": [{"inputs": pick, "prediction": prediction} for pick, prediction in best],
        "held": {column: _json(series.iloc[0]) for column, series in held.items()},
        "typical_columns": typical,
        "trials": done,
        "stopped": stopped,
        "warnings": _warnings(model, variables, held, typical),
    }
