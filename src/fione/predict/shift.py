"""Whether the rows to predict look like the training rows: a quick classifier tells the one
from the other. Over the local train and test pairs the AUC was 0.45 to 0.56 where the test rows
were drawn like the training rows, about 0.6 to 1 where they differ (other times, other subjects,
rows chosen by a column)."""

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold

SHIFT_ROWS = 5_000  # rows read of each side, spread over the file
SHIFT_CELLS = 300_000  # ... fewer on a wide table, so the check takes a few seconds at most
SHIFT_MIN_ROWS = 50  # rows of each side the check needs
# ... and rows to predict in a batch prediction: of 50 drawn like the training rows, up to 7 in
# 100 samples reached SHIFT_AUC, of 100 or more at most 1
SHIFT_MIN_BATCH_ROWS = 100
SHIFT_MAX_COLUMNS = 600  # columns read: a wider table is checked over this many, spread across it
SHIFT_MAX_LEVELS = 200  # a text column of more values is not read by the check
SHIFT_TREES = 50
SHIFT_AUC = 0.60  # from this AUC the rows are told apart
_SHIFT_SHOWN = 3  # columns named


def sample_of(columns: list[str], max_columns: int = SHIFT_MAX_COLUMNS) -> tuple[list[str], int]:
    """(the columns to read, the rows to read of each side)."""
    if len(columns) > max_columns:  # too few rows would be read of each side
        spread = np.linspace(0, len(columns) - 1, max_columns).astype(int)
        columns = [columns[i] for i in spread]
    return columns, max(min(SHIFT_ROWS, SHIFT_CELLS // len(columns)), SHIFT_MIN_ROWS)


def _text(values: pd.Series) -> pd.Series:
    """Values as text, so that a code read as the number 1.0 on one side is the text ``1``."""
    text = values.astype(str)
    if pd.api.types.is_float_dtype(values):
        number = values.astype(float)
        whole = (number % 1 == 0) & (number.abs() < 2**53)
        text = text.where(~whole, number.where(whole, 0).astype("int64").astype(str))
    return text.where(values.notna())


def separation(
    train: pd.DataFrame,
    test: pd.DataFrame,
    columns: list[str],
    *,
    numeric: set[str],
    group: str | None = None,
) -> tuple[float, list[str]] | None:
    """``(AUC, the columns it relies on most)`` of a classifier telling the rows of ``test`` from
    those of ``train`` over ``columns``, those not in ``numeric`` read as categories. None when
    not judged. With ``group``, a column of ``train`` not among ``columns``, the classifier's
    folds keep the rows of a group together: a value that is the same on every row of a group
    would otherwise let it recognize the training groups, and tell any other groups apart however
    alike they are."""
    if min(len(train), len(test)) < SHIFT_MIN_ROWS:
        return None
    used, X = [], {}
    for name in columns:
        sides = train[name], test[name]
        if name in numeric and all(pd.api.types.is_numeric_dtype(s) for s in sides):
            values = pd.concat(sides, ignore_index=True)
            X[f"c{len(used)}"] = pd.to_numeric(values, errors="coerce").astype(float)
        else:
            text = pd.concat([_text(s) for s in sides], ignore_index=True)
            if text.nunique() > SHIFT_MAX_LEVELS:
                continue
            X[f"c{len(used)}"] = pd.Categorical(text)
        used.append(name)
    if not used:
        return None
    X = pd.DataFrame(X)
    y = np.r_[np.zeros(len(train)), np.ones(len(test))]

    scores, gain = np.zeros(len(y)), np.zeros(len(used))
    folds = StratifiedKFold(3, shuffle=True, random_state=0).split(X, y)
    if group is not None and group not in columns and group in train.columns:
        # a test row without the group column is a group of its own
        own = pd.Series([f"\x00row {i}" for i in range(len(test))], dtype=object)
        test_groups = (
            test[group].astype(str).where(test[group].notna(), own) if group in test else own
        )
        groups = pd.concat([train[group].astype(str), test_groups], ignore_index=True)
        if groups.iloc[: len(train)].nunique() >= 3:
            folds = StratifiedGroupKFold(3, shuffle=True, random_state=0).split(X, y, groups)
    for fit_rows, held in folds:
        model = lgb.LGBMClassifier(  # seeded and deterministic: the same data, the same verdict
            n_estimators=SHIFT_TREES,
            learning_rate=0.1,
            importance_type="gain",
            n_jobs=2,
            random_state=0,
            deterministic=True,
            force_row_wise=True,
            verbose=-1,
        ).fit(X.iloc[fit_rows], y[fit_rows])
        scores[held] = model.predict_proba(X.iloc[held])[:, 1]
        gain += model.feature_importances_
    auc = float(roc_auc_score(y, scores))
    order = np.argsort(-gain, kind="stable")
    return auc, [used[i] for i in order[:_SHIFT_SHOWN] if gain[i] > 0]
