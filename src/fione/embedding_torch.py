"""The torch backend of ``fione.engine.embedding``: the mean over a text's tokens of one hidden
layer of a causal or masked language model. Torch and transformers are imported when a backend
is built, so Fione runs without them everywhere the vectors are only read from the cache.

The model is read from the directory in ``FIONE_EMBEDDING_MODEL_DIR`` (a Hugging Face model
directory); ``EmbeddingSpec.model`` is only its label. The layer is ``round(layer * depth)``.

With several GPUs, a model that fits on each is copied to every one of them and the batches are
dealt out among the copies, so all of them work at once; a larger model is spread over them."""

import copy
import gc
import glob
import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from fione.engine.embedding import MODEL_ENV, EmbeddingSpec, EmbeddingUnavailable, plain_label

BATCH = 16
FIT_SHARE = 0.7  # a copy of the model goes on a GPU when its weights take at most this share


def model_directory(spec: EmbeddingSpec) -> str:
    """``FIONE_EMBEDDING_MODEL_DIR`` itself, or its subdirectory named like the model's label when
    that holds a model (so that several models can sit side by side). The label is a plain name,
    so the model read is always one in that directory."""
    base = os.environ.get(MODEL_ENV)
    if not base:
        raise EmbeddingUnavailable(f"set {MODEL_ENV} to the directory of the model")
    if not plain_label(spec.model):
        raise EmbeddingUnavailable("the model's label must be a plain name, not a path")
    sub = os.path.join(base, spec.model)
    return sub if os.path.isfile(os.path.join(sub, "config.json")) else base


def weight_bytes(directory: str) -> int:
    """The size of the model's weight files (at most what they take on a GPU in 16 bits)."""
    return sum(os.path.getsize(f) for f in glob.glob(os.path.join(directory, "*.safetensors")))


def copies_fit(weights: int, memories: Sequence[int]) -> bool:
    """Whether a copy of weights of this size goes on each of several GPUs with this much memory
    free."""
    return len(memories) > 1 and 0 < weights <= FIT_SHARE * min(memories)


class TorchLMBackend:
    def __init__(self, spec: EmbeddingSpec):
        import torch
        from transformers import AutoModel, AutoTokenizer

        directory = model_directory(spec)
        self.spec, self._torch = spec, torch
        self.device = (
            "cuda"
            if torch.cuda.is_available()
            else "mps"
            if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available()
            else "cpu"
        )
        dtype = torch.float16 if self.device != "cpu" else torch.float32
        self.tokenizer = AutoTokenizer.from_pretrained(directory)
        self.tokenizer.padding_side = "right"
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        self.models = self._load(AutoModel, directory, dtype)
        self._set_layer(spec)

    def _set_layer(self, spec: EmbeddingSpec) -> None:
        depth = self.models[0].config.num_hidden_layers
        self.spec = spec
        self.layer = max(1, min(depth, round(spec.layer * depth)))

    def view(self, spec: EmbeddingSpec) -> "TorchLMBackend":
        """The same model read at another layer of ``spec`` (nothing is loaded again)."""
        other = copy.copy(self)
        other._set_layer(spec)
        return other

    def _load(self, auto_model, directory: str, dtype) -> list:
        """The model on the GPU: a copy on each GPU when it fits on each, else spread over them
        (a model larger than one of them); on another device, or where ``accelerate`` is
        missing, all on the one device. A copy is sized against the memory each GPU has free,
        and a copy that still runs out of it gives way to spreading."""
        if self.device == "cuda":
            cuda = self._torch.cuda
            free = [cuda.mem_get_info(i)[0] for i in range(cuda.device_count())]
            try:
                if copies_fit(weight_bytes(directory), free):
                    copies = []
                    try:
                        for i in range(len(free)):
                            copies.append(
                                auto_model.from_pretrained(
                                    directory, dtype=dtype, device_map={"": i}, use_safetensors=True
                                ).eval()
                            )
                        return copies
                    except (cuda.OutOfMemoryError, ImportError, ValueError):
                        pass
                    copies.clear()  # the copies made so far go, and spreading takes their place
                    gc.collect()
                    cuda.empty_cache()
                return [
                    auto_model.from_pretrained(
                        directory, dtype=dtype, device_map="auto", use_safetensors=True
                    ).eval()
                ]
            except (ImportError, ValueError):
                pass
        return [
            auto_model.from_pretrained(directory, dtype=dtype, use_safetensors=True)
            .to(self.device)
            .eval()
        ]

    def close(self) -> None:
        """Free the model's memory (on the GPU too)."""
        self.models = []
        gc.collect()
        if self.device != "cpu" and hasattr(self._torch, "cuda"):
            self._torch.cuda.empty_cache()

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        order = np.argsort([len(t) for t in texts], kind="stable")  # similar lengths per batch
        batches = []
        for start in range(0, len(texts), BATCH):
            at = order[start : start + BATCH]
            tokens = self.tokenizer(  # here, not in the workers: one tokenizer, one thread
                [texts[i] or " " for i in at],  # a text of no tokens would be a batch of none
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=self.spec.max_length,
            )
            batches.append((at, tokens))
        models = self.models
        if len(models) == 1:
            parts = self._run(models[0], batches)
        else:  # dealt in turn: each copy gets short and long texts alike
            with ThreadPoolExecutor(len(models)) as pool:
                shares = [
                    pool.submit(self._run, model, batches[i :: len(models)])
                    for i, model in enumerate(models)
                ]
                parts = [part for share in shares for part in share.result()]
        if not parts:
            return np.zeros((0, 0), dtype=np.float32)
        out = np.zeros((len(texts), parts[0][1].shape[1]), dtype=np.float32)
        for at, vectors in parts:
            out[at] = vectors
        return out

    def _run(self, model, batches: list) -> list:
        """``(rows, vectors)`` of each batch, read by one copy of the model."""
        return [(at, self._vectors(model, dict(tokens.to(model.device)))) for at, tokens in batches]

    def _vectors(self, model, tokens: dict) -> np.ndarray:
        """The vectors of one batch; a batch too large for the GPU's memory is read in halves
        (down to one text at a time)."""
        cuda = getattr(self._torch, "cuda", None)
        out_of_memory = getattr(cuda, "OutOfMemoryError", ())
        try:
            return self._pool(model, tokens)
        except out_of_memory:
            if len(tokens["input_ids"]) == 1:
                raise
        gc.collect()  # here, once the failed run's memory is no longer held
        cuda.empty_cache()
        half = len(tokens["input_ids"]) // 2
        return np.concatenate(
            [
                self._vectors(model, {k: v[:half] for k, v in tokens.items()}),
                self._vectors(model, {k: v[half:] for k, v in tokens.items()}),
            ]
        )

    def _pool(self, model, tokens: dict) -> np.ndarray:
        """The mean over each text's tokens of the layer read."""
        torch = self._torch
        with torch.no_grad():
            states = self._states(model, tokens)
            mask = tokens["attention_mask"].unsqueeze(-1).to(states.device, torch.float32)
            mean = (states.float() * mask).sum(1) / mask.sum(1).clamp(min=1)
        return mean.cpu().numpy()

    def _states(self, model, tokens):
        """The hidden states of the layer read. Where the model's layers are a list, the layer
        read is not the last, and stopping there was seen to give what the model gives (checked
        once per copy, on one text), the run stops at that layer: the layers above it are not
        run, and the states of the layers below it are not kept."""
        layers = getattr(model, "layers", None)
        if layers is None or not 0 < self.layer < len(layers) or not self._stops(model, tokens):
            return model(**tokens, output_hidden_states=True).hidden_states[self.layer]
        return self._stopped(model, tokens, self.layer)

    def _stops(self, model, tokens) -> bool:
        """Whether the states caught at layer 1 are the model's ``hidden_states[1]``, the
        numbering the layer read assumes."""
        seen = self.__dict__.setdefault("_stops_seen", {})
        if id(model) not in seen:
            one = {k: v[:1] for k, v in tokens.items()}
            full = model(**one, output_hidden_states=True).hidden_states[1]
            caught = self._stopped(model, one, 1)
            seen[id(model)] = (
                caught is not None
                and getattr(caught, "shape", None) == getattr(full, "shape", ())
                and bool((caught == full).all())
            )
        return seen[id(model)]

    @staticmethod
    def _stopped(model, tokens, layer: int):
        caught = []

        def catch(module, args, output):
            caught.append(output[0] if isinstance(output, tuple) else output)
            raise _Reached

        hook = model.layers[layer - 1].register_forward_hook(catch)
        try:
            model(**tokens)
        except _Reached:
            pass
        finally:
            hook.remove()
        return caught[0] if caught else None  # None: the layer was not run


class _Reached(Exception):
    """Raised from the read layer's hook to end the run there."""
