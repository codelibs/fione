"""Batch prediction: a frame in, the predictions bound to the chosen input columns out."""

import sys
from collections.abc import Iterator, Sequence

import numpy as np
import pandas as pd

from fione.data.numbers import THOUSANDS_NUMBER, marked_numbers
from fione.engine import explain
from fione.engine.config import ConfigError
from fione.engine.model import TrainedModel
from fione.engine.prep import MIN_ROWS, OUTSIDE_SHARE

PREDICT = "predict"
RANGE_COLUMNS = [f"{PREDICT}_lower", f"{PREDICT}_upper"]  # of a regression with a range
# The notices of a batch prediction about its rows: they name columns, never a row's value.
ROW_NOTICES = ("columns_emptier", "inputs_outside", "categories_unseen", "rows_shifted")
CHUNK_ROWS = 50_000
MAX_CONTRIBUTION_ROWS = 100_000  # contributions cost 30-300x a prediction
CONTRIBUTION_CHUNK_ROWS = 5_000
REASONS = 3  # inputs named for each row, the largest contributions first
_SHOWN_VALUES = 3
SHOWN_COLUMNS = 5  # columns a notice about the rows to predict names


class PredictInputError(ValueError):
    """The data cannot be predicted on; the message is meant for the user."""


def class_columns(classes: Sequence | None) -> list[str]:
    """``predict``, then ``p_<class>`` per class (``None`` for regression)."""
    return [PREDICT] + [f"p_{label}" for label in classes or []]


def prediction_columns(model: TrainedModel) -> list[str]:
    """``predict``, then ``p_<class>`` per class for classification, or ``RANGE_COLUMNS`` for a
    regression with a range."""
    return class_columns(model.classes_) + (RANGE_COLUMNS if model.half_width is not None else [])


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
    frame = pd.DataFrame({c: [row[c] for row in instances] for c in model.columns})
    return blank_as_missing(model, frame)


def blank_as_missing(model: TrainedModel, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame``, of input columns, with ``""`` in a text one read as missing, as an uploaded
    file reads an empty cell; a column whose training rows held ``""`` keeps it."""
    numeric = set(model.prep.numeric_columns)
    learned = {**model.prep.categories, **model.prep.frequencies}
    for column in frame.columns:
        if column not in numeric and "" not in learned.get(column, ()):
            frame[column] = frame[column].mask(frame[column].eq(""))
    return frame


def contribution_columns(model: TrainedModel) -> list[str]:
    """``contrib_<column>`` per model column, then the bias: ``contrib_bias``, or
    ``contrib_bias_2``... while a model column's name takes it (a column named ``bias``)."""
    names = [f"contrib_{column}" for column in model.columns]
    bias, number = "contrib_bias", 1
    while bias in names:
        number += 1
        bias = f"contrib_bias_{number}"
    return [*names, bias]


def reason_columns(model: TrainedModel) -> list[str]:
    """``reason_<i>``, an input's name, and ``reason_<i>_effect``, its contribution, for the
    ``REASONS`` inputs that moved a row's prediction most."""
    found = range(1, min(REASONS, len(model.columns)) + 1)
    return [name for i in found for name in (f"reason_{i}", f"reason_{i}_effect")]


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
        reserved |= set(contribution_columns(model)) | set(reason_columns(model))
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
    # to_numeric raises on a whole number past any float instead of coercing it
    huge = values.map(lambda v: isinstance(v, int) and abs(v) > sys.float_info.max).astype(bool)
    broken = unencodable_text(values) | huge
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
                f"column {column!r} was learned as text with thousands separators, but the file "
                "now reads it as numbers: train the model again on the current upload"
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
            how = "? among its numbers" if first == "?" else "blanks around its numbers"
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
        for column, trained, now in found[:SHOWN_COLUMNS]
    )
    more = len(found) - SHOWN_COLUMNS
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
        f"{column} ({share:.0%} of the rows, trained on {number_text(low)} to {number_text(high)})"
        for column, share, low, high in found[:SHOWN_COLUMNS]
    )
    more = len(found) - SHOWN_COLUMNS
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


def unseen_notice(model: TrainedModel, df: pd.DataFrame) -> dict | None:
    """The data of a notice for the text inputs whose values in the rows to predict are often
    ones the training rows never held, or None. Predictions do not stop: the model cannot tell
    such values apart, so it predicts those rows without what the column says."""
    if len(df) < MIN_ROWS:
        return None
    found = [
        (column, float(rows.mean()))
        for column, problem, rows in model.prep.unfamiliar(df)
        if problem == "unseen_value" and rows.mean() >= OUTSIDE_SHARE
    ]
    if not found:
        return None
    found.sort(key=lambda item: -item[1])
    shown = ", ".join(
        f"{column} ({share:.0%} of the rows)" for column, share in found[:SHOWN_COLUMNS]
    )
    more = len(found) - SHOWN_COLUMNS
    if more > 0:
        shown += f" and {more} more"
    message = (
        f"the rows to predict have values that the training rows never held in {shown}. The "
        "model cannot tell them apart: check for another spelling of a known value, or train "
        "again on rows that hold these values"
    )
    columns = [{"column": c, "share": share} for c, share in found]
    return {"message": message, "kind": "categories_unseen", "columns": columns}


def shift_notice(auc: float, columns: list[str]) -> dict:
    """The data of the notice for rows to predict that can be told from the training rows."""
    message = (
        f"the rows to predict can be told from the training rows (AUC {auc:.2f}), most by "
        f"{', '.join(columns)}: the model's scores may not hold on them. Check how those columns "
        "differ, and train again on recent rows if the difference will last"
    )
    found = [{"column": c} for c in columns]
    return {"message": message, "kind": "rows_shifted", "auc": round(auc, 2), "columns": found}


def row_warnings(model: TrainedModel, df: pd.DataFrame) -> list[list[dict]]:
    """Per row of ``df``, ``{"column", "problem"}`` for each input unlike the training rows (see
    ``Prep.unfamiliar``). No value of the row or of the training rows is named."""
    found: list[list[dict]] = [[] for _ in range(len(df))]
    for column, problem, rows in model.prep.unfamiliar(df):
        for at in np.flatnonzero(rows):
            found[at].append({"column": column, "problem": problem})
    return found


def number_text(value: float) -> str:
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
            if model.half_width is not None:
                ends = model.bounds(result[PREDICT].to_numpy())
                result[RANGE_COLUMNS[0]], result[RANGE_COLUMNS[1]] = ends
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
    """Each row's contributions to its explained output, then that output's bias and reasons."""
    c = explain.contributions(model, part)
    rows = np.arange(len(part))
    effects = c.values[rows, slots]
    values = np.column_stack([effects, c.bias[rows, slots]])
    out = pd.DataFrame(values, columns=contribution_columns(model))
    order = np.argsort(-np.abs(effects), axis=1, kind="stable")
    inputs = np.asarray(model.columns, dtype=object)
    names = reason_columns(model)
    for i, (name, effect) in enumerate(zip(names[::2], names[1::2], strict=True)):
        out[name] = inputs[order[:, i]]
        out[effect] = effects[rows, order[:, i]]
    return out


def batch_predict(
    model: TrainedModel,
    df: pd.DataFrame,
    include_columns: Sequence[str] | None = None,
    *,
    chunk_rows: int = CHUNK_ROWS,
    contributions: bool = False,
) -> pd.DataFrame:
    """Predictions for every row of ``df``, in order, with a fresh 0..n-1 index.

    Columns: ``predict``, one ``p_<class>`` per class (classification) or ``predict_lower`` and
    ``predict_upper`` (a regression with a range), with ``contributions``
    the ``contribution_columns`` (to ``p_<classes_[1]>`` for binary, to the predicted class's
    ``p_`` for multiclass, to ``predict`` for regression; they and the bias add up to it, before
    any rounding or floor of the prediction), then
    the ``reason_columns``, then the input columns chosen by ``include_columns`` (all of them
    by default; see ``included_columns`` for renames). Raises ``PredictInputError`` for missing
    columns, unknown ``include_columns`` or text in a column the model reads as numeric. Rows
    are predicted ``chunk_rows`` at a time.
    """
    return pd.concat(
        predict_chunks(
            model, df, include_columns, chunk_rows=chunk_rows, contributions=contributions
        ),
        ignore_index=True,
    )
