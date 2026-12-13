"""Words of a text column: term statistics, co-occurrence and topics.

Every module here, and Tokenize text, splits a text with ``word_splitter``, in mode ``auto``
after ``with_mode`` chose one from the column. Mode ``japanese``
reads Japanese with SudachiPy (SudachiDict-core, the long split: a compound noun is one word);
the other modes take words between spaces or punctuation and suit space-separated languages.
A missing value is no document. The state of ``topics_train`` is plain JSON and
``topics_predict`` applies it through the function the train module uses for its own output.
"""

import functools
import re
import unicodedata
import warnings
from array import array
from collections import Counter
from collections.abc import Callable, Iterator

import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.decomposition import NMF
from sklearn.exceptions import ConvergenceWarning
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS
from sklearn.preprocessing import normalize

from fione.modules.registry import (
    Module,
    ModuleError,
    ModuleOutput,
    check_cells,
    pick_columns,
    register,
    require_column,
)
from fione.modules.unsupervised import nmf_project
from fione.projects.ingest import unique_names
from fione.schema import validate_args

# Bounds of the word counts held in memory: different words, and (document, word) pairs.
MAX_DISTINCT_TERMS = 2_000_000
MAX_ENTRIES = 50_000_000
MAX_GROUPS = 10_000
# Numbers in the word weights of the topics (topics x words), at most: the saved state stays
# well under its 8 MB.
MAX_TOPIC_WEIGHTS = 250_000
TOPIC_FIT_ROWS = 200_000  # documents the topics are fitted on (a seeded sample; all are scored)
TOPIC_WORDS_LISTED = 8  # words of a topic in the note
TOPIC_WORDS_SHOWN = 5  # ... and in the column topic_words
# SudachiPy refuses more than 49,149 bytes at once; a character is at most 4.
_PIECE = 10_000
_BREAKS = "\n。!?！？ "
_WORD = re.compile(r"\w+")  # fixed and linear: no user pattern ever reaches the regex engine
_KANA = re.compile(r"[぀-ヿｦ-ﾟ]")
_CONTENT = frozenset({"名詞", "動詞", "形容詞", "形状詞", "副詞"})
_INFLECTED = frozenset({"動詞", "形容詞", "助動詞"})
# Japanese words of grammar that are tagged as content words, as written or as the dictionary
# normalizes them (there, ある is 有る).
_LIGHT = frozenset(
    "する 為る いる 居る ある 有る なる 成る できる 出来る れる られる せる させる こと 事 もの 物"
    " ため 為 よう そう ない 無い おる おく くれる 呉れる もらう 貰う しまう 仕舞う いただく 頂く"
    " くださる 下さる ござる 御座る".split()
)


@functools.cache
def _dictionary():
    """The Japanese dictionary, loaded on first use: only a job that reads Japanese pays for it."""
    from sudachipy import Dictionary

    return Dictionary()


def _pieces(text: str) -> Iterator[str]:
    start = 0
    while len(text) - start > _PIECE:
        cut = max(text.rfind(c, start, start + _PIECE) for c in _BREAKS)
        end = cut + 1 if cut >= start else start + _PIECE
        yield text[start:end]
        start = end
    yield text[start:]


def _japanese(content_only: bool) -> Callable[[str], Iterator[str]]:
    """Words of Japanese text: verbs and adjectives in their dictionary form, without spaces and
    punctuation; with ``content_only``, only nouns (not numbers), verbs, adjectives and adverbs."""
    from sudachipy import SplitMode

    tokenizer = _dictionary().tokenizer(mode=SplitMode.C)

    def split(text: str) -> Iterator[str]:
        # full-width letters and half-width kana become the usual ones
        for piece in _pieces(unicodedata.normalize("NFKC", text)):
            for morpheme in tokenizer.tokenize(piece):
                pos = morpheme.part_of_speech()
                # a word of a script the dictionary does not know is tagged as a symbol too
                if pos[0] == "空白" or (
                    pos[0] == "補助記号" and not _WORD.search(morpheme.surface())
                ):
                    continue
                word = morpheme.dictionary_form() if pos[0] in _INFLECTED else morpheme.surface()
                if content_only and (
                    pos[0] not in _CONTENT
                    or pos[1] == "数詞"
                    or word in _LIGHT
                    or morpheme.normalized_form() in _LIGHT
                ):
                    continue
                yield word

    return split


def with_mode(params: dict, texts: pd.Series) -> dict:
    """``params`` with mode ``auto`` decided for the column ``texts``: ``japanese`` when at least
    one text in ten holds kana, else ``word``."""
    if params["mode"] != "auto":
        return params
    kana = [bool(_KANA.search(t)) for t in texts if isinstance(t, str) and t.strip()]
    japanese = kana and sum(kana) * 10 >= len(kana)
    return {**params, "mode": "japanese" if japanese else "word"}


def word_splitter(params: dict, common: frozenset) -> Callable[[str], list[str]]:
    """The function from a text to its words, for the tokenizing ``params`` of a module;
    ``common`` are the words ``use_stop_words`` drops."""
    mode, delimiter = params["mode"], params["delimiter"]
    if mode == "delimiter" and not delimiter:
        raise ModuleError("the delimiter mode needs a delimiter")
    if mode == "japanese":
        split = _japanese(params["content_words"])
    elif mode == "whitespace":
        split = str.split
    elif mode == "word":
        split = _WORD.findall
    else:

        def split(text):
            return text.split(delimiter)

    lower, shortest = params["lower_case"], params["min_word_len"]
    stops = params["stop_words"]
    if mode == "japanese":  # written as the words of the text are
        stops = [unicodedata.normalize("NFKC", w) for w in stops]
    dropped = {w.lower() if lower else w for w in stops}
    if params["use_stop_words"]:
        dropped |= common

    def words(text: str) -> list[str]:
        return [
            w
            for w in split(text.lower() if lower else text)
            if w and len(w) >= shortest and w not in dropped
        ]

    return words


def token_params(lower_case: bool, use_stop_words: bool, content_words: bool) -> dict:
    """The parameters ``word_splitter`` reads, with a module's defaults."""
    return {
        "mode": {
            "type": "string",
            "enum": ["auto", "whitespace", "word", "delimiter", "japanese"],
            "default": "auto",
            "description": (
                "how to split a text into words: auto reads a column with kana in one text in ten"
                " or more as japanese, else as word; japanese for Japanese; word (letters and"
                " digits) or whitespace for languages written with spaces; delimiter"
            ),
        },
        "delimiter": {"type": "string", "maxLength": 20, "default": ""},
        "lower_case": {"type": "boolean", "default": lower_case},
        "min_word_len": {"type": "integer", "minimum": 0, "default": 0},
        "use_stop_words": {
            "type": "boolean",
            "default": use_stop_words,
            "description": "drop common English words",
        },
        "stop_words": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 1000,
            "default": [],
            "description": "words to drop",
        },
        "content_words": {
            "type": "boolean",
            "default": content_words,
            "description": "japanese mode: keep only nouns, verbs, adjectives and adverbs",
        },
    }


def text_column(df: pd.DataFrame, name: str) -> pd.Series:
    column = require_column(df, name)
    if not (pd.api.types.is_string_dtype(df[column]) or pd.api.types.is_object_dtype(df[column])):
        raise ModuleError(f"'{column}' is not a text column")
    return df[column]


# --- counting words ---------------------------------------------------------------------------


def _documents(
    texts: pd.Series, params: dict, vocabulary: dict[str, int] | None = None
) -> tuple[list[str], sparse.csr_matrix, int]:
    """``(words, counts, documents)``: how often each row (a matrix row) holds each word (a
    column), and the number of rows that have a text. With a ``vocabulary``, only its words."""
    split = word_splitter(with_mode(params, texts), ENGLISH_STOP_WORDS)
    found = {} if vocabulary is None else vocabulary
    indices, data, indptr = array("i"), array("i"), array("q", [0])
    documents = 0
    for text in texts:
        if isinstance(text, str):
            documents += 1
            for word, count in Counter(split(text)).items():
                at = found.get(word)
                if at is None:
                    if vocabulary is not None:
                        continue
                    at = found[word] = len(found)
                indices.append(at)
                data.append(count)
            if len(found) > MAX_DISTINCT_TERMS or len(indices) > MAX_ENTRIES:
                raise ModuleError(
                    "the texts have too many words to count; use fewer rows, or drop words with"
                    " min_word_len, stop_words or content_words"
                )
        indptr.append(len(indices))
    counts = sparse.csr_matrix(
        (np.asarray(data), np.asarray(indices), np.asarray(indptr)),
        shape=(len(texts), len(found)),
    )
    counts.sort_indices()
    return list(found), counts, documents


def _mode_note(words: list[str], params: dict) -> tuple[dict, ...]:
    """A note when Japanese text was split at spaces and punctuation only."""
    if params["mode"] not in ("word", "whitespace"):
        return ()
    if not any(len(w) >= 10 and _KANA.search(w) for w in words):
        return ()
    message = (
        "the text looks Japanese, and this mode leaves a phrase as one word; choose mode 'japanese'"
    )
    return ({"message": message, "kind": "japanese_text"},)


def _ranks(words: list[str]) -> np.ndarray:
    """The place of each word in alphabetical order, to break ties the same way every time."""
    ranks = np.empty(len(words), dtype=np.int64)
    ranks[sorted(range(len(words)), key=words.__getitem__)] = np.arange(len(words))
    return ranks


def _presence(counts: sparse.csr_matrix) -> sparse.csr_matrix:
    found = counts.copy()
    found.data[:] = 1
    return found


def _idf(found: np.ndarray, documents: int) -> np.ndarray:
    """The smoothed inverse document frequency of words held by ``found`` documents."""
    return np.log((1 + documents) / (1 + found)) + 1


def term_frequency(df, params, ctx):
    """The words of a column with how often they occur, in how many rows, and ``tfidf``: the
    count times the inverse document frequency over all rows; per value of ``group_column``."""
    texts = text_column(df, params["target_column"])
    params = with_mode(params, texts)  # the note below reads the mode chosen
    group = params["group_column"]
    if group:
        require_column(df, group)
        codes = pd.factorize(df[group], use_na_sentinel=False)[0]
    else:
        codes = np.zeros(len(df), dtype=np.int64)
    n_groups = int(codes.max()) + 1 if len(codes) else 0
    if n_groups > MAX_GROUPS:
        raise ModuleError(f"'{group}' has {n_groups} values; at most {MAX_GROUPS} groups")
    words, counts, documents = _documents(texts, params)
    presence = _presence(counts)
    idf = _idf(np.bincount(presence.indices, minlength=len(words)), documents)
    members = sparse.csr_matrix(
        (np.ones(len(df), dtype=np.int64), (codes, np.arange(len(df)))),
        shape=(n_groups, len(df)),
    )
    totals, held = (members @ counts).tocsr(), (members @ presence).tocsr()
    totals.sort_indices()
    held.sort_indices()  # the same places as totals
    ranks = _ranks(words)
    picked, of_group = [np.empty(0, dtype=np.int64)], [np.empty(0, dtype=np.int64)]
    for g in range(n_groups):
        start, end = totals.indptr[g], totals.indptr[g + 1]
        order = np.lexsort((ranks[totals.indices[start:end]], -totals.data[start:end]))
        picked.append(start + order[: params["max_terms"]])
        of_group.append(np.full(len(picked[-1]), g))
    picked, of_group = np.concatenate(picked), np.concatenate(of_group)
    check_cells(len(picked), 5)
    terms = totals.indices[picked]
    names = ["term", "count", "documents", "tfidf"]
    values = [
        pd.Series([words[t] for t in terms], dtype="str"),
        pd.Series(totals.data[picked], dtype="int64"),
        pd.Series(held.data[picked], dtype="int64"),
        pd.Series(totals.data[picked] * idf[terms], dtype="float64"),
    ]
    if group:
        first = np.unique(codes, return_index=True)[1]  # a row of each group, for its value
        names.insert(0, group)
        values.insert(0, df[group].iloc[first[of_group]].reset_index(drop=True))
    out = pd.concat(values, axis=1)
    return ModuleOutput(out.set_axis(unique_names(names), axis=1), notes=_mode_note(words, params))


def cooccurrence(df, params, ctx):
    """Pairs of words that occur in the same rows: the number of rows and the Jaccard similarity
    (those rows over the rows with either word)."""
    texts = text_column(df, params["target_column"])
    params = with_mode(params, texts)  # the note below reads the mode chosen
    words, counts, _ = _documents(texts, params)
    presence = _presence(counts)
    found = np.bincount(presence.indices, minlength=len(words))
    ranks = _ranks(words)
    order = np.lexsort((ranks, -found))
    keep = order[found[order] >= params["min_documents"]][: params["max_terms"]]
    keep = keep[np.argsort(ranks[keep])]  # alphabetical, so term_1 comes before term_2
    matrix = presence[:, keep]
    together = sparse.triu(matrix.T @ matrix, k=1).tocoo()
    often = together.data >= params["min_documents"]
    a, b, shared = together.row[often], together.col[often], together.data[often]
    alone = found[keep]
    jaccard = shared / (alone[a] + alone[b] - shared)
    best = np.lexsort((b, a, -jaccard, -shared))[: params["max_pairs"]]
    check_cells(len(best), 4)
    out = pd.DataFrame(
        {
            "term_1": pd.Series([words[t] for t in keep[a[best]]], dtype="str"),
            "term_2": pd.Series([words[t] for t in keep[b[best]]], dtype="str"),
            "documents": shared[best].astype("int64"),
            "jaccard": jaccard[best].astype("float64"),
        }
    )
    return ModuleOutput(out, notes=_mode_note(words, params))


# --- topics (NMF of the TF-IDF word weights) --------------------------------------------------


def _weights(counts: sparse.csr_matrix, idf: np.ndarray) -> sparse.csr_matrix:
    """The TF-IDF word weights of each row, of length 1."""
    return normalize(counts @ sparse.diags(idf)) if counts.shape[0] else counts


def _top_words(state: dict, components: np.ndarray, count: int) -> list[list[str]]:
    words = state["vocabulary"]
    return [
        [words[i] for i in np.argsort(-row, kind="stable")[:count] if row[i] > 0]
        for row in components
    ]


def _topic_state(state: dict | None) -> tuple[dict, np.ndarray, np.ndarray]:
    if not isinstance(state, dict) or state.get("type") != "topics":
        raise ModuleError("the model is not a topic model")
    try:
        idf = np.asarray(state["idf"], dtype=float)
        components = np.asarray(state["components"], dtype=float)
        words = state["vocabulary"]
        if not (
            isinstance(state["column"], str)
            and all(isinstance(w, str) for w in words)
            and idf.shape == (len(words),)
            and components.ndim == 2
            and components.shape[1] == len(words)
        ):
            raise ValueError
        tokens = validate_args(_schema(_ANALYSIS, ()), state["tokens"])
    except (KeyError, TypeError, ValueError):
        raise ModuleError("the model state is damaged") from None
    return {**state, "tokens": tokens}, idf, components


def _projection(
    df: pd.DataFrame,
    state: dict,
    weights: sparse.csr_matrix,
    components: np.ndarray,
    output_columns: list[str],
) -> pd.DataFrame:
    """Each row's main topic (empty for a row with none of the model's words), that topic's
    words and the weight of every topic, from the rows' word ``weights``."""
    k = len(components)
    check_cells(len(df), k + 2 + len(output_columns))
    shares = nmf_project(weights, components)
    known = shares.max(axis=1, initial=0.0) > 0
    main = shares.argmax(axis=1)
    labels = [", ".join(w) for w in _top_words(state, components, TOPIC_WORDS_SHOWN)]
    out = pd.DataFrame(shares, columns=[f"topic_{i + 1}" for i in range(k)])
    out.insert(0, "topic", pd.Series(main + 1, dtype="Int64").where(known))
    out.insert(1, "topic_words", pd.Series([labels[t] for t in main], dtype="str").where(known))
    if not output_columns:
        return out
    kept = df[pick_columns(df, output_columns)].reset_index(drop=True)
    return pd.concat([out, kept], axis=1)


def topics_train(df, params, ctx):
    texts = text_column(df, params["target_column"])
    # the state keeps the mode chosen here, so that other rows are split the same way
    tokens = with_mode({name: params[name] for name in _ANALYSIS}, texts)
    words, counts, documents = _documents(texts, tokens)
    found = np.bincount(counts.indices, minlength=len(words))
    order = np.lexsort((_ranks(words), -found))
    keep = order[found[order] >= params["min_documents"]][: params["max_terms"]]
    k = params["n_topics"]
    if not len(keep):
        raise ModuleError(
            f"no word is in {params['min_documents']} rows or more; check 'mode' or lower"
            " min_documents"
        )
    if k * len(keep) > MAX_TOPIC_WEIGHTS:
        raise ModuleError(
            f"{k} topics of {len(keep)} words are too large to keep; use a smaller max_terms or"
            " n_topics"
        )
    idf = _idf(found[keep], documents)
    matrix = _weights(counts[:, keep], idf)
    rows = np.flatnonzero(np.diff(matrix.indptr))  # the rows with a word that is kept
    if k > min(len(rows), len(keep)):
        raise ModuleError(
            f"n_topics={k} is more than the {len(rows)} rows or the {len(keep)} words to learn"
            " from; check 'mode', or lower n_topics or min_documents"
        )
    if len(rows) > TOPIC_FIT_ROWS:
        rows = np.random.default_rng(params["seed"]).choice(rows, TOPIC_FIT_ROWS, False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ConvergenceWarning)  # the fit is as good as it gets
        model = NMF(n_components=k, init="nndsvda", max_iter=300, random_state=params["seed"]).fit(
            matrix[rows]
        )
    # each topic of length 1, so that the weights of a row compare across topics
    components = normalize(model.components_).round(6)
    state = {
        "type": "topics",
        "column": params["target_column"],
        "tokens": tokens,
        "vocabulary": [words[i] for i in keep],
        "idf": idf.tolist(),
        "components": components.tolist(),
    }
    out = _projection(df, state, matrix, components, params["output_columns"])
    sizes = out["topic"].value_counts().reindex(range(1, k + 1), fill_value=0)
    listed = _top_words(state, components, TOPIC_WORDS_LISTED)
    message = "; ".join(
        f"topic {i + 1} ({sizes.iloc[i]:,} rows): {', '.join(w)}" for i, w in enumerate(listed)
    )
    note = {"message": message, "kind": "topic_words", "topics": listed}
    return ModuleOutput(out, state, (note, *_mode_note(words, tokens)))


def topics_predict(df, params, ctx):
    state, idf, components = _topic_state(ctx.state)
    texts = text_column(df, params["target_column"] or state["column"])
    vocabulary = {w: i for i, w in enumerate(state["vocabulary"])}
    _, counts, _ = _documents(texts, state["tokens"], vocabulary)
    weights = _weights(counts, idf)
    return ModuleOutput(_projection(df, state, weights, components, params["output_columns"]))


_NAME = {"type": "string", "maxLength": 1000}
_NAMES = {"type": "array", "items": {"type": "string"}, "maxItems": 1000, "default": []}
_COLUMN = {**_NAME, "column_of": "dataset"}  # a text that names a column
_COLUMNS = {**_NAMES, "column_of": "dataset"}
_ANALYSIS = token_params(lower_case=True, use_stop_words=True, content_words=True)


def _schema(properties: dict, required: tuple[str, ...]) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


for module in (
    Module(
        "term_frequency",
        "Term frequency and TF-IDF",
        "frame",
        _schema(
            {
                "target_column": _COLUMN,
                "group_column": {**_COLUMN, "default": ""},
                "max_terms": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1_000_000,
                    "default": 1000,
                    "description": "the most frequent words kept (of each group)",
                },
                **_ANALYSIS,
            },
            ("target_column",),
        ),
        term_frequency,
    ),
    Module(
        "cooccurrence",
        "Word co-occurrence",
        "frame",
        _schema(
            {
                "target_column": _COLUMN,
                "max_terms": {
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 2000,
                    "default": 500,
                    "description": "only the words found in the most rows are paired",
                },
                "min_documents": {"type": "integer", "minimum": 1, "default": 2},
                "max_pairs": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1_000_000,
                    "default": 1000,
                },
                **_ANALYSIS,
            },
            ("target_column",),
        ),
        cooccurrence,
    ),
    Module(
        "topics_train",
        "Topics (train)",
        "train",
        _schema(
            {
                "target_column": _COLUMN,
                "n_topics": {"type": "integer", "minimum": 1, "maximum": 100, "default": 5},
                "max_terms": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20_000,
                    "default": 2000,
                    "description": "the words found in the most rows that topics are made of",
                },
                "min_documents": {"type": "integer", "minimum": 1, "default": 2},
                "output_columns": _COLUMNS,
                "seed": {"type": "integer", "minimum": 0, "maximum": 2**31 - 1, "default": 0},
                **_ANALYSIS,
            },
            ("target_column",),
        ),
        topics_train,
    ),
    Module(
        "topics_predict",
        "Topics (assign)",
        "predict",
        _schema(
            {
                "module_model_id": {"type": "integer", "minimum": 1},
                "target_column": {**_COLUMN, "default": ""},
                "output_columns": _COLUMNS,
            },
            ("module_model_id",),
        ),
        topics_predict,
    ),
):
    register(module)
