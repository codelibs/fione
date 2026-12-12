"""Telling the rows to predict from the training rows."""

import numpy as np
import pandas as pd

from fione.predict import shift


def test_the_same_codes_read_as_numbers_on_one_side_are_the_same_values():
    codes = np.random.default_rng(0).integers(1, 4, 400)
    train = pd.DataFrame({"c": [str(c) for c in codes]})
    test = pd.DataFrame({"c": codes.astype(float)})  # a file with gaps elsewhere reads 1 as 1.0
    auc, _ = shift.separation(train, test, ["c"], numeric=set())
    assert auc < shift.SHIFT_AUC


def test_too_few_rows_are_not_judged():
    frame = pd.DataFrame({"a": np.arange(shift.SHIFT_MIN_ROWS - 1)})
    assert shift.separation(frame, frame + 100, ["a"], numeric={"a"}) is None


def test_huge_and_infinite_numbers_read_as_categories_are_compared():
    train = pd.DataFrame({"c": [1e20, np.inf, 3.0, np.nan] * 30})
    test = pd.DataFrame({"c": ["1e+20", "inf", "3", None] * 30})
    assert shift.separation(train, test, ["c"], numeric=set()) is not None


def test_nullable_columns_read_the_same_as_plain_ones():
    codes = np.random.default_rng(0).integers(1, 4, 400).astype(float)
    codes[::7] = np.nan
    train = pd.DataFrame({"c": codes, "n": codes})
    test = train.astype("Int64")
    auc, _ = shift.separation(train, test, ["c", "n"], numeric={"n"})
    assert auc < shift.SHIFT_AUC
