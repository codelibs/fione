import pickle

import numpy as np
import pandas as pd
import pytest
from sklearn.tree import DecisionTreeClassifier

from fione.engine import features, level_models
from fione.engine.automl import AutoML
from fione.engine.config import ConfigError, Deadline, TrainConfig
from fione.engine.features import (
    CategoryFrequency,
    CategoryPairs,
    ClusterDistances,
    CodeParts,
    DateDifferences,
    DateParts,
    GroupMeans,
    IdParts,
    ListValues,
    NotationShares,
    NumberPairs,
    RowCounts,
    RowMean,
    RowStatistics,
    SetStatistics,
    TextPairs,
    TextShape,
    TextTokens,
    TextTopics,
    TextValueEncoding,
    ValueEncoding,
    ValueFrequency,
    alike_columns,
    encoding_keys,
    encoding_rows,
    paired,
    passes,
    select_groups,
    text_value_encoding,
)
from fione.engine.model import attribution, feature_importance
from fione.engine.prep import Prep

TITLES = ["Mr", "Mrs", "Miss", "Master", "Rev"]


def people(n=600, seed=0):
    """Names whose title decides the label; the other columns are noise."""
    rng = np.random.default_rng(seed)
    title = rng.choice(TITLES, n, p=[0.4, 0.2, 0.2, 0.15, 0.05])
    surname = rng.choice([f"Name{i}" for i in range(80)], n)
    X = pd.DataFrame(
        {
            "name": [f"{s}, {t}." for s, t in zip(surname, title, strict=True)],
            "noise": rng.normal(size=n),
            "group": rng.choice(["a", "b", "c"], n),
        }
    )
    y = np.isin(title, ["Mrs", "Miss", "Master"]).astype(int)
    flip = rng.random(n) < 0.05
    return X, np.where(flip, 1 - y, y)


def noise_text(n=600, seed=1):
    """Free text from a vocabulary that has nothing to do with the label."""
    rng = np.random.default_rng(seed)
    words = [f"w{i}" for i in range(30)]
    X = pd.DataFrame(
        {
            "text": [" ".join(rng.choice(words, rng.integers(1, 6))) for _ in range(n)],
            "x": rng.normal(size=n),
        }
    )
    return X, rng.integers(0, 2, n)


def test_text_tokens_flags_common_letter_runs_and_keeps_missing():
    X, _ = people()
    X.loc[0, "name"] = None
    group = TextTokens("name").fit(X)
    assert {"name__has_mr", "name__has_mrs", "name__has_miss", "name__has_master"} <= set(
        group.names
    )
    out = group.transform(X)
    assert out["name__has_mr"].isna().tolist() == [True] + [False] * (len(X) - 1)
    mrs = X["name"].str.contains(", Mrs.", regex=False)
    assert (out["name__has_mrs"][1:] == mrs[1:].astype(float)).all()
    assert all(group.sources[i] == ("name",) for i in range(len(group.names)))


def test_text_tokens_splits_letters_from_digits():
    X = pd.DataFrame({"cabin": ["C85", "C23 C25", "B5", "B57", "C1", "B9", "E1", "E2"] * 4})
    group = TextTokens("cabin").fit(X)
    assert {"cabin__has_c", "cabin__has_b"} <= set(group.names)


def test_text_shape_measures_length_words_digits_and_the_first_number():
    X = pd.DataFrame({"t": ["PC 17599", "A/5 21171", None, "ab", "ab cd", "x1", "y22", "z"]})
    group = TextShape("t").fit(X)
    out = group.transform(X)
    assert out["t__length"].tolist()[:2] == [8.0, 9.0]
    assert out["t__words"].iloc[0] == 2
    assert out["t__number"].iloc[:2].tolist() == [17599.0, 5.0]
    assert out["t__digit_share"].iloc[0] == pytest.approx(5 / 8)
    assert out["t__length"].isna().iloc[2]


def sentences(n=300, seed=0):
    """Short texts about one of three subjects; the label is the subject."""
    rng = np.random.default_rng(seed)
    subjects = {
        "space": "rocket orbit launch moon satellite telescope planet engine crew mission".split(),
        "food": "bread cheese soup butter pepper dinner kitchen recipe flour sauce".split(),
        "law": "court judge appeal verdict statute lawyer clause trial ruling contract".split(),
    }
    labels = rng.choice(list(subjects), n)
    texts = [" ".join(rng.choice(subjects[label], 8)) for label in labels]
    return pd.DataFrame({"text": texts}), labels


def test_text_topics_separate_subjects_and_keep_missing():
    X, labels = sentences()
    X.loc[0, "text"] = None
    group = TextTopics("text").fit(X)
    assert group.names[0] == "text__topic0" and 2 <= len(group.names) <= features.TOPICS
    assert all(group.sources[i] == ("text",) for i in range(len(group.names)))
    out = group.transform(X)
    assert out.iloc[0].isna().all() and not out.iloc[1:].isna().any().any()
    # a plain tree on the topics must tell the subjects apart
    tree = DecisionTreeClassifier(max_depth=4, random_state=0).fit(out.iloc[1:], labels[1:])
    assert tree.score(out.iloc[1:], labels[1:]) > 0.9
    assert np.array_equal(
        group.transform(X.head(1)).to_numpy()[0], out.iloc[0].to_numpy(), equal_nan=True
    )


def test_text_topics_without_words_give_no_features():
    X = pd.DataFrame({"text": ["", "-", "?!", ".."] * 10})
    assert TextTopics("text").fit(X).names == []


def test_text_topics_are_offered_for_prose_only():
    X, _ = sentences()
    X["name"] = [f"Mr. Number{i}" for i in range(len(X))]  # 2 words: a name, not prose
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert "text topics of text" in labels and "text topics of name" not in labels


def test_text_topics_survive_pickling_and_the_views():
    import pickle

    X, _ = sentences()
    prep = Prep().fit(X, [TextTopics("text")])
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    for view in ("tree", "dense", "catboost", "linear"):
        pd.testing.assert_frame_equal(getattr(prep, view)(X), getattr(clone, view)(X))


def sequences(n=300, seed=0):
    """DNA-like strings of varying length, all different: a notation, no words."""
    rng = np.random.default_rng(seed)
    return pd.Series(["".join(rng.choice(list("AACGTTN"), rng.integers(20, 90))) for _ in range(n)])


def test_notation_shares_sum_to_one_and_an_unseen_character_is_other(monkeypatch):
    monkeypatch.setattr(features, "NOTATION_CHARS", 3)  # A, T and one of C, G: the rest is other
    X = pd.DataFrame({"seq": sequences()})
    group = NotationShares("seq").fit(X)
    out = group.transform(X)
    shares = out.drop(columns="seq__length")
    assert len(shares.columns) == 4 and "seq__share_other" in shares
    assert np.allclose(shares.sum(axis=1), 1.0)
    assert (out["seq__length"] == X["seq"].str.len()).all()
    new = group.transform(pd.DataFrame({"seq": ["AAZZ", "", None]}))
    assert new.loc[0, "seq__share_A"] == 0.5 and new.loc[0, "seq__share_other"] == 0.5
    assert new.iloc[1:].drop(columns="seq__length").isna().all().all()


def test_character_shares_are_offered_for_a_notation_only():
    X, _ = sentences()
    X["seq"] = sequences()
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert "character shares of seq" in labels and "character shares of text" not in labels
    numbers = pd.DataFrame({"x": np.arange(300.0), "c": ["a", "b", "c"] * 100})
    labels = [g.label for g in features.candidates(Prep().fit(numbers), numbers, [])]
    assert not any(label.startswith("character shares") for label in labels)


def test_notation_shares_survive_pickling_and_the_views():
    X = pd.DataFrame({"seq": sequences(), "x": np.arange(300.0)})
    prep = Prep().fit(X, [NotationShares("seq")])
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    for view in ("tree", "dense", "catboost", "linear"):
        pd.testing.assert_frame_equal(getattr(prep, view)(X), getattr(clone, view)(X))


def test_list_values_of_short_lists_of_one_length_are_the_positions():
    X = pd.DataFrame({"c": [str([i, i + 1, i * 2]) for i in range(50)]})
    group = ListValues("c").fit(X)
    assert group.names == ["c__p0", "c__p1", "c__p2"]
    out = group.transform(
        pd.DataFrame({"c": ["[7, 8]", "no list", None, "[[1, 2]]", "[1, 2, 3, 4]", "[" * 100_000]})
    )
    assert out.iloc[0].tolist()[:2] == [7.0, 8.0] and np.isnan(out.iloc[0, 2])
    assert out.iloc[1:4].isna().all().all()
    assert out.iloc[4].tolist() == [1.0, 2.0, 3.0]  # the extra number is not read
    assert out.iloc[5].isna().all()  # nested too deep to parse: missing, no error


def test_list_values_of_ragged_lists_are_their_statistics():
    rng = np.random.default_rng(1)
    X = pd.DataFrame(
        {"c": [str(rng.integers(0, 9, rng.integers(2, 60)).tolist()) for _ in range(80)]}
    )
    out = ListValues("c").fit(X).transform(pd.DataFrame({"c": ["[1, 5, 3]"]}))
    assert out.iloc[0].tolist() == pytest.approx([3, 3, np.std([1, 5, 3]), 1, 5, 1, 3])


def test_list_values_leave_a_null_out_of_the_statistics():
    rng = np.random.default_rng(1)
    X = pd.DataFrame(
        {"c": [str(rng.integers(0, 9, rng.integers(2, 60)).tolist()) for _ in range(80)]}
    )
    group = ListValues("c").fit(X)
    out = group.transform(pd.DataFrame({"c": ["[null, 1, 5, null, 3, null]", "[null, null]"]}))
    # the length counts every place; the numbers make the rest, the first and last included
    assert out.iloc[0].tolist() == pytest.approx([6, 3, np.std([1, 5, 3]), 1, 5, 1, 3])
    assert out.iloc[1].tolist()[0] == 2 and out.iloc[1].iloc[1:].isna().all()
    frames = pd.DataFrame(
        {"c": [str(rng.integers(0, 9, (rng.integers(2, 5), 2)).tolist()) for _ in range(80)]}
    )
    grid = ListValues("c").fit(frames).transform(pd.DataFrame({"c": ["[[1, null], [3, 4]]"]}))
    assert grid.loc[0, "c__mean_0"] == 2 and grid.loc[0, "c__mean_1"] == 4
    assert grid.loc[0, "c__min_1"] == 4 and grid.loc[0, "c__std_1"] == 0
    short = pd.DataFrame({"c": [str([i, i + 1, i * 2]) for i in range(50)]})
    places = ListValues("c").fit(short).transform(pd.DataFrame({"c": ["[7, null, 9]"]}))
    assert places.iloc[0, 0] == 7 and np.isnan(places.iloc[0, 1]) and places.iloc[0, 2] == 9


def test_list_values_of_lists_of_lists_are_means_and_spreads_per_position():
    rng = np.random.default_rng(2)
    X = pd.DataFrame(
        {"c": [str(rng.integers(0, 9, (rng.integers(2, 5), 3)).tolist()) for _ in range(80)]}
    )
    group = ListValues("c").fit(X)
    assert group.names[:5] == ["c__lists", "c__mean_0", "c__std_0", "c__min_0", "c__max_0"]
    out = group.transform(pd.DataFrame({"c": ["[[1, 2, 3], [3, 4, 5]]"]}))
    assert (
        out.loc[0, "c__lists"] == 2 and out.loc[0, "c__mean_2"] == 4 and out.loc[0, "c__max_0"] == 3
    )
    fixed = pd.DataFrame({"c": [str(rng.integers(0, 9, (2, 3)).tolist()) for _ in range(80)]})
    assert "c__cell_1_2" in ListValues("c").fit(fixed).names  # 6 numbers in all: each one too
    wide = pd.DataFrame({"c": [str(rng.integers(0, 9, (3, 40)).tolist()) for _ in range(30)]})
    names = ListValues("c").fit(wide).names
    assert "c__mean_39" in names and not any("__min_" in n or "__cell_" in n for n in names)


def test_list_values_are_offered_for_a_list_column_only_and_survive_pickling():
    rng = np.random.default_rng(3)
    X, _ = sentences()
    X["emb"] = [str(rng.integers(0, 9, (3, 4)).tolist()) for _ in range(len(X))]
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert "list values of emb" in labels and "list values of text" not in labels
    assert not any(label.endswith("of emb") and "list" not in label for label in labels)
    prep = Prep().fit(X, [ListValues("emb")])
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    for view in ("tree", "dense", "linear"):
        pd.testing.assert_frame_equal(getattr(prep, view)(X), getattr(clone, view)(X))


def test_constant_outputs_are_dropped():
    X = pd.DataFrame({"t": ["abcdef", "ghijkl"] * 5})
    names = TextShape("t").fit(X).names
    assert "t__length" not in names and "t__words" not in names


def test_category_frequency_unseen_is_the_rarest_share_and_missing_stays_missing():
    X = pd.DataFrame({"c": ["a"] * 6 + ["b"] * 3 + [None]})
    group = CategoryFrequency(["c"]).fit(X)
    out = group.transform(pd.DataFrame({"c": ["a", "b", "zzz", None]}))["c__frequency"]
    assert out.iloc[:3].tolist() == pytest.approx([6 / 9, 3 / 9, 3 / 9])  # of the non-missing rows
    assert np.isnan(out.iloc[3])


def test_category_frequency_pickled_without_the_unseen_share_keeps_zero():
    X = pd.DataFrame({"c": ["a"] * 6 + ["b"] * 3})
    group = CategoryFrequency(["c"]).fit(X)
    del group.__dict__["_unseen"]
    loaded = pickle.loads(pickle.dumps(group))
    assert loaded.transform(pd.DataFrame({"c": ["zzz"]}))["c__frequency"].tolist() == [0.0]


def test_row_counts_count_missing_and_zero_values():
    X = pd.DataFrame({"a": [0, 1, None, 0], "b": [None, None, 5, 0], "c": ["x", None, "y", "z"]})
    out = RowCounts(["a", "b", "c"], ["a", "b"]).fit(X).transform(X)
    assert out["missing_count"].tolist() == [1, 2, 1, 0]
    assert out["zero_count"].tolist() == [1, 0, 0, 2]


def test_row_statistics_summarise_the_numbers_that_are_neither_zero_nor_missing():
    X = pd.DataFrame({"a": [0, 3.0, None, -3.0], "b": [0, 0, 0, 7.0], "c": [0, 1.0, 0, 0]})
    group = RowStatistics(["a", "b", "c"]).fit(X)
    out = group.transform(X)
    one, three, seven = np.log1p(1), np.log1p(3), np.log1p(7)
    assert list(out.columns) == [f"{n}_nonzero" for n in ("mean", "median", "max", "std")]
    assert out.loc[0].isna().all()  # nothing but zeros
    assert out.loc[1, "mean_nonzero"] == pytest.approx((three + one) / 2)
    assert out.loc[1, "max_nonzero"] == pytest.approx(three)
    assert out.loc[2].isna().all()  # a gap and zeros
    assert out.loc[3, "max_nonzero"] == pytest.approx(seven)  # the sign survives the log
    assert out.loc[3, "median_nonzero"] == pytest.approx((seven - three) / 2)
    assert out.loc[3, "std_nonzero"] == pytest.approx(np.std([-three, seven]))
    assert group.sources == [("a", "b", "c")] * 4


def hands(n=1500, seed=0):
    """Five cards as suits S1..S5 (1-4) and ranks C1..C5 (1-13), and a class that depends only on
    how the ranks repeat and whether the suits agree, never on which card is where."""
    rng = np.random.default_rng(seed)
    ranks = rng.integers(1, 14, (n, 5))
    pairs = rng.random(n) < 0.3  # a repeated rank is rare among random hands
    ranks[pairs, 1] = ranks[pairs, 0]
    suits = rng.integers(1, 5, (n, 5))
    flush = rng.random(n) < 0.3
    suits[flush] = suits[flush, :1]
    X = pd.DataFrame(
        np.hstack([suits, ranks]),
        columns=[f"S{i}" for i in range(1, 6)] + [f"C{i}" for i in range(1, 6)],
    )
    repeats = 5 - np.array([len(set(row)) for row in ranks])
    return X, np.minimum(repeats, 1) + 2 * flush


def test_set_statistics_describe_a_row_whatever_the_order_of_its_columns():
    X = pd.DataFrame(
        {
            "d1": [2, 5, 3, 1],
            "d2": [2, 5, 3, 2],
            "d3": [2, 4, 1, 3],
            "d4": [4, 6, 3, 4],
            "d5": [4, 4, 3, 5],
        }
    )
    group = SetStatistics([list(X.columns)]).fit(X)
    out = group.transform(X)
    name = "d1..d5"
    assert out[f"{name} distinct values"].tolist() == [2, 3, 2, 5]
    assert out[f"{name} commonest count"].tolist() == [3, 2, 4, 1]
    assert out[f"{name} second commonest count"].tolist() == [2, 2, 1, 1]
    assert out[f"{name} range"].tolist() == [2, 2, 2, 4]
    assert out[f"{name} value 1 in order"].tolist() == [2, 4, 1, 1]
    assert out[f"{name} value 5 in order"].tolist() == [4, 6, 3, 5]
    assert group.sources == [tuple(X.columns)] * len(group.names)
    shuffled = group.transform(X[["d4", "d2", "d5", "d1", "d3"]].set_axis(X.columns, axis=1))
    pd.testing.assert_frame_equal(shuffled, out)  # the same cards in another order


def test_set_statistics_leave_a_row_with_a_gap_missing_and_do_not_mind_other_numbers():
    X = pd.DataFrame({"a": [1.0, 2, 3], "b": [1.0, 2, None], "c": [2.0, 2, 3]})
    group = SetStatistics([["a", "b", "c"]]).fit(X)
    out = group.transform(X)
    assert out.loc[2].isna().all() and not out.loc[:1].isna().any().any()
    assert out["a..c distinct values"].tolist()[:2] == [2, 1]
    odd = pd.DataFrame({"a": [1.5, 2.0], "b": [1.5, 2.5], "c": [9.0, 9.0]})  # not whole numbers
    assert group.transform(odd)["a..c commonest count"].tolist() == [2, 1]


def test_set_statistics_do_not_depend_on_how_many_rows_are_computed_at_once(monkeypatch):
    X, _ = hands(40)
    group = SetStatistics([list(X.columns[:5]), list(X.columns[5:])]).fit(X)
    whole = group.transform(X)
    monkeypatch.setattr(features, "STATISTIC_CELLS", 30)  # 3 rows at a time
    pd.testing.assert_frame_equal(group.transform(X), whole)
    pd.testing.assert_frame_equal(group.transform(X), whole)  # and the same again
    assert len(group.transform(X.head(0))) == 0


def test_alike_columns_are_numbers_over_the_same_few_whole_values():
    rng = np.random.default_rng(0)
    n = 200
    X = pd.DataFrame(
        {
            **{f"d{i}": rng.integers(1, 7, n) for i in range(4)},  # dice
            **{f"s{i}": rng.integers(0, 2, n) for i in range(3)},  # flags
            "age": rng.integers(18, 90, n),
            "price": rng.normal(size=n),
            "text": rng.choice(list("xyz"), n),
        }
    )
    prep = Prep().fit(X)
    assert alike_columns(prep, X, {}) == [["d0", "d1", "d2", "d3"], ["s0", "s1", "s2"]]
    assert alike_columns(prep, X, {"s1": 0}) == [["s0", "s1", "s2"], ["d0", "d1", "d2", "d3"]]
    labels = [g.label for g in features.candidates(prep, X, [])]
    assert "statistics of alike columns per row" in labels


def test_no_set_when_columns_differ_in_domain_or_are_too_few_or_too_many_or_not_whole():
    rng = np.random.default_rng(1)
    n = 100

    def sets(frame):
        return alike_columns(Prep().fit(frame), frame, {})

    assert not sets(
        pd.DataFrame(
            {"a": rng.integers(1, 7, n), "b": rng.integers(1, 5, n), "c": rng.integers(0, 9, n)}
        )
    )
    assert not sets(pd.DataFrame({"a": rng.integers(1, 7, n), "b": rng.integers(1, 7, n)}))  # two
    wide = pd.DataFrame(rng.integers(0, 2, (n, 13)), columns=[f"f{i}" for i in range(13)])
    assert not sets(wide)  # too many to be a hand
    assert sets(wide.iloc[:, :12])
    floats = pd.DataFrame(rng.integers(1, 7, (n, 3)) + 0.5, columns=list("abc"))
    assert not sets(floats)
    wide_range = pd.DataFrame(rng.integers(0, 1000, (n, 4)), columns=list("abcd"))
    assert not sets(wide_range)  # a span of hundreds is a measure, not a kind of value
    many = pd.DataFrame(
        {f"g{k}_{i}": rng.integers(0, k + 2, n) for k in range(5) for i in range(3)}
    )
    assert len(sets(many)) == features.MAX_SETS


def test_the_gate_adopts_set_statistics_for_a_label_that_depends_on_how_cards_repeat():
    X, y = hands()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert "statistics of alike columns per row" in {g.label for g in kept}
    rng = np.random.default_rng(3)  # the same cards with a label that has nothing to do with them
    kept, verdicts = select_groups(
        X, rng.integers(0, 3, len(X)), "classification", 5, 0, Deadline(120)
    )
    assert "statistics of alike columns per row" not in {g.label for g in kept}


def test_set_statistics_survive_pickling():
    X, _ = hands(60)
    group = SetStatistics([list(X.columns[:5]), list(X.columns[5:])]).fit(X)
    clone = pickle.loads(pickle.dumps(group))  # noqa: S301 - a frame this test built
    pd.testing.assert_frame_equal(clone.transform(X), group.transform(X))
    assert clone.sources == group.sources


def test_candidates_offer_row_statistics_only_for_many_numbers():
    rng = np.random.default_rng(0)
    wide = pd.DataFrame(rng.normal(size=(50, 12)), columns=[f"n{i}" for i in range(12)])
    labels = [g.label for g in features.candidates(Prep().fit(wide), wide, [])]
    assert "statistics of numbers per row" in labels and "mean of numbers per row" in labels
    narrow = wide.iloc[:, :4]
    labels = [g.label for g in features.candidates(Prep().fit(narrow), narrow, [])]
    assert "statistics of numbers per row" not in labels and "mean of numbers per row" not in labels


def test_the_row_mean_keeps_zeros_and_leaves_missing_numbers_out():
    X = pd.DataFrame({"a": [0.0, 3.0, np.nan], "b": [4.0, np.nan, np.nan]})
    out = RowMean(["a", "b"]).fit(X).transform(X)
    assert out["mean"].iloc[:2].tolist() == [2.0, 3.0] and np.isnan(out["mean"].iloc[2])


def test_the_gate_adopts_the_row_mean_for_a_target_that_totals_columns_of_one_scale():
    rng = np.random.default_rng(0)
    X = pd.DataFrame(rng.integers(0, 15, (1500, 20)), columns=[f"n{i}" for i in range(20)])
    y = X.sum(axis=1).to_numpy() + rng.normal(size=len(X))
    kept, _ = select_groups(X, y, "regression", 5, 0, Deadline(120))
    assert "mean of numbers per row" in {g.label for g in kept}


def test_row_statistics_do_not_depend_on_how_many_rows_are_computed_at_once(monkeypatch):
    rng = np.random.default_rng(0)
    X = pd.DataFrame(rng.normal(size=(25, 4)) * (rng.random((25, 4)) < 0.6), columns=list("abcd"))
    group = RowStatistics(list(X.columns)).fit(X)
    whole = group.transform(X)
    monkeypatch.setattr(features, "STATISTIC_CELLS", 12)  # 3 rows at a time
    pd.testing.assert_frame_equal(group.transform(X), whole)
    assert len(group.transform(X.head(0))) == 0


def test_text_pairs_compare_the_words_of_two_columns():
    X = pd.DataFrame(
        {
            "a": ["How to learn Python 3", "What is a cat", "Same words", None, "go 2 the end"],
            "b": [
                "how to learn Python 3?",
                "Why is the sky blue today",
                "words Same",
                "x y",
                "go 3 the end",
            ],
        }
    )
    group = TextPairs(["a", "b"]).fit(X)
    out = group.transform(X).set_axis(TextPairs._PARTS, axis=1)
    assert out.loc[0, "equal"] == 1 and out.loc[0, "jaccard"] == 1 and out.loc[0, "common"] == 5
    assert out.loc[1, "common"] == 1 and out.loc[1, "same_first"] == 0
    assert out.loc[1, "words_diff"] == 2 and out.loc[1, "words_ratio"] == pytest.approx(4 / 6)
    assert out.loc[1, "shorter_share"] == pytest.approx(1 / 4)
    assert out.loc[2, "jaccard"] == 1 and out.loc[2, "equal"] == 0  # the same words, not the order
    assert out.loc[2, "same_first"] == 0 and out.loc[2, "same_last"] == 0
    assert out.loc[3].isna().all()  # a missing text
    assert out.loc[4, "same_numbers"] == 0 and out.loc[4, "same_first"] == 1
    assert out.loc[4, "same_last"] == 1
    assert group.sources == [("a", "b")] * len(TextPairs._PARTS)


def test_text_pairs_weigh_a_rare_shared_word_and_a_word_spelt_alike():
    common = [f"the cat sat {i}" for i in range(20)]  # "the" is in nearly every text: low weight
    X = pd.DataFrame(
        {
            "a": ["a quokka smiles", "the dog runs", "the colour red", "same text", None, *common],
            "b": ["one quokka here", "the bird flies", "the color red", "same text", "x", *common],
        }
    )
    group = TextPairs(["a", "b"]).fit(X)
    out = group.transform(X).set_axis(TextPairs._PARTS, axis=1)
    rare, frequent = out.loc[0, "tfidf_cosine"], out.loc[1, "tfidf_cosine"]
    assert out.loc[0, "common"] == out.loc[1, "common"] == 1  # one word shared in each
    assert rare > frequent  # but a rare one says more
    assert out.loc[3, "tfidf_cosine"] == pytest.approx(1) and out.loc[3, "char3_jaccard"] == 1
    assert out.loc[2, "char3_jaccard"] > out.loc[2, "jaccard"]  # colour and color share letters
    assert np.isnan(out.loc[4, "tfidf_cosine"]) and np.isnan(out.loc[4, "char3_jaccard"])
    new = pd.DataFrame({"a": ["zebra fish"], "b": ["zebra fish"]})  # words no training text has
    assert group.transform(new).set_axis(TextPairs._PARTS, axis=1).loc[0, "tfidf_cosine"] == 0
    old = pickle.loads(pickle.dumps(group))  # noqa: S301 - a group this test built
    del old.__dict__["_tfidf"]  # as a group saved before the weights existed
    kept = old.transform(X).set_axis(TextPairs._PARTS, axis=1)
    assert kept["tfidf_cosine"].isna().all()
    pd.testing.assert_series_equal(kept["char3_jaccard"], out["char3_jaccard"])


def test_text_pairs_do_not_depend_on_how_many_rows_are_read_at_once(monkeypatch):
    X = pd.DataFrame(
        {
            "a": [f"x{i % 3} y z{i % 5}" for i in range(25)],
            "b": [f"y x{i % 4} q" for i in range(25)],
        }
    )
    group = TextPairs(["a", "b"]).fit(X)
    whole = group.transform(X)
    monkeypatch.setattr(features, "PAIR_ROWS", 4)
    pd.testing.assert_frame_equal(group.transform(X), whole)
    assert len(group.transform(X.head(0))) == 0


def test_the_gate_adopts_row_statistics_that_explain_a_target_of_many_sparse_columns(monkeypatch):
    rng = np.random.default_rng(0)
    n, width = 1200, 40
    X = pd.DataFrame(
        rng.exponential(1000, (n, width)) * (rng.random((n, width)) < 0.2),
        columns=[f"n{i}" for i in range(width)],
    )
    level = rng.normal(size=n)  # the log scale of a row's values moves them all together
    X = X * np.exp(level)[:, None]
    y = np.log1p(X.where(X > 0)).mean(axis=1).fillna(0).to_numpy()
    kept, verdicts = select_groups(X, y, "regression", 5, 0, Deadline(120))
    assert "statistics of numbers per row" in {g.label for g in kept}
    monkeypatch.setattr(features, "MIN_STATISTIC_COLUMNS", 10**6)  # not offered
    kept, verdicts = select_groups(X, y, "regression", 5, 0, Deadline(120))
    assert "statistics of numbers per row" not in {v.group for v in verdicts}


def test_candidates_offer_text_pairs_only_for_two_text_columns():
    rng = np.random.default_rng(0)
    words = [f"word{i}" for i in range(40)]
    sentence = lambda: " ".join(rng.choice(words, 6))  # noqa: E731
    X = pd.DataFrame({"a": [sentence() for _ in range(200)], "b": [sentence() for _ in range(200)]})
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert "similarity of texts" in labels
    one = X[["a"]]
    labels = [g.label for g in features.candidates(Prep().fit(one), one, [])]
    assert "similarity of texts" not in labels


def test_candidates_try_text_pairs_early_for_running_texts_and_last_for_other_texts():
    rng = np.random.default_rng(0)
    words = [f"word{i}" for i in range(40)]
    sentence = lambda n: " ".join(rng.choice(words, n))  # noqa: E731
    prose = pd.DataFrame({c: [sentence(8) for _ in range(200)] for c in "ab"})
    labels = [g.label for g in features.candidates(Prep().fit(prose), prose, [])]
    assert labels.index("similarity of texts") < labels.index("text tokens of a")
    codes = pd.DataFrame({c: [f"{rng.choice(words)} {k % 50}" for k in range(200)] for c in "ab"})
    labels = [g.label for g in features.candidates(Prep().fit(codes), codes, [])]
    assert labels[-1] == "similarity of texts"  # no identifier column here


def test_text_pairs_compare_running_texts_even_when_other_text_columns_rank_higher():
    rng = np.random.default_rng(0)
    words = [f"word{i}" for i in range(60)]
    n = 300
    X = pd.DataFrame(
        {
            **{f"c{i}": [f"{rng.choice(words[:5])} {k % 40}" for k in range(n)] for i in range(3)},
            **{
                q: [" ".join(rng.choice(words, 9)) + f" {k}" for k in range(n)]
                for q in ("q1", "q2")
            },
        }
    )
    ranked = ["c0", "c1", "c2", "q1", "q2"]
    found = features.candidates(Prep().fit(X), X, ranked)
    pairs = next(g for g in found if g.label == "similarity of texts")
    assert pairs.columns[:2] == ("q1", "q2")
    labels = [g.label for g in found]
    assert labels.index("similarity of texts") < labels.index("text tokens of c0")


def test_candidates_try_the_differences_between_dates_before_the_groups_of_each_text():
    days = pd.date_range("2024-01-01", periods=300, freq="D")
    X = pd.DataFrame(
        {
            "start": days,
            "end": days + pd.to_timedelta(np.arange(300) % 30, unit="D"),
            "ids": [" ".join(str(i * 7 + k) for k in range(9)) for i in range(300)],
        }
    )
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert labels.index("differences between dates") < labels.index("text tokens of ids")
    assert labels.index("text shape of ids") < labels.index("more parts of dates")


def test_the_gate_adopts_text_pairs_that_explain_whether_two_texts_match(monkeypatch):
    rng = np.random.default_rng(0)
    words = [f"w{i}" for i in range(300)]
    n = 1500
    first, second, y = [], [], []
    for _ in range(n):
        one = list(rng.choice(words, 8, replace=False))
        same = rng.random() < 0.5
        other = list(one) if same else list(rng.choice(words, 8, replace=False))
        if same:
            rng.shuffle(other)
            other[0] = str(rng.choice(words))
        first.append(" ".join(one))
        second.append(" ".join(other))
        y.append(int(same))
    X, y = pd.DataFrame({"a": first, "b": second}), np.array(y)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert "similarity of texts" in {g.label for g in kept}
    monkeypatch.setattr(features, "MAX_PAIR_TEXTS", 1)  # never offered
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert "similarity of texts" not in {v.group for v in verdicts}


def test_date_parts_and_differences():
    X = pd.DataFrame(
        {
            "a": pd.to_datetime(["2024-01-06 13:30", "2024-03-02 01:00", "2024-07-01 23:59"]),
            "b": pd.to_datetime(["2024-01-05 13:30", "2024-03-01 01:00", "2024-06-01 23:59"]),
        }
    )
    parts = DateParts(["a"]).fit(X)
    out = parts.transform(X)
    assert out["a__hour"].tolist() == [13, 1, 23]
    assert out["a__is_weekend"].tolist() == [1.0, 1.0, 0.0]
    diff = DateDifferences(["a", "b"]).fit(X).transform(X)
    assert diff["a - b"].tolist() == [86400.0, 86400.0, 30 * 86400.0]
    assert DateDifferences(["a", "b"]).fit(X).sources == [("a", "b")]


def test_date_parts_of_day_first_strings():
    X = pd.DataFrame(
        {
            "a": ["25-12-2024 13:30", "02-10-2024 01:00"],
            "b": ["24-12-2024 13:30", "30-09-2024 01:00"],
        }
    )
    out = DateParts(["a"]).fit(X).transform(X)
    assert out["a__hour"].tolist() == [13, 1] and out["a__dayofyear"].tolist() == [360, 276]
    diff = DateDifferences(["a", "b"]).fit(X).transform(X)
    assert diff["a - b"].tolist() == [86400.0, 2 * 86400.0]
    fitted = DateParts(["a"]).fit(X)
    one = fitted.transform(X.head(1).assign(a="03-11-2024 10:00"))
    assert one["a__dayofyear"].tolist() == [308]  # 3 November: day first, as fitted


def test_number_pairs_cover_each_operation_and_guard_division():
    X = pd.DataFrame({"a": [1.0, 2.0, 3.0, 4.0], "b": [0.0, 2.0, 5.0, 8.0]})
    assert NumberPairs("sum", ["a", "b"]).fit(X).transform(X)["a + b"].tolist() == [1, 4, 8, 12]
    assert NumberPairs("product", ["a", "b"]).fit(X).transform(X)["a * b"].tolist() == [
        0,
        4,
        15,
        32,
    ]
    ratio = NumberPairs("ratio", ["a", "b"]).fit(X)
    assert set(ratio.names) == {"a / b", "b / a"}
    assert np.isnan(ratio.transform(X)["a / b"].iloc[0])
    assert ratio.transform(X)["b / a"].tolist() == [0, 1, 5 / 3, 2]


def test_group_means_need_enough_rows_per_level():
    X = pd.DataFrame({"c": ["a"] * 6 + ["b"] * 2, "n": [1.0, 2, 3, 4, 5, 6, 10, 20]})
    group = GroupMeans(["c"], ["n"]).fit(X)
    out = group.transform(X)
    assert out["n mean by c"].iloc[0] == pytest.approx(3.5)
    assert np.isnan(out["n mean by c"].iloc[-1])  # two rows: not enough
    assert out["n minus mean by c"].iloc[0] == pytest.approx(-2.5)


def test_category_pairs_share_of_the_combination():
    X = pd.DataFrame({"a": ["x", "x", "y", "y"], "b": ["p", "p", "p", "q"]})
    out = CategoryPairs(["a", "b"]).fit(X).transform(X)["a x b frequency"]
    assert out.tolist() == [0.5, 0.5, 0.25, 0.25]


def test_category_pairs_give_an_unseen_pair_the_rarest_share():
    X = pd.DataFrame({"a": ["x", "x", "y", "y"], "b": ["p", "p", "p", "q"]})
    group = CategoryPairs(["a", "b"]).fit(X)
    new = pd.DataFrame({"a": ["x", "z"], "b": ["q", "p"]})  # a new combination, a new category
    assert group.transform(new)["a x b frequency"].tolist() == [0.25, 0.25]


def test_category_pairs_pickled_without_the_unseen_share_keep_zero():
    X = pd.DataFrame({"a": ["x", "x", "y", "y"], "b": ["p", "p", "p", "q"]})
    group = CategoryPairs(["a", "b"]).fit(X)
    del group.__dict__["_unseen"]
    loaded = pickle.loads(pickle.dumps(group))
    out = loaded.transform(pd.DataFrame({"a": ["z"], "b": ["p"]}))["a x b frequency"]
    assert out.tolist() == [0.0]


def test_prep_adds_groups_after_the_plain_features_and_names_their_sources():
    X, _ = people()
    plain = Prep().fit(X)
    prep = Prep().fit(X, [TextTokens("name")])
    assert prep.feature_names[: len(plain.feature_names)] == plain.feature_names
    extra = prep.feature_names[len(plain.feature_names) :]
    assert extra and all(name.startswith("name__has_") for name in extra)
    assert prep.sources[len(plain.feature_names) :] == [("name",)] * len(extra)
    for view in (prep.tree(X), prep.dense(X), prep.catboost(X)):
        assert view.shape == (len(X), len(prep.feature_names))
    assert prep.linear(X).shape[0] == len(X)
    assert prep.columns == plain.columns  # derived features need no extra input columns


def test_prep_skips_groups_on_columns_it_does_not_use():
    X, _ = people()
    X["const"] = 1
    prep = Prep().fit(X, [TextTokens("const"), TextTokens("name")])
    assert [g.columns for g in prep.groups] == [("name",)]


def test_groups_are_fitted_on_a_copy():
    X, _ = people()
    group = TextTokens("name")
    Prep().fit(X, [group])
    assert not hasattr(group, "_tokens")


def test_attribution_splits_a_feature_over_its_sources_and_sums_to_one():
    X = pd.DataFrame({"a": np.arange(30.0), "b": np.arange(30.0)[::-1] ** 2, "c": list("xy") * 15})
    prep = Prep().fit(X, [NumberPairs("sum", ["a", "b"])])
    matrix = attribution(prep)
    assert matrix.shape == (3, len(prep.feature_names))
    assert np.allclose(matrix.sum(axis=0), 1.0)
    pair = prep.feature_names.index("a + b")
    assert matrix[:, pair].tolist() == [0.5, 0.5, 0.0]


def test_attribution_reads_models_whose_sources_are_plain_names():
    X = pd.DataFrame({"a": np.arange(30.0), "b": np.arange(30.0)[::-1] ** 2})
    prep = Prep().fit(X)
    prep.sources = ["a", "b"]  # what models of older versions hold
    assert attribution(prep).tolist() == [[1.0, 0.0], [0.0, 1.0]]


def test_a_prep_pickled_by_an_older_version_still_transforms():
    import pickle

    rng = np.random.default_rng(0)
    X = pd.DataFrame({"a": rng.normal(size=60), "c": rng.choice(list("xy"), 60)})
    prep = Prep().fit(X)
    for name in ("groups", "_logged"):  # attributes that older versions never set
        prep.__dict__.pop(name, None)
    prep.sources = [s[0] for s in prep.sources]  # older versions held plain names
    old = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    assert old.tree(X).shape == (60, 2) and old.linear(X).shape[0] == 60
    assert attribution(old).tolist() == [[1.0, 0.0], [0.0, 1.0]]


def test_linear_view_log_transforms_skewed_non_negative_numbers_only():
    rng = np.random.default_rng(0)
    X = pd.DataFrame({"skew": rng.exponential(1.0, 500) ** 4, "even": rng.normal(size=500)})
    prep = Prep().fit(X)
    view = prep.linear(X)
    assert prep._logged == ("f0",)
    assert abs(view["f0"].mean()) < 1e-9 and abs(view["f0"].skew()) < 2
    assert view["f1"].corr(X["even"]) > 0.999


def test_value_frequency_counts_repeated_numbers_and_gives_unseen_the_rarest_share():
    X = pd.DataFrame({"fare": [7.25] * 6 + [10.0] * 3 + [None]})
    group = ValueFrequency(["fare"]).fit(X)
    out = group.transform(pd.DataFrame({"fare": [7.25, 10.0, 99.0, None]}))["fare__value_frequency"]
    assert out.iloc[:3].tolist() == pytest.approx([6 / 9, 3 / 9, 3 / 9])  # unseen = rarest
    assert np.isnan(out.iloc[3])
    singles = pd.DataFrame({"fare": [7.25] * 6 + [10.0] * 3 + [1.0]})
    out = ValueFrequency(["fare"]).fit(singles).transform(pd.DataFrame({"fare": [99.0]}))
    assert out["fare__value_frequency"].tolist() == pytest.approx([1 / 10])  # one row's share


def test_value_frequency_pickles_with_its_unseen_share():
    X = pd.DataFrame({"fare": [7.25] * 6 + [10.0] * 3})
    loaded = pickle.loads(pickle.dumps(ValueFrequency(["fare"]).fit(X)))
    out = loaded.transform(pd.DataFrame({"fare": [99.0]}))["fare__value_frequency"]
    assert out.tolist() == pytest.approx([3 / 9])


def test_cluster_distances_assign_a_cluster_and_a_distance_to_every_row():
    rng = np.random.default_rng(0)
    near = rng.normal(0, 0.1, (150, 2))
    far = rng.normal(10, 0.1, (150, 2))
    X = pd.DataFrame(np.vstack([near, far]), columns=["a", "b"])
    X.loc[0, "a"] = None
    group = ClusterDistances(["a", "b"]).fit(X)
    out = group.transform(X)
    assert out.shape == (300, 2) and not out.isna().any().any()
    assert out["cluster"].iloc[1] != out["cluster"].iloc[-1]
    assert out["cluster_distance"].max() < 3  # every row is close to a centre
    assert group.sources == [("a", "b")] * 2


def test_candidates_offer_value_frequency_only_for_repeating_numbers():
    rng = np.random.default_rng(0)
    X = pd.DataFrame({"repeats": rng.choice(np.arange(20.0), 300), "unique": rng.normal(size=300)})
    labels = [g.label for g in features.candidates(Prep().fit(X), X, ["unique", "repeats"])]
    assert "frequencies of repeated numbers" in labels
    assert "clusters of numbers" in labels
    only_unique = X[["unique"]]
    labels = [g.label for g in features.candidates(Prep().fit(only_unique), only_unique, [])]
    assert "frequencies of repeated numbers" not in labels and "clusters of numbers" not in labels


def test_paired_and_passes_demand_a_clear_consistent_gain():
    before = np.full(10, 0.5)
    assert passes(before, before - np.linspace(0.02, 0.03, 10))
    assert not passes(before, before)  # no gain
    noisy = before - np.array([0.1, -0.09, 0.1, -0.09, 0.1, -0.09, 0.1, -0.09, 0.1, -0.08])
    assert not passes(before, noisy)  # a mean gain the folds do not agree on
    assert not passes(before, before - 1e-5)  # too small a share of the loss
    gain, error, share = paired(before, before - 0.01)
    assert gain == pytest.approx(0.01) and share == 1.0 and error == pytest.approx(0.0)


def test_the_gate_adopts_a_group_that_explains_the_label():
    X, y = people()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    adopted = {v.group for v in verdicts if v.adopted}
    assert "text tokens of name" in adopted
    assert [g.label for g in kept] == [v.group for v in verdicts if v.adopted]
    assert all(v.reason == "adopted" for v in verdicts if v.adopted)


def test_the_gate_keeps_the_rows_of_a_group_in_one_fold():
    X, y = people()
    groups = np.arange(len(X)) // 6
    gate = features._Gate(X, y, "classification", 5, 0, groups=groups)
    for repeat in range(2):
        for train, valid in gate.folds(repeat):
            assert not set(groups[train]) & set(groups[valid])
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120), row_groups=groups)
    assert verdicts


def test_the_gate_lowers_its_folds_to_the_groups_it_has():
    X, y = people()
    gate = features._Gate(X, y, "classification", 5, 0, groups=np.arange(len(X)) % 3)
    assert gate.nfolds == 3


def test_the_gate_adopts_nothing_for_noise():
    X, y = noise_text()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert kept == []
    assert not any(v.adopted for v in verdicts)
    assert verdicts  # the candidates were judged


def test_the_gate_does_not_reward_columns_that_carry_nothing():
    """The label is learnable (a product of two numbers) but only from those two columns, so a
    group must not win merely by adding columns that a column-sampling model could draw."""
    rng = np.random.default_rng(0)
    n = 600
    X = pd.DataFrame(
        {
            "a": rng.normal(size=n),
            "b": rng.normal(size=n),
            "c": rng.choice(list("wxyz"), n),
            "t": [f"x{k} y" for k in rng.integers(0, 40, n)],
        }
    )
    y = (X["a"] * X["b"] > 0).astype(int).to_numpy()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    adopted = {v.group for v in verdicts if v.adopted}
    assert not adopted & {
        "text shape of t",
        "text tokens of t",
        "means of numbers within categories",
    }
    assert "product of numbers" in adopted or not adopted  # the real structure may be found


def test_the_sample_keeps_every_class_and_never_fails(monkeypatch):
    monkeypatch.setattr(features, "GATE_ROWS", 300)
    rng = np.random.default_rng(0)
    for n, classes in ((301, 2), (305, 10), (2000, 3)):
        y = np.arange(n) % classes
        rows = features._sample(y, "classification", 0)
        assert set(y[rows]) == set(range(classes)) and len(rows) >= 300
        assert (np.diff(rows) > 0).all()
    X = pd.DataFrame({"a": rng.normal(size=301), "b": rng.normal(size=301)})
    kept, verdicts = select_groups(X, np.arange(301) % 2, "classification", 5, 0, Deadline(60))
    assert verdicts
    assert len(features._sample(np.zeros(1000), "regression", 0)) == 300


def _gate_sizes(monkeypatch, deadline_secs):
    """Rows of every gate that ``select_groups`` builds, when a repeat of the folds takes 10 s."""
    sizes = []

    class Recording(features._Gate):
        def __init__(self, X, *args, **kwargs):
            sizes.append(len(X))
            super().__init__(X, *args, **kwargs)

        def secs(self, groups):
            return 10.0

    monkeypatch.setattr(features, "_Gate", Recording)
    monkeypatch.setattr(features, "GATE_ROWS", 600)
    monkeypatch.setattr(features, "GATE_MIN_ROWS", 100)
    X, y = people(1000)
    _, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(deadline_secs))
    return sizes, verdicts


def test_a_short_gate_judges_on_fewer_rows(monkeypatch):
    (first, second), verdicts = _gate_sizes(
        monkeypatch, 60
    )  # 60 s cover 6 repeats of the 40 wanted
    assert first == 600 and 100 <= second < 600
    assert any(v.reason != "time" for v in verdicts)  # groups were judged on the smaller gate


def test_a_gate_with_time_enough_keeps_all_its_rows(monkeypatch):
    assert _gate_sizes(monkeypatch, 10_000)[0] == [600]


def test_the_gate_works_for_regression_too():
    X, y = people()
    kept, verdicts = select_groups(X, y.astype(float), "regression", 5, 0, Deadline(120))
    assert "text tokens of name" in {g.label for g in kept}


def test_the_gate_builds_no_view_once_the_time_is_gone(monkeypatch):
    X, y = people()
    gate = features._Gate(X, y, "classification", 5, 0, lambda: True)
    monkeypatch.setattr(
        features.Prep, "tree", lambda *_: pytest.fail("the view was built after the deadline")
    )
    with pytest.raises(features._OutOfTime):
        gate.losses([], range(1))


def test_the_gate_stops_at_the_deadline_and_on_cancellation():
    X, y = people()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(0))
    assert (
        kept == [] and verdicts and {v.reason for v in verdicts} <= {"time", "no varying feature"}
    )
    kept, verdicts = select_groups(
        X, y, "classification", 5, 0, Deadline(120), should_stop=lambda: True
    )
    assert kept == []


def test_the_final_check_drops_everything_when_the_kept_groups_do_not_hold_up(monkeypatch):
    X, y = people()
    real = features.passes
    calls = []

    def fail_the_last(before, after, z=features.GATE_Z):
        calls.append(len(before))
        return False if len(before) == 2 * features.GATE_FOLDS else real(before, after, z)

    monkeypatch.setattr(features, "passes", fail_the_last)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert kept == []
    assert any(v.reason == "final check" for v in verdicts)


def test_the_gate_samples_large_data_without_changing_the_columns(monkeypatch):
    monkeypatch.setattr(features, "GATE_ROWS", 300)
    X, y = people(900)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert "text tokens of name" in {g.label for g in kept}


def test_automl_records_the_groups_it_tried_and_uses_the_adopted_ones():
    X, y = people()
    df = X.assign(label=np.where(y == 1, "yes", "no"))
    config = TrainConfig(target="label", max_runtime_secs=60, max_models=4)
    events = []
    model = AutoML(config, emit=events.append, families=["LightGBM"]).fit(df)
    tried = {row["group"]: row for row in model.features}
    assert tried["text tokens of name"]["adopted"]
    assert any(name.startswith("name__has_") for name in model.prep.feature_names)
    notice = [e for e in events if e.type == "notice" and e.data.get("kind") == "features"]
    assert len(notice) == 1 and notice[0].data["groups"] == model.features
    assert model.predict(df).tolist() == df["label"].tolist() or model.metrics["accuracy"] > 0.9
    importance = model.feature_importance
    assert importance["name"] > 0.5 and abs(importance.sum() - 1) < 1e-9
    assert feature_importance(model.members, model.prep).equals(importance)


def test_automl_without_feature_engineering_adds_nothing():
    X, y = people()
    df = X.assign(label=np.where(y == 1, "yes", "no"))
    config = TrainConfig(
        target="label", max_runtime_secs=60, max_models=4, feature_engineering=False
    )
    model = AutoML(config, families=["LightGBM"]).fit(df)
    assert model.features is None
    assert model.prep.groups == ()


def test_automl_trains_on_when_the_gate_fails(monkeypatch):
    X, y = people()
    df = X.assign(label=np.where(y == 1, "yes", "no"))

    def boom(*args, **kwargs):
        raise RuntimeError("gate broke")

    monkeypatch.setattr("fione.engine.automl.select_groups", boom)
    events = []
    config = TrainConfig(target="label", max_runtime_secs=60, max_models=4)
    model = AutoML(config, emit=events.append, families=["LightGBM"]).fit(df)
    assert model.prep.groups == () and model.features is None
    assert any(e.data.get("kind") == "features_error" for e in events if e.type == "notice")


def test_feature_engineering_must_be_a_flag():
    from fione.engine.config import ConfigError

    assert TrainConfig(target="t").feature_engineering is True
    with pytest.raises(ConfigError, match="feature_engineering"):
        TrainConfig(target="t", feature_engineering="yes").validate()


def test_groups_whose_last_check_is_cut_short_by_the_deadline_are_not_kept(monkeypatch):
    X, y = people()
    real = features._Gate.losses

    def cut_the_final_check(self, groups, repeats):
        if min(repeats) >= features.GATE_REPEATS:  # the folds only the final check uses
            raise features._OutOfTime
        return real(self, groups, repeats)

    monkeypatch.setattr(features._Gate, "losses", cut_the_final_check)
    monkeypatch.setattr(features, "DECISIVE_GAIN", 2.0)  # no gain is that large
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert kept == [] and not any(v.adopted for v in verdicts)
    assert "time" in {v.reason for v in verdicts}


def test_a_decisive_group_is_kept_when_the_deadline_cuts_the_last_check(monkeypatch):
    X, y = people()
    real = features._Gate.losses

    def cut_the_final_check(self, groups, repeats):
        if min(repeats) >= features.GATE_REPEATS:
            raise features._OutOfTime
        return real(self, groups, repeats)

    monkeypatch.setattr(features._Gate, "losses", cut_the_final_check)
    monkeypatch.setattr(features, "DECISIVE_GAIN", 0.0)  # every adopted group counts
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    adopted = {v.group for v in verdicts if v.adopted}
    assert adopted and {g.label for g in kept} == adopted


def test_the_gate_fits_each_group_once_however_many_views_read_it(monkeypatch):
    X, y = people()
    fits = []
    real = features.Group.fit

    def counting(self, frame, y=None):
        fits.append(self.label)
        return real(self, frame, y)

    monkeypatch.setattr(features.Group, "fit", counting)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert kept and len(fits) == len(set(fits))
    assert {v.group for v in verdicts if v.features} <= set(fits)


class _Clock:
    """A deadline with this much time left that never expires, so only the choice of what to
    judge can be told apart from the gate being cut off."""

    def __init__(self, left):
        self.left = left

    def remaining(self):
        return self.left

    def expired(self):
        return False


def test_the_search_stops_for_the_last_check_when_time_is_short(monkeypatch):
    X, y = people()
    monkeypatch.setattr(features, "DECISIVE_GAIN", 2.0)  # no gain is that large
    full_kept, full = select_groups(X, y, "classification", 5, 0, Deadline(120))
    monkeypatch.setattr(features._Gate, "last_check_secs", lambda self, groups: 10.0)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, _Clock(5.0))
    adopted = [v.group for v in verdicts if v.adopted]
    assert adopted and [g.label for g in kept] == adopted  # confirmed, not dropped for time
    assert all(v.reason == "adopted" for v in verdicts if v.adopted)
    left = [v for v in verdicts if v.reason == "time"]
    assert left and len(verdicts) == len(full)  # every candidate has a verdict
    assert len(left) > len([v for v in full if v.reason == "time"])


def test_the_search_goes_on_while_the_time_left_covers_the_last_check(monkeypatch):
    X, y = people()
    monkeypatch.setattr(features, "DECISIVE_GAIN", 2.0)
    monkeypatch.setattr(features._Gate, "last_check_secs", lambda self, groups: 1.0)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, _Clock(1e9))
    assert not any(v.reason == "time" for v in verdicts)


def test_a_decisive_group_needs_no_time_for_the_last_check(monkeypatch):
    X, y = people()
    monkeypatch.setattr(features, "DECISIVE_GAIN", 0.0)  # every adopted group counts
    monkeypatch.setattr(features._Gate, "last_check_secs", lambda self, groups: 10.0)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, _Clock(5.0))
    assert not any(v.reason == "time" for v in verdicts)


def test_the_gate_estimates_the_last_check_from_the_repeats_it_has_run():
    X, y = people()
    gate = features._Gate(X, y, "classification", 5, 0)
    group = features.TextTokens("name")
    gate.losses([], range(1))
    gate.losses([group], range(1))
    assert gate.secs([group]) == gate._secs[(group.label,)] > 0
    secs = gate.last_check_secs([group])
    assert secs == features.FINAL_REPEATS * (gate.secs([]) + gate.secs([group])) > 0
    assert gate.secs([features.TextShape("name")]) == max(gate._secs.values())  # not measured


def test_the_deadline_is_polled_inside_the_comparisons():
    X, y = people()
    polls = []

    def stop():
        polls.append(1)
        return len(polls) > 12  # a few folds into the first candidate

    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120), should_stop=stop)
    assert kept == [] and len(polls) <= 14
    assert {v.reason for v in verdicts} == {"time"}


def test_every_seed_gives_valid_folds(monkeypatch):
    monkeypatch.setattr(features, "GATE_ROWS", 150)  # so that the sampling path runs too
    X, y = people(200)
    kept, verdicts = select_groups(X, y, "classification", 5, 2**32 - 1, Deadline(120))
    assert verdicts


def test_a_model_with_adopted_groups_survives_the_signed_artifact_round_trip(tmp_path):
    from fione.engine.artifact import load_model, save_model
    from fione.engine.explain import contributions
    from fione.storage import LocalStorage

    X, y = people()
    df = X.assign(label=np.where(y == 1, "yes", "no"))
    config = TrainConfig(target="label", max_runtime_secs=60, max_models=4)
    model = AutoML(config, families=["LightGBM"]).fit(df)
    assert model.prep.groups
    storage, secret = LocalStorage(tmp_path / "store"), bytes(range(32))
    save_model(model, storage, "models/1/", secret, image_tag="test")
    loaded = load_model(storage, "models/1/", secret)
    assert loaded.prep.feature_names == model.prep.feature_names
    assert loaded.predict_proba(df).equals(model.predict_proba(df))
    again, before = contributions(loaded, df.head(20)), contributions(model, df.head(20))
    assert np.array_equal(again.values, before.values)
    assert loaded.features == model.features


def test_every_kind_of_group_pickles_and_transforms_alike():
    import pickle

    rng = np.random.default_rng(0)
    n = 120
    X = pd.DataFrame(
        {
            "a": rng.normal(size=n),
            "b": rng.integers(0, 20, n).astype(float),
            "k1": rng.integers(1, 7, n),
            "k2": rng.integers(1, 7, n),
            "k3": rng.integers(1, 7, n),
            "c": rng.choice(list("xyz"), n),
            "d": rng.choice(list("pq"), n),
            "t": [
                f"{['red', 'green', 'blue'][i % 3]} {['apple', 'pear'][i % 2]} {i}"
                for i in range(n)
            ],
            "u": [f"{['red', 'blue'][i % 2]} {i % 7} apple" for i in range(n)],
            "when": pd.date_range("2024-01-01", periods=n, freq="7h"),
            "then": pd.date_range("2023-06-01", periods=n, freq="5h"),
        }
    )
    groups = [
        TextShape("t"),
        TextTokens("t"),
        CategoryFrequency(["c", "d"]),
        RowCounts(list(X.columns), ["a", "b"]),
        RowStatistics(["a", "b"]),
        TextPairs(["t", "u"]),
        DateParts(["when", "then"]),
        DateDifferences(["when", "then"]),
        NumberPairs("ratio", ["a", "b"]),
        GroupMeans(["c"], ["a", "b"]),
        CategoryPairs(["c", "d"]),
        ValueFrequency(["b"]),
        ClusterDistances(["a", "b"]),
        SetStatistics([["k1", "k2", "k3"]]),
    ]
    prep = Prep().fit(X, groups)
    assert {type(g) for g in prep.groups} == {type(g) for g in groups}
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    for view in ("tree", "dense", "catboost", "linear"):
        pd.testing.assert_frame_equal(getattr(prep, view)(X), getattr(clone, view)(X))
    for view in ("tree", "dense", "catboost", "linear"):
        assert len(getattr(prep, view)(X.head(0))) == 0
    one_row = X.head(1)
    assert np.array_equal(prep.dense(one_row), prep.dense(X).head(1))  # no batch dependence


def test_text_groups_are_offered_for_structured_strings_only():
    rng = np.random.default_rng(0)
    n = 300
    X = pd.DataFrame(
        {
            "name": [f"Smith{i % 40}, Mr. John{i}" for i in range(n)],
            "cabin": [f"{rng.choice(list('ABCDE'))}{rng.integers(1, 99)}" for _ in range(n)],
            "town": rng.choice([f"Town{chr(97 + i)}" for i in range(20)], n),  # one word
            "x": rng.normal(size=n),
        }
    )
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert "text tokens of name" in labels and "text tokens of cabin" in labels
    assert not any("town" in label for label in labels)


def test_many_string_columns_do_not_crowd_out_the_other_groups():
    rng = np.random.default_rng(0)
    n = 300
    X = pd.DataFrame(
        {f"text{i}": [f"a{j % 30} b{j % 7}" for j in rng.integers(0, 1000, n)] for i in range(25)}
    )
    X["a"], X["b"], X["c"] = rng.normal(size=n), rng.normal(size=n), rng.integers(0, 20, n)
    labels = [g.label for g in features.candidates(Prep().fit(X), X, [])]
    assert sum(label.startswith("text tokens") for label in labels) == features.MAX_TEXT_COLUMNS
    assert "sum of numbers" in labels and "clusters of numbers" in labels
    assert len(labels) <= features.MAX_CANDIDATES


def test_value_frequency_stores_only_repeated_values_up_to_the_cap(monkeypatch):
    monkeypatch.setattr(features, "MAX_REPEATED_VALUES", 3)
    values = [1.0] * 10 + [2.0] * 8 + [3.0] * 6 + [4.0] * 4 + list(np.arange(100.0, 120.0))
    X = pd.DataFrame({"v": values})
    group = ValueFrequency(["v"]).fit(X)
    assert set(group._shares["v"]) == {1.0, 2.0, 3.0}
    out = group.transform(pd.DataFrame({"v": [1.0, 4.0, 105.0, 555.0]}))["v__value_frequency"]
    n = len(values)
    assert out.tolist() == pytest.approx([10 / n, 1 / n, 1 / n, 1 / n])


@pytest.mark.parametrize(
    ("left", "secs"),
    [(60.0, 18.0), (120.0, 30.0), (180.0, 30.0), (600.0, 90.0), (3600.0, 540.0)],
)
def test_a_short_run_gives_the_feature_choice_a_minimum_of_time(left, secs):
    assert AutoML._feature_secs(left) == pytest.approx(secs)


def _id_frame(n=60):
    # groups of 1, 2 and 3 members, and decks that are not equally common
    pid = [f"{g:04d}_{m:02d}" for g in range(1, n) for m in range(1, (g - 1) % 3 + 2)][:n]
    deck = "ABBCCCDDDD"
    return pd.DataFrame(
        {
            "pid": pid,
            "cabin": [f"{deck[i % 10]}/{i % 17}/{'S' if i % 3 == 0 else 'P'}" for i in range(n)],
            "x": np.arange(n, dtype=float),
        }
    )


def test_id_parts_read_numbers_frequencies_and_the_group_size():
    X = _id_frame()
    group = IdParts(["pid", "cabin"]).fit(X)
    assert group.names == [
        "pid__part1",
        "pid__part2",
        "pid__group_size",
        "cabin__part2",
        "cabin__part3_frequency",
        "cabin__group_size",
    ]
    out = group.transform(X)
    assert out["pid__part1"].iloc[:4].tolist() == [1, 2, 2, 3]
    assert out["pid__part2"].iloc[:4].tolist() == [1, 1, 2, 1]
    assert out["pid__group_size"].iloc[:4].tolist() == [1, 2, 2, 3]
    assert out["cabin__group_size"].iloc[0] == 6  # the deck is the first field: A in 6 rows
    assert out["cabin__part2"].iloc[:3].tolist() == [0, 1, 2]
    assert out["cabin__part3_frequency"].iloc[0] == pytest.approx(20 / 60)  # side S
    assert group.sources == [("pid",)] * 3 + [("cabin",)] * 3


def test_id_parts_give_missing_for_unseen_values_and_do_not_depend_on_the_batch():
    X = _id_frame()
    group = IdParts(["pid", "cabin"]).fit(X)
    new = pd.DataFrame(
        {
            "pid": ["0002_01", "9999_01", None, "oops", "0003_x"],
            "cabin": ["B/3/P", "Z/3/P", None, "B/3", "B/3/Q"],
        }
    )
    out = group.transform(new)
    assert out["pid__group_size"].iloc[0] == 2
    assert out["pid__group_size"].iloc[1:4].isna().all()  # unseen, missing, not splitting
    assert out["pid__part1"].iloc[1] == 9999 and np.isnan(out["pid__part1"].iloc[3])
    assert np.isnan(out["pid__part2"].iloc[4])  # not a number
    assert out["cabin__group_size"].iloc[0] > 0 and np.isnan(out["cabin__group_size"].iloc[1])
    assert out["cabin__part3_frequency"].iloc[0] > 0
    assert np.isnan(out["cabin__part3_frequency"].iloc[4])
    assert out["cabin__group_size"].isna().iloc[[1, 2, 3]].all()  # unseen deck: not zero
    for i in range(len(new)):  # one row at a time gives the same values
        pd.testing.assert_frame_equal(group.transform(new.iloc[[i]]), out.iloc[[i]])
    assert len(group.transform(new.head(0))) == 0


def test_id_parts_are_offered_last_and_only_for_identifier_columns():
    X = _id_frame()
    prep = Prep().fit(X)
    labels = [g.label for g in features.candidates(prep, X, ["x"])]
    assert labels[-1] == "parts of identifiers"
    ids = features.candidates(prep, X, [])[-1]
    assert ids.columns == ("pid", "cabin")
    # without such a column the candidates are the ones there are without this group
    plain = X.assign(
        pid=[f"id{i}" for i in range(len(X))],  # no delimiter
        cabin=[f"{'ABCDE'[i % 5]}/{i % 17}/{'PS'[i % 2]}/{i % 3}/q" for i in range(len(X))],  # 5
    )
    plain_labels = [g.label for g in features.candidates(Prep().fit(plain), plain, [])]
    assert "parts of identifiers" not in plain_labels
    expected = [g.label for g in features.candidates(prep, X, [])][:-1]
    assert [g.label for g in features.candidates(prep, X, [])][-1] == "parts of identifiers"
    assert expected  # the other candidates stay as they are


def test_candidates_are_unchanged_when_no_column_is_an_identifier(monkeypatch):
    rng = np.random.default_rng(0)
    n = 300
    X = pd.DataFrame(
        {
            "name": [f"Smith{i % 40}, Mr. John{i}" for i in range(n)],
            "town": rng.choice([f"Town{chr(97 + i)}" for i in range(20)], n),
            "mixed": [f"{'ABCDE'[i % 5]}{i % 99}" for i in range(n)],
            "a": rng.normal(size=n),
            "b": rng.normal(size=n),
        }
    )
    before = [(type(g).__name__, g.label) for g in features.candidates(Prep().fit(X), X, [])]
    assert "IdParts" not in [name for name, _ in before]
    monkeypatch.setattr(features, "IdParts", None)  # would fail if it were ever built
    after = [(type(g).__name__, g.label) for g in features.candidates(Prep().fit(X), X, [])]
    assert after == before


def test_id_layout_needs_a_common_field_count_and_many_distinct_values():
    layout = features._id_layout
    assert layout(pd.Series([f"{i}_{i % 3}" for i in range(50)])) == ("_", 2)
    assert layout(pd.Series([f"{i}.{i % 3}.{i % 5}" for i in range(50)])) == (".", 3)
    assert layout(pd.Series([f"a:{i}" for i in range(50)])) == (":", 2)
    assert layout(pd.Series([f"{i}" for i in range(50)])) is None  # one field
    assert layout(pd.Series([f"{i}_{i}_{i}_{i}_{i}" for i in range(50)])) is None  # five fields
    assert layout(pd.Series(["a_b", "c_d", "e_f"] * 20)) is None  # three distinct values
    mostly = [f"{i}_{i % 3}" for i in range(97)] + ["x", "y", "z"]
    assert layout(pd.Series(mostly)) == ("_", 2)  # 97 % split alike
    assert layout(pd.Series(mostly[:90] + ["x"] * 10)) is None  # 90 %
    assert layout(pd.Series([None] * 20)) is None


def test_id_parts_pickle_with_a_prep_and_transform_alike():
    import pickle

    X = _id_frame()
    prep = Prep().fit(X, [IdParts(["pid", "cabin"])])
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    for view in ("tree", "dense", "catboost", "linear"):
        pd.testing.assert_frame_equal(getattr(prep, view)(X), getattr(clone, view)(X))
    assert not prep.linear(X.head(1)).isna().any().any()  # the linear view fills the gaps


def test_id_parts_skip_fields_that_act_as_a_row_index():
    n = 100
    X = pd.DataFrame(
        {
            "user": [f"user_{1000 + i}" for i in range(n)],  # a running number
            "mixed": [f"g{min(i // 3, 20)}_{i % 4}_{i}" for i in range(n)],  # unique last field
        }
    )
    group = IdParts(["user", "mixed"]).fit(X)
    assert group.names == ["mixed__part2", "mixed__group_size"]
    assert group.transform(X.head(1)).columns.tolist() == group.names


def _code_frame(n=400, length=6, seed=0):
    rng = np.random.default_rng(seed)
    letters = np.array(list("ABCDEFG"))
    codes = ["".join(r) for r in rng.choice(letters, (n, length))]
    return pd.DataFrame({"code": codes, "x": rng.normal(size=n)})


def test_code_parts_read_characters_distinct_characters_and_the_longest_repeat():
    X = _code_frame()
    group = CodeParts(["code"]).fit(X)
    assert group.names == [f"code__char{i}" for i in range(1, 7)] + [
        "code__distinct_chars",
        "code__most_repeated_char",
    ]
    assert group.sources == [("code",)] * 8
    out = group.transform(pd.DataFrame({"code": ["ABCDEF", "GGGAAB", "AAAAAA", "BABABA"]}))
    assert out.iloc[0].tolist() == [0, 1, 2, 3, 4, 5, 6, 1]  # characters by rank, all different
    assert out.iloc[1].tolist() == [6, 6, 6, 0, 0, 1, 3, 3]
    assert out.iloc[2]["code__distinct_chars"] == 1 and out.iloc[2]["code__most_repeated_char"] == 6
    assert out.iloc[3]["code__distinct_chars"] == 2 and out.iloc[3]["code__most_repeated_char"] == 3


def test_code_parts_give_missing_for_unseen_characters_other_lengths_and_missing_values():
    X = _code_frame()
    group = CodeParts(["code"]).fit(X)
    new = pd.DataFrame({"code": ["ABCDEZ", "ABC", None, "ABCDEFG", "abcdef", "GFEDCB"]})
    out = group.transform(new)
    assert out["code__char5"].iloc[0] == 4 and np.isnan(out["code__char6"].iloc[0])  # Z unseen
    assert out["code__distinct_chars"].iloc[0] == 6  # counted on the value itself
    assert out.iloc[1:3].isna().all().all()  # other length, missing
    assert out.iloc[3].isna().all()
    assert out.iloc[4].drop(["code__distinct_chars", "code__most_repeated_char"]).isna().all()
    assert out.iloc[5].tolist() == [6, 5, 4, 3, 2, 1, 6, 1]
    for i in range(len(new)):  # one row at a time gives the same values
        pd.testing.assert_frame_equal(group.transform(new.iloc[[i]]), out.iloc[[i]])
    assert len(group.transform(new.head(0))) == 0


def test_code_parts_read_the_first_positions_of_a_long_code_only():
    X = _code_frame(length=20)
    group = CodeParts(["code"]).fit(X)
    assert len(group.names) == features.MAX_CODE_POSITIONS + 2
    assert "code__char17" not in group.names
    tail = group.transform(pd.DataFrame({"code": ["A" * 16 + "BCDE"]}))
    assert tail["code__distinct_chars"].iloc[0] == 5  # the whole code, not its first positions
    assert tail["code__most_repeated_char"].iloc[0] == 16


def test_code_length_needs_a_common_length_within_range_and_no_spaces():
    length = features._code_length
    assert length(pd.Series([f"AB{i:04d}" for i in range(300)])) == 6
    assert length(pd.Series(["AB1"] * 5 + ["QWERTYU"] * 5)) is None  # half of each
    assert length(pd.Series([f"AB{i:04d}" for i in range(99)] + ["x"])) == 6  # 99 %
    assert length(pd.Series([f"AB{i:04d}" for i in range(90)] + ["x"] * 10)) is None
    assert length(pd.Series([f"A{i:01d}" for i in range(9)])) is None  # two characters
    assert length(pd.Series(["A" * 33] * 20)) is None  # too long
    assert length(pd.Series([f"A B{i:03d}" for i in range(20)])) is None  # a space
    assert length(pd.Series([None] * 20)) is None


def test_code_parts_are_offered_for_nearly_unique_codes_of_one_length_only():
    X = _code_frame()
    prep = Prep().fit(X)
    assert prep.kind_of("code") == "frequency"
    found = [g for g in features.candidates(prep, X, ["x"]) if isinstance(g, CodeParts)]
    assert [g.columns for g in found] == [("code",)]
    skipped = {
        "varying length": X.assign(code=[c[: 3 + i % 4] for i, c in enumerate(X["code"])]),
        "few levels": X.assign(code=[c[:2] + "AB"[i % 2] for i, c in enumerate(X["code"])]),
        "structured text (fields)": X.assign(code=[f"{i:03d}_{i % 7}" for i in range(len(X))]),
        "structured text (letters and digits)": X.assign(
            code=[f"AB{i:04d}" for i in range(len(X))]
        ),
        "spaces": X.assign(code=[f"the {c} fox jumps" for c in X["code"]]),
    }
    for reason, frame in skipped.items():
        labels = [g.label for g in features.candidates(Prep().fit(frame), frame, ["x"])]
        assert "characters of codes" not in labels, reason


def test_code_parts_come_before_the_generic_groups_and_leave_other_candidates_alone():
    X = _code_frame()
    prep = Prep().fit(X)
    labels = [g.label for g in features.candidates(prep, X, ["x"])]
    assert labels[0] == "characters of codes"
    bare = X.drop(columns=["code"])
    others = [g.label for g in features.candidates(Prep().fit(bare), bare, ["x"])]
    assert labels[1:] == others  # the other candidates stay as they are


def test_code_parts_pickle_with_a_prep_and_transform_alike():
    X = _code_frame()
    prep = Prep().fit(X, [CodeParts(["code"])])
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    for view in ("tree", "dense", "catboost", "linear"):
        pd.testing.assert_frame_equal(getattr(prep, view)(X), getattr(clone, view)(X))
    assert not prep.linear(X.head(1)).isna().any().any()


def _entities(n_entities, size, seed=0):
    """Rows of entities that each occur ``size`` times, named by an id and a surname that
    neither identifies an entity alone."""
    rng = np.random.default_rng(seed)
    ids = np.repeat(np.arange(n_entities), size)
    return pd.DataFrame(
        {
            "cid": ids + 1000,
            "surname": [f"name{i % 151}" for i in ids],
            "x": rng.normal(size=len(ids)),
        }
    ).sample(frac=1, random_state=seed, ignore_index=True)


def test_an_entity_key_needs_more_than_the_levels_of_a_category_and_a_share_of_repeats():
    def column(levels_repeated, singles):
        return pd.Series(
            [*np.repeat(np.arange(levels_repeated), 2), *range(10_000, 10_000 + singles)]
        )

    # 50 levels in all is a small category; 51 is not.
    assert not features._entity_key(pd.Series(np.tile(np.arange(50), 4)))
    assert features._entity_key(pd.Series(np.tile(np.arange(51), 4)))
    # 300 of 1,000 rows share their value (0.3); 290 do not make it.
    assert features._entity_key(column(150, 700))
    assert not features._entity_key(column(145, 710))
    assert not features._entity_key(pd.Series(np.arange(1000)))  # nothing repeats
    assert not features._entity_key(pd.Series([None] * 100))


def test_candidates_offer_pairs_of_repeated_values_only_for_two_entity_columns():
    X = _entities(300, 6)
    labels = [g.label for g in features.candidates(Prep().fit(X), X, ["x"])]
    assert "frequencies of repeated pairs" in labels
    group = next(
        g
        for g in features.candidates(Prep().fit(X), X, ["x"])
        if g.label == "frequencies of repeated pairs"
    )
    assert set(group.columns) == {"cid", "surname"}
    for kept in (["cid", "x"], ["surname", "x"]):  # one entity column alone has no pair
        one = X[kept]
        labels = [g.label for g in features.candidates(Prep().fit(one), one, ["x"])]
        assert "frequencies of repeated pairs" not in labels
    unique = X.assign(cid=np.arange(len(X)), surname=[f"s{i}" for i in range(len(X))])
    labels = [g.label for g in features.candidates(Prep().fit(unique), unique, ["x"])]
    assert "frequencies of repeated pairs" not in labels


FREQUENCY_LABELS = {"frequencies of repeated pairs", "frequencies of repeated numbers"}


def test_candidates_offer_no_frequencies_when_columns_repeat_together_over_groups_of_rows():
    rng = np.random.default_rng(0)
    X = _entities(300, 6)  # an id and a surname that repeat: frequencies are offered
    X["amount"] = np.round(rng.lognormal(3, 1, len(X)), 1)  # a number that repeats
    labels = {g.label for g in features.candidates(Prep().fit(X), X, ["x"])}
    assert FREQUENCY_LABELS <= labels
    # the same rows with the features of their entity joined on: three numbers shared by the
    # rows of an entity, none a copy of another
    shared = pd.DataFrame(rng.normal(size=(300, 3)), columns=["s1", "s2", "s3"])
    joined = pd.concat([X, shared.loc[X["cid"] - 1000].reset_index(drop=True)], axis=1)
    assert features.repeated_blocks(joined, ["s1", "s2", "s3"]) is not None
    labels = {g.label for g in features.candidates(Prep().fit(joined), joined, ["x"])}
    assert not FREQUENCY_LABELS & labels
    assert "difference of numbers" in labels  # the other groups are still offered


def test_repeated_blocks_need_columns_that_are_not_copies_and_values_that_repeat():
    rng = np.random.default_rng(1)
    base = rng.integers(0, 400, 1200)
    levels = rng.normal(size=(400, 3))
    shared = pd.DataFrame(levels[base], columns=["a", "b", "c"])
    found = features.repeated_blocks(shared, ["a", "b", "c"])
    assert found is not None and set(found[0]) == {"a", "b", "c"}
    assert found[1] == pytest.approx(3, rel=0.1)
    assert features.repeated_blocks(shared, ["a", "b"]) is None  # two columns are not enough
    copies = pd.DataFrame({"a": levels[base, 0]})
    copies["b"], copies["c"] = copies["a"] * 2, np.exp(copies["a"])
    assert features.repeated_blocks(copies, ["a", "b", "c"]) is None
    alone = pd.DataFrame(rng.normal(size=(1200, 3)), columns=["a", "b", "c"])
    assert features.repeated_blocks(alone, ["a", "b", "c"]) is None  # no value repeats
    assert features.repeated_blocks(shared.iloc[:150], ["a", "b", "c"]) is None  # too few rows


def test_repeated_blocks_are_not_found_in_columns_that_only_look_alike():
    rng = np.random.default_rng(2)
    n = 3000
    # three independent numbers that each repeat (rounded): no one is a function of another
    rounded = pd.DataFrame(np.round(rng.normal(size=(n, 3)), 1) * 100, columns=["a", "b", "c"])
    assert features.repeated_blocks(rounded, ["a", "b", "c"]) is None
    # a filler (0 or -999) on the same rows is a repeat of one value, not of many
    filler = pd.DataFrame(rng.normal(size=(n, 3)), columns=["a", "b", "c"])
    filler[rng.random(n) < 0.6] = -999.0
    assert features.repeated_blocks(filler, ["a", "b", "c"]) is None
    # a day of the year and its sine and cosine have fewer levels than the day
    day = rng.integers(1, 366, n)
    cyclic = pd.DataFrame({"day": day.astype(float)})
    cyclic["sin"], cyclic["cos"] = np.sin(2 * np.pi * day / 365), np.cos(2 * np.pi * day / 365)
    assert features.repeated_blocks(cyclic, ["day", "sin", "cos"]) is None
    # one missing value is a value that is not shared
    base = rng.integers(0, 400, n)
    levels = rng.normal(size=(400, 3))
    block = pd.DataFrame(levels[base], columns=["a", "b", "c"])
    assert features.repeated_blocks(block, ["a", "b", "c"]) is not None
    block.loc[0, "c"] = np.nan
    assert features.repeated_blocks(block, ["a", "b", "c"]) is None


def test_candidates_pair_the_entity_columns_with_the_most_levels():
    X = _entities(300, 6)
    X["code"] = X["cid"] % 60  # repeated, 60 levels: fewer than the id
    X["town"] = X["cid"] % 80
    X["more"] = X["cid"] % 70
    group = next(
        g
        for g in features.candidates(Prep().fit(X), X, ["x"])
        if g.label == "frequencies of repeated pairs"
    )
    assert len(group.columns) == features.MAX_ENTITY_COLUMNS
    assert group.columns[0] == "cid" and "code" not in group.columns


def test_candidates_find_entity_columns_in_all_rows_that_a_sample_thins_out():
    rng = np.random.default_rng(0)
    n = 300_000
    ids = np.repeat(np.arange(n // 3), 3)  # an entity occurs 3 times
    X = pd.DataFrame(
        {
            "cid": ids + 1000,
            "surname": [f"name{i % 151}" for i in ids],
            "x": rng.normal(size=n),
        }
    )
    sample = X.sample(20_000, random_state=0).reset_index(drop=True)
    assert not features._entity_key(sample["cid"])  # a sample shows 1 row in 8 of an entity again
    assert features._entity_key(X["cid"])

    def pairs(*args):
        found = features.candidates(Prep().fit(sample), sample, ["x"], *args)
        return [g for g in found if g.label == "frequencies of repeated pairs"]

    assert pairs() == []  # without the rows, as before: only the surname repeats in the sample
    (group,) = pairs(X)
    assert set(group.columns) == {"cid", "surname"}


def test_candidates_leave_duration_columns_out_of_the_entity_columns():
    rng = np.random.default_rng(0)
    n = 3000
    ids = rng.integers(0, 200, n)
    X = pd.DataFrame(
        {
            "cid": ids + 1000,
            "stay": [f"{i % 90 + 1} days" for i in ids],  # a duration with 90 levels that repeat
            "x": rng.normal(size=n),
        }
    )
    prep = Prep().fit(X)
    assert "stay" in prep.duration_columns
    labels = [g.label for g in features.candidates(prep, X, ["x"])]
    assert "frequencies of repeated pairs" not in labels  # only the id is left
    X["town"] = [f"town{i % 120}" for i in ids]
    found = features.candidates(Prep().fit(X), X, ["x"])
    (group,) = [g for g in found if g.label == "frequencies of repeated pairs"]
    assert set(group.columns) == {"cid", "town"}


class _Spy(features.Group):
    """A group that records how many rows it was fitted on."""

    def __init__(self, label, density):
        self.label, self.columns, self.density, self.fitted_on = label, ("x",), density, []

    def _fit(self, X):
        self.fitted_on.append(len(X))
        self._sources = {"spy": ("x",)}

    def _compute(self, df):
        return pd.DataFrame({"spy": df["x"].to_numpy() * 2.0}, index=df.index)


def test_the_gate_fits_groups_that_count_rows_on_all_rows_and_the_others_on_the_sample():
    # About 130,000 rows of entities that occur 4 or 8 times (6 on average).
    X = pd.concat(
        [_entities(10_800, 4), _entities(10_800, 8, seed=1).assign(cid=lambda d: d.cid + 50_000)],
        ignore_index=True,
    )
    X = X.sample(frac=1, random_state=0, ignore_index=True)
    y = (np.arange(len(X)) % 2).astype(int)
    sample = np.sort(np.random.default_rng(1).choice(len(X), 20_000, replace=False))
    Xs, ys = X.iloc[sample].reset_index(drop=True), y[sample]
    gate = features._Gate(Xs, ys, "classification", 5, 0, all_rows=X)
    counting, plain = _Spy("counting", True), _Spy("plain", False)
    gate.fitted(counting), gate.fitted(plain)
    assert gate.fitted(counting).fitted_on == [len(X)]
    assert gate.fitted(plain).fitted_on == [len(Xs)]
    pairs = CategoryPairs(["cid", "surname"], "pairs")
    name = "cid x surname frequency"
    share = gate.fitted(pairs).transform(Xs)[name]
    assert set(np.round(share * len(X))) == {
        4.0,
        8.0,
    }  # the entity's rows of all, not of the sample
    thin = features._Gate(Xs, ys, "classification", 5, 0).fitted(pairs).transform(Xs)[name]
    assert thin.mean() * len(Xs) < 2  # a sample shows an entity once or twice, not 6 times


def test_select_groups_hands_the_gate_all_the_rows_also_after_it_shrinks(monkeypatch):
    rows = []

    class Recording(features._Gate):
        def __init__(self, X, *args, **kwargs):
            super().__init__(X, *args, **kwargs)
            rows.append((len(X), len(self.all_rows)))

        def secs(self, groups):
            return 10.0

    monkeypatch.setattr(features, "_Gate", Recording)
    monkeypatch.setattr(features, "GATE_ROWS", 600)
    monkeypatch.setattr(features, "GATE_MIN_ROWS", 100)
    X, y = people(1000)
    select_groups(X, y, "classification", 5, 0, Deadline(60))
    assert len(rows) == 2 and rows[0][0] == 600 and rows[1][0] < 600
    assert [n for _, n in rows] == [1000, 1000]


def test_the_gate_adopts_pairs_of_repeated_values_when_the_size_of_an_entity_explains_the_label(
    monkeypatch,
):
    monkeypatch.setattr(features, "GATE_ROWS", 3000)
    rng = np.random.default_rng(0)
    sizes = rng.choice([1, 2, 10], 4000, p=[0.5, 0.3, 0.2])
    ids = np.repeat(np.arange(len(sizes)), sizes)
    X = pd.DataFrame(
        {
            "cid": ids + 1000,
            "surname": [f"name{i % 151}" for i in ids],
            "x": rng.normal(size=len(ids)),
        }
    )
    y = (np.repeat(sizes, sizes) >= 10).astype(int)
    flip = rng.random(len(y)) < 0.05
    y = np.where(flip, 1 - y, y)
    assert len(X) > 3 * 3000 / 2
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert "frequencies of repeated pairs" in {v.group for v in verdicts if v.adopted}


def test_category_pairs_with_a_label_pickle_through_prep_and_keep_it():
    X = pd.concat([_entities(60, 2), _entities(40, 5, seed=1).assign(cid=lambda d: d.cid + 5000)])
    group = CategoryPairs(["cid", "surname"], "frequencies of repeated pairs")
    prep = Prep().fit(X, [group])
    clone = pickle.loads(pickle.dumps(prep))  # noqa: S301 - a frame this test built
    assert [g.label for g in clone.groups] == ["frequencies of repeated pairs"]
    pd.testing.assert_frame_equal(prep.tree(X), clone.tree(X))
    assert prep.sources[-1] == ("cid", "surname")


def test_groups_pickled_before_density_existed_still_load_and_count_rows_as_before():
    assert all("density" not in vars(g) for g in (CategoryFrequency(["c"]), ValueFrequency(["b"])))
    for group in (CategoryPairs(["a", "b"]), CategoryFrequency(["a"]), ValueFrequency(["a"])):
        loaded = pickle.loads(pickle.dumps(group))  # noqa: S301 - a group this test built
        assert "density" not in vars(loaded) and loaded.density
    assert not features.Group.density and not TextShape("t").density


def _labels_and_measures(n=3000, seed=0, task="classification"):
    """A label (accounts spread over a wide range, each with its own rate), a measure that
    explains the target smoothly, a label that explains nothing, and an age."""
    rng = np.random.default_rng(seed)
    accounts = rng.choice(rng.integers(0, 500_000, 120), n)
    effect = {a: rng.normal(scale=1.5) for a in np.unique(accounts)}
    measure = rng.integers(0, 40_000, n) * 7  # whole numbers with gaps, each value rare
    measure = np.round(measure / 300).astype(int) * 300  # ~130 values, spread out
    noise_label = rng.choice(rng.integers(0, 500_000, 120), n)
    age = rng.integers(18, 90, n)
    score = (
        pd.Series(accounts).map(effect).to_numpy() + measure / measure.std() + rng.normal(size=n)
    )
    y = (score > np.median(score)).astype(int) if task == "classification" else score
    X = pd.DataFrame(
        {"account": accounts, "measure": measure, "noise_label": noise_label, "age": age}
    )
    return X, y


@pytest.mark.parametrize("task", ["classification", "regression"])
def test_a_label_is_a_code_and_a_measure_or_an_empty_label_is_not(task):
    X, y = _labels_and_measures(task=task)
    assert features.code_columns(Prep().fit(X), X, y, task) == ["account"]


def test_the_codes_stay_whatever_the_gate_judges_of_the_other_groups():
    X, y = _labels_and_measures()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert kept[0].label == features.CODES_LABEL and kept[0].columns == ("account",)
    assert verdicts[0].group == features.CODES_LABEL and verdicts[0].adopted
    prep = Prep().fit(X, kept)
    assert prep.codes == ("account",)


def test_no_code_group_for_data_without_labels():
    X, y = noise_text()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    assert features.CODES_LABEL not in [g.label for g in kept] + [v.group for v in verdicts]


def test_the_code_screen_is_deterministic_and_reads_columns_with_missing_values():
    X, y = _labels_and_measures()
    X.loc[::7, "account"] = np.nan
    first = features.code_columns(Prep().fit(X), X, y, "classification")
    assert first == ["account"]
    assert features.code_columns(Prep().fit(X), X, y, "classification") == first


def test_the_code_screen_reads_several_classes_and_many():
    X, y = _labels_and_measures()
    classes = np.digitize(y + np.random.default_rng(1).normal(size=len(y)), [0.3, 0.6])
    assert features.code_columns(Prep().fit(X), X, classes, "classification") == ["account"]
    many = np.random.default_rng(2).integers(0, 15, len(X))  # more classes than it reads
    assert features.code_columns(Prep().fit(X), X, many, "classification") == []


def test_the_code_screen_is_silent_for_a_constant_target_few_rows_and_no_time():
    X, y = _labels_and_measures()
    prep = Prep().fit(X)
    assert features.code_columns(prep, X, np.zeros(len(X), int), "classification") == []
    assert (
        features.code_columns(prep.fit(X.head(200)), X.head(200), y[:200], "classification") == []
    )
    assert features.code_columns(prep.fit(X), X, y, "classification", None, lambda: True) == []


def test_no_codes_are_read_when_the_gate_keeps_the_rows_of_a_group_together():
    X, y = _labels_and_measures()
    kept, verdicts = select_groups(
        X, y, "classification", 5, 0, Deadline(120), row_groups=np.arange(len(X)) // 6
    )
    assert features.CODES_LABEL not in [v.group for v in verdicts]


def test_the_verdict_names_the_code_columns_and_claims_no_gain():
    X, y = _labels_and_measures()
    _, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(120))
    codes = verdicts[0].to_dict()
    assert codes["columns"] == ["account"] and codes["gain"] == 0.0
    assert codes["reason"] == features.CODES_REASON
    assert "columns" not in verdicts[1].to_dict()


def test_a_model_with_codes_keeps_them_after_pickling():
    X, y = _labels_and_measures()
    prep = Prep().fit(X, [features.CodeLevels(["account"])])
    again = pickle.loads(pickle.dumps(prep))
    assert again.codes == ("account",)
    pd.testing.assert_frame_equal(again.catboost(X), prep.catboost(X))
    pd.testing.assert_frame_equal(again.levels(X), prep.levels(X))
    old = pickle.loads(pickle.dumps(Prep().fit(X)))  # fitted before codes existed
    del old.__dict__["codes"], old.__dict__["_code_shares"], old.__dict__["_code_unseen"]
    assert old.codes == () and old.tree(X).shape[1] == len(old.feature_names)


def test_characters_of_codes_are_read_for_two_string_columns_at_most():
    wide = pd.concat(
        [_code_frame(seed=s)["code"].rename(f"code{s}") for s in range(5)] + [_code_frame()["x"]],
        axis=1,
    )
    prep = Prep().fit(wide)
    found = [g for g in features.candidates(prep, wide, ["x"]) if isinstance(g, CodeParts)]
    assert [len(g.columns) for g in found] == [features.MAX_CODE_COLUMNS] == [2]


def test_a_column_that_is_not_all_whole_numbers_is_never_read_as_codes():
    X, _ = _labels_and_measures()
    X["account"] = X["account"] + (np.arange(len(X)) == 5) * 0.5  # one value of 2.5 in a label
    assert Prep().fit(X, [features.CodeLevels(["account"])]).codes == ()


def test_a_label_with_no_effect_is_not_a_code_even_when_the_target_is_rare():
    rng = np.random.default_rng(0)
    for p in (0.05, 0.01):
        fired = 0
        for _ in range(40):
            X = pd.DataFrame({"label": rng.integers(0, 20_000 // 3, 20_000) * 11})
            y = (rng.random(len(X)) < p).astype(int)
            fired += bool(features.code_columns(Prep().fit(X), X, y, "classification"))
        assert fired <= 1


def test_a_label_with_no_effect_is_not_a_code_for_many_classes_or_a_heavy_tailed_target():
    rng = np.random.default_rng(1)
    shares = np.array([0.4, 0.25, 0.15, 0.08, 0.05, 0.03, 0.02, 0.01, 0.005, 0.005])
    fired = 0
    for _ in range(30):
        X = pd.DataFrame({"label": rng.integers(0, 20_000 // 3, 20_000) * 11})
        classes = rng.choice(len(shares), len(X), p=shares)
        fired += bool(features.code_columns(Prep().fit(X), X, classes, "classification"))
        heavy = rng.lognormal(0, 2, len(X))
        fired += bool(features.code_columns(Prep().fit(X), X, heavy, "regression"))
    assert fired <= 1


def _prices(n=4000, seed=0):
    """A price whose whole part decides the label, and an unrelated one."""
    rng = np.random.default_rng(seed)
    price = rng.integers(0, 40, n) + rng.integers(0, 10, n) / 10
    y = (rng.random(n) < np.where(np.floor(price) % 4 == 0, 0.6, 0.05)).astype(int)
    return pd.DataFrame({"price": price, "noise": rng.normal(size=n)}), y


def test_encoding_keys_choose_numbers_with_repeated_values_only():
    X, _ = _prices()
    X["unique"] = np.arange(len(X)) + 0.5
    X["count"] = np.arange(len(X)) % 3
    assert encoding_keys(["price", "noise", "unique", "count"], X) == [
        ("price", "whole"),
        ("price", "value"),
    ]


def test_the_encodings_are_judged_on_more_rows_when_the_time_covers_them():
    from fione.engine.features import ENCODING_ROWS, ENCODING_ROWS_MAX

    assert encoding_rows(1_000_000, 1e-4, 10_000) == ENCODING_ROWS_MAX  # 30 s of 5,000
    assert encoding_rows(1_000_000, 1e-4, 10) == ENCODING_ROWS  # as before: no more than that
    assert ENCODING_ROWS < encoding_rows(1_000_000, 1e-4, 40) < ENCODING_ROWS_MAX
    assert encoding_rows(50_000, 1e-4, 10_000) == 50_000  # never more rows than there are


class _FakeGate:
    """A gate whose repeats cost a set time and whose group lowers every fold's loss by 10 %."""

    task = "classification"
    seed = 0

    def __init__(self, rows, secs, cut_after=None):
        self.X = pd.DataFrame({"a": np.arange(rows)})
        self.cost, self.cut_after, self.computed = secs, cut_after, set()

    def secs(self, groups):
        return self.cost[bool(groups)]

    def fitted(self, group):
        return type("Fitted", (), {"names": ["rates"]})()

    def losses(self, groups, repeats):
        done = []
        for repeat in repeats:
            if self.cut_after is not None and repeat >= self.cut_after:
                raise features._OutOfTime
            self.computed.add(repeat)
            base = 1.0 + 0.01 * np.arange(5)
            done.append(base * (0.9 if groups else 1.0))
        return np.concatenate(done)


def _judge(wide_secs, remaining, gate_secs=None, cut_after=None, decisive_only=False):
    """What ``_judge_encoding`` does for a gate of 100 rows, a wide gate whose repeats take
    ``wide_secs`` (without and with the group), and ``remaining`` seconds; the kept groups, the
    verdicts, the repeats the wide gate computed and what it returned."""
    group = type("Group", (), {"label": "rates", "uses_target": True})()
    wide = _FakeGate(5000, wide_secs, cut_after)
    narrow = _FakeGate(100, gate_secs or {False: 1.0, True: 1.0})
    deadline = type("Left", (), {"remaining": lambda self: remaining})()
    all_rows, all_y = pd.DataFrame({"a": np.arange(5000)}), np.arange(5000) % 2
    kept, verdicts = [], []
    over = features._judge_encoding(
        group, kept, verdicts, narrow, lambda *a: wide, all_rows, all_y, deadline, decisive_only
    )
    return kept, verdicts, wide.computed, over


def test_an_encoding_is_judged_when_the_first_repeat_shows_the_rest_fit_in_the_time_left():
    kept, verdicts, computed, _ = _judge({False: 1.0, True: 1.0}, remaining=20)
    assert [v.reason for v in verdicts] == ["adopted"] and len(kept) == 1
    assert computed == {0, 1, 2, 3, 4}


def test_an_encoding_is_judged_though_the_gates_few_rows_would_have_predicted_too_long():
    # 400 s of fits at the pace of the 100-row gate scaled to the rows; the repeats take 1 s
    kept, verdicts, *_ = _judge(
        {False: 1.0, True: 1.0}, remaining=20, gate_secs={False: 50.0, True: 50.0}
    )
    assert [v.reason for v in verdicts] == ["adopted"] and len(kept) == 1


def test_an_encoding_is_left_unjudged_when_the_first_repeat_shows_the_rest_will_not_fit():
    kept, verdicts, computed, _ = _judge({False: 20.0, True: 20.0}, remaining=100)
    assert kept == [] and verdicts == []  # no verdict: listed as not judged for lack of time
    assert computed == {0}  # nothing but the first repeat was spent


def test_an_encoding_cut_by_the_deadline_is_never_kept_on_fewer_repeats():
    kept, verdicts, computed, _ = _judge({False: 1.0, True: 1.0}, remaining=100, cut_after=3)
    assert kept == [] and verdicts == []
    assert computed == {0, 1, 2}


def test_a_decisive_judgment_the_time_does_not_cover_is_over_and_unjudged_without_a_second_try():
    # the first repeat shows 2 s for the pair; the two fresh repeats need 1.2 * 2 * 40 = 96 s
    kept, verdicts, computed, over = _judge(
        {False: 20.0, True: 20.0}, remaining=60, decisive_only=True
    )
    assert over is True  # the caller does not send it to the full judgment, which would refit it
    assert kept == [] and verdicts == [] and computed == {0}


def test_a_decisive_judgment_the_time_covers_adopts_the_group_on_two_fresh_repeats():
    kept, verdicts, computed, over = _judge(
        {False: 20.0, True: 20.0}, remaining=100, decisive_only=True
    )
    assert over is True and [v.reason for v in verdicts] == ["adopted"] and len(kept) == 1
    assert computed == {0, 7, 8}  # the first repeat and the two fresh ones


@pytest.mark.parametrize(
    ("remaining", "judged"), [(9.7, True), (9.5, False)], ids=["just enough", "just short"]
)
def test_the_full_judgment_needs_a_fifth_more_than_the_four_pairs_still_to_do(remaining, judged):
    # a pair takes 2 s; the repeats to do are the two more of the gate's and the two fresh ones
    kept, verdicts, *_ = _judge({False: 1.0, True: 1.0}, remaining=remaining)
    assert bool(verdicts) is judged and len(kept) == judged


@pytest.mark.parametrize(
    ("remaining", "judged"), [(4.9, True), (4.7, False)], ids=["just enough", "just short"]
)
def test_the_decisive_judgment_needs_a_fifth_more_than_the_two_pairs_still_to_do(remaining, judged):
    kept, verdicts, *_ = _judge({False: 1.0, True: 1.0}, remaining=remaining, decisive_only=True)
    assert bool(verdicts) is judged and len(kept) == judged


def _odds(rate):
    """The log-odds of a rate: what a classification's encodings are."""
    return float(np.log(rate / (1 - rate)))


def _amounts(n=20000, seed=0):
    """An amount in cents whose fraction decides the label (a round amount is the risky one)."""
    rng = np.random.default_rng(seed)
    amount = rng.integers(1, 30, n) + rng.integers(0, 100, n) / 100
    cents = np.round((amount - np.floor(amount)) * 100)
    y = (rng.random(n) < np.where(cents == 0, 0.5, 0.05)).astype(int)
    return pd.DataFrame({"amount": amount}), y


def test_encoding_keys_read_the_cents_of_an_amount_but_not_of_a_whole_number():
    X, _ = _amounts()
    X["count"] = np.arange(len(X)) % 50
    kinds = [kind for column, kind in encoding_keys(["amount", "count"], X) if column == "amount"]
    assert "cents" in kinds
    assert ("count", "cents") not in encoding_keys(["amount", "count"], X)
    prices, _ = _prices()  # tenths only: fewer than ENCODING_MIN_LEVELS fractions
    assert ("price", "cents") not in encoding_keys(["price"], prices)


def test_value_encoding_by_cents_gives_the_rate_of_the_fraction():
    X, y = _amounts()
    group = ValueEncoding([("amount", "cents")]).fit(X, y)
    out = group.transform(pd.DataFrame({"amount": [5.0, 5.37, 12.0, np.nan]}))
    rates = out["amount__cents_target"].to_numpy()
    assert rates[0] == pytest.approx(rates[2])  # the same fraction, whatever the whole part
    assert rates[0] > _odds(0.3) > rates[1]  # round amounts are the risky ones
    assert rates[3] == pytest.approx(_odds(y.mean()))


def test_value_encoding_gives_training_rows_rates_that_never_saw_their_own_target():
    X, y = _prices()
    group = ValueEncoding([("price", "value")]).fit(X, y)
    train = group.transform(X)["price__value_target"].to_numpy()
    full = group.transform(X.copy().assign(price=X["price"] + 0.0))["price__value_target"]
    assert np.allclose(train, full)  # a copy of the training rows is still the training rows
    other = group.transform(X.iloc[:50].reset_index(drop=True))["price__value_target"].to_numpy()
    assert not np.allclose(train[:50], other)  # other rows get the rate of all the rows
    # a value that occurs once is given the overall rate (the other folds know nothing of it)
    rng = np.random.default_rng(1)
    prices = np.append(rng.integers(0, 50, 300) / 10, 99.9)
    labels = np.append(rng.integers(0, 2, 300), 1)
    frame = pd.DataFrame({"price": prices})
    one = ValueEncoding([("price", "value")]).fit(frame, labels)
    rates = one.transform(frame)["price__value_target"]
    assert rates.iloc[-1] == pytest.approx(_odds(labels.mean()), abs=1e-5)
    other = one.transform(pd.DataFrame({"price": [99.9]}))["price__value_target"]
    assert other.iloc[0] > rates.iloc[-1]  # a new row with that value gets the rate with its label


def test_value_encoding_gives_each_training_row_the_rate_of_the_rows_before_it_in_a_random_order():
    rng = np.random.default_rng(3)
    keys = np.repeat(np.arange(40), 6) * 1.5
    y = rng.integers(0, 2, len(keys))
    X = pd.DataFrame({"k": keys})
    group = ValueEncoding([("k", "value")]).fit(X, y)
    rates = group.transform(X)["k__value_target"].to_numpy()
    order = np.random.default_rng(0).permutation(len(keys))  # the order the rates are read in
    prior, expected, seen = y.mean(), np.empty(len(keys)), {}
    for row in order:
        total, count = seen.get(keys[row], (0.0, 0))
        expected[row] = _odds(
            (total + prior * features.ENCODING_SMOOTHING) / (count + features.ENCODING_SMOOTHING)
        )
        seen[keys[row]] = (total + y[row], count + 1)
    assert rates == pytest.approx(expected, abs=1e-4)
    # a row's rate holds no label of its own: changing it leaves the rate as it was, and moves
    # the rates of the rows of its value that come after it
    row = int(order[10])
    flipped = y.copy()
    flipped[row] = 1 - flipped[row]
    other = ValueEncoding([("k", "value")]).fit(X, flipped).transform(X)["k__value_target"]
    later = [r for r in order[11:] if keys[r] == keys[row]]
    assert other.iloc[row] == pytest.approx(rates[row], abs=0.05)  # (the prior moved a little)
    assert later and max(abs(other.iloc[r] - rates[r]) for r in later) > 0.1


def test_value_encoding_reads_a_two_valued_number_as_a_mean_not_a_rate():
    X, _ = _prices()
    y = np.where(np.floor(X["price"].to_numpy()) % 2 == 0, 100.0, 200.0)
    group = ValueEncoding([("price", "whole")]).fit(X, y)
    rates = group.transform(pd.DataFrame({"price": [2.5, 3.5]}))["price__whole_target"]
    assert rates.iloc[0] < 130 < 170 < rates.iloc[1]


def test_value_encoding_gives_unseen_values_the_overall_rate_and_pickles_without_rows():
    X, y = _prices()
    group = ValueEncoding([("price", "whole")]).fit(X, y)
    out = group.transform(pd.DataFrame({"price": [1000.5, np.nan]}))["price__whole_target"]
    assert out.tolist() == pytest.approx([_odds(y.mean())] * 2)
    loaded = pickle.loads(pickle.dumps(group))
    assert loaded._oof is None
    rates = loaded.transform(X.iloc[:5])["price__whole_target"]
    assert rates.tolist() == pytest.approx(
        group.transform(X.iloc[:5])["price__whole_target"].tolist()
    )


def test_prep_fits_a_group_that_reads_the_target_only_when_it_is_given():
    X, y = _prices()
    group = ValueEncoding([("price", "whole")])
    assert Prep().fit(X, [group]).groups == ()
    prep = Prep().fit(X, [group], y)
    assert [g.label for g in prep.groups] == ["target rates of number values"]
    assert prep.tree(X).shape[1] == 3


def test_select_groups_judges_value_encoding_on_more_rows_and_keeps_it_when_it_helps():
    X, y = _prices(60000)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    verdict = next(v for v in verdicts if v.group == "target rates of number values")
    assert verdict.adopted and any(isinstance(g, ValueEncoding) for g in kept)


def test_select_groups_does_not_keep_value_encoding_on_targets_with_no_signal():
    rng = np.random.default_rng(0)
    n = 60000
    key = rng.permutation(np.repeat(np.round(rng.uniform(0, 1000, n // 6 + 1), 3), 6)[:n])
    X = pd.DataFrame({"key": key, "noise": rng.normal(size=n)})
    y = rng.integers(0, 2, n)  # a key of 6 rows a value, and a target that tells nothing of it
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    assert not any(isinstance(g, ValueEncoding) for g in kept)
    assert all(not v.adopted for v in verdicts if v.group == "target rates of number values")


def _thin_values(n, seed):
    """A number whose value sets the target and is seen on about 1.3 of 4,000 rows, but on many
    of the rows of a table ten times as long."""
    rng = np.random.default_rng(seed)
    effect = np.random.default_rng(100).normal(size=3000)
    key = rng.integers(0, 3000, n)
    X = pd.DataFrame({"key": (key * 7919 % 3000).astype(float), "noise": rng.normal(size=n)})
    return X, effect[key] + 0.5 * rng.normal(size=n)


def test_encoding_keys_count_the_extra_rows_and_take_a_value_most_rows_share():
    X = pd.DataFrame({"v": np.arange(4000) + 0.25})  # no value repeats
    assert ("v", "value") not in encoding_keys(["v"], X)
    shared = pd.DataFrame({"v": np.repeat(np.arange(400) + 0.25, 10)})  # 400 values of 11 rows
    # 4,400 of 8,000 rows are on values of 5 rows or more, though a value has 2 on average
    assert ("v", "value") in encoding_keys(["v"], X, shared)
    assert ("v", "value") not in encoding_keys(["v"], X, shared.iloc[:3000])


def test_value_encoding_among_extra_rows_reads_their_targets_and_orders_the_datas_own():
    X = pd.DataFrame({"key": np.arange(40) % 20 + 0.5})
    y = np.zeros(40)
    more = pd.concat([X] * 50, ignore_index=True)
    more_y = (more["key"].to_numpy() > 10).astype(float)
    group = ValueEncoding([("key", "value")]).fit_among(X, y, more, more_y)
    own = group.transform(X)["key__value_target"].to_numpy()
    assert len(own) == len(X)
    assert (own[X["key"] > 10] > own[X["key"] < 10].max()).all()  # from the extra rows
    # another frame gets the rate of all the rows of a value: 100 of 102 targets one, smoothed
    other = group.transform(pd.DataFrame({"key": [19.5]}))["key__value_target"].iloc[0]
    prior = more_y.sum() / (len(more) + len(X))
    rate = (100 + features.ENCODING_SMOOTHING * prior) / (102 + features.ENCODING_SMOOTHING)
    assert other == pytest.approx(np.log(rate / (1 - rate)) if group._logit else rate)


def test_select_groups_judges_value_encoding_with_the_extra_rows():
    X, y = _thin_values(4000, 1)
    more = _thin_values(40000, 2)
    kept, _ = select_groups(X, y, "regression", 5, 0, Deadline(3600))
    assert not any(isinstance(g, ValueEncoding) for g in kept)
    kept, verdicts = select_groups(X, y, "regression", 5, 0, Deadline(3600), extra=more)
    verdict = next(v for v in verdicts if v.group == "target rates of number values")
    assert verdict.adopted and any(isinstance(g, ValueEncoding) for g in kept)


def test_select_groups_does_not_encode_values_for_many_classes_or_grouped_folds():
    X, y = _prices(3000)
    many = np.arange(len(y)) % (features.MAX_RATED_CLASSES + 1)
    _, verdicts = select_groups(X, many, "classification", 5, 0, Deadline(60))
    assert all(v.group != "target rates of number values" for v in verdicts)
    groups = np.arange(len(X)) // 6
    _, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(60), row_groups=groups)
    assert all(v.group != "target rates of number values" for v in verdicts)


def _three_classes(n=60000, seed=0):
    """A price whose whole part sets which of three classes is likely."""
    X, _ = _prices(n, seed)
    rng = np.random.default_rng(seed + 100)
    likely = (np.floor(X["price"].to_numpy()).astype(int) * 7) % 3
    y = np.where(rng.random(n) < 0.6, likely, rng.integers(0, 3, n))
    return X, y


def test_value_encoding_gives_the_rate_of_each_class_it_is_given():
    X, y = _three_classes(3000)
    group = ValueEncoding([("price", "whole")], (0, 2)).fit(X, y)
    assert list(group.names) == ["price__whole_target_0", "price__whole_target_2"]
    assert group.sources == [("price",), ("price",)]
    new = pd.DataFrame({"price": [3.5, 1000.5]})
    out = group.transform(new)
    whole = np.floor(X["price"].to_numpy())
    for c in (0, 2):
        prior = (y == c).mean()
        m = features.ENCODING_SMOOTHING
        rate = ((y[whole == 3] == c).sum() + prior * m) / ((whole == 3).sum() + m)
        values = out[f"price__whole_target_{c}"].tolist()
        assert values == pytest.approx([_odds(rate), _odds(prior)])
    # a training row's rates hold no label of its own
    train = group.transform(X)
    row = int(np.random.default_rng(0).permutation(len(X))[10])
    flipped = y.copy()
    flipped[row] = (flipped[row] + 1) % 3
    other = ValueEncoding([("price", "whole")], (0, 2)).fit(X, flipped).transform(X)
    assert np.abs(other.iloc[row] - train.iloc[row]).max() < 0.01  # (the priors moved a little)
    loaded = pickle.loads(pickle.dumps(group))
    assert loaded.transform(new).to_numpy() == pytest.approx(out.to_numpy())


def test_value_encoding_of_whole_ratings_without_classes_stays_a_mean():
    X, y = _three_classes(3000)
    group = ValueEncoding([("price", "whole")]).fit(X, y)
    rates = group.transform(X.iloc[:5].copy().assign(price=3.5))
    assert list(rates.columns) == ["price__whole_target"]
    assert ((rates > 0) & (rates < 2)).all().all()


def test_value_encoding_pickled_before_it_knew_classes_still_gives_its_rates():
    X, y = _prices(3000)
    group = ValueEncoding([("price", "whole")]).fit(X, y)
    new = pd.DataFrame({"price": [3.5, 1000.5]})
    expected = group.transform(new).to_numpy()
    old = pickle.loads(pickle.dumps(group))
    del old.__dict__["_priors"]  # as such a group was kept
    assert old.transform(new).to_numpy() == pytest.approx(expected)


def test_select_groups_judges_value_encoding_for_three_classes(monkeypatch):
    def binary_only(*args, **kwargs):
        raise AssertionError("a group of two classes was built for three")

    monkeypatch.setattr(level_models, "level_models", binary_only)
    monkeypatch.setattr(features, "text_value_encoding", binary_only)
    X, y = _three_classes()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    verdict = next(v for v in verdicts if v.group == "target rates of number values")
    assert verdict.adopted
    group = next(g for g in kept if isinstance(g, ValueEncoding))
    assert len(group._classes) == 2 and int(np.bincount(y).argmax()) not in group._classes


def test_rates_of_many_classes_are_limited_in_features_and_in_rates(monkeypatch):
    rng = np.random.default_rng(0)
    X = pd.DataFrame({f"c{i}": rng.integers(0, 50, 2000) + 0.5 for i in range(12)})

    def keys(classes):
        found = features.candidates(Prep().fit(X), X, list(X.columns), classes=classes)
        return next((g._keys for g in found if isinstance(g, ValueEncoding)), [])

    every = keys(())
    assert len(keys((1, 2))) == len(every)  # few classes, few values: every key
    nine = keys(tuple(range(1, 10)))
    assert nine == every[: features.MAX_RATED_FEATURES // 9]
    monkeypatch.setattr(features, "TEXT_KEY_MAX_LEVELS", 250)  # room for two keys of 50 values
    assert keys((1, 2)) == every[:2]
    monkeypatch.setattr(features, "TEXT_KEY_MAX_LEVELS", 50)
    assert keys((1, 2)) == []


def test_value_encoding_reads_the_mean_of_a_numeric_target():
    X, _ = _prices()
    y = np.floor(X["price"].to_numpy()) * 2.0 + 100
    group = ValueEncoding([("price", "whole")]).fit(X, y)
    rates = group.transform(pd.DataFrame({"price": [3.5, 10.2]}))["price__whole_target"]
    # the mean of each whole part (106, 120), pulled a little towards the overall mean (about 140)
    assert 106 < rates.iloc[0] < 115 and 120 < rates.iloc[1] < 128


def test_value_encoding_does_not_take_the_training_rows_in_another_order_for_themselves():
    X, y = _prices()
    group = ValueEncoding([("price", "value")]).fit(X, y)
    order = np.random.default_rng(0).permutation(len(X))
    shuffled = group.transform(X.iloc[order].reset_index(drop=True))["price__value_target"]
    straight = group.transform(X)["price__value_target"].to_numpy()
    allrows = group._log_odds(
        X["price"].iloc[order].round(6).map(group._rates[0]).fillna(group._priors[0]).to_numpy()
    )
    allrows = pd.Series(allrows)
    assert np.allclose(shuffled.to_numpy(), allrows.to_numpy())  # the rates of all rows
    assert not np.allclose(shuffled.to_numpy(), straight)  # not the folds' values in their order


def test_automl_keeps_the_value_encoding_honest_and_through_a_save_and_load():
    from sklearn.metrics import roc_auc_score

    X, y = _prices(60000)
    config = TrainConfig(target="label", task="classification", max_runtime_secs=6000, max_models=3)
    model = AutoML(config, families=["LightGBM"]).fit(X.assign(label=y))
    tried = {row["group"]: row for row in model.features}
    assert tried["target rates of number values"]["adopted"]
    fresh_X, fresh_y = _prices(8000, seed=9)
    proba = model.predict_proba(fresh_X)
    auc = roc_auc_score(fresh_y, proba[proba.columns[1]])
    assert abs(auc - model.metrics["auc"]) < 0.02  # the validation did not see its own target
    loaded = pickle.loads(pickle.dumps(model))
    assert np.allclose(loaded.predict_proba(fresh_X).to_numpy(), proba.to_numpy())


def _sparse(n=1500, columns=60, seed=0):
    """Mostly zeros in every column; the label is whether a row has many non-zero values."""
    rng = np.random.default_rng(seed)
    X = pd.DataFrame(
        rng.normal(size=(n, columns)) * (rng.random((n, columns)) < 0.15),
        columns=[f"c{i}" for i in range(columns)],
    )
    return X, ((X != 0).sum(axis=1) > columns * 0.15).astype(int).to_numpy()


def _widths_read_by_the_gate(monkeypatch):
    """The number of columns every fit of the gate's reference model reads."""
    widths = []
    model = features._Gate._model

    def spy(self):
        fitted = model(self)
        fit = fitted.fit

        def counting(X, y, *args, **kwargs):
            widths.append(X.shape[1])
            return fit(X, y, *args, **kwargs)

        fitted.fit = counting
        return fitted

    monkeypatch.setattr(features._Gate, "_model", spy)
    return widths


def test_the_gate_reads_the_top_columns_of_a_wide_table_and_every_group_feature(monkeypatch):
    X, y = _sparse()
    widths = _widths_read_by_the_gate(monkeypatch)
    monkeypatch.setattr(features, "GATE_COLUMNS", 20)
    monkeypatch.setattr(features, "GATE_NARROW_COLUMNS", 50)
    _, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(600))
    row_counts = next(v for v in verdicts if v.group == "missing and zero counts per row")
    assert row_counts.adopted  # judged with the top columns and its own features
    ranking = widths.pop(0)  # the ranking reads every column once
    assert ranking == 60
    # the top columns, the features of the groups kept and those of the one judged
    largest = max(v.features for v in verdicts)
    assert max(widths) <= 20 + largest + sum(v.features for v in verdicts if v.adopted)
    assert max(widths) < 60
    assert min(widths) == 20  # the base fits, without a group
    widths.clear()
    monkeypatch.setattr(
        features, "GATE_NARROW_COLUMNS", 60
    )  # a table of that many columns or fewer
    select_groups(X, y, "classification", 5, 0, Deadline(600))
    assert min(widths) == 60


def test_the_gate_judges_a_table_of_at_most_the_limit_exactly_as_before(monkeypatch):
    X, y = _sparse(columns=30)
    monkeypatch.setattr(features, "GATE_COLUMNS", 10)
    monkeypatch.setattr(features, "GATE_NARROW_COLUMNS", 30)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(600))
    monkeypatch.setattr(features, "GATE_NARROW_COLUMNS", 10_000)
    again, same = select_groups(X, y, "classification", 5, 0, Deadline(600))
    assert [v.to_dict() for v in verdicts] == [v.to_dict() for v in same]
    assert [g.label for g in kept] == [g.label for g in again]
    monkeypatch.setattr(features, "GATE_NARROW_COLUMNS", 30)
    gate = features._Gate(X, y, "classification", 5, 0)
    assert gate.narrowed(list(X.columns)) is None
    assert gate.narrowed([*X.columns, "extra"]) == frozenset(list(X.columns)[:10])


def _shops(n=12_000, levels=1000, seed=0, signal=0.5, noise_column=True):
    """Shops (text values) whose own rate of the label differs, and a column of other values."""
    rng = np.random.default_rng(seed)
    shop = rng.integers(0, levels, n)
    rate = rng.uniform(0.5 - signal / 2, 0.5 + signal / 2, levels)
    y = (rng.random(n) < rate[shop]).astype(int)
    X = pd.DataFrame({"shop": [f"shop {i}" for i in shop], "amount": rng.normal(size=n)})
    if noise_column:
        X["branch"] = [f"branch {i}" for i in rng.integers(0, 40, n)]
    return X, y


def test_a_text_value_gets_the_rate_of_the_other_folds_and_a_new_one_the_rate_of_all_rows():
    X, y = _shops()
    group = TextValueEncoding(["shop"]).fit(X, y)
    train = group.transform(X)["shop__text_target"].to_numpy()
    assert np.allclose(train, group.transform(X.copy())["shop__text_target"])  # a copy of the rows
    again = group.transform(X.iloc[::-1].reset_index(drop=True))["shop__text_target"].to_numpy()
    assert not np.allclose(
        train[::-1], again
    )  # other rows (here in another order) get all rows' rate
    rate = pd.Series(y).groupby(X["shop"].to_numpy()).mean()
    rows = X.iloc[:300].reset_index(drop=True)
    expected = rows["shop"].map(lambda v: group._rates[0][v]).to_numpy()
    out = group.transform(rows)["shop__text_target"].to_numpy()
    assert np.allclose(out, np.log(expected / (1 - expected)))
    assert np.corrcoef(out, rate[rows["shop"]].to_numpy())[0, 1] > 0.9
    # a row never sees its own label: with one row per value there is nothing but the prior
    values = pd.DataFrame({"shop": [f"v{i}" for i in range(40)]})
    one = TextValueEncoding(["shop"]).fit(values, np.array([0, 1] * 20))
    assert one.transform(values).shape[1] == 0  # all the prior: no feature that varies


def test_an_unseen_or_missing_text_value_gets_the_overall_rate_and_the_group_pickles():
    X, y = _shops()
    group = TextValueEncoding(["shop"]).fit(X, y)
    odd = pd.DataFrame({"shop": ["never seen", None, np.nan, "shop 3"]})
    out = group.transform(odd)["shop__text_target"].to_numpy()
    prior = np.log(y.mean() / (1 - y.mean()))
    assert out[:3] == pytest.approx([prior] * 3)
    assert out[3] != pytest.approx(prior)
    loaded = pickle.loads(pickle.dumps(group))
    assert loaded._oof is None
    assert loaded.transform(odd)["shop__text_target"].tolist() == pytest.approx(out.tolist())
    assert group.transform(X.iloc[:5])["shop__text_target"].notna().all()


def test_the_fingerprint_of_text_values_sees_a_changed_value_in_any_row():
    X, y = _shops()
    group = TextValueEncoding(["shop"]).fit(X, y)
    changed = X.copy()
    changed.loc[changed.index[-1], "shop"] = "shop 999"
    assert group._fingerprint(X) == group._fingerprint(X.copy())
    assert group._fingerprint(X) != group._fingerprint(changed)
    assert not np.allclose(
        group.transform(changed)["shop__text_target"], group.transform(X)["shop__text_target"]
    )


def test_a_text_column_is_encoded_when_its_values_repeat_and_their_rates_differ():
    X, y = _shops(signal=0.9)
    prep = Prep().fit(X)
    found = text_value_encoding(prep, X, y, list(X.columns))
    assert found.columns == ("shop",)  # the other column's values have no rates of their own
    assert found.judged_first  # a strong difference
    X["id"] = [f"row {i}" for i in range(len(X))]  # a value per row is an id
    X["few"] = np.where(y == 1, "yes", "no")
    X["few"] = [
        v if i % 3 else "other" for i, v in enumerate(X["few"])
    ]  # 3 values: a plain category
    assert text_value_encoding(Prep().fit(X), X, y, ["id", "few", "shop"]).columns == ("shop",)
    flat, y_flat = _shops(signal=0.0)
    assert text_value_encoding(Prep().fit(flat), flat, y_flat, ["shop"]) is None


def test_a_weaker_difference_builds_the_group_but_does_not_judge_it_first(monkeypatch):
    X, y = _shops(signal=0.5)
    group = text_value_encoding(Prep().fit(X), X, y, ["shop"])
    assert group is not None and not group.judged_first
    z, _ = features._order_share(
        pd.factorize(X["shop"])[0].astype(float), np.asarray(y, dtype=float)[:, None]
    )
    monkeypatch.setattr(features, "TEXT_KEY_Z", z * 2)
    assert text_value_encoding(Prep().fit(X), X, y, ["shop"]) is None


def test_a_text_column_of_prose_is_not_a_key():
    rng = np.random.default_rng(0)
    words = ["lorem", "ipsum", "dolor", "amet", "elit", "sed", "tempor", "magna"]
    text = [" ".join(rng.choice(words, 12)) for _ in range(30)]
    X = pd.DataFrame({"comment": [text[i % 30] for i in range(3000)]})
    y = (np.arange(3000) % 30 < 15).astype(int)
    assert text_value_encoding(Prep().fit(X), X, y, ["comment"]) is None


def _only_the_text_key(monkeypatch):
    monkeypatch.setattr(features, "candidates", lambda *args, **kwargs: [])


def test_select_groups_judges_a_strong_text_key_first_and_keeps_it(monkeypatch):
    _only_the_text_key(monkeypatch)
    X, y = _shops(n=12_000, levels=1000, signal=0.95)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    ours = [v for v in verdicts if v.group == "target rates of text values"]
    assert len(ours) == 1 and ours[0].adopted and ours[0].gain > 0.05
    assert any(isinstance(g, TextValueEncoding) for g in kept)
    assert verdicts[0].group == "target rates of text values"  # judged before the others


def test_a_gain_that_is_not_decisive_is_left_to_the_last_judgment_which_judges_it_once(monkeypatch):
    _only_the_text_key(monkeypatch)
    monkeypatch.setattr(features, "DECISIVE_GAIN", 10.0)  # no gain is decisive
    X, y = _shops(n=12_000, levels=1000, signal=0.95)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    ours = [v for v in verdicts if v.group == "target rates of text values"]
    assert len(ours) == 1 and ours[0].adopted
    assert not next(g for g in kept if isinstance(g, TextValueEncoding)).judged_first


def test_a_text_key_is_kept_for_a_number_to_predict(monkeypatch):
    _only_the_text_key(monkeypatch)
    X = _shops(n=12_000, levels=1000, signal=0.9)[0]
    shop = pd.factorize(X["shop"])[0]
    effect = np.random.default_rng(3).normal(size=shop.max() + 1)
    y = effect[shop] + np.random.default_rng(4).normal(scale=0.5, size=len(X))
    found = text_value_encoding(Prep().fit(X), X, y, ["shop"])
    assert found is not None and found.columns == ("shop",)
    kept, verdicts = select_groups(X, y, "regression", 5, 0, Deadline(3600))
    ours = [v for v in verdicts if v.group == "target rates of text values"]
    assert len(ours) == 1 and ours[0].adopted


def test_a_text_key_is_kept_next_to_a_model_per_value_that_was_kept_early(monkeypatch):
    _only_the_text_key(monkeypatch)
    rng = np.random.default_rng(0)
    n, units, shops = 8000, 30, 1200
    y = rng.integers(0, 2, n)
    unit = rng.integers(0, units, n)
    direction = rng.normal(size=(units, 6))
    direction /= np.linalg.norm(direction, axis=1, keepdims=True)
    numbers = rng.normal(size=(n, 8))
    numbers[:, :6] += 1.6 * (2 * y - 1)[:, None] * direction[unit]
    cls = rng.permutation(shops) % 2  # the class most of the rows of a shop have
    pure = rng.random(n) < 0.9
    shop = np.where(
        pure,
        [rng.choice(np.flatnonzero(cls == c)) for c in y],
        rng.integers(0, shops, n),
    )
    X = pd.DataFrame(numbers, columns=[f"x{i}" for i in range(8)])
    X.insert(0, "unit", unit)
    X["shop"] = [f"shop {i}" for i in shop]
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    adopted = {v.group for v in verdicts if v.adopted}
    assert "target rates of text values" in adopted
    assert len(adopted) == 2 and len(kept) == 2


def test_no_text_key_is_built_for_three_classes_or_with_groups_of_rows(monkeypatch):
    monkeypatch.setattr(
        features,
        "text_value_encoding",
        lambda *args, **kwargs: pytest.fail("a key was looked for"),
    )
    X, y = _shops(n=6000, levels=1000, signal=0.9)
    select_groups(X, y + (np.arange(len(y)) % 3 == 0), "classification", 5, 0, Deadline(2))
    select_groups(X, y, "classification", 5, 0, Deadline(2), row_groups=np.arange(len(X)) // 6)


def test_a_flat_key_is_not_encoded_however_many_rows_it_has():
    X, y = _shops(n=50_000, levels=1000, signal=0.0)
    assert text_value_encoding(Prep().fit(X), X, y, ["shop"]) is None


def test_the_screen_stops_when_time_is_out_and_keeps_the_strongest_keys_within_the_budget(
    monkeypatch,
):
    X, y = _shops(n=12_000, levels=1000, signal=0.9)
    noisy = np.random.default_rng(5).random(len(X)) < 0.7  # a key that is the shop on 30 % only
    other = [f"store {i}" for i in np.random.default_rng(6).integers(0, 1000, len(X))]
    X["store"] = np.where(noisy, other, X["shop"])
    prep = Prep().fit(X)
    assert text_value_encoding(prep, X, y, ["shop"], out_of_time=lambda: True) is None
    both = text_value_encoding(prep, X, y, ["store", "shop"])
    assert set(both.columns) == {"shop", "store"}
    monkeypatch.setattr(features, "TEXT_KEY_MAX_LEVELS", 1500)  # room for one key
    assert text_value_encoding(prep, X, y, ["store", "shop"]).columns == ("shop",)
    monkeypatch.setattr(features, "MAX_TEXT_KEYS", 1)
    monkeypatch.setattr(features, "TEXT_KEY_MAX_LEVELS", 500_000)
    assert text_value_encoding(prep, X, y, ["store", "shop"]).columns == ("shop",)  # strongest


def test_a_text_key_outside_the_narrowed_columns_is_still_judged_and_kept(monkeypatch):
    _only_the_text_key(monkeypatch)
    monkeypatch.setattr(features, "GATE_NARROW_COLUMNS", 5)
    monkeypatch.setattr(features, "GATE_COLUMNS", 3)
    X, y = _shops(n=12_000, levels=1000, signal=0.95)
    noise = np.random.default_rng(1).normal(size=(len(X), 12))
    X = pd.concat([pd.DataFrame(noise).add_prefix("n"), X], axis=1)
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(3600))
    ours = [v for v in verdicts if v.group == "target rates of text values"]
    assert len(ours) == 1 and ours[0].adopted


def test_a_text_key_is_judged_on_rows_for_each_of_its_values_within_the_limits():
    X, y = _shops(signal=0.9)
    assert text_value_encoding(Prep().fit(X), X, y, ["shop"]).judge_rows == 50_000
    assert TextValueEncoding(["shop"], values=300).judge_rows == features.GATE_ROWS
    many = TextValueEncoding(["shop"], values=30_000)
    assert many.judge_rows == features.ENCODING_ROWS
    assert encoding_rows(1_000_000, 1e-6, 1000.0, least=20_000) >= 20_000
    assert encoding_rows(50_000, 1e-3, 10.0, least=20_000) == 20_000


def test_a_text_column_of_fewer_than_1000_values_is_not_a_key():
    X, y = _shops(n=12_000, levels=300, signal=0.9)
    assert text_value_encoding(Prep().fit(X), X, y, ["shop"]) is None


def test_a_missing_value_in_training_and_a_key_only_the_new_rows_have_get_the_overall_rate():
    X, y = _shops(n=12_000, levels=1000, signal=0.9)
    X.loc[X.index[::20], "shop"] = np.nan
    group = TextValueEncoding(["shop"]).fit(X, y)
    new = pd.DataFrame({"shop": [np.nan, "a shop only the new rows have", "shop 7"]})
    out = group.transform(new)["shop__text_target"].to_numpy()
    prior = np.log(y.mean() / (1 - y.mean()))
    assert out[:2] == pytest.approx([prior, prior]) and out[2] != pytest.approx(prior)
    assert group.transform(X)["shop__text_target"].notna().all()


def _rows_until_an_event(entities=1500, months=16, seed=0):
    """Entities with rows until they acquire something: the label is 1 on that last row, so how
    many rows an entity has (and how often its pair of columns occurs) tells the label."""
    rng = np.random.default_rng(seed)
    event = rng.random(entities) < 0.3
    rows = np.where(event, rng.integers(1, months, entities), months)
    entity = np.repeat(np.arange(entities), rows)
    y = np.zeros(len(entity), dtype=int)
    y[np.cumsum(rows)[event] - 1] = 1
    X = pd.DataFrame(
        {
            "customer": 100_000 + entity,
            "income": np.round(rng.lognormal(10, 0.6, entities), 2)[entity],
            "age": rng.integers(18, 80, entities)[entity],
            "x": rng.normal(size=len(entity)),
        }
    )
    return X, y, entity


def test_counts_of_rows_are_taken_from_outside_the_validation_groups(monkeypatch):
    """A row's count of its pair of columns, with the entity's rows to keep together in a fold,
    must not include the rows of its own entity: the count would tell the label."""
    monkeypatch.setattr(
        features, "candidates", lambda *a, **k: [CategoryPairs(["customer", "income"])]
    )
    X, y, entity = _rows_until_an_event()
    kept, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(600), row_groups=entity)
    assert not any(v.adopted for v in verdicts)
    assert any(v.group == "frequencies of category pairs" and v.gain < 0.05 for v in verdicts)


def test_counts_of_rows_still_count_the_rows_of_other_groups(monkeypatch):
    monkeypatch.setattr(features, "candidates", lambda *a, **k: [ValueFrequency(["price"])])
    rng = np.random.default_rng(0)
    n, points = 8000, 300
    popularity = 1 / np.arange(1, points + 1)
    point = rng.choice(points, n, p=popularity / popularity.sum())
    price = rng.permutation(np.round(rng.uniform(1, 500, points), 2))[point]  # a price point
    share = pd.Series(point).map(pd.Series(point).value_counts(normalize=True)).to_numpy()
    y = (rng.random(n) < np.where(share > np.quantile(share, 0.6), 0.8, 0.1)).astype(int)
    X = pd.DataFrame({"price": price, "x": rng.normal(size=n)})
    blocks = rng.integers(0, 300, n)  # groups of rows that share nothing with the price points
    _, verdicts = select_groups(X, y, "classification", 5, 0, Deadline(600), row_groups=blocks)
    assert [v.adopted for v in verdicts if v.group == "frequencies of repeated numbers"] == [True]


@pytest.mark.parametrize(
    "make",
    [
        lambda: CategoryPairs(["customer", "income"]),
        lambda: CategoryFrequency(["customer"]),
        lambda: ValueFrequency(["age"]),
    ],
)
def test_the_honest_counts_of_a_fold_leave_out_its_validation_groups(make):
    X, y, entity = _rows_until_an_event(entities=300)
    X["customer"] = X["customer"].astype(str)
    group = make().fit(X, y)
    gate = features._Gate(
        X, y, "classification", 5, 0, groups=entity, all_rows=X, all_groups=entity
    )
    leaked = group.transform(X).to_numpy()
    nothing = gate.honest(group, 0, 0, np.array([], dtype=int))  # no group held out: the same
    assert np.allclose(nothing, leaked)
    entities = [e for e in range(300) if (entity == e).sum() >= 5][:2]
    valid = np.flatnonzero(np.isin(entity, entities))
    honest = gate.honest(group, 0, 1, valid)
    assert honest.shape == leaked.shape
    outside = np.setdiff1d(np.arange(len(X)), valid)
    assert (honest[valid] < leaked[valid]).any()
    if isinstance(group, ValueFrequency):  # an age is shared by other entities too
        outside = np.flatnonzero(~X["age"].isin(X["age"].iloc[valid]).to_numpy())
        assert (honest[valid] <= leaked[valid] + 1e-12).all()
    else:
        assert (leaked[valid] > honest[valid]).all()  # an entity's rows are not in its count
    assert np.allclose(honest[outside], leaked[outside], rtol=0.05)  # the others hardly change


def test_honest_counts_of_values_past_the_cut_are_those_of_a_plain_refit(monkeypatch):
    monkeypatch.setattr(features, "MAX_REPEATED_VALUES", 50)  # fewer repeating values than prices
    rng = np.random.default_rng(0)
    entity = rng.integers(0, 600, 6000)
    price = np.round(rng.lognormal(3, 0.5, 600), 1)[entity] + rng.integers(0, 3, 6000) * 0.1
    X = pd.DataFrame({"price": price})
    y = rng.integers(0, 2, 6000)
    group = ValueFrequency(["price"]).fit(X, y)
    assert (pd.Series(price).value_counts() > 1).sum() > 50
    gate = features._Gate(
        X, y, "classification", 5, 0, groups=entity, all_rows=X, all_groups=entity
    )
    valid = np.flatnonzero(np.isin(entity, [3, 4, 5]))
    fresh = ValueFrequency(["price"])
    fresh._fit(X.iloc[np.flatnonzero(~np.isin(entity, [3, 4, 5]))])
    assert np.allclose(gate.honest(group, 0, 0, valid), fresh._compute(X)[group.names])


def _sparse_rows(n=1200, width=40):
    rng = np.random.default_rng(0)
    X = pd.DataFrame(
        rng.exponential(1000, (n, width)) * (rng.random((n, width)) < 0.2),
        columns=[f"n{i}" for i in range(width)],
    )
    X = X * np.exp(rng.normal(size=n))[:, None]
    return X, np.log1p(X.where(X > 0)).mean(axis=1).fillna(0).to_numpy()


def test_the_gate_judges_on_later_parts_when_the_rows_have_a_time_order(monkeypatch):
    X, y = _sparse_rows()
    seen = []
    folds = features._Gate.folds

    def watched(self, repeat):
        found = folds(self, repeat)
        seen.extend(found)
        return found

    monkeypatch.setattr(features._Gate, "folds", watched)
    monkeypatch.setattr(features, "make_folds", lambda *a, **k: pytest.fail("shuffled folds"))
    kept, _ = select_groups(
        X, y, "regression", 5, 0, Deadline(120), order=np.arange(len(X), dtype=np.int64)
    )
    assert "statistics of numbers per row" in {g.label for g in kept}
    assert seen and all(train.max() < valid.min() for train, valid in seen)


def test_the_gate_does_not_offer_what_reads_the_target_with_a_time_order():
    rng = np.random.default_rng(0)
    n = 1500
    X = pd.DataFrame({"key": rng.integers(0, 60, n).astype(float), "noise": rng.normal(size=n)})
    y = (X["key"] % 3 == 0).astype(int).to_numpy()
    order = np.arange(n, dtype=np.int64)
    _, shuffled = select_groups(X, y, "classification", 5, 0, Deadline(120))
    _, ordered = select_groups(X, y, "classification", 5, 0, Deadline(120), order=order)
    named = {g.label for g in features.candidates(Prep().fit(X), X, []) if g.uses_target}
    assert named and named & {v.group for v in shuffled}
    assert not named & {v.group for v in ordered}


def test_a_run_with_a_time_column_judges_derived_features_on_later_parts(monkeypatch):
    from fione.engine import automl
    from fione.engine.automl import AutoML
    from fione.engine.config import TrainConfig

    seen = {}
    real = automl.select_groups

    def watched(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(automl, "select_groups", watched)
    rng = np.random.default_rng(0)
    n = 1500
    frame = pd.DataFrame(
        {
            "when": pd.date_range("2020-01-01", periods=n, freq="h"),
            "a": rng.normal(size=n),
            "b": rng.normal(size=n),
        }
    )
    frame["y"] = frame["a"] + rng.normal(0, 0.1, n)
    events = []
    config = TrainConfig(
        target="y", time_column="when", max_runtime_secs=60, max_models=1, nfolds=3
    )
    AutoML(config, events.append).fit(frame)
    assert seen["trend"] == "when" and list(seen["order"]) == sorted(seen["order"])
    messages = [e.data["message"] for e in events if e.type == "notice"]
    assert not any("not tried with a time column" in m for m in messages)
    assert any(m.startswith("derived features:") for m in messages)


def test_the_groups_that_combine_numbers_leave_out_the_time_column_and_what_moves_with_it():
    rng = np.random.default_rng(0)
    n = 600
    X = pd.DataFrame(
        {
            "tick": np.arange(n, dtype=float),
            "tick2": np.arange(n, dtype=float) * 2 + 5,
            **{f"n{i}": rng.normal(size=n) for i in range(12)},
        }
    )
    prep = Prep().fit(X, trend="tick")
    groups = features.candidates(prep, X, [], trend="tick")
    combined = [
        g
        for g in groups
        if isinstance(g, NumberPairs | RowStatistics | RowMean | features.ClusterDistances)
    ]
    assert combined and all("tick" not in g.columns for g in combined)
    assert all("tick2" not in g.columns for g in combined)
    plain = features.candidates(Prep().fit(X), X, [])
    assert any("tick" in g.columns for g in plain if isinstance(g, NumberPairs | RowStatistics))


def test_the_gate_adopts_nothing_for_noise_with_a_time_order():
    rng = np.random.default_rng(1)
    n = 2000
    X = pd.DataFrame({f"n{i}": rng.normal(size=n) for i in range(12)})
    y = rng.normal(size=n)
    order = np.arange(n, dtype=np.int64)
    kept, verdicts = select_groups(X, y, "regression", 5, 0, Deadline(120), order=order)
    assert not kept and not any(v.adopted for v in verdicts)


def test_a_time_order_of_few_moments_is_refused_since_every_repeat_cuts_the_same_parts():
    rng = np.random.default_rng(2)
    n = 1500
    X = pd.DataFrame({f"n{i}": rng.normal(size=n) for i in range(12)})
    y = rng.normal(size=n)
    order = (np.arange(n) >= n // 2).astype(np.int64)  # two moments: one fold, repeated
    with pytest.raises(ConfigError, match="different times"):
        select_groups(X, y, "regression", 5, 0, Deadline(120), order=order)


def test_a_gate_that_cannot_cut_later_parts_leaves_the_run_with_the_base_features(monkeypatch):
    from fione.engine import automl
    from fione.engine.automl import AutoML
    from fione.engine.config import TrainConfig

    def refused(*args, **kwargs):
        raise ConfigError("too few later parts")

    monkeypatch.setattr(automl, "select_groups", refused)
    rng = np.random.default_rng(0)
    n = 800
    frame = pd.DataFrame({"t": np.arange(n), "a": rng.normal(size=n)})
    frame["y"] = frame["a"] + rng.normal(0, 0.1, n)
    events = []
    config = TrainConfig(target="y", time_column="t", max_runtime_secs=60, max_models=1, nfolds=3)
    model = AutoML(config, events.append).fit(frame)
    assert model is not None
    assert any(e.data.get("kind") == "features_error" for e in events if e.type == "notice")
