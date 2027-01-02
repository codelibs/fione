# Fione Serving

Fione Serving is a small prediction API for one trained model. You download the model from
Fione as a *serving bundle* (a zip), unpack it and run the `fione-serving` image on it. The
image is the same for every model; the bundle holds only the model files.

## Get the image

Images are published for amd64 and arm64:

```sh
docker pull ghcr.io/codelibs/fione-serving:20.0.0
```

The serving image must have the **same tag as the `fione` image** that trained the model, because a
model records that tag and the serving image refuses models of another tag. If you build Fione from
this repository, build the serving image too, with the same `FIONE_IMAGE_TAG`.

With Docker Compose, from the repository root (the tag comes from `docker/.env`, default
`dev`):

```sh
docker compose -f docker/compose.yaml --env-file docker/.env --profile serving build fione-serving
```

Or with plain Docker:

```sh
docker build -f docker/Dockerfile.serving --build-arg FIONE_IMAGE_TAG=dev \
    -t ghcr.io/codelibs/fione-serving:dev .
```

The image is about 1.3 GB on arm64: it carries the same machine-learning libraries as Fione.

## Run a model

On the model's **Prediction summary** page, the *Serve it from your own system* card offers
**Download the serving bundle** and shows the command to run. For a model trained by an image
tagged `20.0.0` it reads:

```sh
docker run --rm -p 8081:8080 -e FIONE_SERVING_API_KEY -v "$PWD/model:/model:ro" ghcr.io/codelibs/fione-serving:20.0.0
```

Run it where you unpacked the bundle: the zip holds a `model/` directory with
`manifest.json` and `model.joblib`.

```sh
unzip fione-serving-*.zip
docker run --rm -p 8081:8080 -e FIONE_SERVING_API_KEY -v "$PWD/model:/model:ro" ghcr.io/codelibs/fione-serving:20.0.0
```

The API listens on port 8080 in the container (`-p 8081:8080` publishes it on 8081, on every
network interface of the host). **Without an [API key](#api-key) anyone who can reach the
port can predict.** There is no rate or concurrency limit for predictions beyond the request
size limits below (only requests for [contributions](#contributions) are limited in number at
once). To keep the API on this machine, publish it as `-p 127.0.0.1:8081:8080`. The process runs as a non-root user and only reads `/model`. If the model
cannot be served, the container prints one line and exits with status 1, for example:

```text
ERROR: the model in /model was made for image tag 'dev', but this image is tag '9.9'; run it with the image tagged dev
```

The same bundle and command are available from the API: `GET /api/v1/models/{id}/serving`
(the zip) and `GET /api/v1/models/{id}/serving/info` (the command and an example `curl`).

## API key

Set `FIONE_SERVING_API_KEY` to require a key. Use a long random value, printable ASCII:

```sh
export FIONE_SERVING_API_KEY="$(openssl rand -hex 32)"
docker run --rm -p 8081:8080 -e FIONE_SERVING_API_KEY -v "$PWD/model:/model:ro" ghcr.io/codelibs/fione-serving:20.0.0
```

`-e FIONE_SERVING_API_KEY` passes the variable of your shell to the container, so `export` it;
if it is not set, the API asks for no key. With Compose, set it in the shell or in `docker/.env`.

`POST /invocations` and `GET /model` then answer only requests with the header
`Authorization: Bearer <key>`; others get status 401. `GET /ping` and `GET /` need no key, so
health checks keep working. The key is one shared secret: change it by restarting the
container with another. The server speaks plain HTTP, so to serve other machines put a
reverse proxy with TLS in front of it.

## API

Responses are JSON. Request bodies need no particular `Content-Type`.

### `POST /invocations`

Predicts each instance. The request is `{"instances": [...]}`, one object per row with a value
for every input column; extra keys are ignored. A missing value is `null`; `""` in a text column
is read the same way, as an empty cell of an uploaded file is (unless the training rows held `""`).

```sh
curl -s -X POST localhost:8081/invocations -H "Authorization: Bearer $FIONE_SERVING_API_KEY" \
  -H 'Content-Type: application/json' -d '{"instances":[
  {"sepal length (cm)":5.1,"sepal width (cm)":3.5,"petal length (cm)":1.4,"petal width (cm)":0.2},
  {"sepal length (cm)":6.3,"sepal width (cm)":3.3,"petal length (cm)":6.0}]}'
```

The response has one prediction per instance, in order. A row that cannot be predicted gets
`{"exception": "..."}` and does not fail the others. From a real run with an iris model:

```json
{"predictions":[
  {"label":"setosa","index":0,"class_probabilities":[0.9934803442259019,0.003455065889847104,0.0030645898842508773]},
  {"exception":"missing columns: ['petal width (cm)']"}]}
```

- Classification (two or more classes): `label` (the predicted class), `index` (its position
  in the class list of `GET /model`) and `class_probabilities` (in that order).
- Regression: `{"value": 12.3, "lower": 9.8, "upper": 14.8}`. `lower` to `upper` is the range
  of the prediction: on rows like the training ones, about 9 in 10 true values fall inside it,
  and it is as wide for every row (see [known limitations](known-limitations.md)). A model
  without a range answers `{"value": 12.3}`.
- A number column given text that is not a number, a missing column or a row that is not an
  object: `{"exception": "..."}` for that row.

Whole-request errors answer `{"error": "..."}`: status 400 for a body that is not JSON (or
holds `NaN`/`Infinity`) or has no `instances` list, 413 for a body over 10 MiB or more than
10,000 instances. Both limits can be changed (see below).

At most 16 requests to `/invocations` are taken at once, running or waiting for the model;
another one gets 503 with `Retry-After: 1` before its body is read. `/ping` and `/model` are not
counted. A body that has not fully arrived within 30 seconds gets 408. There is no limit on
requests per second and no limit per caller; set those on a reverse proxy.

#### Warnings

A predicted row that is unlike the training rows also has `warnings`; other rows do not have the
key. Each entry names the input column and the problem, never a value:

```json
{"label":"setosa","index":0,"class_probabilities":[0.97,0.02,0.01],
 "warnings":[{"column":"sepal length (cm)","problem":"outside_range"}]}
```

| `problem` | Meaning |
|---|---|
| `unseen_value` | A text value the training rows never held, in a column whose values repeat (names and free text are not checked). |
| `outside_range` | A number below the least or above the greatest training value: the model extrapolates there. |

The row is predicted all the same. The time column of a model validated by time, the columns
that move with it and dates written as whole numbers are not checked against the range.

#### Contributions

Add `"contributions": true` to the request to get, for each predicted row, how much each input
column moved the prediction away from the model's average prediction (`bias`):

```sh
curl -s -X POST localhost:8081/invocations -H "Authorization: Bearer $FIONE_SERVING_API_KEY" \
  -H 'Content-Type: application/json' -d '{"instances":[
  {"sepal length (cm)":5.1,"sepal width (cm)":3.5,"petal length (cm)":1.4,"petal width (cm)":0.2},
  {"sepal length (cm)":6.3,"sepal width (cm)":3.3,"petal length (cm)":6.0}],
  "contributions":true}'
```

Each predicted row keeps its usual keys and gains `contributions` last; a row that cannot be
predicted stays `{"exception": "..."}`. From a real run with an iris model of another
training (so its probabilities differ from the example above):

```json
{"predictions":[
  {"label":"setosa","index":0,"class_probabilities":[0.9958831248710637,0.0024227084186831337,0.0016941667102532],
   "contributions":{"bias":0.3770290408942638,"columns":{"sepal length (cm)":0.08218648759824686,
     "sepal width (cm)":0.12263535619818028,"petal length (cm)":0.20102939560338035,"petal width (cm)":0.21300284457699228}}},
  {"exception":"missing columns: ['petal width (cm)']"}]}
```

- `bias` plus the values in `columns` adds up to the output explained:
  - two classes: the probability of the second class, `class_probabilities[1]`;
  - more classes: the probability of the predicted class, `class_probabilities[index]`;
  - regression: `value`, or, for a model whose `value` is a whole number (`rounded_qwk`, or a
    whole-number target ranked by `mae`), the prediction before it is turned into that number.
- `columns` has one entry per input column, in the order of `GET /model`'s `names`. The bias is
  kept outside it, so an input column named `bias` cannot clash with it.
- The values are in probability (or target) units, not log-odds. They come from the libraries'
  tree contributions (TreeSHAP for the boosters, path contributions for the forests, coefficients for Linear, integrated gradients for DeepLearning) combined over
  the ensemble, so they are approximate: they add up to the output (to rounding), but they are
  exact Shapley values only for a single booster in its own margin units.
- Contributions cost much more than a prediction. One request takes at most 100 instances
  (413 beyond that), and a model with very many classes and columns takes fewer (422).
  At most 2 such requests run at once; another one gets 503 with `Retry-After: 1` straight
  away. Both numbers can be changed (see below).
- Threads: LightGBM and XGBoost compute contributions on as many threads as the model's own
  predictions, which follow the threads it was trained with; CatBoost, RandomForest and
  ExtraTrees use at most 4 here. Linear, TextLinear and DeepLearning run on the numerical library's own
  threads, which Fione does not limit. No thread limit is added: the caps above are what keep
  their cost bounded.
- Plain predictions wait while a contribution request computes, because the model answers one
  call at a time. The instance cap is the lever: a lower
  `FIONE_SERVING_MAX_CONTRIBUTION_INSTANCES` shortens each wait.
- Memory: a contribution request at the 10 MiB body limit can take about 100 MiB while its
  response is built, so two in flight can need about 0.5 GB with their bodies and contribution
  arrays. Leave room for it when you size the container.
  A plain request of 10,000 rows of 60 numbers takes about 40 MiB while it waits for the model,
  but every key of every instance is parsed, so a 10 MiB body built to be large (many small lists
  or objects) takes about 200 MiB, and 16 of them about 3.5 GB. A lower
  `FIONE_SERVING_MAX_REQUESTS` lowers that.
- `"contributions"` must be `true`, `false` or `null` (400 otherwise). Without it, or with
  `false` or `null`, the response is exactly the same as before contributions existed.

### `GET /model`

What the model expects and predicts. From the same iris model:

```json
{"names":["sepal length (cm)","sepal width (cm)","petal length (cm)","petal width (cm)","species"],
 "domains":[null,null,null,null,["setosa","versicolor","virginica"]],
 "responseColumn":"species","category":"Multinomial","nclasses":3,"nfeatures":4,
 "uuid":"bae3b2e75a8474233aab6ce1ad9163b8",
 "instance":{"sepal length (cm)":"?","sepal width (cm)":"?","petal length (cm)":"?","petal width (cm)":"?"},
 "engine":"fione","fioneVersion":"20.0.0"}
```

| Field | Meaning |
|---|---|
| `names` | The input columns, then the column to predict. |
| `domains` | Per name, the known categories of a category column (`null` for numbers, or for more than 1,000 categories); last, the classes (`null` for regression). |
| `responseColumn` | The column to predict. |
| `category` | `Binomial` (two classes), `Multinomial` (more) or `Regression`. |
| `nclasses` | The number of classes (`1` for regression). |
| `nfeatures` | The number of input columns. |
| `uuid` | The first 32 hex digits of the model file's SHA-256. |
| `instance` | A template request row. |
| `engine`, `fioneVersion` | `fione` and the Fione version that trained the model. |

### `GET /ping` and `GET /`

An empty `200` response while the server runs. The image's Docker health check uses it. (There
is no `/health` endpoint on Fione Serving; `/api/v1/health` belongs to the Fione server.)

## Model files and trust

A model is `model.joblib` (a joblib pickle of Fione's model classes) plus `manifest.json`
(the image tag, the Fione version, the task, the target and the SHA-256 of each file). Inside
Fione the manifest is also signed with the install's secret key, and Fione only loads models
whose signature verifies.

Fione Serving cannot check that signature (it has no secret). It checks that the image tag
matches and that every file matches its recorded SHA-256, then unpickles the model. **Loading
a pickle runs code**: only serve bundles you downloaded from your own Fione. The same applies
to model imports in Fione, which only administrators can do: importing a file that was not
signed by this install needs the explicit *trust* option, which means "I vouch for this
file"; the model is then shown as of unverified origin.

## Settings of the serving image

| Variable | Default | What it does |
|---|---|---|
| `FIONE_MODEL_DIR` | `/model` | The model directory. |
| `FIONE_SERVING_API_KEY` | unset | The [API key](#api-key) requests must send; unset or empty, none. |
| `FIONE_IMAGE_TAG` | the image's tag | Must equal the model's tag (set at build time). |
| `FIONE_SERVING_MAX_BODY` | `10485760` | The largest request body in bytes. |
| `FIONE_SERVING_MAX_INSTANCES` | `10000` | The most instances per request. |
| `FIONE_SERVING_MAX_REQUESTS` | `16` | How many requests to `/invocations` may run or wait at once; more get 503. |
| `FIONE_SERVING_MAX_CONTRIBUTION_INSTANCES` | `100` | The most instances per request with `"contributions": true`. |
| `FIONE_SERVING_MAX_CONTRIBUTION_REQUESTS` | `2` | How many requests with contributions may run at once; more get 503. |
| `PORT` | `8080` | The port inside the container. |

One prediction runs at a time per container (the libraries use several CPU cores). A request with
contributions computes them in the same turn as its predictions, so plain predictions wait
while it runs.
