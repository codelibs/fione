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


def test_the_torch_backend_stops_the_run_at_the_layer_it_reads():
    from types import SimpleNamespace

    from fione import embedding_torch

    ran = []

    class Layer:
        def __init__(self, number):
            self.number, self.hooks = number, []

        def register_forward_hook(self, hook):
            self.hooks.append(hook)
            return SimpleNamespace(remove=lambda: self.hooks.remove(hook))

        def __call__(self, value):
            ran.append(self.number)
            out = (value + self.number,)
            for hook in list(self.hooks):
                hook(self, (value,), out)
            return out

    class Model:
        embeddings_first = True  # hidden_states[0] is the input, [k] the output of layer k

        def __init__(self):
            self.layers = [Layer(n) for n in (1, 2, 3, 4)]

        def __call__(self, output_hidden_states=False, value=None):
            states = [value]
            for layer in self.layers:
                states.append(layer(states[-1])[0])
            if not self.embeddings_first:
                states = states[1:]
            return SimpleNamespace(hidden_states=states if output_hidden_states else None)

    backend = object.__new__(embedding_torch.TorchLMBackend)
    model, tokens = Model(), {"value": np.array([10, 20])}
    backend.layer = 2
    assert backend._states(model, tokens).tolist() == [13, 23]
    ran.clear()  # the numbering is checked once; after that only the layers up to the read one run
    assert backend._states(model, tokens).tolist() == [13, 23] and ran == [1, 2]
    assert all(not layer.hooks for layer in model.layers)  # the hook is taken off again
    ran.clear()
    backend.layer = 4  # the last layer: the whole run, as the model gives it
    assert backend._states(model, tokens).tolist() == [20, 30] and ran == [1, 2, 3, 4]
    other = Model()
    other.embeddings_first = False  # numbered otherwise: the whole run, read as the model gives it
    backend.layer = 2
    assert backend._states(other, tokens).tolist() == [16, 26]

    class Skipping(Model):  # its run does not pass through its layers
        def __call__(self, output_hidden_states=False, value=None):
            return SimpleNamespace(hidden_states=[value + k for k in range(5)])

    assert backend._states(Skipping(), tokens).tolist() == [12, 22]  # no hook fires: the whole run


def test_the_torch_backend_reads_a_batch_too_large_for_the_gpu_in_halves():
    from types import SimpleNamespace

    from fione import embedding_torch

    class OutOfMemory(RuntimeError):
        pass

    sizes, emptied = [], []

    def pool(model, tokens):
        sizes.append(len(tokens["input_ids"]))
        if len(tokens["input_ids"]) > 4 or model == "tiny":
            raise OutOfMemory
        return tokens["input_ids"][:, :1].astype(float)

    backend = object.__new__(embedding_torch.TorchLMBackend)
    backend._torch = SimpleNamespace(
        cuda=SimpleNamespace(OutOfMemoryError=OutOfMemory, empty_cache=lambda: emptied.append(1))
    )
    backend._pool = pool
    ids = np.arange(16).reshape(16, 1)
    tokens = {"input_ids": ids, "attention_mask": np.ones_like(ids)}
    out = backend._vectors("model", tokens)
    assert out[:, 0].tolist() == list(range(16))  # every row, in order
    assert sizes == [16, 8, 4, 4, 8, 4, 4] and len(emptied) == 3
    with pytest.raises(OutOfMemory):  # one text that does not fit: the error stands
        backend._vectors("tiny", {"input_ids": ids[:1], "attention_mask": ids[:1]})


def test_two_text_columns_are_compared_by_the_cosine_of_their_standardised_vectors():
    from fione.engine.features import EmbeddingPairs

    spec = _config().embedding
    left = _texts(120, seed=1)["text"]
    right = left.copy()
    right.iloc[60:] = _texts(60, seed=2)["text"].to_numpy()  # half the pairs differ
    right.iloc[5] = None
    X = pd.DataFrame({"left": left, "right": right})
    group = EmbeddingPairs(["left", "right"], spec).fit(X)
    out = group.transform(X)["left ~ right__lm_cosine"]
    assert np.allclose(out.iloc[:5], 1) and np.isnan(out.iloc[5])  # the same text: cosine 1
    assert out.iloc[60:].mean() < out.iloc[6:60].mean()
    again = pickle.loads(pickle.dumps(group))  # the model keeps the group: spec and scales only
    assert np.allclose(again.transform(X).to_numpy(), group.transform(X).to_numpy(), equal_nan=True)


def test_the_language_model_pairs_are_a_candidate_only_with_an_embedding_and_two_texts():
    from fione.engine.features import EmbeddingPairs, candidates
    from fione.engine.prep import Prep

    X = pd.DataFrame({"left": _texts(80, seed=1)["text"], "right": _texts(80, seed=2)["text"]})
    prep, spec, both = Prep().fit(X), _config().embedding, ("left", "right")

    def offered(**given):
        found = candidates(prep, X, list(X.columns), **given)
        return [g for g in found if isinstance(g, EmbeddingPairs)]

    assert [g.columns for g in offered(embedding=spec, embedding_columns=both)] == [both]
    assert not offered(embedding=None, embedding_columns=both)
    assert not offered(embedding=spec, embedding_columns=("left",))  # one text: no pair


class OffsetBackend(StyleBackend):
    """The style vectors moved far along one shared direction, as a model's hidden states are:
    the cosine of any two of them is close to 1."""

    def embed(self, texts):
        return super().embed(texts) + 5.0


def test_the_cosine_is_of_vectors_standardised_so_a_shared_direction_does_not_hide_differences(
    monkeypatch,
):
    from fione.engine.features import EmbeddingPairs

    monkeypatch.setitem(embedding.BACKENDS, "offset", OffsetBackend)
    spec = embedding.EmbeddingSpec("offset", "toy")
    left = _texts(120, seed=1)["text"]
    X = pd.DataFrame({"left": left, "right": _texts(120, seed=2)["text"]})  # different texts
    raw = embedding.embed_texts(spec, list(left)), embedding.embed_texts(spec, list(X["right"]))
    cosine = (
        (raw[0] * raw[1]).sum(1) / np.linalg.norm(raw[0], axis=1) / np.linalg.norm(raw[1], axis=1)
    )
    assert cosine.min() > 0.99  # as they come, the vectors cannot tell the texts apart
    out = EmbeddingPairs(["left", "right"], spec).fit(X).transform(X)["left ~ right__lm_cosine"]
    assert out.mean() < 0.5


def test_no_rows_are_compared_without_asking_the_model():
    from fione.engine.features import EmbeddingPairs

    X = pd.DataFrame({"left": _texts(40, seed=1)["text"], "right": _texts(40, seed=2)["text"]})
    group = pickle.loads(
        pickle.dumps(EmbeddingPairs(["left", "right"], _config().embedding).fit(X))
    )
    embedding.forget()  # a fresh process: nothing in memory
    calls = len(StyleBackend.calls)
    out = group.transform(X.iloc[:0])
    assert list(out.columns) == ["left ~ right__lm_cosine"] and len(out) == 0
    assert len(StyleBackend.calls) == calls


def test_the_texts_compared_by_the_model_are_embedded_once_before_the_gate_extra_rows_too():
    config = TrainConfig(
        target="y", max_runtime_secs=120, stopping_rounds=1, stopping_tolerance=0.5,
        embedding_backend="style", embedding_model="toy",
    )  # fmt: skip
    rng = np.random.default_rng(0)
    data = _texts(200, seed=1).rename(columns={"text": "left"})
    data["right"] = np.where(rng.random(200) < 0.5, data["left"], _texts(200, seed=2)["text"])
    data["y"] = np.where(data["left"] == data["right"], "same", "other")
    extra = data.iloc[150:].copy()
    model = AutoML(config, families=["LightGBM", "TextEmbedding"]).fit(
        data.iloc[:150], extra=extra.reset_index(drop=True)
    )
    tried = [v["group"] for v in model.features or []]
    assert "language-model similarity of texts" in tried
    texts = set(data["left"]) | set(data["right"])
    assert sum(StyleBackend.calls) == len(texts)  # each text once, the extra rows' in the fill
    embedding.forget()
    StyleBackend.calls = []  # without TextEmbedding in the search the model is not asked at all
    model = AutoML(config, families=["LightGBM"]).fit(data.iloc[:150])
    assert "language-model similarity of texts" not in [v["group"] for v in model.features or []]
    assert not StyleBackend.calls
