import json

import numpy as np
import pandas as pd
import pytest

from fione.modules import registry, text_ops
from fione.modules.registry import ModuleContext, ModuleError, get_builtin, validate_output
from fione.schema import validate_args

SKY = "東京スカイツリーで機械学習の打ち合わせをしました。"
STAY = [
    "部屋は静かで快適でした",
    "部屋が静かで快適だった。部屋は広い",
    "料理は美味しい。朝食の料理も良い",
    "朝食が美味しい料理でした",
]


def run(op, df, params=None, state=None):
    """Run a built-in the way the handler does: validated params, checked output."""
    module = get_builtin(op)
    out = module.run(
        df.copy(), validate_args(module.params, params or {}), ModuleContext(None, state)
    )
    return validate_output(out.df), out


def tokens(text, **params):
    params = {"target_column": "t", "mode": "japanese", **params}
    out, _ = run("tokenize", pd.DataFrame({"t": [text]}), params)
    return out["t"].dropna().tolist()


# --- Japanese words -----------------------------------------------------------------------


def test_japanese_text_is_split_into_words():
    assert tokens(SKY) == [
        "東京スカイツリー", "で", "機械学習", "の", "打ち合わせ", "を", "する", "ます", "た",
    ]  # fmt: skip
    assert tokens(SKY, content_words=True) == ["東京スカイツリー", "機械学習", "打ち合わせ"]


def test_japanese_content_words_keep_adjectives_and_drop_grammar_and_numbers():
    text = "部屋は3つあり、とても静かでした。料理は良くないことをしている。"
    assert tokens(text, content_words=True) == ["部屋", "とても", "静か", "料理", "良い"]


def test_japanese_content_words_drop_grammar_written_in_kanji_too():
    words = tokens("出来る事が有る。問題は無い。物の為に居る。", content_words=True)
    assert words == ["問題"]


def test_japanese_width_case_and_stop_words():
    assert tokens("ＡＩとｻｰﾊﾞｰ", content_words=True) == ["AI", "サーバー"]
    assert tokens("ＡＩとｻｰﾊﾞｰ", content_words=True, lower_case=True) == ["ai", "サーバー"]
    assert tokens("ＡＩとｻｰﾊﾞｰ", content_words=True, stop_words=["ｻｰﾊﾞｰ"]) == ["AI"]
    assert tokens("ＡＩとｻｰﾊﾞｰ", content_words=True, min_word_len=3) == ["サーバー"]


def test_japanese_mode_keeps_words_of_scripts_the_dictionary_does_not_know():
    assert tokens("서울 여행、😀") == ["서울", "여행"]


def test_stop_words_apply_to_the_other_modes():
    out, _ = run(
        "tokenize",
        pd.DataFrame({"t": ["Red, green, blue", None]}),
        {"target_column": "t", "lower_case": True, "stop_words": ["GREEN"]},
    )
    assert out["t"].fillna("-").tolist() == ["red", "blue", "-", "-"]


@pytest.mark.parametrize(
    "text", ["a " * 25_000, "あ" * 40_000, "㍿" * 16_000, "ﷺ" * 16_000, "机。" * 20_000]
)
def test_japanese_reads_texts_longer_than_the_tokenizer_takes_at_once(text):
    assert tokens(text)


def test_pieces_cut_at_the_end_of_a_sentence():
    text = "机。" * 7_000
    pieces = list(text_ops._pieces(text))
    assert "".join(pieces) == text and len(pieces) == 2
    assert all(p.endswith("。") and len(p) <= text_ops._PIECE for p in pieces)


# --- term frequency -----------------------------------------------------------------------


def reviews():
    return pd.DataFrame({"text": [*STAY, None], "hotel": ["a", "a", "b", "b", "b"]})


def test_term_frequency_counts_words_and_rows():
    out, _ = run("term_frequency", reviews(), {"target_column": "text", "mode": "japanese"})
    assert list(out.columns) == ["term", "count", "documents", "tfidf"]
    rows = out.set_index("term")
    assert (rows.loc["部屋", "count"], rows.loc["部屋", "documents"]) == (3, 2)
    assert (rows.loc["料理", "count"], rows.loc["料理", "documents"]) == (3, 2)
    idf = np.log((1 + 4) / (1 + 2)) + 1  # four rows have a text
    assert rows.loc["部屋", "tfidf"] == pytest.approx(3 * idf)
    assert out["count"].is_monotonic_decreasing


def test_term_frequency_by_group_keeps_the_top_words_of_each():
    params = {"target_column": "text", "mode": "japanese", "group_column": "hotel", "max_terms": 2}
    out, _ = run("term_frequency", reviews(), params)
    assert list(out.columns) == ["hotel", "term", "count", "documents", "tfidf"]
    assert out["hotel"].tolist() == ["a", "a", "b", "b"]
    assert set(out["term"][:2]) == {"部屋", "快適"} and set(out["term"][2:]) == {"料理", "朝食"}
    assert out["count"].tolist() == [3, 2, 3, 2]


def test_term_frequency_takes_a_group_column_named_as_an_output_column():
    df = reviews().rename(columns={"hotel": "term"})
    params = {"target_column": "text", "mode": "japanese", "group_column": "term"}
    out, _ = run("term_frequency", df, params)
    assert len(set(out.columns)) == 5


@pytest.mark.parametrize("op", ["term_frequency", "cooccurrence"])
def test_texts_without_words_give_an_empty_table(op):
    for df in (
        pd.DataFrame({"t": pd.Series([None, ""], dtype="str")}),
        pd.DataFrame({"t": pd.Series([], dtype="str")}),
    ):
        out, _ = run(op, df, {"target_column": "t"})
        assert len(out) == 0


def test_japanese_text_split_at_spaces_gets_a_note():
    df = pd.DataFrame({"text": ["東京都の会議室はとても静かでした"]})
    _, out = run("term_frequency", df, {"target_column": "text", "mode": "word"})
    assert [n["kind"] for n in out.notes] == ["japanese_text"]
    _, out = run("term_frequency", df, {"target_column": "text", "mode": "japanese"})
    assert out.notes == ()


def test_a_japanese_column_is_read_as_japanese_without_choosing_a_mode():
    df = pd.DataFrame({"text": ["部屋は静かでした", "OK", None]})
    chosen, out = run("term_frequency", df, {"target_column": "text"})
    said, _ = run("term_frequency", df, {"target_column": "text", "mode": "japanese"})
    assert chosen["term"].tolist() == said["term"].tolist() and "部屋" in said["term"].tolist()
    assert out.notes == ()
    words, _ = run("tokenize", df, {"target_column": "text"})
    assert "部屋" in words["text"].tolist()


def test_a_column_with_little_kana_is_read_as_words():
    df = pd.DataFrame({"text": ["red apples"] * 9 + ["りんごは赤い"]})
    assert text_ops.with_mode({"mode": "auto"}, df["text"])["mode"] == "japanese"
    df = pd.DataFrame({"text": ["red apples"] * 30 + ["りんごは赤い"]})
    assert text_ops.with_mode({"mode": "auto"}, df["text"])["mode"] == "word"


def test_topics_keep_the_mode_they_were_learned_with():
    texts = ["部屋は静かでした", "朝食がおいしい", "部屋が広くて静か", "朝食は普通でした"]
    df = pd.DataFrame({"t": texts})
    _, out = run("topics_train", df, {"target_column": "t", "n_topics": 2, "min_documents": 1})
    assert out.state["tokens"]["mode"] == "japanese"


@pytest.mark.parametrize("op", ["term_frequency", "cooccurrence"])
def test_a_few_japanese_texts_among_many_still_get_the_note(op):
    df = pd.DataFrame({"text": ["red apples"] * 30 + ["東京都の会議室はとても静かでした"]})
    _, out = run(op, df, {"target_column": "text"})
    assert [n["kind"] for n in out.notes] == ["japanese_text"]


def test_english_common_words_are_dropped_by_default():
    df = pd.DataFrame({"text": ["The cat and the dog", "a cat"]})
    out, _ = run("term_frequency", df, {"target_column": "text"})
    assert out["term"].tolist() == ["cat", "dog"]


def test_the_count_of_different_words_is_bounded(monkeypatch):
    monkeypatch.setattr(text_ops, "MAX_DISTINCT_TERMS", 3)
    df = pd.DataFrame({"text": ["alpha beta gamma delta"]})
    with pytest.raises(ModuleError, match="too many words"):
        run("term_frequency", df, {"target_column": "text"})


def test_the_output_cap_holds(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 4)
    df = pd.DataFrame({"text": ["alpha beta gamma delta"]})
    with pytest.raises(ModuleError, match="4 cells"):
        run("term_frequency", df, {"target_column": "text"})


def test_one_sign_that_reads_as_several_words_is_within_the_cap(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 100)
    with pytest.raises(ModuleError, match="100 cells"):  # 41 signs and gaps, over 100 tokens
        tokens("\ufdfa" * 40)


@pytest.mark.parametrize("op", ["term_frequency", "cooccurrence", "topics_train"])
def test_a_column_that_is_not_text_is_refused(op):
    with pytest.raises(ModuleError, match="not a text column"):
        run(op, pd.DataFrame({"n": [1, 2]}), {"target_column": "n"})


# --- co-occurrence ------------------------------------------------------------------------


def test_cooccurrence_counts_rows_and_jaccard():
    df = pd.DataFrame({"t": ["cat dog cat", "cat dog", "cat fish", "dog", "fish bird", None]})
    out, _ = run("cooccurrence", df, {"target_column": "t", "min_documents": 1})
    pairs = {(a, b): (n, j) for a, b, n, j in out.itertuples(index=False)}
    assert pairs[("cat", "dog")] == (2, pytest.approx(2 / 4))
    assert pairs[("cat", "fish")] == (1, pytest.approx(1 / 4))
    assert pairs[("bird", "fish")] == (1, pytest.approx(1 / 2))
    assert len(out) == 3 + 0 and out.iloc[0]["documents"] == 2
    often, _ = run("cooccurrence", df, {"target_column": "t"})
    assert often[["term_1", "term_2"]].values.tolist() == [["cat", "dog"]]
    one, _ = run("cooccurrence", df, {"target_column": "t", "min_documents": 1, "max_pairs": 1})
    assert len(one) == 1
    few, _ = run("cooccurrence", df, {"target_column": "t", "min_documents": 1, "max_terms": 2})
    assert few[["term_1", "term_2"]].values.tolist() == [["cat", "dog"]]


# --- topics -------------------------------------------------------------------------------


def topic_frame():
    animals = ["cat dog pet", "dog pet fur", "cat fur pet", "pet cat dog"]
    money = ["bank loan rate", "loan rate cash", "bank cash rate", "rate bank loan"]
    return pd.DataFrame({"t": [*animals, *money, None, "zebra"], "id": range(10)})


def test_topics_separate_the_texts_and_name_their_words():
    out, result = run("topics_train", topic_frame(), {"target_column": "t", "n_topics": 2})
    assert list(out.columns) == ["topic", "topic_words", "topic_1", "topic_2"]
    main = out["topic"]
    assert main[:4].nunique() == 1 and main[4:8].nunique() == 1 and main[0] != main[4]
    assert "pet" in out["topic_words"][0] and "rate" in out["topic_words"][4]
    assert main[8:].isna().all() and out["topic_words"][8:].isna().all()
    note = result.notes[0]
    assert note["kind"] == "topic_words" and len(note["topics"]) == 2
    assert "topic 1 (4 rows): " in note["message"]
    assert result.state["type"] == "topics"


def test_topics_predict_gives_what_train_gave():
    df = topic_frame()
    out, result = run(
        "topics_train", df, {"target_column": "t", "n_topics": 2, "output_columns": ["id"]}
    )
    state = json.loads(json.dumps(result.state, allow_nan=False))
    again, _ = run(
        "topics_predict", df, {"module_model_id": 1, "output_columns": ["id"]}, state=state
    )
    pd.testing.assert_frame_equal(again, out)
    renamed = df.rename(columns={"t": "u"}).iloc[:2]
    other, _ = run("topics_predict", renamed, {"module_model_id": 1, "target_column": "u"}, state)
    assert other["topic"].tolist() == out["topic"][:2].tolist()
    empty, _ = run("topics_predict", df.iloc[:0], {"module_model_id": 1}, state)
    assert len(empty) == 0


def test_topics_of_japanese_texts():
    df = pd.DataFrame({"t": STAY * 3})
    params = {"target_column": "t", "mode": "japanese", "n_topics": 2}
    out, result = run("topics_train", df, params)
    assert out["topic"][0] == out["topic"][1] != out["topic"][2] == out["topic"][3]
    assert "部屋" in out["topic_words"][0] and "料理" in out["topic_words"][2]
    again, _ = run("topics_predict", df, {"module_model_id": 1}, state=result.state)
    pd.testing.assert_frame_equal(again, out)


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"n_topics": 9}, "n_topics=9 is more than"),
        ({"min_documents": 99}, "no word is in 99 rows"),
    ],
)
def test_topics_refuses_what_cannot_be_learned(params, message):
    with pytest.raises(ModuleError, match=message):
        run("topics_train", topic_frame(), {"target_column": "t", **params})


def test_the_topic_state_is_bounded(monkeypatch):
    monkeypatch.setattr(text_ops, "MAX_TOPIC_WEIGHTS", 10)
    with pytest.raises(ModuleError, match="too large to keep"):
        run("topics_train", topic_frame(), {"target_column": "t", "n_topics": 2})


def test_topics_predict_refuses_another_state():
    with pytest.raises(ModuleError, match="not a topic model"):
        run("topics_predict", topic_frame(), {"module_model_id": 1}, {"type": "kmeans"})
    _, result = run("topics_train", topic_frame(), {"target_column": "t", "n_topics": 2})
    for damage in ({"idf": [1.0]}, {"tokens": {"mode": "regex"}}):
        with pytest.raises(ModuleError, match="damaged"):
            run("topics_predict", topic_frame(), {"module_model_id": 1}, {**result.state, **damage})
