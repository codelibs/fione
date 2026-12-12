"""Batch prediction: a frame in, the predictions bound to the chosen input columns out."""

from collections.abc import Iterator, Sequence

import numpy as np
import pandas as pd

from fione.engine import explain, metrics
from fione.engine.config import ConfigError
from fione.engine.model import TrainedModel
from fione.engine.search import row_copies
from fione.projects.ingest import THOUSANDS_NUMBER, marked_numbers

PREDICT = "predict"
CHUNK_ROWS = 50_000
MAX_CONTRIBUTION_ROWS = 100_000  # contributions cost 30-300x a prediction
CONTRIBUTION_CHUNK_ROWS = 5_000
_SHOWN_VALUES = 3
_SHOWN_COLUMNS = 5


class PredictInputError(ValueError):
    """The data cannot be predicted on; the message is meant for the user."""


def class_columns(classes: Sequence | None) -> list[str]:
    """``predict``, then ``p_<class>`` per class (``None`` for regression)."""
    return [PREDICT] + [f"p_{label}" for label in classes or []]


def prediction_columns(model: TrainedModel) -> list[str]:
    """``predict``, then ``p_<class>`` per class for classification."""
    return class_columns(model.classes_)


def instances_frame(
    model: TrainedModel, instances: list[dict], noun: str = "instance"
) -> pd.DataFrame:
    """The model's columns of ``instances`` (other keys are ignored, as in Fione Serving).
    A numeric column takes no ``true``/``false``. ``PredictInputError`` names the offending
    ``noun`` by position and the columns, never a value."""
    numeric = set(model.prep.numeric_columns)
    for i, row in enumerate(instances):
        missing = [c for c in model.columns if c not in row]
        if missing:
            raise PredictInputError(f"{noun} {i}: missing columns: {missing}")
        flags = [c for c in model.columns if c in numeric and isinstance(row[c], bool)]
        if flags:
            raise PredictInputError(f"{noun} {i}: numbers expected, not true or false: {flags}")
    return pd.DataFrame({c: [row[c] for row in instances] for c in model.columns})


def contribution_columns(model: TrainedModel) -> list[str]:
    """``contrib_<column>`` per model column, then the bias: ``contrib_bias``, or
    ``contrib_bias_2``... while a model column's name takes it (a column named ``bias``)."""
    names = [f"contrib_{column}" for column in model.columns]
    bias, number = "contrib_bias", 1
    while bias in names:
        number += 1
        bias = f"contrib_bias_{number}"
    return [*names, bias]


def check_contribution_rows(n_rows: int) -> None:
    if n_rows > MAX_CONTRIBUTION_ROWS:
        raise PredictInputError(f"contributions are limited to {MAX_CONTRIBUTION_ROWS:,} rows")


def check_include_columns(columns: Sequence[str], include_columns: Sequence[str] | None) -> None:
    if include_columns is None:
        return
    known = set(columns)
    unknown = [c for c in include_columns if c not in known]
    if unknown:
        raise PredictInputError(f"unknown columns in include_columns: {unknown}")


def included_columns(
    model: TrainedModel,
    columns: Sequence[str],
    include_columns: Sequence[str] | None = None,
    *,
    contributions: bool = False,
) -> dict[str, str]:
    """Output name -> input column, in output order, for the input columns carried along.

    An input column named like a prediction column (or, with ``contributions``, a contribution
    column) is renamed with an ``input_`` prefix (and a numeric suffix while that still
    collides with another output or input column).
    """
    check_include_columns(columns, include_columns)
    chosen = list(columns if include_columns is None else include_columns)
    reserved = set(prediction_columns(model))
    if contributions:
        reserved |= set(contribution_columns(model))
    taken = reserved | {c for c in chosen if c not in reserved}
    out: dict[str, str] = {}
    for column in chosen:
        name = column
        if column in reserved:
            name, number = f"input_{column}", 1
            while name in taken:
                number += 1
                name = f"input_{column}_{number}"
            taken.add(name)
        out[name] = column
    return out


def encodable(text: str) -> bool:
    """False for text that cannot be written as UTF-8, such as a lone surrogate."""
    if text.isascii():
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def unencodable_text(values: pd.Series) -> pd.Series:
    """True where ``values`` holds text that is not valid Unicode (see ``encodable``).

    Pandas' string handling raises ``UnicodeEncodeError`` on such text, so it is found before
    anything else looks at the column.
    """
    if pd.api.types.is_numeric_dtype(values.dtype) or pd.api.types.is_datetime64_any_dtype(
        values.dtype
    ):
        return pd.Series(False, index=values.index)
    return pd.Series([isinstance(v, str) and not encodable(v) for v in values], index=values.index)


def unreadable_numbers(values: pd.Series) -> pd.Series:
    """True where ``values`` holds something a numeric column cannot read as a number.

    Missing values, blank text and ``?`` count as missing, as in the engine, so they are
    readable.
    Text that is not valid Unicode is unreadable. A value like ``1e999`` reads as infinity,
    which the engine treats as missing.
    """
    if pd.api.types.is_numeric_dtype(values.dtype):
        return pd.Series(False, index=values.index)
    broken = unencodable_text(values)
    values = values.mask(broken)
    blank = values.astype(str).str.strip().isin(["", "?"])
    return (pd.to_numeric(values, errors="coerce").isna() & values.notna() & ~blank) | broken


def check_inputs(model: TrainedModel, df: pd.DataFrame) -> None:
    missing = [c for c in model.prep.columns if c not in df.columns]
    if missing:
        raise PredictInputError(f"missing columns: {missing}")
    if model.config.base_column is not None:
        try:
            model.base_values(df)
        except ConfigError as e:
            raise PredictInputError(str(e)) from None
    numeric = model.prep.numeric_columns
    for column in model.prep.columns:
        if column not in numeric and unencodable_text(df[column]).any():
            raise PredictInputError(f"column {column!r} has text that is not valid Unicode")
    learned = {**model.prep.categories, **model.prep.frequencies}
    for column, levels in learned.items():
        levels = pd.Series(list(levels), dtype=object)
        separated = levels[levels.str.contains(",", regex=False)]
        if (
            len(separated)
            and pd.api.types.is_numeric_dtype(df[column].dtype)
            and levels.str.fullmatch(THOUSANDS_NUMBER).all()
        ):
            raise PredictInputError(
                f"column {column!r} was learned as text with thousands separators (such as "
                f"{separated.iloc[0]!r}), but the file now reads it as numbers: train the model "
                "again on the current upload"
            )
        if pd.api.types.is_numeric_dtype(df[column].dtype) and len(
            marked := marked_numbers(levels)
        ):
            first = marked.iloc[0]
            # whole numbers with no gap held no ?, so an upload reads them as it always did,
            # and they turn back into the learned text (a float would read 12 as 12.0)
            if (
                first == "?"
                and pd.api.types.is_integer_dtype(df[column].dtype)
                and not df[column].isna().any()
            ):
                continue
            how = (
                "? among its numbers"
                if first == "?"
                else f"blanks around its numbers (such as {first!r})"
            )
            raise PredictInputError(
                f"column {column!r} was learned as text with {how}, but the file now reads it "
                "as numbers: train the model again on the current upload"
            )
    for column in numeric:
        values = df[column]
        unreadable = values[unreadable_numbers(values)]
        if len(unreadable):
            shown = unreadable.drop_duplicates().head(_SHOWN_VALUES).tolist()
            raise PredictInputError(
                f"column {column!r} must hold numbers, but has values such as {shown}"
            )


def emptier_notice(model: TrainedModel, df: pd.DataFrame) -> dict | None:
    """The data of a notice for the columns the rows to predict mostly lack although the model
    learned from them filled in, or None. Predictions do not stop: the model reads a missing
    value like any other, but one that leans on such a column cannot be trusted."""
    found = model.prep.emptier(df)
    if not found:
        return None
    shown = ", ".join(
        f"{column} ({trained:.0%} of the training rows, {now:.0%} here)"
        for column, trained, now in found[:_SHOWN_COLUMNS]
    )
    more = len(found) - _SHOWN_COLUMNS
    if more > 0:
        shown += f" and {more} more"
    message = (
        f"columns that the model learned from are mostly empty in the rows to predict: {shown}. "
        "Predictions that lean on them are unreliable: check that these rows get the same "
        "columns filled in as the training rows (a lag or a rolling statistic of the target, "
        "for example, cannot reach beyond the end of the history)"
    )
    columns = [{"column": c, "trained": t, "now": n} for c, t, n in found]
    return {"message": message, "kind": "columns_emptier", "columns": columns}


def outside_notice(model: TrainedModel, df: pd.DataFrame) -> dict | None:
    """The data of a notice for the number inputs whose values in the rows to predict often lie
    outside the range of the training rows, or None. Predictions do not stop, but there the model
    extrapolates, which its validation, drawn from the training rows, could not test."""
    found = model.prep.outside(df)
    if not found:
        return None
    shown = ", ".join(
        f"{column} ({share:.0%} of the rows, trained on {_number(low)} to {_number(high)})"
        for column, share, low, high in found[:_SHOWN_COLUMNS]
    )
    more = len(found) - _SHOWN_COLUMNS
    if more > 0:
        shown += f" and {more} more"
    message = (
        f"the rows to predict have values outside the range of the training rows in {shown}. "
        "There the model extrapolates, which its validation could not test: tree models stay "
        "flat beyond the values they saw. Check those predictions, or train on rows that cover "
        "these values (for a product, a ratio or a power of the inputs, their logarithms help)"
    )
    columns = [
        {"column": c, "share": share, "low": low, "high": high} for c, share, low, high in found
    ]
    return {"message": message, "kind": "inputs_outside", "columns": columns}


def _number(value: float) -> str:
    """A number for people: a whole number as such, otherwise 4 significant digits."""
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.4g}"


def predict_chunks(
    model: TrainedModel,
    df: pd.DataFrame,
    include_columns: Sequence[str] | None = None,
    *,
    chunk_rows: int = CHUNK_ROWS,
    contributions: bool = False,
) -> Iterator[pd.DataFrame]:
    """``batch_predict`` piece by piece, ``chunk_rows`` input rows at a time (index 0..n-1 within
    each piece; an empty input gives one empty piece with the columns).

    With ``contributions`` the pieces are at most ``CONTRIBUTION_CHUNK_ROWS`` rows, fewer for
    a model whose rows x classes x columns would pass the explanations' cell cap, and the
    input is limited to ``MAX_CONTRIBUTION_ROWS`` rows.

    The input is validated before this returns, so ``PredictInputError`` is raised here and
    not midway through the iteration.
    """
    if chunk_rows < 1:
        raise ValueError("chunk_rows must be at least 1")
    kept = included_columns(model, df.columns, include_columns, contributions=contributions)
    check_inputs(model, df)
    if contributions:
        check_contribution_rows(len(df))
        rows = explain.contribution_rows(model, CONTRIBUTION_CHUNK_ROWS)
        if rows == 0:
            raise PredictInputError("this model is too wide to explain row by row")
        chunk_rows = min(chunk_rows, rows)
    return (
        _predict(
            model, df.iloc[start : start + chunk_rows].reset_index(drop=True), kept, contributions
        )
        for start in range(0, len(df), chunk_rows) or [0]
    )


def _predict(
    model: TrainedModel, part: pd.DataFrame, kept: dict[str, str], contributions: bool = False
) -> pd.DataFrame:
    try:
        if model.classes_ is None:
            result = pd.DataFrame({PREDICT: model.predict(part).to_numpy()})
            slots = np.zeros(len(part), dtype=int)
        else:
            proba = model.predict_proba(part).to_numpy()
            chosen = model.choose(proba)
            labels = np.asarray(model.classes_, dtype=object)[chosen]
            result = pd.DataFrame({PREDICT: pd.Series(labels).astype(model.label_dtype)})
            result[prediction_columns(model)[1:]] = proba
            # binary explains its positive class; multiclass the class in ``predict``
            slots = chosen if len(model.classes_) > 2 else np.zeros(len(part), dtype=int)
        parts = [result]
        if contributions:
            parts.append(_contributions(model, part, slots))
    except ConfigError as e:
        raise PredictInputError(str(e)) from e
    inputs = part[list(kept.values())]
    inputs.columns = list(kept)
    return pd.concat([*parts, inputs], axis=1)


def _contributions(model: TrainedModel, part: pd.DataFrame, slots: np.ndarray) -> pd.DataFrame:
    """Each row's contributions to its explained output, then that output's bias."""
    c = explain.contributions(model, part)
    rows = np.arange(len(part))
    values = np.column_stack([c.values[rows, slots], c.bias[rows, slots]])
    return pd.DataFrame(values, columns=contribution_columns(model))


_BOTH_CLASSES = ("auc", "aucpr", "mcc", "f1", "precision", "recall", "lift")


def labelled_scores(
    model: TrainedModel,
    truth: pd.Series,
    predicted: pd.DataFrame,
    weight: pd.Series | None = None,
) -> dict | None:
    """How good ``predicted`` (the ``prediction_columns`` of ``model``) is against ``truth``, the
    target column of the rows predicted: ``rows`` compared, ``rows_left_out`` (no value, a label
    the model does not know, not a number) and ``metrics``, weighted by ``weight`` (the model's
    weight column, when the data holds it). ``not_comparable`` names the metrics that the
    cross-validation measured in another way. None with no row to compare, and for a model of
    the time until an event."""
    if model.config.event_column is not None:
        return None
    if model.classes_ is None:
        if truth.dtype.kind in "mM":  # dates are not the numbers that were learned
            return None
        y = pd.to_numeric(truth, errors="coerce").to_numpy("float64", na_value=np.nan)
        pred = predicted["predict"].to_numpy("float64")
        known = np.isfinite(y)
        prior = None  # the predictions are final: the cut points of a rating are applied
    else:
        values = truth.astype(object).where(truth.notna(), None)
        y = pd.Index(model.classes_).get_indexer(values)
        pred = predicted[prediction_columns(model)[1:]].to_numpy("float64")
        known = y >= 0
        prior = model.class_prior
    rows = int(known.sum())
    if not rows:
        return None
    y_known, pred_known = y[known], pred[known]
    weighted = False
    if weight is not None:
        w = pd.to_numeric(weight, errors="coerce").to_numpy("float64", na_value=np.nan)[known]
        if np.isfinite(w).all() and (w >= 0).all() and w.sum() > 0:
            taken = np.repeat(np.arange(rows), row_copies(w))
            y_known, pred_known, weighted = y_known[taken], pred_known[taken], True
    found = metrics.summary(model.task, y_known, pred_known, prior, model.config.quantile)
    one_class = model.classes_ is not None and len(np.unique(y_known)) < 2
    values = {
        name: float(v)
        for name, v in found.items()
        if np.isfinite(v) and not (one_class and name in _BOTH_CLASSES)
    }
    if model.config.weight_column is not None and not weighted:
        other = list(values)
    elif model.classes_ is None and isinstance(model.class_prior, metrics.Cuts):
        # the cross-validation scored the numbers before the cut points gave them a rating
        other = [name for name in values if name != "rounded_qwk"]
    else:
        other = []
    return {
        "rows": rows,
        "rows_left_out": len(known) - rows,
        "metrics": values,
        "not_comparable": other,
    }


def batch_predict(
    model: TrainedModel,
    df: pd.DataFrame,
    include_columns: Sequence[str] | None = None,
    *,
    chunk_rows: int = CHUNK_ROWS,
    contributions: bool = False,
) -> pd.DataFrame:
    """Predictions for every row of ``df``, in order, with a fresh 0..n-1 index.

    Columns: ``predict``, one ``p_<class>`` per class (classification), with ``contributions``
    the ``contribution_columns`` (to ``p_<classes_[1]>`` for binary, to the predicted class's
    ``p_`` for multiclass, to ``predict`` for regression; they and the bias add up to it, before
    any rounding or floor of the prediction), then
    the input columns chosen by ``include_columns`` (all of them by default; see
    ``included_columns`` for renames). Raises ``PredictInputError`` for missing columns,
    unknown ``include_columns`` or text in a column the model reads as numeric. Rows are
    predicted ``chunk_rows`` at a time.
    """
    return pd.concat(
        predict_chunks(
            model, df, include_columns, chunk_rows=chunk_rows, contributions=contributions
        ),
        ignore_index=True,
    )
