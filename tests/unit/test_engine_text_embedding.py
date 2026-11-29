"""The TextEmbedding family: a linear model on the vectors a backend gives the prose columns."""

import pickle

import numpy as np
import pandas as pd
import pytest

from fione.engine import embedding
from fione.engine.automl import AutoML
from fione.engine.config import ConfigError, TrainConfig
from fione.engine.embedding import CACHE_ENV, text_keys

DIM = 32
MARKS = {"a": " ;;", "b": " ??", "c": " !!"}  # how each class ends its texts: a style, not a topic


class StyleBackend:
    """Counts of character pairs: it sees the punctuation, not the topic."""

    calls: list[int] = []

    def __init__(self, spec):
        self.spec = spec

    def embed(self, texts):
        StyleBackend.calls.append(len(texts))
        out = np.zeros((len(texts), DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for at in range(len(text) - 1):
                out[row, (ord(text[at]) * 31 + ord(text[at + 1])) % DIM] += 1
        return out / np.maximum(1, np.linalg.norm(out, axis=1, keepdims=True))


@pytest.fixture(autouse=True)
def backend(monkeypatch, tmp_path):
    StyleBackend.calls = []
    embedding.forget()
    monkeypatch.setitem(embedding.BACKENDS, "style", StyleBackend)
    monkeypatch.setenv(CACHE_ENV, str(tmp_path / "cache"))
    yield
    embedding.forget()


def _texts(n=240, seed=0):
    rng = np.random.default_rng(seed)
    words = "river stone engine copper garden velvet harbor signal meadow bridge".split()
    labels = rng.choice(list(MARKS), n)
    text = [" ".join(rng.choice(words, 14)) + MARKS[k] for k in labels]
    return pd.DataFrame({"text": text, "y": labels})


def _config(**more):
    return TrainConfig(
        target="y", max_runtime_secs=120, stopping_rounds=1, stopping_tolerance=0.5,
        feature_engineering=False, embedding_backend="style", embedding_model="toy",
        **more,
    )  # fmt: skip


def test_the_family_is_searched_with_a_backend_and_embeds_each_text_once():
    events = []
    model = AutoML(_config(), events.append, families=["TextLinear", "TextEmbedding"]).fit(_texts())
    assert "TextEmbedding" in set(model.trials["family"])
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "embedding_rows" in kinds and "family_error" not in kinds
    assert sum(StyleBackend.calls) <= 240  # the trials and folds read the cache, never the model
    assert model.predict(_texts(30, seed=3).drop(columns="y")).shape[0] == 30


def test_it_is_not_searched_without_a_backend_and_cannot_be_asked_for():
    config = _config().to_dict() | {"embedding_backend": None}
    model = AutoML(TrainConfig(**config), families=["TextLinear"]).fit(_texts())
    assert "TextEmbedding" not in set(model.trials["family"]) and not StyleBackend.calls
    with pytest.raises(ConfigError, match="needs an embedding_backend"):
        AutoML(TrainConfig(**config), families=["TextEmbedding"])


def test_a_model_holds_the_fingerprint_and_no_path_and_predicts_from_the_cache(tmp_path):
    model = AutoML(_config(), families=["TextEmbedding"]).fit(_texts())
    blob = pickle.dumps(model)
    assert str(tmp_path).encode() not in blob  # nothing of where the cache is
    new = _texts(20, seed=5).drop(columns="y")
    expected = model.predict(new)
    embedding.forget()  # another process: nothing in memory, the cache on disk
    StyleBackend.calls = []
    again = pickle.loads(blob).predict(new)
    assert list(again) == list(expected) and StyleBackend.calls == []


def test_a_row_the_cache_lacks_is_embedded_by_the_backend_at_prediction():
    model = AutoML(_config(), families=["TextEmbedding"]).fit(_texts())
    StyleBackend.calls = []
    fresh = pd.DataFrame({"text": ["completely new words here ;;", "other new words ??"]})
    assert len(model.predict(fresh)) == 2 and sum(StyleBackend.calls) == 2


def test_training_stops_at_the_start_when_the_backend_cannot_run(monkeypatch):
    monkeypatch.setitem(embedding.BACKENDS, "style", "no_such_module:Nothing")
    embedding.forget()
    with pytest.raises(ConfigError, match="cannot run here"):
        AutoML(_config(), families=["TextEmbedding"]).fit(_texts())


def test_the_prose_view_holds_only_the_texts():
    from fione.engine.prep import Prep

    X = _texts().drop(columns="y")
    X["n"] = np.arange(len(X), dtype=float)
    prep = Prep().fit(X)
    view = prep.text_prose(X)
    assert view.shape[1] == 1 and view.columns[0].endswith("_t")
    assert text_keys(view.iloc[:, 0].tolist()).shape == (len(X),)


def test_predicting_no_rows_gives_nothing_even_in_a_fresh_process():
    model = AutoML(_config(), families=["TextEmbedding"]).fit(_texts())
    embedding.forget()
    empty = _texts().drop(columns="y").iloc[:0]
    assert len(model.predict(empty)) == 0
    assert model.predict_proba(empty).shape[0] == 0


def test_an_empty_text_has_a_vector_like_any_other():
    model = AutoML(_config(), families=["TextEmbedding"]).fit(_texts())
    odd = pd.DataFrame({"text": ["", " ", None]})
    assert len(model.predict(odd)) == 3


def test_asking_for_it_on_data_without_prose_is_refused():
    frame = pd.DataFrame(
        {"x": np.arange(120.0), "z": np.arange(120.0) % 7, "y": np.arange(120) % 2}
    )
    with pytest.raises(ConfigError, match="needs a column of text"):
        AutoML(_config(), families=["TextEmbedding"]).fit(frame)
    model = AutoML(_config(), families=["LightGBM", "TextEmbedding"]).fit(frame)  # not searched
    assert "TextEmbedding" not in set(model.trials["family"])


def test_its_contributions_add_up_to_the_prediction_per_text_column():
    from fione.engine import explain

    frame = _texts()
    frame["n"] = np.arange(len(frame), dtype=float) % 5
    model = AutoML(_config(), families=["TextEmbedding"]).fit(frame)
    assert [m.key for m in model.members] == ["TextEmbedding"]
    X = frame.drop(columns="y").iloc[:12]
    out = explain.contributions(model, X)
    assert out.columns == ["text", "n"] and out.values.shape == (12, 3, 2)
    assert np.allclose(out.values[:, :, 1], 0)  # the number is not in this view
    assert np.allclose(out.prediction, model.predict_proba(X), atol=1e-6)
    assert explain.pd_rows(model, 100, 5) >= 1 and explain.contribution_rows(model, 100) >= 1
    curve = explain.partial_dependence(model, X, "n", grid_size=3, max_rows=6)
    assert curve is not None


def _binary_texts(n=200, seed=1):
    frame = _texts(n, seed)
    frame["y"] = (frame["y"] == "a").astype(int)
    return frame


def test_a_binary_task_fits_predicts_and_explains():
    from fione.engine import explain

    frame = _binary_texts()
    model = AutoML(_config(), families=["TextEmbedding"]).fit(frame)
    X = frame.drop(columns="y")
    assert model.predict(X.iloc[:0]).shape[0] == 0 and len(model.predict(X)) == len(X)
    out = explain.contributions(model, X.iloc[:10])
    assert np.allclose(
        out.prediction[:, 0], np.asarray(model.predict_proba(X.iloc[:10]))[:, 1], atol=1e-6
    )


def test_a_regression_task_fits_predicts_and_explains():
    from fione.engine import explain

    frame = _texts(200, 2)
    frame["y"] = frame["text"].str.len().astype(float) + (frame["y"] == "a") * 5.0
    model = AutoML(_config(), families=["TextEmbedding"]).fit(frame)
    X = frame.drop(columns="y")
    assert model.predict(X.iloc[:0]).shape[0] == 0 and len(model.predict(X)) == len(X)
    out = explain.contributions(model, X.iloc[:10])
    assert np.allclose(out.prediction[:, 0], model.predict(X.iloc[:10]), atol=1e-4)


def test_extra_rows_are_embedded_before_the_search_and_a_broken_backend_stops_there(monkeypatch):
    own, more = _texts(120, 0), _texts(100, 9)
    events = []
    AutoML(_config(), events.append, families=["TextEmbedding"]).fit(own, extra=more)
    first = next(i for i, e in enumerate(events) if e.type == "embedding")
    assert (
        first < next(i for i, e in enumerate(events) if e.type == "trial")
        if any(e.type == "trial" for e in events)
        else True
    )
    assert sum(StyleBackend.calls) <= 220  # every text once, extra rows included
    monkeypatch.setitem(embedding.BACKENDS, "style", "no_such_module:Nothing")
    embedding.forget()
    with pytest.raises(ConfigError, match="cannot run here"):
        AutoML(_config(), families=["TextEmbedding"]).fit(_texts(80, 4), extra=_texts(60, 8))


def test_vectors_that_are_not_finite_never_reach_the_cache(monkeypatch):
    class Overflow(StyleBackend):
        def embed(self, texts):
            return np.full((len(texts), DIM), 1e9, dtype=np.float32)  # float16 holds 65504

    monkeypatch.setitem(embedding.BACKENDS, "style", Overflow)
    embedding.forget()
    with pytest.raises(embedding.EmbeddingUnavailable, match="not finite"):
        embedding.embed_texts(_config().embedding, ["alpha beta"])
    assert embedding.missing(_config().embedding, ["alpha beta"]) == 1


def test_a_stop_is_heard_while_the_vectors_are_made(monkeypatch):
    from fione.engine.config import NoModelError

    monkeypatch.setattr(embedding, "CHUNK", 50)
    stop = lambda: len(StyleBackend.calls) >= 1  # noqa: E731
    with pytest.raises(NoModelError, match="cancelled"):
        AutoML(_config(), should_stop=stop, families=["TextEmbedding"]).fit(_texts())
    assert sum(StyleBackend.calls) <= 100  # not all 240 texts


def _two_models(**more):
    return _config(embedding_extra=[{"model": "toy2", "layer": 0.5}], **more)


def test_each_model_of_embedding_extra_reads_the_texts_in_a_family_of_its_own():
    config = _two_models()
    first, second = config.embedding_for("TextEmbedding"), config.embedding_for("TextEmbedding2")
    assert (first.model, second.model, second.layer) == ("toy", "toy2", 0.5)
    assert (
        config.embedding_for("TextEmbedding3") is None and config.embedding_for("LightGBM") is None
    )
    events = []
    model = AutoML(config, events.append, families=["TextEmbedding", "TextEmbedding2"]).fit(
        _texts()
    )
    assert {"TextEmbedding", "TextEmbedding2"} <= set(model.trials["family"])
    assert sum(StyleBackend.calls) <= 480  # each text once per model, never per trial
    assert len(model.predict(_texts(25, seed=3).drop(columns="y"))) == 25
    from fione.engine import explain

    X = _texts(8, seed=4).drop(columns="y")
    out = explain.contributions(model, X)
    assert np.allclose(out.prediction, model.predict_proba(X), atol=1e-6)


def test_the_settings_of_several_models_are_checked():
    ok = _two_models()
    assert ok.validate() is ok
    for bad in (
        {"embedding_extra": "toy2"},
        {"embedding_extra": [{"model": m} for m in "abcd"]},
        {"embedding_extra": [{"name": "toy2"}]},
        {"embedding_extra": [{"model": " "}]},
        {"embedding_extra": [{"model": "toy2", "layer": 2}]},
    ):
        with pytest.raises(ConfigError):
            _config(**bad).validate()
    with pytest.raises(ConfigError, match="needs an embedding_backend"):
        TrainConfig(target="y", embedding_extra=[{"model": "toy2"}]).validate()
    with pytest.raises(ConfigError, match="embedding_extra"):
        AutoML(_config(), families=["TextEmbedding2"])


def test_the_torch_backend_finds_each_model_in_a_directory_of_models(monkeypatch, tmp_path):
    from fione import embedding_torch
    from fione.engine.embedding import MODEL_ENV, EmbeddingSpec

    (tmp_path / "small").mkdir()
    (tmp_path / "small" / "config.json").write_text("{}")
    monkeypatch.setenv(MODEL_ENV, str(tmp_path))
    assert embedding_torch.model_directory(EmbeddingSpec("torch_lm", "small")) == str(
        tmp_path / "small"
    )
    assert embedding_torch.model_directory(EmbeddingSpec("torch_lm", "big")) == str(tmp_path)
    (tmp_path.parent / "outside").mkdir(exist_ok=True)
    (tmp_path.parent / "outside" / "config.json").write_text("{}")
    for label in ("../outside", "..", str(tmp_path.parent / "outside")):
        with pytest.raises(embedding.EmbeddingUnavailable, match="plain name"):
            embedding_torch.model_directory(EmbeddingSpec("torch_lm", label))


def test_an_extra_model_without_a_label_is_a_config_error_that_names_the_entry():
    for bad in ({}, {"layer": 0.5}):
        with pytest.raises(ConfigError, match="embedding_extra entry"):
            _config(embedding_extra=[bad]).validate()
    with pytest.raises(ConfigError, match=r"embedding_extra\[0\]"):
        _config(embedding_extra=[{"model": "toy2", "layer": 5}]).validate()


def test_a_backend_another_thread_releases_is_not_used_after_it_closed(monkeypatch):
    import threading
    import time

    class Closing(StyleBackend):
        def close(self):
            self.closed = True

        def embed(self, texts):
            time.sleep(0.005)  # long enough for another thread to come in
            assert not getattr(self, "closed", False)
            return super().embed(texts)

    monkeypatch.setitem(embedding.BACKENDS, "style", Closing)
    monkeypatch.setattr(embedding, "CHUNK", 20)
    first = _config().embedding
    other = embedding.EmbeddingSpec(first.backend, "toy-other", first.layer, first.max_length)
    texts = [f"text number {i}" for i in range(400)]
    errors = []

    def run(spec, offset):
        try:
            embedding.embed_texts(spec, [t + offset for t in texts])
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [
        threading.Thread(target=run, args=(spec, str(i)))
        for i, spec in enumerate([first, other] * 3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors


def test_the_torch_backend_copies_a_model_to_each_gpu_only_when_it_fits_on_each(tmp_path):
    from fione import embedding_torch

    (tmp_path / "model-1.safetensors").write_bytes(b"0" * 600)
    (tmp_path / "model-2.safetensors").write_bytes(b"0" * 400)
    (tmp_path / "config.json").write_text("{}")
    weights = embedding_torch.weight_bytes(str(tmp_path))
    assert weights == 1000
    assert embedding_torch.copies_fit(weights, [2000, 2000])
    assert not embedding_torch.copies_fit(weights, [2000, 1200])  # no room left on the smaller
    assert not embedding_torch.copies_fit(weights, [2000])  # one GPU: nothing to copy to
    assert not embedding_torch.copies_fit(0, [2000, 2000])  # weights not found: spread them


def test_the_torch_backend_deals_batches_to_its_copies_and_puts_the_vectors_back_in_order():
    from fione import embedding_torch

    class Tokens(dict):
        def __init__(self, texts):
            super().__init__(texts=texts)

    seen = {}

    def run(model, batches):
        seen[model] = seen.get(model, 0) + len(batches)
        return [
            (at, np.array([[len(t), model] for t in tokens["texts"]], float))
            for at, tokens in batches
        ]

    backend = object.__new__(embedding_torch.TorchLMBackend)
    backend.spec = embedding.EmbeddingSpec("torch_lm", "toy")
    backend.tokenizer = lambda texts, **_: Tokens(texts)
    backend.models = [0, 1]
    backend._run = run
    texts = ["x" * (i % 37) for i in range(200)]
    out = backend.embed(texts)
    assert out[:, 0].tolist() == [len(t or " ") for t in texts]
    assert set(out[:, 1]) == {0.0, 1.0} and abs(seen[0] - seen[1]) <= 1
    one = object.__new__(embedding_torch.TorchLMBackend)
    one.__dict__.update(backend.__dict__, models=[0])
    assert np.array_equal(one.embed(texts)[:, 0], out[:, 0])


def test_the_torch_backend_spreads_a_model_whose_copies_do_not_fit_or_run_out_of_memory(
    tmp_path,
):
    from types import SimpleNamespace

    from fione import embedding_torch

    (tmp_path / "model.safetensors").write_bytes(b"0" * 1000)

    class OutOfMemory(RuntimeError):
        pass

    def backend(free, fail_on=None):
        asked = []

        class Model:
            def __init__(self, device_map):
                if device_map == {"": fail_on}:
                    raise OutOfMemory
                asked.append(device_map)

            def eval(self):
                return self

        cuda = SimpleNamespace(
            device_count=lambda: len(free),
            mem_get_info=lambda i: (free[i], 9999),
            OutOfMemoryError=OutOfMemory,
            empty_cache=lambda: None,
        )
        made = object.__new__(embedding_torch.TorchLMBackend)
        made.device, made._torch = "cuda", SimpleNamespace(cuda=cuda)
        auto = SimpleNamespace(from_pretrained=lambda d, dtype, device_map, **_: Model(device_map))
        return made._load(auto, str(tmp_path), None), asked

    models, asked = backend([2000, 2000])
    assert len(models) == 2 and asked == [{"": 0}, {"": 1}]
    models, asked = backend([2000, 1000])  # too little free on the second
    assert len(models) == 1 and asked == ["auto"]
    models, asked = backend([2000, 2000], fail_on=1)  # the second copy runs out of memory
    assert len(models) == 1 and asked == [{"": 0}, "auto"]
