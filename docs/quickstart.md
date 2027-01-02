# Quick start

From nothing to a trained model, a prediction file and a running prediction API, with Docker.

## What you need

- Docker with Compose v2 (Docker Desktop, or Docker Engine with the compose plugin).
- About 3 GB of disk space for the images (`fione` and SeaweedFS), 1.3 GB more for Fione Serving,
  plus room for your data.
- `git`, `openssl`, `unzip` and `curl`.
- A recent browser: Chrome or Edge 123+, Firefox 120+ or Safari 17.5+ (older ones get the
  light theme only).

The images `ghcr.io/codelibs/fione:20.0.0` and `ghcr.io/codelibs/fione-serving:20.0.0` are published for
amd64 and arm64 (Apple silicon). To build them from this repository instead, leave out the
`FIONE_IMAGE_TAG` line below and use `--build` in place of `--no-build`; allow about 6 GB of disk
space for that.

## 1. Get Fione and set its secrets

```sh
git clone --branch v20.0.0 https://github.com/codelibs/fione.git
cd fione
printf 'FIONE_S3_ACCESS_KEY=%s\nFIONE_S3_SECRET_KEY=%s\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 32)" > docker/.env
echo 'FIONE_IMAGE_TAG=20.0.0' >> docker/.env
```

`docker/.env` holds the credentials Fione and its storage (SeaweedFS) share. It is ignored by
git; keep it private. `docker/.env.example` lists the other optional values (see
[Configuration](configuration.md)).

## 2. Start it

```sh
docker compose -f docker/compose.yaml --env-file docker/.env up -d --no-build --wait
```

The first start downloads the images. `--wait` returns when both containers are healthy. Fione is
then at <http://127.0.0.1:8080/> (this machine only; see
[Configuration](configuration.md#behind-a-reverse-proxy) to serve others).

## 3. Create the administrator

Fione has no default password. Until an administrator exists, it writes a setup token to its
log at every start:

```sh
docker compose -f docker/compose.yaml --env-file docker/.env logs fione | grep "Setup token"
```

Open <http://127.0.0.1:8080/>. The page **Create the administrator account** asks for the
**Setup token**, an **Administrator username** and a **Password** (8 characters or more,
twice). Press **Create administrator**; you are signed in.

Do this soon after the first start: until an administrator exists, anyone who can read the
log can do it.

## 4. Get a file to try

An Excel workbook (`.xlsx` or `.xlsm`), a Parquet file, a CSV or JSON file works. Of a workbook
the first sheet is read: its first row that holds anything is the header (a title row above it, with text
in the first cell only, is skipped, and so are up to three with an empty row among or under them), empty rows are skipped, a
formula is read as the value saved with it, and a value to the right of the last column name is
refused. `.xls` files and workbooks with a password are refused. A Parquet file keeps its column
types; lists and objects become their JSON text. For both, the upload limit applies to the
unpacked size. A workbook is also refused when a part declares its own DTD (Excel writes none) or
holds far more than a sheet can, such as a row of over 16,384 cells. Any CSV with a header row works, in UTF-8, Shift_JIS, EUC-JP or Windows-1252 (a file that none of
the first three reads, such as one saved by Excel in a Western language), and a quoted cell may hold
line breaks, as a text of several paragraphs does (in a column's name, a two-line header, a line
break becomes a space). A row with fewer fields than the header gets
empty cells at its end, as a spreadsheet reads it (and empty names at the header's end are
dropped); a row with more fields is refused. JSON works too: an array of objects (`[{"a": 1}, ...]`, up
to 200 MB) or JSON Lines (one object per line, a line up to about 200 million characters, the file up to
the upload limit). A file may have up to 100,000 keys, and its table (rows times keys) no more cells than
the upload limit has bytes. Each
top-level key becomes a column, in the order first seen; a list or an object in a value is kept
as its JSON text; a column of numbers and text is text. A single object whose keys are all whole
numbers and whose values are all lists or objects (`{"7": [...], "12": [...]}`, rows keyed by an
id) is refused: it would be one row of as many columns, so write it as JSON Lines or an array of
objects instead. Any of these may be uploaded compressed with gzip (`.csv.gz`, `.jsonl.gz`); the
upload limit then also applies to the unpacked file.

A ZIP of documents works too, and gives one row per document with three columns: `path` (where the
file is in the archive), `folder` (its top folder, empty for a file at the root) and `text`. Plain
text and Markdown (`.txt`, `.md`, `.markdown`, in the encodings of a CSV), PDF (the text layer
only, no OCR) and Word (`.docx`, the body) are read. Other files, images and archives inside the
ZIP among them, and files that cannot be read (damaged, encrypted, without text such as a scanned
PDF, or too large) are left out: the upload says how many for each reason, and a ZIP with nothing
to read is refused. To learn which folder a document belongs to, sort the documents into one folder
per answer and compress them (or the folder that holds them: a folder that holds every file is not
part of the paths), and choose `folder` as the column to predict. `path` starts with the answer,
so it is left unchecked then; with the REST API or the SDK, put it in `ignored_columns`. A file at
the root has no `folder`, and training needs one on every row: the training screen says how to set
those rows aside and predict them.

A ZIP of images (`.jpg`, `.jpeg`, `.png`, with no document beside them) gives one row per image:
`path`, `folder` and 384 numbers (`image_000` to `image_383`) that a pretrained network reads from
the picture. To teach image classes, put each class in a folder of its own and predict `folder`.
The images are read by a job: the screen shows its progress and goes on to the dataset when it
ends, the REST API answers `202` with a `job_id` (the finished job's result has `dataset_id`) and
the SDK's `upload` waits for it. Predict on a second ZIP of images; Fione Serving takes the
`image_` columns, not pictures.

To try with the classic iris flowers, export the copy that
ships with scikit-learn from the running container:

```sh
docker compose -f docker/compose.yaml --env-file docker/.env exec -T fione python -c "from sklearn.datasets import load_iris; d = load_iris(as_frame=True); f = d.frame; f['species'] = d.target_names[f.pop('target')]; f.to_csv('/dev/stdout', index=False)" > iris.csv
```

This writes `iris.csv`: 150 rows, four measurements and the `species` column.

No file at hand? Under **Try with sample data** on **Projects**, two buttons each create a project
with made-up data: one predicts yes or no (will a member leave?), one a number (the drinks a
shop sells in a day). Each project holds 400 rows of training data and 20 rows to predict, with
column names in the language of the screen. In the project press **Continue to data analysis**
and go on from item 3 of *Train a model* below; in *Make predictions*, choose the dataset of rows
to predict and press **Use this dataset**.

## 5. Train a model (EasyML)

1. On **Projects**, type a name under **New project** (for example `Iris`) and press
   **Create project**. Open the project.
2. Press **Upload training data**, choose `iris.csv` and press **Upload and analyze**.
3. **Data analysis** shows each column. Fione suggests the column to predict
   (**What do you want to predict?**: `species`), the **Prediction type** (classification) and
   which columns to learn from. Columns that are a copy of the answer, or whose value decides
   it, and columns that only identify rows are unchecked, with the reason. A column that only
   predicts the answer suspiciously well stays checked, with a warning: check that its value is
   known when you make predictions. With [the assistant](assistant.md) on, it also comments on
   the data in plain words above and may propose a training you can start with one button.
4. Under **Maximum run time** choose **1 min**, then press **Run**.
5. The progress page shows what is being tried. When training ends, the
   **Prediction summary** opens: the best model, a rating from 1 to 5 stars, what the score
   means in plain words (and a short comment from the assistant when it is on).

**Try other values.** **Change one row's values and see the prediction** on the summary opens a
form that starts with a row of the training data (**Start from row** picks another). Change some
values and press **Predict**: the page shows the prediction of the row as it is beside the one of
your values, with the class probabilities. An empty field is a gap. It tells what the model does
with those values, not what changing them in the world would cause.

**Search inputs.** **Search inputs** on a model's page (**Open advanced details** on the summary
leads there) looks for the inputs that make the prediction as high or as low as possible, or close
to a value; for a classification, the probability of the class you pick (of two classes, the second,
the positive one, is picked first). For each column choose **Keep**, **Vary in a range** (a number
column, with **Whole numbers** for integers, ticked at first for a column of whole numbers in the
training data), **Vary among choices** (one per line) or **Fix to a value** (empty is a gap). At
least one column is varied, at most 50, with at most 100 choices each. A kept column holds the value
of the training row given in **Start from row (optional)**, else a typical value of the training
rows (the most frequent category, else the median). The page tries up to 200 rows within 10 seconds
and shows up to 5 distinct inputs, the best first, with warnings for values outside the training
rows. One search runs at a time. It tells what the model predicts for those values, not what setting
them would cause. The page takes models of up to 200 columns.

**See the model as rules.** **See roughly how the model decides** on the summary shows a small
tree of at most three questions, fitted to what the model predicts for up to 2,000 rows of its
training data. It says how often the tree agrees with the model (for a number, how much of the
difference between predictions it explains), measured on rows the tree was not made from. Dates and
columns of over 20 different values that are not numbers are left out and named.

## 6. Make predictions

On the summary, press **Make predictions**, choose a CSV with the same input columns (the
column to predict is not needed; `iris.csv` works) and press **Upload**, or choose a dataset of
the project that has every input column (one a module made, say) and press **Use this dataset**. Then choose the
columns to keep next to the prediction and press **Predict**. The result page shows the first rows and offers the file,
`predict_<name>.csv`, with a `predict` column (the predicted class) and one `p_<class>`
probability column per class. With **Explain each prediction** ticked, the file also has each
input's contribution to every row (`contrib_<column>`) and names the three inputs that moved the
row most (`reason_1` to `reason_3`, each with `reason_<i>_effect`). The result page warns when a number column of the rows to predict
lies outside the range of the training rows (below their least or above their greatest value) on
5% of the rows or more: there the model extrapolates, which its validation could not test. It
names each such column, the share of rows and the training range; the time column of a time split,
whose later rows lie beyond by design, is not checked. It also warns when a text column holds, on
5% of the rows or more, values that the training rows never held (checked in columns whose values
repeat, not in names or free text).

When the data to predict holds the column to predict too, the prediction is also scored: the
result page shows each metric on these rows next to the one of the cross-validation (in the API,
`scores` of the job's result: the rows compared, the rows left out for having no usable value, and
the metrics). Use rows the model did not learn from; scores on training rows are far too good. No scores are
given for a dataset the model was trained on, extra training data included; the result page says
so, and the job's result has `scores_withheld`.
A model trained with a weight column weights the scores by that column when the data holds it
with a number of 0 or more on every row.
Where the cross-validation measured a metric in another way (weighted rows and data without the
weight column, or a rating given by cut points), its value is not shown next to it
(`not_comparable` in `scores`).

## 7. Serve the model

The summary's card *Serve it from your own system* offers **Download the serving bundle** and
shows a `docker run` command. Download the serving image once (its tag must be Fione's, which
the model records):

```sh
docker pull ghcr.io/codelibs/fione-serving:20.0.0
```

If you built Fione yourself, build the serving image too: see
[Fione Serving](serving.md#get-the-image).

Then, in the directory where you downloaded the bundle:

```sh
unzip fione-serving-*.zip
docker run --rm -p 8081:8080 -e FIONE_SERVING_API_KEY -v "$PWD/model:/model:ro" ghcr.io/codelibs/fione-serving:20.0.0
```

In another terminal:

```sh
curl -s -X POST localhost:8081/invocations -H "Authorization: Bearer $FIONE_SERVING_API_KEY" -H 'Content-Type: application/json' -d '{"instances":[{"sepal length (cm)":5.1,"sepal width (cm)":3.5,"petal length (cm)":1.4,"petal width (cm)":0.2}]}'
```

```json
{"predictions":[{"label":"setosa","index":0,"class_probabilities":[0.9934803442259019,0.003455065889847104,0.0030645898842508773]}]}
```

Press Ctrl+C to stop it. The prediction API asks for no key unless you `export FIONE_SERVING_API_KEY`
before the `docker run` (see [API key](serving.md#api-key)), and `-p 8081:8080` opens it on every
network interface of this machine; to keep it on this machine only, use
`-p 127.0.0.1:8081:8080`. See [Fione Serving](serving.md) for the API.

**Keep a report.** **Download a report** at the foot of the summary saves one HTML file about the
model: the columns of the training data and how each was used, the metrics and how they were
measured, the training settings, the leaderboard, the importance of the inputs and the warnings of
the training. It opens in a browser without the server.

## Beyond the wizard

Choose **View: Detailed** in the account menu (your name, top right) for the AutoML screens: every
column's statistics and charts, the full training settings (which start with the run time
recommended for the size of the data and show the same warnings and tips as **Data analysis**),
the job list, the models with their leaderboard, variable importance and score history, a
side-by-side comparison of two models' scores, settings and input columns, model export and
import, and project sharing. On a model's page you can give it a name such as `production`
that programs predict with (and later go back to the model that had it), rename it, describe it
and train it again on new data with the same settings. Administrators also
manage users, Python modules and the
system status from that menu.

Data that is in PostgreSQL, MySQL or MariaDB needs no file: once an administrator has
[added the connection](configuration.md#importing-from-a-database) on the **Database
connections** page (or the server's configuration has it), **Import from a database** on the
**Datasets** page makes a dataset from the result of a query.

To drive Fione from Python, use `fione-sdk` (see [sdk/README.md](../sdk/README.md)). To use it
from AI tools such as Claude Code or Codex, create an API token on the **Account** page and give
it to the tool with the `/mcp` address (see [MCP](mcp.md)). To ask questions about your
data and models in plain language in the browser, set up [the assistant](assistant.md) (it needs
a language model: Ollama or Claude).

## Choosing the score

A training run also says when its validated score is suspicious: an R-squared of 0.999 or more
(or an AUC of 0.9995 or more for two classes) usually means a column gives the answer away and
will not be known when the model is used, and an R-squared of 0.02 or less (or an AUC of 0.55 or
less) means the model is hardly better than the average. For more than two classes the run says the same when the validated log loss is hardly better than that of predicting every class at its share of the rows (a gain of 2% or less). When the ranking metric is `mae`,
`medae` or `pinball`, the run says so as well when its validated error is less than 1% better
than predicting the median (or the quantile) of the training rows every time, since an
R-squared does not show that for a heavy-tailed target.

"Ranking metric" orders the leaderboard; "Stopping metric" decides whether a try improved
(`sort_metric` and `stopping_metric` in the API; *Automatic* is log loss for classification and
RMSE for regression). The models are trained on log loss or squared error, and so are the
weights of the final blend, except that for a regression ranking metric of `mae`, `medae`,
`smape`, `rmsle`, `poisson` or a relative error the blend picks its weights by that metric,
in the target's own units, so that the ensemble is never worse on it than its best model. The
ranking metric ranks the models and is reported; whether the search still improves is judged by
the stopping metric. Every metric that fits the data is listed on the model's Metrics tab, in the
target's own units.
For two classes the tab also has **Decision threshold and profit**: enter what one row of each
outcome is worth (a loss is negative) to see the most profitable threshold on `p_<class>`, or
enter a threshold to see its correct, false, missed and rejected rows. The counts come from the
cross-validation predictions at the points of the stored ROC curve. It does not change what the
model predicts: to act at a threshold, compare `p_<class>` with it.
A relative error (`mape`, `rmspe`) goes further: each row then counts by its share of
that error (weight 1 / |y| or 1 / y², capped at the 99th percentile; with `target_transform`
`log1p`, the weight allows for the log), in the training and in the blend, so the models fit the
small targets as closely as the large ones.

For a table with columns of 3 to 100 different whole numbers (a code, a month, a count), the
search also tries LightGBM_Levels: LightGBM that reads each of those columns as a category too,
beside its number, so that its trees can single out values in any order. It takes half of
LightGBM's share of the search time, and the blend gives it weight only where it helps. A table
with more than 100 such columns does not get it, nor does a quantile model.

With a regression ranking metric of `mae`, `medae` or `smape` (and no quantile), the search also tries
LightGBM_L1, XGBoost_L1 and CatBoost_L1, the boosting models trained to predict the median
instead of the mean, which suits a target with large outliers. They run after the other
models, in the search time left for them, and the blend gives them weight only where they
improve it on the ranking metric.

With a regression target of 0 or more that is exactly 0 in at least 30 % of the rows (claim
amounts, spend, usage), ranked by anything but `mae`, `medae` or `smape`, the search also tries
LightGBM_Tweedie, XGBoost_Tweedie and CatBoost_Tweedie: the boosting models with a Tweedie
objective, which suits many zeros and a long tail above them. Their predictions are never
negative. They are not tried with a quantile, an event column, a base column,
`monotone_constraints` or `target_transform` `log1p`. Their contributions are shared out in the target's own units in
proportion to their log-scale values, an approximation, and still add up to the prediction.

- Classification: log loss, AUC, accuracy, average precision (`aucpr`), Gini, lift of the top 10%
  (`lift_top_group`), balanced accuracy, error rate (`misclassification`), mean error per class
  (`mean_per_class_error`), F1, macro F1 (`macro_f1`), precision, recall, MCC, kappa, quadratic weighted kappa (`qwk`),
  Brier score, balanced log loss (`balanced_logloss`), top-3 accuracy (`top3_accuracy`) and MAP@3
  (`map3`).
- Regression: RMSE, MAE, R², MSE, RMSLE, MAPE, RMSPE, SMAPE, median absolute error (`medae`), explained
  variance, correlation (`pearson`), rank correlation (`spearman`), normalized Gini
  (`normalized_gini`), Poisson deviance (`poisson`), quadratic weighted kappa of the rounded
  predictions (`rounded_qwk`), for a quantile (see below), the pinball loss (`pinball`) and, for a
  time that may be cut short (see below), the concordance (`concordance`).

`balanced_logloss` is the log loss of a task whose classes count alike, however rare one is: each
class's mean log loss, averaged. It is measured on the probabilities shifted so that every class
is as common as the others, and a model ranked by it delivers those probabilities (and the label
that is the largest of them), so the score on its page is the score of what it predicts.

When you name no metric, EasyML and the training proposal (`propose_training_config` over
[MCP](mcp.md), and the assistant's card) rank by average precision (`aucpr`)
for two classes with a rare one (under 10% of the rows), and the engine's *Automatic* is log loss
or RMSE otherwise. Name the score your goal uses (a metric the task fixes, say) in the training
settings, in the API, or to an MCP client or the assistant, which set it in the training proposal.

Metrics that count right answers (accuracy, F1, kappa, ...) use the predicted class described
below; with more than two classes precision, recall and F1 are the mean over the classes, and with
two classes they describe the class listed last. The ranking measures (AUC, average precision,
Gini, lift) are reported for two classes only; with three to twenty classes the summary of `train_and_predict` (see [MCP](mcp.md)) gives the AUC of each class against the others. Kappa and `qwk` take the classes in their sorted
order, so `qwk` suits ratings. RMSLE, Poisson deviance and normalized Gini need target values of
0 or more, MAPE and RMSPE need values other than 0, `rounded_qwk` needs whole numbers, and top-3 accuracy
needs more than three classes and MAP@3 three or more; training stops with an error when the target does not fit.

With `rounded_qwk` on whole-number ratings (three to fifty different ones), the cut points that
turn a prediction into a rating are fitted to the order of the ratings, on the final blend's
out-of-fold predictions, instead of rounding at the middles between whole numbers: a model that
predicts the middle ratings too often gets its rare high ratings back. The reported value counts
the ratings at those cut points (it is a little optimistic, as the cut points were fitted on the
same predictions), and `predict` returns the rating they give, not the fraction. The cut points
are part of the model: do not apply them again to its predictions. `keep_cv_predictions` keeps the
blend's fractions, before the cut points.

With `mae` as the ranking metric on a target of whole numbers (a count, a number of days), the
absolute error is lowest at a whole number. So when rounding the final blend's out-of-fold
predictions to the nearest whole number lowers their error, `predict` returns whole numbers, and a
notice of the training says so. The scores of the model are those of the rounded predictions; the
explanation of a row shows the prediction before rounding. A quantile model and one that learns the
difference from a column are not rounded.

## Calibrated probabilities

A model's probabilities can be more, or less, certain than the data supports. After the search,
a classification tries one temperature on the ensemble's validation predictions: above 1 it pulls
every probability towards equal, below 1 towards certainty. It is kept only where it lowers the
log loss by at least 1 % on rows it was not fitted on (each fold at the temperature of the other
folds), with at least 200 validation rows, and a notice gives its value. It is not tried with a
`time_column` or with `decision: "balanced"`. The most probable class of a row does not change
(with `balanced_logloss`, whose probabilities are shifted to equal class priors afterwards, it
can). The scores, the diagnostics, the thresholds below, batch prediction, Fione Serving and the
explanation use the calibrated probabilities, and the rows of the single models on the leaderboard
are scored at the same temperature. It is chosen on the same validation predictions the scores
are reported on, so they are very slightly optimistic. Set `calibrate_probabilities` to `false`
(in the training form or the API) to have the probabilities as the models give them.

## Choosing the predicted class

A classification model predicts the class with the largest probability. When one class is much
rarer than the others and the score treats every class alike (balanced accuracy, macro recall,
macro F1), set "Choosing the predicted class" to *Adjust for class sizes* (`decision: "balanced"`
in the API). The predicted label is then the class whose probability is largest relative to its share of
the training data, so rare classes are predicted more often. The probabilities do not change;
the accuracy and the confusion matrix of the training result, batch prediction, Fione Serving
and the explanation follow the same rule. It cannot be combined with "Balance the classes",
which corrects the same imbalance while learning, and it is ignored for regression. When the
score is a log loss averaged over the classes instead, rank by `balanced_logloss`: it changes the
probabilities themselves. When it is MCC or F1 of two classes, rank by that metric with *Fit to the
ranking metric* (below): with a rare class, the most likely class is nearly always the common one,
and a threshold fitted to the score predicts the rare one where it pays. The training proposal
names all three when a class is rare. A proposal asked for `sort_metric` `balanced_accuracy` or
`mean_per_class_error` over three or more classes sets `decision` `balanced` itself, unless a
decision is given, and then does not name them.

For two classes scored by a metric that counts right answers, *Fit to the ranking metric*
(`decision: "tuned"`) picks the probability threshold that gives that metric its best value on the
validation predictions, instead of 0.5; the ranking metric must be one of accuracy, error rate,
balanced accuracy, mean error per class, F1, macro F1, MCC, kappa or `qwk` (precision and recall
alone would be best served by predicting almost nothing or almost everything). For two classes F1 is that of the
class listed last, which for a common class rewards predicting it for almost every row; macro F1
averages the F1 of both classes (for more classes F1 is already that average). The threshold is stored with
the model and used by predictions, Fione Serving and the explanation; the probabilities do not
change, and the leaderboard scores each row at its own best threshold. The threshold is chosen on
the same validation predictions the scores are reported on, so those scores are somewhat
optimistic, most with few rows or few cases of the rare class. The stopping metric, and the
ensemble's progress scores while training, are evaluated at 0.5.

When a miss and a false alarm cost different amounts (a fraud let through, a customer asked to
confirm a payment that was fine), `decision: "cost"` (two classes, in the API and in the
assistant's proposal) takes `cost_miss`, the cost of a row of the class listed last (the largest
label in sorted order; the proposal and the notice name it) that is given the other class, and
`cost_false_alarm`, the cost of the opposite. Both are numbers above 0 and up to 1e12 in the same
unit, and are refused without this decision. It picks the probability threshold with the lowest total cost on
the validation predictions instead of 0.5, and a notice gives the cost per row at that threshold
and at the most probable class. A cost is one number for every row: a cost that differs by row,
such as the amount of each payment, is not used. Unlike `tuned`, it works with any `sort_metric`
(log loss or AUC too): the metric ranks the models and does not depend on the threshold, which
only decides the predicted label. The threshold is stored with the model and used like the one
above, and the probabilities do not change. It is chosen on the same validation predictions the
cost is reported on, so that cost is somewhat optimistic, most with few rows of the rare class.
For regression the decision is ignored.

For ordered classes (a rating of 0 to 4, an adoption speed) scored by `qwk`, the class with the
largest probability is a poor answer: it is far from the truth more often than the middle one.
With `decision: "tuned"` and `sort_metric: "qwk"`, for up to 50 classes in the order of their
labels, Fione takes each row's expected class number (the probabilities times the class numbers)
and fits cut points on it, on the validation predictions, that give the best `qwk`; a row is the
class its expected number falls in. The cut points are stored with the model and used like the
threshold above; without `tuned`, a `qwk` run says in a notice that it would score better with
them.

A training proposal asked for `sort_metric` `qwk` over three or more classes that are numbers sets
`decision` `tuned` itself, unless a decision is given; text labels are left at `argmax`, as the
alphabetical order of their names need not be their order.

The analysis page and the training proposal suggest `qwk` with `tuned` when the classes are three to ten
whole numbers in a row starting at 0 or 1 (a rating of 1 to 5). A regression
ranked by `rounded_qwk` is the alternative: it needs no decision, and its cut points are fitted on
the blend. The suggestion is a hint, since codes and counts of the same shape (digits 0 to 9, a
number of children) are not ordered ratings.

With the prediction type left to Fione, a target of text or of at most 20 whole numbers is a
classification and any other number a regression. When the target is whole numbers that are every
value from 0 or 1 up to a number between 50 and 1,000, each on 100 rows or more (class numbers, a
category code), the training proposal still reads it as a regression and warns that the values
may be classes; setting the prediction type to classification trains on them as classes.

## Text columns

A column of running text (the median value has five words or more, or three or more in values that are mostly different, such as the title of a product, or that take a thousand different values or more, such as a search query; so is a column of notations without spaces, such as molecules written as SMILES or DNA sequences, whose values are mostly different, 15 characters or longer and of varying length, or of one length when they are an aligned sequence: 100 characters or longer, written in at most 30 different characters, nearly all letters, which an id or a hash of one length is not) is read in two ways. Its
topics are derived features (see below). A model family called TextLinear also reads its words:
a logistic (or ridge) regression on the TF-IDF weights of words and word pairs, with the other
columns beside them, learned again on each training fold. Each punctuation mark or symbol counts as a word of its own, and so does a one-letter word, since how a text is punctuated can tell its author or its mood. Japanese and Chinese, written without spaces, are read by their characters: each kana or kanji is a word, so the word pairs are pairs of characters. It joins the search and the ensemble
only for data with such a column, and its predictions are mixed with the other families' by the
same cross-validation scores. TextLinear fits all its rows in one unit that cannot be cut short, and a fit of many classes takes longer (about 3 s plus 2.4 s per class for 40,000 texts of 150 characters), so the recommended run time for data with text grows with the amount of text (about 28 microseconds per character of the text columns for two classes or a number, which takes the first trial's share of the run and a slower machine into account) and with the number of classes: a short run leaves TextLinear without a model, and the run says so.

Three variants of it are *late candidates*: TextLinearWide (up to 100,000 words and word pairs
per column), TextLinearChar (the words and also the character n-grams of 2 to 5 letters; it is
left out when the text is very large or has no spaces, unless it is such a notation) and TextLinearPlain (without the derived features; it is
tried only when derived features were added). They run after all the other families, in the
search time that is left: 15% of the search time is kept for the late candidates (taken from
the other families, not from TextLinear), and what the other families leave unused is added. Each takes a share of that time, and one that cannot finish
a first trial in its share is skipped. A late candidate stays in the model
only when its cross-validation scores improve the ensemble; otherwise it gets weight 0 and is
dropped. The three variants are not run for data without a text column. LinearBoost, small
trees boosted from a linear model, is a late candidate of every table: it runs after them and
takes the time they leave. LinearOpen, the same on numbers that are not clipped, follows it for
a regression on a table where a number has outliers. LinearValues, small trees boosted from a
linear model that also has a 0/1 column for every value of the categorical columns and of the
numbers whose values repeat, runs on tables with a number that has 3 to 20,000 values and on
average 20 rows or more for each (not counting a column of up to 30 whole numbers or one read as
a code, which are read value by value already, nor a date written as a number, the time column
or a column that moves with it): it helps where the target follows the exact value of such a
number. LinearSpline, a linear model with a piecewise
linear curve for each number that has many values, runs on the tables that have such numbers.

### Language-model vectors of text

Where words say what a text is about, the hidden states of a pretrained language model also carry how it is written (who wrote it, in which style). With `embedding_backend` set (a training setting of the engine, with `embedding_model`, a label for the model, a plain name of letters, digits, `.`, `_` and `-`, `embedding_layer`, the fraction of the model's depth, 0.667 by default, and `embedding_max_length`, the longest text read, in tokens), a family called TextEmbedding joins the search, with the share of the search time TextLinear has: a logistic (or ridge) regression on the standardised vectors of the prose columns, each vector the mean over a text's tokens of one hidden layer. It stays in the model only when its cross-validation scores improve the ensemble; otherwise it gets weight 0.

Models read texts differently, and the ensemble gains from more than one. `embedding_extra` lists up to three more models (`[{"model": "label", "layer": 0.667}, ...]`, the layer defaulting to `embedding_layer`): each gets a family of its own, TextEmbedding2 to TextEmbedding4, with a smaller share of the search time, and the ensemble blends their predictions with the others'. Each model's vectors are made and cached once.

Fione's core does not load a model. A *backend* turns texts into vectors, and every vector is kept in a cache keyed by the backend, the model, the layer, the length and the text, so a text is embedded once, however many trials and folds read it. Two environment variables say where things are: `FIONE_EMBEDDING_CACHE_DIR` is the cache (unset, the vectors stay in memory for the process), and `FIONE_EMBEDDING_MODEL_DIR` is the model's directory for the `torch_lm` backend (with several models, a directory that holds one subdirectory per model, named by the model's label), which reads a Hugging Face model (its weights in safetensors files) with torch and transformers (where there is a GPU, in a notebook or on a server). With several GPUs, a model that fits on each is copied to every one and they embed at once; a larger model is spread over them. `fione.engine.embedding.extract` fills the cache there; a fit elsewhere reads it. Texts the cache lacks are embedded by the backend, at the start of the fit and at prediction; where the backend cannot run (no torch, no model), training stops at the start and a prediction for texts that are not in the cache fails, saying so. A trained model holds the fingerprint of what it read and no path.

## Running a module

A module takes a dataset and makes a new one: preparing data (slicing, sorting, joining, adding
columns) or grouping rows. A person who can edit the project presses **Run a module** on a
dataset's page and chooses one, or presses **Run** on the **Python modules** page (in the account
menu in the Detailed view, and always for administrators) and then chooses the dataset. The form has one field for each of the module's parameters,
named as in the sections below and in the API. It offers the dataset's columns where a parameter
names columns, the project's datasets for a second dataset, and the trained models for a module
that applies one. A list takes one value per line, and a field left empty takes the module's
default. Running it starts a job; when the job is done, **See the result** opens the new dataset's
rows. If the job fails, **Back to the module settings** shows the form as it was filled in, with
the job's message.

A module an administrator uploaded has the same form, built from its `params`. To have the form
offer columns for a text or list parameter, give the parameter `"column_of": "dataset"`, or
`"other_dataset"` for the columns of the dataset that `other_dataset_id` names.

## Joining datasets

When a project holds two or more training datasets (upload another table as training data), the
project's dashboard and its **Datasets** page show **Join datasets**. Choose the column to predict and press
**Propose a join**: Fione looks for the columns that link the datasets, by their names and
values, and proposes the first join. No language model is used. The base is the dataset that
has the column to predict (a training dataset before a test dataset that has it too, empty on the
rows to predict, say, or a dataset made from that test data while its upload is still in the
project), and the dataset to add is the one its best link joins to; when the
dataset to add has several rows per key, they are summarized to one row per key (the number of
rows, and the mean, minimum, maximum and sum of each number, named like `Sales_sum`; such a
whole number stays a number even when it differs on every row; and of a text column, the number
of different values and the rows with each value, named like `kind_refund`: of every value when
it has at most 500, else of the 500 found with the most keys, of those found with at least two,
the rest uncounted. A whole number named like an id, such as `product_id`, is summarized as a text
column is, not as a number; a text column with one value for at least 99% of the keys that have one, such as
the city of a customer listed twice, also gives that value under its own name). The proposal
shows the key,
whether the rows are summarized, the columns added and what to check (a key that repeats, few
matching keys, a result over the limit). Anyone who can read the project sees it; a person who
can edit the project presses **Create the joined dataset**, which starts a Join job and opens
it. Where the rows are summarized and both datasets have a date or number column, the proposal
also offers **Only records from before each row's time (optional)**: choose the time column of each dataset,
and, if you want, how far back to look (see below). Fione does not choose these columns for you.
Fione checks the proposal again before the job starts. The result is a new dataset, and the
base dataset stays as it is. Press **Propose a join** again to join the next table: the proposal
starts from the joined dataset and does not add a dataset joined into it again, and says when
every link is joined. A table joined only into the test data is still offered for the training
data. A dataset made from another by a module with the same rows and all of its
columns (a column added with **Calc**, say) is joined in place of it, so what you added comes
along, and the one it replaces does not count among the datasets the search reads; when the fuller
dataset links to nothing a join can follow, the one it was made from is joined. Join only what is
known when the model predicts.

When the other table holds dated records (orders, visits, readings), a plain summary also counts
what happened after the moment each row is predicted, which the model will not know. Choose the
time columns on the proposal, or give the module `time` (the column of the base dataset that says when each row is predicted) and
`other_time` (the column of the other dataset that dates its records), with `summarize`: each row
is then summarized from the records of its key that are **earlier** than its own `time` (one at
the same time is left out), and with `span`, not more than that far back (days between dates,
else the columns' own units). Both columns hold dates, or both numbers. A row with no earlier
record gets empty values, and the job says how many; a row with no `time` gets them too. The
records are summarized in the order of their time, so `last` is the latest one. The rows to
predict need their own `time` column, joined the same way.

The search reads the 8 oldest datasets of the project, whose columns the list offers (for the
proposal, the training datasets with the column to predict first, the newest first, the test and
prediction datasets that have it too last, and none already joined into the training data, so the
last joined dataset and the tables left to join are read however many the project holds), and
stops after 30 seconds; two searches run at once on the server, and another is asked to wait;
[Several tables](assistant.md#several-tables) says how the links are found. To join two
datasets of your choice, or to set the summary's statistics, run the **Join datasets by key
columns** module. A join job tells how many rows found no row with their key in the other dataset
and names their most frequent keys, the first five with their rows; with several key columns, it
names the values of each that the other dataset does not have at all (a country name spelt
differently, counted over all its years). A key written another way in the two tables can so be
found and fixed.

A table of several rows for each thing to predict (the radar readings of each rain gauge
hour, the events of each incident) becomes one row per thing with **Summarize rows by key**
(`group`): name the `key` column (or `keys`, several that identify a thing together). The
columns named in `keep`, such as the column to predict when it repeats on the rows of a key,
keep their value under their own name (the first that is not empty; the job says when a kept
column holds more than one value within a key). Every other column gets the summary that a
summarizing join adds: the number of rows, and the mean, minimum, maximum and sum of each
number (named like `level_mean`) and the number of different values of a text column. Name `stats`
to take others, from `mean`, `min`, `max`, `sum`, `std`, `last` and `counts` (the rows with
each value of a text column of at most 500 values), and `columns` to summarize only those. Rows
with an empty key are left out, and the job says how many. Summarize the rows to predict the
same way, without the column to predict in `keep`: the columns follow from these settings and
the columns' names and types, so both get the same columns, except with `counts`, whose columns follow the
values each side holds.

To stack files of one table whose column names changed from one file to the next (a yearly
release, say), give the columns one name with **Rename columns** (`rename`: the `columns` and
their new `names`, in the same order) and then stack the rows with **Concatenate datasets**
(`concat`, `axis` 0). Concatenate keeps a column that only one file has, empty in the other's
rows, and its job names such columns.

## Data with one column per time

Sales kept as one column per day (`d_1`, `d_2`, ...) have a column for every time and no column
for the time itself. The built-in **Unpivot columns into rows** module (`unpivot`) turns them into
rows: name the columns to keep as they are (`keep`, such as the item and the shop), and every
other column (or only those named in `columns`, when it is not all of them) becomes one row per
original row, with the column's name in the new column that `name` names (`variable` by default) and its
value in the one that `value` names (`value` by default). Add the time of each day with **Join datasets by key columns**
before using **Add values from earlier times**.

## Values from earlier times

For data over time, the value of a column at an earlier time is often the best feature (last
month's sales of the same shop and item). The built-in **Add values from earlier times**
module (`lag`) adds them: name the `time` column (whole numbers such as a month number, or dates,
where a step is a day; text must be written year-month-day, such as `2015-07-01`; for times that
are not whole numbers, such as readings every 0.0001, or dates a week apart, set `step` to the gap
between neighbouring times, 0.0001 or 7, and every time must be a whole number of steps from the
others), the columns to
read (`columns`), the group each row belongs to (`by`, such as a shop and an item) and
the steps back (`lags`, such as `1,2,3,12`). `sales_lag3` is the value of `sales` three steps of
the time before, so a time with no row gives an empty value, never the row before. The rows of
a group at one time are reduced to their mean (or sum, with `how`) first, so a coarser `by`
gives, for example, the mean of an item over all its shops one month earlier. A lag that comes out empty on nearly every row is reported (months written as dates are not
a step of one apart). No row reads its
own time or a later one, but the module does not know which rows are to be predicted: to give
the rows to predict their lags, put them in the same dataset (with the target empty) before
adding the lags. Training refuses a target with missing values (its message, like the proposal's
warning, names the condition for each part below), so take the rows to learn from
with **Slice rows** (such as `month < 34`, or `sales is not empty` for the rows where `sales`
has a value; `is empty` selects the others) before training, and the rows to predict with
another slice for the prediction. A value with spaces, `&` or `|` is written in quotes
(`country == "Trinidad & Tobago"`; quotes are optional otherwise), and the job notes a text value
that no row of the column holds, for which `==` matches no row and `!=` every row. A date
column is compared with a date written year-month-day
(`ordered >= 2015-07-01`, or `ordered < 2015-07-01 08:30` with a time of day; without one it is
midnight, in the time zone of the column if it has one). A lag cannot reach beyond the end of the history, so rows to predict
that lie further ahead than the lag have it empty: a prediction run reports the columns that
the model learned from filled in and the rows to predict mostly lack, and a model that leans on
them is not to be trusted.

A table of things followed over time (a column of at least 20 values, each on 5 rows or more,
seen once at each time of a date column or of the `time_column`) whose target follows its own
value at the previous time (correlation 0.7 or more once the mean of each thing and of each time
are taken off) while no numeric column tells the target at least 0.8 of that well gets a notice:
the model sees each row alone, and the module above adds what the same thing did earlier. A thing
named by several columns together (a shop and an item), a time that is not a date or the
`time_column`, a table of over 200 columns, a classification, a quantile and a survival fit get
none.

A regression over a date column or the `time_column` also gets a notice when some values of a
column (a store, a product; a column of at most 1,000 values) have a target of 0 on every row of
at least 14 of their times in a row (14 days or more for dates), with other targets before and
after the stretch, while zero
is otherwise unusual for them (at most a fifth of their times outside such stretches, and the
stretches on at most half of their times, so a weekly closing day does not hide a closure):
periods when they were
closed or not recorded. Zeros at the start or the end of a value's history (opened later, closed
for good) are not told, and a stretch whose rows were all told under a column with more values
is not told again (a store, not its city). The notice names the two columns with the most rows in such
stretches, and the longest stretches with their dates; a table of over 200 columns, a
classification, a quantile and a survival fit get none. A model learns those zeros as part of the values and
the dates (a day of the year, a lag of a year) and can predict them again, at the same time of a
later year too; if they will not come back, leave those rows out of the training data with
**Slice rows**, one per stretch (`shop != 7 | date < 2021-03-01 | date > 2021-04-15` keeps every
row but those of shop 7 in that stretch).

## Forecasting several periods ahead

To forecast a number for several periods at once (the sales of every shop over the next 12
months, say), use the built-in **Rows to forecast several periods ahead** module
(`forecast_rows`). It reads a table with one row per date of each series: name the column of
dates (`time`, a date column or text such as `2015-07-01`), the number to forecast (`target`),
the columns that identify a series (`by`, such as the shop; none for a single series) and the
number of periods to forecast (`horizon`). Name in `known` the columns whose value for a date is
settled before that date, such as a price, a planned promotion or a holiday: each row then holds
the value at the date forecast, not at the date it is forecast from. An attribute of a series that
never changes (the region of a shop) can be named in `by` with the series columns, and is then on
every row. Other columns are left out.

1. Run it with `mode` `train`. Each row of the result is what was known of a series at one date,
   a number of periods ahead (`steps_ahead`), the date so reached (under the name of the date
   column) and the value of that date (under the name of the target). What was known is the
   latest values (`sales_last1` to `sales_last7`; `lags` sets how many) and their mean. With a
   cycle (`season`: 7 periods for daily dates, 52 for weekly, 12 for monthly, 6 for two-monthly,
   4 for quarterly) it also holds the mean of the last cycle and the latest value a whole number of
   cycles before the date (`sales_season12` for monthly dates).
2. Train a model on that dataset: choose **View: Detailed** in the account menu, open the
   dataset, press **Train a model on this dataset**, choose the target as the column to predict
   and the date column in **Order of the rows in time** (`time_column`). Do not leave that out:
   the value of one date is in several rows, so shuffled validation parts score far too well.
   Keep every input: the season column can repeat the value to forecast, but it holds only
   earlier values, and the screen leaves it checked.
3. Run the module on the same history again, with `mode` `forecast` and every other setting as
   before. The result has one row for each period to forecast of each series, without the target.
   With `known` columns, first add to the history one row for each period to forecast of each
   series, with those values and an empty target; a period without such a row is forecast with the
   values empty, and the job says how many.
4. Press **Make predictions** on the model, choose that dataset (**Use this dataset**), keep the
   series and date columns, and press **Predict**.

The dates must be evenly spaced, the same way in every series: daily, weekly, monthly by
calendar month (on one day of the month, or at month ends), or another fixed number of days or
months. The smallest step between two dates is the period ([Known
limitations](known-limitations.md#forecasting-several-periods-ahead) says which series are
refused). A period with no row, or with an empty target, stays empty: the values read from it are
empty, no row learns it, and it is not skipped over. Each series is forecast from its own last
value, so rows at the end with an empty target are among the periods forecast. To see how good
the forecast is, leave the latest periods out of the history, forecast them and compare.

## Statistics of nearby values

For a signal or a sensor, the rows next to a row often say more than the row: a level that
the readings around it stay near, how much they spread. The built-in **Add statistics of nearby
values** module (`rolling`) adds them: name the `order` column (numbers, or dates such as
`2015-07-01`; text must be a date written year-month-day), the columns to read (`columns`),
the group each row belongs to (`by`, such as a machine), the `window` (a number of rows) or the `span`
(a range of the order, such as 0.0005, or a number of days for dates; name one of the two) and
the statistics (`stats`: `mean`, `std`, `min`, `max`, `sum`, `count`, separated by commas). A `span` makes a row
read the rows within that range, so a gap in the readings gives a shorter window instead of
one that reaches further back. The rows are taken
in the order of the `order` column, whatever order they are in the file. With `side` set to
`before` (the default), `signal_before5_mean` is the mean of the 5 rows before the row: only
rows whose order is earlier than the row's, so the row itself, later rows and rows with the
same order (several rows of one day) are never read. With `around`, `signal_around5_std` is the
standard deviation of the 5 rows centred on the row, itself included (the window must be odd);
it reads later rows and rows with the same order, so use it only on columns whose later values
are also known when the model is used, never on the target. With `after`, `signal_after5_mean` is
the mean of the 5 rows after the row: only rows whose order is later than the row's, so the row
itself, earlier rows and rows with the same order are never read; the same caution applies, and
next to a `before` window it shows what changes at a row (a level that drops or rises). With a
`span`, `before` reads the rows within the span before the row, `after` the rows within the span
after it, and `around` the rows within half of the span either side of it, itself included. A window at the edge of a group is shorter, a `std` needs at least two
values, and an infinite value counts as missing. A row with no `order` or no `by` value gets
empty values and is left out of the windows of the others. A `window` wider than any group
(up to 1,000,000 rows) makes `before` read every earlier row of the group, so `sum` gives a
running total (`signal_before1000000_sum`) and `count` the number of earlier rows that hold a
value; a row with no earlier row, or none that holds a value, stays empty.

The `order` column can be one of the `columns` too, when it holds numbers (an order column of
dates named there is left out). With a `window` of 1 before and the statistic `max`,
`time_before1_max` is the time of the group's previous event, and **Add a calculated column**
with `time - time_before1_max` gives the time since it. Whole numbers above about 9 × 10^15,
such as nanosecond timestamps, are rounded here; give such times in microseconds or longer
units.

## The rank within a group

A value is often meaningful only against the others of its group: a player's damage compared
with the rest of the match. The built-in **Add the rank within a group** module (`rank`) adds
one column, `column_rank`: name the numeric `column` and the group each row belongs to (`by`;
all rows form one group if it is empty). The rank is the number of values in the group that are
smaller than the row's value, plus one, divided by the number of values in the group, so the
smallest is 1/n, the largest is 1, and tied values share the lowest rank of the tie (a
group of one gets 1). With `how` set to `dense`, `column_dense_rank` is 1 for the smallest
value, 2 for the next one above it, and so on, tied values sharing a rank. With `among` (a column
inside each `by` group, such as the team inside a match), each `among` group is first reduced to the mean of `column`, and the rank is that of the group's mean among the
groups of its `by` group, so every row of a team gets its team's rank in the match. A row with no value
(or no `by` or `among` value) gets an empty rank and is left out of the others' ranks. The rank is computed from the rows of the dataset it is added to.

## A column computed from other columns

The built-in **Add a calculated column** module (`calc`) adds one column made from the numeric columns
of the dataset: name the new column (`name`; it must not exist yet) and write how to compute it
(`expression`, up to 1,000 characters). The other columns and the rows stay as they are, and the new
column holds decimal numbers. For example `close / close_before1_mean - 1` (a return),
`price - price_around999999_mean` (a value relative to its group's mean), `flag - flag_lag1` (a change
from the month before) or `rowsum("flag_*")` (the number of the flags `flag_...` that are set).

An expression is built from:

- numbers, and the names of columns. A name with spaces or symbols, or one that is not a plain word,
  is written `col("unit price")`. A column must be numeric (a yes/no column counts as 0 and 1).
- `+ - * / **` and parentheses (`nan` is an empty value, unless a column has that name).
- comparisons `== != < <= > >=`, which give 1 or 0 (a comparison with an empty value gives 0, and
  `!=` gives 1), and `&`, `|`, `~` for "and", "or", "not" on such values, which also give 1 or 0 (an
  empty value is false). Put each comparison in parentheses: `(a > 0) & (b > 0)`. A text column is
  compared with text in quotes by `==` or `!=` in the same way: `team == "home"` or
  `col("play side") != "left"` (a column of numbers or dates is not compared with text).
- `abs`, `sqrt`, `log`, `log1p`, `exp`, `floor`, `sin`, `cos` and `radians` (an angle in degrees to radians:
  `sin(radians(lat))`), `atan2(y, x)` (the angle of the point `(x, y)` in radians, from -pi to pi),
  `min2(x, y)` and `max2(x, y)` (the smaller and larger of two values), `mod2(x, y)` (the remainder of `x` over `y`, with the sign of `y`; empty for a `y` of 0:
  `mod2(month_index, 12)` is the month of the year), `clip(x, low, high)`, `isnull(x)` (1 where `x` is empty) and `where(condition, x, y)`
  (`x` where the condition is true, `y` elsewhere).
- `rownumber()` for the position of the row, 1 for the first. On its own it makes a column of
  whole numbers, such as the order of the rows of a file listed in time order (see
  [Data that follows time](#data-that-follows-time)).
- `days(column)` for a column of dates, or of text written year-month-day (`2015-07-01`, with a time
  of day if you like): the days since 1970-01-01, with the time of day as a fraction, and empty
  for a missing date. A column of whole numbers that training reads as dates is one too: dates
  written as digits (`20150701`, `2015070113` with the hour, `20150701133000`) or Unix seconds or
  milliseconds between 2000 and 2100. The difference of two such columns is the days between them,
  and a column of other numbers is written without it. Text in another order (`7/1/2015`) is refused, since
  it could be read as two different days.
- `number(column)` for the first number in each text value of a column (`number(seed)` is 16 for
  `X16a`, -3.5 for `-3.5 kg`): an optional sign, digits and an optional decimal part. A comma ends
  the number, so thousands separators are not read (`1,200` gives 1); a value without a number, or
  a missing one, is empty, and a column of numbers is taken as it is.
- `rowsum`, `rowmean`, `rowcount`, `rowmax` and `rowmin` of any number of values on one row, which
  skip the empty ones: `rowsum(a, b, c)`, or a pattern in quotes for every column whose name matches
  it (`*` for any characters, also none; it is the only wildcard), such as `rowsum("flag_*_on")`,
  which gives the number of such flags that are set, or `rowmax("p_*")`, the largest class
  probability of a prediction. `rowsum` of nothing but empty values is 0, `rowmean`, `rowmax` and
  `rowmin` are empty, and `rowcount` is the number of values that are not empty.
- `listmean`, `listmin`, `listmax`, `liststd` and `listquantile(column, q)` (q from 0 to 1) of the
  numbers in each value of a column of JSON lists (`[1.5, 2, 3]`, or lists of lists, whose numbers
  all count; a `null` is left out): a list column holds one value per row, such as the pixels of
  an image or the readings of a signal, and these give the row its own figures, such as
  `listquantile(pixels, 0.9)` or `listmax(pixels) - listmean(pixels)`. A missing value, one that is
  no list of numbers, or an empty list gives an empty result.

A result that is infinite is empty: a division by zero (`a / 0`), `log(0)` or an overflow; the job
reports how many rows had one, and an infinite value in a column counts as empty without a report.
A column that several patterns of one row function match is read once. The row functions read at most
10,000 columns and values in all, and the rows times those read is limited like the size of a result
(150 million cells). An expression also holds a number of columns of intermediate values while it
runs (a sum written `a+b+c` holds three; `-a+(-a+(...))` nested on the right holds one more for each
level), and that number plus the dataset's columns times the rows is limited the same way.

Nothing is run but this arithmetic: calls to other functions, attribute access, indexing and the
like are refused with a message, as are an unknown column or one that is not numeric. An expression can nest to about 100 levels.

## Grouping rows without a column to predict

For a table with no column to predict, the built-in modules **K-means (train)** (`kmeans_train`)
and **Gaussian mixture (train)** (`gmm_train`) add a `cluster` column to every row and keep the
model, which **K-means (assign clusters)** and **Gaussian mixture (assign clusters)** apply to other
rows. Name the number columns to group by in `columns` (by default every number column but one
that is an id or holds one value: such a column says nothing of which rows are alike, and the job
names it). Both fill a gap with the column's mean and standardize the columns first
(`standardize`).

K-means makes round groups of a similar size. A Gaussian mixture also learns each group's shape:
`covariance` `full` lets a group be long and tilted, `diag` only stretched along the columns.
`n_components` is the number of groups; `bayesian` leaves the ones the data does not need nearly
empty, `power_transform` first makes each column more bell-shaped (Yeo-Johnson), and `probability`
adds `cluster_probability`, how sure the row's group is. The job tells the rows in each group and
the BIC of the fit: lower is better between runs with another `n_components` on the same columns,
but it does not choose the number of groups for you. A mixture is fitted on at most 200,000 rows
(all are assigned), and one with full covariances over very many columns is refused (use `diag`).

## Filling missing numbers

Training reads missing values as they are, so a dataset needs no filling before it. To fill them
for another use (an export, a clustering or projection that would otherwise take the column's
mean, a calculated column), use **Fill missing numbers (train)** (`impute_train`). With the default
`method`, `iterative`, each number column is learned from the other chosen columns (a penalised
linear regression, repeated for up to `max_iterations` rounds), so a gap in a related column gets
a value that fits the row; `mean` and `median` fill with the column's statistic. A filled value
stays within the range seen in training, and the other columns and values are kept as they are.
A filled column of whole numbers can hold fractions.
**Fill missing numbers (apply)** fills other rows with the same rule, so the data a model will
predict is filled as its training data was.

`columns` names the number columns to fill and learn from; by default every number column but an
id or one that holds one value. Name them when the dataset holds the value you want to predict:
leave it out, or its value shapes the fills. `iterative` takes at most 200 columns and is fitted
on at most 50,000 rows.

To fill gaps from the rows next to them (a series), use **Fill missing values** (`fillna`).

## Finding unusual rows

To rank rows by how unusual they are when no column says which ones are (frauds, faults, odd
readings), use **Low-rank projection (train)** (`lowrank_train`). It learns the few directions
(`n_components`) that most rows follow, from the number columns (`columns`; by default every number
column but an id or one that holds one value, a gap counting as the column's mean), and adds the
row's position along each as `component_1`, `component_2`, …. With `error`, it also adds
`reconstruction_error`: how far the row is from what those directions rebuild, the sum of the
squared differences over its columns. **Low-rank projection (project)** applies the model to
other rows, with `error` too.

1. Take the logarithm of a column of amounts that spans several orders of magnitude, with **Add a
   calculated column** (`log1p(amount)`), and use it instead of the amounts: the columns are read on
   their own scale, so the largest values would decide everything.
2. Train on the rows you have, with `columns` naming the inputs, `n_components` well below their
   number and `error` on; `output_columns` keeps an id or other columns next to the result.
3. Project the rows to check with that model and `error` on, and sort them by
   `reconstruction_error`, largest first.

`method` `nmf` (columns of 0 or more) learns parts that add up instead of directions; its error is
read the same way. When some rows are labelled as unusual, a classification learned from them is
usually far better.

**Isolation forest (train)** (`isolation_train`) finds unusual rows without assuming that most rows
follow a few directions: it splits the number columns (`columns`) at random and adds
`anomaly_score`, from 0 to 1, higher for a row that fewer splits single out. Most ordinary rows are
near 0.5 or below; what score is unusual enough is yours to choose. `n_estimators` is the number of
random trees and `sample_size` the rows each is built on (at most all of them). **Isolation forest (score)**
(`isolation_predict`) scores other rows with the same trees; a gap counts as the column's mean.

## Mining a text column

Four built-in modules read the words of a text column (`target_column`):

- **Term frequency and TF-IDF** (`term_frequency`) makes a table of `term`, `count`, the number of
  rows holding it (`documents`) and `tfidf` (the count times a weight that is larger for a word in
  few rows), for the whole column or for each value of `group_column`.
- **Word co-occurrence** (`cooccurrence`) pairs words found in the same rows, with the number of
  rows and the Jaccard similarity.
- **Topics (train)** (`topics_train`) finds `n_topics` groups of words that go together (NMF on
  TF-IDF weights). It adds to every row its main `topic`, that topic's `topic_words` and a weight
  per topic, and the job lists the top words of each topic. **Topics (assign)** (`topics_predict`)
  applies the model to other rows.
- **Tokenize text** (`tokenize`) makes one row per word, with an empty row after each text.

The default `mode`, `auto`, reads a column as Japanese when at least one text in ten holds
hiragana or katakana, and as `word` otherwise; set `mode` to choose yourself. In `japanese` mode
the text is split into words with
[SudachiPy](https://github.com/WorksApplications/SudachiPy), verbs and adjectives in their
dictionary form, and `content_words` keeps only nouns, verbs, adjectives and adverbs. For
languages written with spaces, use `word` or `whitespace`. `stop_words` lists words to leave out;
`use_stop_words` also leaves out common English words.

## Learning a skewed target

For a regression target of 0 or more that is skewed (prices, counts, durations) and is
scored by relative error such as RMSLE, set "Learning the target" to *Logarithm*
(`target_transform: "log1p"` in the API). Fione then learns log(1 + value) and gives predictions
in the column's own units again. The model's scores, the diagnostics, the leaderboard, batch
prediction, Fione Serving and the explanations are all in those units; the explanation shares the
change from the bias to the prediction in proportion to each column's effect on the logarithm,
which is an approximation. Only the scores of the search itself (the trial history) stay on the
logarithm scale. Every value must be above -1, and the setting is ignored for classification.

A log target ranked by a metric in the column's own units (`rmse`, `mae`, `r2`) is blended on
that metric in those units.

The average of log(1 + value) gives back less than the average value, which a squared error asks
for. So when you set the ranking metric to `rmse`, `mse` or `r2` and no value is below 0, Fione
fits one factor on the held-out predictions and multiplies every prediction by it. With the ranking
metric left at *Automatic* (`sort_metric: "auto"`), as in the assistant's proposal, there is no factor. The factor is used only
when factors fitted on the other folds' rows lower the squared error summed over the folds, and a
notice of the training names it. It makes the squared error smaller and an absolute or relative
error (`mae`, `rmsle`) larger, so it is not used with those.

The assistant's training proposal sets *Logarithm* itself when the target is 0 or more and very
skewed (a skewness above 10 that the logarithm evens out), and says so: on such targets the
logarithm is far more accurate for the many small values and for the absolute and relative
errors (`mae`, `rmsle`), but the squared error (`rmse`) can be larger than with the values as they
are. Set "Learning the target" to *As it is* (`target_transform: "none"`) to learn the values
as they are, which is the choice when RMSE is the score. It also sets *Logarithm* for a skewed
target of 0 or more when the request names `smape` or `rmsle` as the ranking metric, which measure
the error relative to the value: for `smape` from a skewness of 1, for `rmsle` from 0.5.
For a target of 0 or more skewed above 1 that the logarithm evens out (when no ranking metric is
named, up to 10; above that it sets *Logarithm*), with
no ranking metric named or one in the target's own units, the proposal
sets "Learning the target" to *Choose automatically*
(`target_transform: "auto"`), and says so. The training then runs its whole search twice over
the same validation, with the target as it is and as log(1 + value), each with half of the
`max_runtime_secs`, and keeps the model whose score in the target's own units is better by 3% or
more (two runs of the same configuration can differ by that much); otherwise the target stays as it is. The
trained model holds the choice, and a notice gives both scores. Only the first search is shown
while the second runs. The target also stays as it is, with a notice, when the data holds dates and
no time column is given (shuffled folds would not show how the logarithm does on later rows), when
each search would get under 30 seconds, or when the second search fails. It applies to a
regression ranked by `rmse`, `mse`, `mae` or `medae` (the default is `rmse`) whose target has no
value of -1 or less, with no base column, event column or quantile. The proposal sets it only for
a target skewed as above, since the second search takes half of the time and rarely pays on a
nearly symmetric target, and does not set it
when the test rows differ from the training rows (the test shift warning) and no time column is
set, since shuffled folds would not show how the logarithm does on rows like those. A ranking
metric named in the request is not changed.

A regression target with no value below 0 (a price, a count) never gets a prediction below 0:
`predict` and batch prediction raise such a prediction to 0, with or without the logarithm. The
scores of the training are those of the predictions before this, and the explanation of a row
shows the prediction it adds up to.

## Learning the difference from a column

Some regression targets stay near a numeric column: a price near the last price, a reading near the
previous reading, a result near an earlier estimate. Set "Learn the difference from" to that column
(`base_column` in the API): the models learn the target minus the column, and every prediction adds
the column back. The models then spend their effort on the step rather than on repeating the column,
and a value of the column beyond the training range still moves the prediction with it.

- The column stays an input, must be numeric and must hold a number on every row, in the training
  data and on the rows to predict. Training refuses a column of one value on every row, and the
  time column where other columns carry its trend: the models would not read them. Batch
  prediction refuses data with a row that has no number, and Fione Serving answers such a row with
  an error of its own.
- Models are ranked by RMSE (*Automatic*), MAE, MSE, the median absolute error or, for a quantile,
  the pinball loss: the errors that are the same for the difference and for the target.
- The model's scores, the diagnostics, the leaderboard and the predictions are of the target. The
  notices about R-squared, the importance of the columns and the derived features are of the
  difference, so the base column itself counts there for little. In a row's explanation, the column
  also carries the value that is added back.
- Regression only; it cannot be combined with the logarithm or with an `event_column`.

Use it only when the column is known for the rows to predict, and compare with a model without it on
rows held out by hand. The assistant's training proposal takes the column when you name it, and
suggests it when the target differs from a closely correlated column by little; it never sets it
unasked.

## Quantities that multiply

When the target is a product, a ratio or a power of the inputs (a force from two charges and their
distance, a pressure from an amount, a temperature and a volume, an area from its sides), every
model family learns it well within the range of the training rows and misses beyond it: trees stay
flat past the largest value they saw, and the others bend away. The validation cannot show it,
since its rows lie within that range too. Taking logarithms turns such a relation into a sum,
which the linear models follow anywhere:

1. With **Add a calculated column**, add `log(x)` for each input of the relation (each must be
   above 0; `log` of 0 or less is empty) and `log(y)` for the target.
2. Train on `log(y)` with the logarithms as inputs, leaving the original columns out.
3. Predict the rows (with the same calculated columns), and turn each prediction back with
   `exp(predict)` (**Add a calculated column** on the predictions) or in a spreadsheet.

"Learning the target" *Logarithm* (above) is close to step 1 for the target alone when its
values are well above 1, and gives the predictions back in its own units; the inputs still need
their logarithms. Do not do this when the relation is a sum of terms, a difference (a distance
between two points), an angle (a sine) or an average, nor for inputs that can be 0 or less: the
logarithm makes those harder to learn. Compare the two on rows beyond the training range, held
out by hand, when that is where the model will be used.

## Predicting a quantile

A regression predicts the mean of the target. To predict a quantile instead (the level a target stays under
nine times in ten, a lower bound, the median), set `quantile` in the API to a number
above 0 and below 1. It applies to regression only. The models then learn the pinball loss at that
level: a prediction too low counts the quantile of its miss, and one too high counts one minus the
quantile. Only LightGBM, XGBoost and CatBoost can do this, so only they are searched, and a notice
says so. The derived features are not tried.

*Automatic* ranking and stopping metrics are then the pinball loss (`pinball`, which is refused
without a quantile), the final blend picks its weights by it, and the Metrics tab lists it besides
the other metrics, which score the quantile as if it were a forecast of the mean. The loss is
measured in the target's own units, also with `target_transform` `log1p` (a quantile follows a
monotone transform). One model learns one quantile: a band between two levels is two runs. The
share of held-out rows below a model's predictions is the check to make on it: it is close to the
quantile with plenty of rows, and falls short of it in the tails (0.1 and 0.9, say) on a small
table.

## Predicting a distribution

To predict how likely each outcome is (the chance that a delivery takes at most n days, the whole
spread of a score) rather than one value or one quantile, predict whole-number bins as classes:

1. Add the bin with **Add a calculated column**: `clip(floor(days), 0, 30)` puts each row in a
   bin from 0 to 30, and the outcomes beyond the ends in the end bins. Keep the bins to the range
   where most rows fall: a bin with few rows is learned from few rows, and a bin with a single row
   stops the training (each class needs two rows or more).
2. Train with the bin as the column to predict, the prediction type set to classification (a
   target of more than 20 whole numbers is read as a regression otherwise), and the column the
   bins came from left out of the inputs.
3. Predictions have a probability column for each bin that the training rows hold, named after
   it (`p_3.0`, since Calc writes decimal numbers); a bin no training row holds has none, and its
   probability is 0. Adding up those columns yourself, from the lowest bin up, gives the
   probability that the outcome is at most each bin: the cumulative distribution, which a score of
   the whole distribution (such as CRPS) reads. Fione does not add them up for you.

One training run gives every level this way; a quantile model (above) gives one level per run.

## Rows of a kind the training rows don't have

A classification model knows only the classes of its training rows. A row of another kind (a
product line, a fault or a species no training row has) gets the known class it most resembles,
often with a high probability, and Fione has no class for "none of these". Such rows usually get
a lower largest probability than the known kinds, though, and a threshold on it marks most of them:

1. Choose the threshold on the training rows, never on the rows you will check or score. Leave one
   known class out with **Slice rows** (`label != "B"`, and `label == "B"` for the class itself), hold
   out part of the other rows with **Split into train, valid and test** (run it twice with the
   same seed, once for the `train` part and once for the `test` part), train on the `train` part,
   and predict both the left-out class and the `test` part: the left-out class plays the unknown
   kind.
2. Add the largest probability to both predictions with **Add a calculated column**:
   `rowmax("p_*")` reads every column whose name starts with `p_`, which are the class
   probabilities `p_<class>` unless you keep another such column next to the predictions (then
   name the classes: `rowmax(p_A, p_C)`). Pick the value below which most rows of the left-out
   class fall and few held-out rows do. Leaving out another class or two in turn shows how much
   the value moves; take one that suits them all.
3. Train on all the training rows, predict the rows to check, and mark those below the threshold
   with **Add a calculated column**, such as `rowmax("p_*") < 0.85` (1 for "none of these").
   When the score wants a probability for the unknown kind, give the marked rows a fixed one and
   the others a small one, chosen in step 2 the same way, and scale the class probabilities by
   what is left.

A new kind that closely resembles a known class (a variant of it) gets high probabilities and is
mostly missed; a threshold picked on the rows you score makes their score look better than it is.

## Predicting the effect of an action (uplift)

To find whom an action changes most (the customers an e-mail makes buy, the patients a treatment
helps), rather than who will respond anyway, you need rows from a test where the action was given
to some and not to others (at random, ideally), with the outcome of each.

With number and text columns, the built-in uplift modules do it in one job:

- **Uplift (train)** (`uplift_train`) takes the outcome (`target`: 1 and 0, or a number) and the
  column saying who got the action (`treatment`: 1 and 0). It learns one model from the rows with
  the action and one from the others, and gives each row `uplift`, `outcome_if_treated` and
  `outcome_if_not`. A training row is scored by models that did not learn from it. `columns` are
  the inputs (when empty, all the others that can be read; the job names those left out): leave
  out identifiers and every column recorded after the action. Inputs are numbers, or text with at
  most 1,000 values. Each group needs 20 rows or
  more. To measure the ranking afterwards, keep the
  `treatment` and `target` columns in the result with `output_columns`.
- **Uplift (predict)** (`uplift_predict`) scores other rows with those models.
- **Uplift curve** (`uplift_curve`) measures a ranking on rows of the test: `score` is the column
  to rank by (`uplift`, or one made another way), with `treatment` and `target`. For each 1 % of the rows ranked first it gives `uplift` (the mean outcome
  with the action less the one without), `qini` (the outcomes gained over the untreated rate) and
  `qini_random`. The job's notice gives the AUUC (the area under `uplift` times the share of rows)
  and the Qini coefficient (the area between `qini` and `qini_random`, per treated row): 0 for
  random order, higher for a better ranking. Both assume the action was given at random. Each
  group needs 20 rows or more here too, and `uplift` and `qini` are 0 while the rows ranked first
  hold none of one group.

Without the modules, one training and two predictions do it, with any kind of input column:

1. Mark who got the action with **Add a calculated column**: `treated` as
   `group == "email"` (1 for those rows, 0 for the others), or the column you already have.
2. Train with the outcome as the column to predict and `treated` as one of the inputs. Leave out
   the column the flag came from, and every column recorded after the action: a later purchase
   or the amount spent is an answer, not an input, and the proposal cannot tell which columns
   came after the action.
3. Predict the rows to target (the customers, without the outcome) twice: once with `treated`
   set to `1`, once with it set to `0`, keeping an id column next to the predictions. Add the
   column to the dataset of those rows with **Add a calculated column** (`1`, then `0` on the
   original) and choose each result on **Make predictions**, or upload two copies of the CSV
   with the column added.
4. The effect for each row is the predicted probability (or value) with the action less the one
   without it: join the two predictions by the id (**Join datasets by key columns**, which names
   the second one's column with a `_2`) and subtract with **Add a calculated column**, such as
   `p_1 - p_1_2`; or subtract in a spreadsheet. Target the rows with the largest difference.

When the two groups differ a lot (a much larger treated group, or other kinds of rows), training
one model on the treated rows and another on the others (**Slice rows**), predicting the rows to
target with each and subtracting works as well. The validation scores of these models rank them by
how well they predict the outcome, not the effect: check the effect itself on rows held out of the
test, comparing the outcome of treated and untreated rows among those ranked first.

## Comparing predictions between groups

To see whether predictions differ between groups (by sex, age band or region, say), run the
built-in module **Fairness by group** (`fairness`) on a file of predictions. A batch prediction
keeps the input columns, so the column to compare by can be one the model was never given; keep
the column of true answers in the rows you predict to compare errors too, and use rows the model
did not learn from.

`group` is the column to compare by, `prediction` the column of predictions (`predict`), `target`
the true answers (optional) and `positive` the class to look at; without `positive` the columns
are read as numbers. Each group gets one row, with its `rows` and their `share` of all rows, and:

- For a class: `selection_rate` (the share predicted `positive`) and `ratio_to_highest` (that rate
  divided by the highest group's). With `target`, also `actual_rate`, `true_positive_rate`,
  `false_positive_rate` and `accuracy`.
- For a number: `mean_prediction`, and with `target` `mean_actual`, `mean_error` (prediction less
  truth) and `rmse`.

Rows without a group form a group of their own, and a group of fewer than 30 rows is marked
`few_rows`: its figures may well be chance. A column of more than 100 groups (an age, say) has to
be put into fewer classes first. A difference between groups is a reason to look closer, not proof
of unfair treatment, and similar figures do not prove fair treatment either.

## A time that may be cut short

A target that is the time until an event (a relapse, a failure, a churn) is often only known to be
at least some value for the rows where the event has not happened yet. Give a column that is 1 where
the event happened at the target's time and 0 where the row was last seen at that time
(`event_column` in the API; the target is then a regression, and the column is not a feature). The
models learn a score that grows with the time, and a prediction is that score: a higher one is a
longer time, and it is not a time in the target's units.
The assistant's proposal takes `event_column` too (a column other than the target, of 0 and 1 on
every row with at least one 1, for a target of 0 or more; `sort_metric` may then be `auto` or
`concordance`), sets no `target_transform` and gives no skew warning then. It also leaves out, with a
warning, a column that gives the event away: the same 0s and 1s, or values that each come with one
event value (the event written the other way round, as 1 for alive; the cause of the event, with
a value for "no event"). When it is not given,
the proposal warns that the target looks like a time when its name is one (`time`, `futime`,
`duration`, `tenure`, `survival_time`, `time_to_failure`, ...) and a column of 0 and 1 without a
missing value is named by a word like an event (`event`, `death`, `churn`, `failed`, ...; `status`
only next to `futime`, `survival` or `follow`).

The score is the probability, by the Kaplan-Meier estimate of all the training rows, that the event
has happened by the row's time (a row with an event) or by the time it is expected to last (a
censored row, taken at its time plus what the estimate leaves of the time up to the last event). It
is computed once from all the rows, as a monotone curve of the times; the validation parts are the
ones the models do not learn from.

*Automatic* ranking and stopping metrics are then the concordance (`concordance`, which is refused
without an `event_column`, and the only metric an `event_column` allows): of the pairs of rows where
one has its event before the other's time (a censored row at the time of an event counts as lasting
longer), the share that the predictions order the same way, equal predictions counting half (1 is
perfect, 0.5 is chance). It is computed on the validation
predictions of all the parts together. The leaderboard and the Metrics tab report it; the other
metrics, which compare a prediction with the time, are not reported. A quantile and a
`target_transform` cannot be used with an `event_column`.

## Data that follows time

When the rows to predict come after the rows to learn from (sales of next month, a later
period of a market), shuffled cross-validation parts overstate the score: a model learns from
days after the ones it predicts. Choose a column that orders the rows in time ("Order of the
rows in time", `time_column` in the API; a number, a date, or text a date can be read from, with
no missing value). Fione then cuts the rows, in the order of that column, into `nfolds` + 1 parts of
about the same size. Fold *j* checks the models on part *j* and learns from the parts before
it, so no model learns from a later row than it predicts. Rows with the same value of the
column are in the same part, and a column with few different values gives fewer folds.
A notice gives the rows (and, for a date column, the days) of the first part, which is only
learned from, and of each validation part. When the dates span over two years and the first part
spans less than one, a second notice says that the first folds learn from less than a yearly
cycle, so their scores may be pessimistic, and that a smaller `nfolds` makes the parts longer.
With "Validation window" (`time_window`, in the units of the column: days for dates) the folds
are instead the last `nfolds` windows of that length, the last one ending at the latest time:
fold *j* checks the models on window *j* and learns from every row before it, as a model that
forecasts that stretch from the whole history does. Set it to the length forecast at once (28 for
the next four weeks of a daily table). The scores then judge the models as they will be used, while
the equal parts judge the earlier folds on models that learned from a small share of the rows.
Each fold learns from almost all the rows, so a trial takes longer and fewer trials fit in the
time. A window with no row gives no fold, and windows that leave fewer earlier rows than the
first window holds are refused. Whole-number dates (20141021, a Unix time) are counted in days
too, as the date features read them.

When the rows are listed in time order but no column says so, add the calculated column
`rownumber()`, choose it as the time column and leave it out of the inputs (among the ignored
columns), so that the rows to predict do not need it. A proposal that is not told the time column
leaves such a column out as an id; one that is given it as `time_column` keeps it as an input.

The assistant's proposal sets it only when the rows to predict are later: when a column of dates
exists and a test dataset of the project holds it with at least 99% of its dates after the last
training date, the proposal sets that column as the time column, says so (the rows to predict are
later) instead of giving the general hint about dates, and says that the time order validates later rows
after earlier ones. Without that evidence the proposal leaves it to you (a column
other than the target with a value on every row).
With a group column too ("Keep related rows together by"), each group is ordered by its
last row and all its rows are in one part, so no group has rows on both sides of a fold, and a
fold learns only from groups that end no later than the ones it predicts. Rows are not ordered
inside a group: an early row of a validated group is predicted from other groups' later rows.
This serves groups that sit inside a stretch of time (the rows of one search, one order, a
short visit). Groups that stay over the whole range (users present at every period of a
stacked table) all end together, so a fold learns from few rows and predicts many, and a notice
says so; with all of them ending at the same value the run is refused. For such data use the
group column alone. With fewer groups than parts the number of folds is lower, as with few
different values of the column.
When a column holds dates, or whole numbers that are dates (20141021, 14102100 for a year,
month, day and hour, or 20141021153045 down to the second) or Unix times (seconds or milliseconds between 2000 and 2100), and no time
column is given (and it is not the group column, which holds out whole dates), a notice points this out, since the score
of shuffled parts is then probably better than on later dates. The models read such a whole-number
column as a number and also as its year, month, day, day of the week, day of the year, week of
the year and, with an hour or a Unix time, hour of the day. A column of dates (or of text a date
can be read from) is read the same way, and as the seconds since 1970 too, except when it is the
time column (see below). The linear models and the neural network leave out the number itself of a
whole-number date (a Unix time, 20240131, ...) whose training rows fall in one year and span a
day or more, first to last (and of one that is the time column when other inputs move with time, with its
year): within a year the number is a straight line through month and day, and a later year would
be read far outside what they learned. Rows that span less than a day keep the number, since
nothing else orders them.
A notice also points this out for a whole-number column named like a time that runs through 20 or
more consecutive numbers (a few may be missing), in a sorted file or a shuffled one. With each
value on one row, a name such as `date`, `day` or `week_no` is enough (a counter of days or
periods). With each value on many rows (the day or period of each row), the name must be a
counter's: a time word and `id`, `idx`, `index`, `no` or `num` (`date_id`, `day_idx`), since a
year, an age or a day of the month repeats over rows too. The notice is conditional on the rows
being ordered in time. When each value is on one row, the training proposal sets the column as "Order of the rows in
time" instead of leaving it out as an ID, unless the classes could not all be validated in that
order. When values repeat, it only warns and sets nothing. It also only warns about a column of
dates (20 or more different dates over 30 days to 50 years, or 2 or more dates each on at least
1% of the rows, such as the week of each row; no missing value, in 300 rows or more, not a birth
date) when it proposes no time column, since the date may order the rows in time. With a time column the derived features are judged on later parts (see Derived features).
When that column of dates sits next to a key of one or two columns (of 2 to 5,000 values, not a part of the
calendar) such that each combination has one row per date on all but 1% of the rows, with 20 rows or
more for each series on average, at least 5 series and series that cover at least half of the dates
between them (a store by week, a shop by day; not random times of events), in a dataset of at most
500,000 rows, the proposal also says the rows look like a panel of series and points at the lag and
rolling modules (with lags at least as long as the time predicted ahead) and at the time order.
When other inputs move with time too (a day counter, a year, a second date: a rank correlation of
0.8 or more with the time column), the model does not read what only grows with the time column
itself. A time column that is a plain number is then left out of the inputs, and a date time column
loses its year and its seconds since 1970 (its month, day, day of the week, day of the year and
week stay, and the hour when it has one). The rows to predict are later than all the rows the
model learned from, so it has not seen their values of what grows, and a tree reads them as the
latest period it knows; the validation parts lie just after the rows they learn from and do not
show that. The inputs that move with time keep a level that changes over time learnable, and a
notice names them. Without such an input the time column is read as it is, since nothing else
would carry that level. A whole-number time column that holds a date (20141021, a Unix time)
keeps its number and its date parts for the trees; the linear models and the neural network leave out
its number and its year.
A notice also points this out for a whole-number column named like a time that runs through 20 or
more consecutive numbers (a few may be missing), in a sorted file or a shuffled one. With each
value on one row, a name such as `date`, `day` or `week_no` is enough (a counter of days or
periods). With each value on many rows (the day or period of each row), the name must be a
counter's: a time word and `id`, `idx`, `index`, `no` or `num` (`date_id`, `day_idx`), since a
year, an age or a day of the month repeats over rows too. The notice is conditional on the rows
being ordered in time. When each value is on one row, the training proposal sets the column as "Order of the rows in
time" instead of leaving it out as an ID, unless the classes could not all be validated in that
order. When values repeat, it only warns and sets nothing. It also only warns about a column of
dates (20 or more different dates over 30 days to 50 years, or 2 or more dates each on at least
1% of the rows, such as the week of each row; no missing value, in 300 rows or more, not a birth
date) when it proposes no time column, since the date may order the rows in time. With a time column the derived features are judged on later parts (see Derived features).
With a time column, the model does not read what only grows with time: a time column that is a
plain number (a day counter) is left out of the inputs, and a date time column loses its year and
its seconds since 1970, while its month, day, day of the week, day of the year and week stay (and the hour, when it has one).
The rows to predict are later than all the rows the model learned from, so it has not seen their
values of what grows, and a tree reads them as the latest period it knows. On tables of hourly
or daily rows and on tables of forecast origins this scored better than reading them (the
validation parts lie just after the rows they learn from and do not show the difference), and
it scored the same where a level moves with time. A whole-number time column that holds a date
(20141021, a Unix time) keeps its number and its date parts for the trees, while the linear models and
the neural network leave out its number and its year; to keep a counter as an input, give
the model a copy of it under another name. A counter that is the only input is kept.

The time the training proposal sets (2 to 120 minutes) is what the data needs to try about 30 models,
from its cells (rows times input columns; a table of fewer than 30 input columns counts as 30,
or as 60 up to 10 minutes whatever the classes, since a trial of such a table costs more than
its cells: the boosting rounds, the date and category encodings and the folds are work per row;
a table of nothing but text counts its own columns), times the number of classes over ten (at
most 30 times) for a classification target of more than ten classes, since a boosting round
grows one tree per class; for columns of lists of
numbers, the time their list statistics need to be judged, if that is more (about 60 microseconds
per number: 13 minutes for 1,300 rows of two lists of 5,000 numbers; short lists rarely need more
than the table); or, for text, from its characters if that is more. When the data needs more than 1.5 times the longest time the training
proposal sets (120 minutes), which holds from about 60 million cells on (2 million rows of 30 columns or
fewer; 6 million with 100 classes), its proposal warns that many models may be cut by time and
each kind tried with few settings. A longer `max_runtime_secs` is allowed, and so is training on a
part of the rows (made with **Split into train, valid and test**).

The first part is only learned from. The scores, the ensemble weights, the diagnostics and the
cross-validation predictions cover the other parts; a row of the first part has no prediction
(empty in the kept predictions, fold -1 in the fold assignment). The final models learn
from all the rows. The column can be left out of the inputs and still order the rows.
The derived features are judged on later parts too (see Derived features). A
classification needs every class in the earlier parts of each fold, and more than one class in
the parts that are predicted. No fold model has read the latest rows, so every family is refit on
all of them, DeepLearning too (without a time column it keeps the average of its fold models);
where that refit does not fit in the time left, the model of the last fold, which learned from the
most rows, stands in alone.

## Repeating the cross-validation

With few rows, one random split into folds is noisy: a search over many trials then picks
settings that happened to score well on that split, and the model does worse on new data than
its score says. Up to 2,000 rows Fione therefore draws the folds three times with other seeds
(twice up to 5,000 rows, the rows of extra training data counted) and judges each trial by the mean of the repeats' scores; the ensemble
is chosen on all repeats. The models, the diagnostics, the leaderboard and the cross-validation
predictions come from the first repeat. Set "Repeats of cross-validation" (`cv_repeats` in the
API) to choose the number yourself (1 to 10); 1 turns it off. With as few groups as folds
(see below) the folds cannot differ between repeats, and folds in time order are one fixed
partition, so neither is repeated. A run of fixed length tries fewer trials the more repeats it
has.

## Keeping related rows together

Fione scores a model on rows it did not learn from, chosen at random. When several rows
belong together (the same customer, patient or store) and the data you will predict holds other
ones, a random split puts rows of one customer on both sides, and the score looks better than it
is. Choose that column as "Keep related rows together by" (`cv_group_column` in the API): the
rows with one value then always stay in the same validation fold, in the search and in the choice
of derived features alike. The column is still an input unless you leave it out
(`ignored_columns`), and a column of more than 200 different values is read as how often each
value occurs, counted over all the training rows. A group the model has not seen gets the share of the
rarest value, so its rows look like a very small group, and the validation, whose groups were
counted too, cannot show that: leave the group column out when the rows to predict hold other groups.
The training proposal sets the column itself when the project has a test dataset that holds it and at
most 10% of the test rows have a value the training rows hold (it warns instead when 90% or more do).
Of several repeated columns named like an identifier (`id`, `user_id`, or an id fused to the initial of what it numbers: `iid`, `pid`, `uid`), it takes the first whose values the test data does not repeat, as a person's `iid` against a subject number `id` that restarts in every block of the data; if none is, the first.
It proposes a repeated column that the project's test datasets all lack as well (and leaves it out of the inputs): the test rows cannot be matched to the training rows by it.
Failing a column named like an identifier, it proposes, and leaves out of the inputs, a column of categories or text whose test values are new in the same way (10 or more values on 2 rows or more each on average, and at most 10% of the test rows with a value the training rows hold), such as a job title that no training row has (of the five such columns with the most values, the first whose test values are new): as an input, a value it has not seen would be read as its rarest one. The analysis page does not show this one. Failing both, it proposes (and keeps as an input) the
column of dates that may order the rows in time when its dates repeat in the same way (10 or more
dates on 2 rows or more each on average), at most 10% of the test rows have a date the training
rows hold, and at least 10% of them are dated within the span of the training dates: the rows to
predict are of other days between the training ones, as surveys of alternate years are, so the
validation holds out whole days. A test dated after the training rows is said instead, with
`time_column`, and the analysis page does not show this one either. Failing these, for a
classification target, it proposes (and keeps as an input) a column whose values come back on few rows (under 5 each on
average) but, when they do, nearly always with one answer: 20 or more repeated values on at least
10% of the rows, 95% of them with a single answer, far more than shuffled answers would give, and
more often than the next value in sorted order shares it (a number that simply decides the answer
shares it with its neighbours too). Such rows may be copies of one thing, such as one scene
photographed twice, and shuffled validation would score them too well. It does not when the test
data shares most of those values with the training rows, nor when one class is so common (above
about 80% of the rows) that single-answer groups come by chance; the analysis page does not show
this one either.
A training run says so when such a column holds codes (values of 8 characters or more with a digit
and no space) on about 3 rows or more each, and holds at least 5% of what the model relies on. It also says so when the group
column, of any kind of values, is an input that holds at least 5% of what the model relies on: groups next to each other in a number
(trial 7 and trial 8) may be related, and the validation cannot show that. A missing value
counts as one group, and with fewer groups than folds the number of folds is lowered to the
number of groups (at least two groups are needed). A class that occurs in so few groups that
some fold's training rows lack it is refused, with the column named; the training proposal names
in advance the classes that occur under a single value of the group column it proposes or suggests
(or the one the request names), with a Slice rows condition that removes their rows; it does not set
such a column itself then, so the proposed configuration runs as it is. The analysis page and the
training proposal suggest this when a column named like an ID (`user_id`, `顧客ID`) repeats its values over rows,
unless a test dataset of the project has, on at least 90% of its rows, a value of that column
that the training rows hold too: the rows to predict then belong to groups the model has seen, a random split
matches how the model will be used, and keeping the groups together would make the score look worse than the
test gives. They say so instead. The check reads the values of the whole training column and a sample of the
test rows; a prediction dataset is not asked, since a batch prediction keeps the values of its own input.
A training run also says so when no group column is given and a text column of 100 or more
values has about 20 rows or more for each value, and the rows of one value share the value of
most other columns (rows of one game or patient look alike).
A run with no group column also says so when three or more number columns take the same values on
the same groups of rows (the features of a team, store or place joined onto its rows: each value
comes back on half the rows or more, over 100 different values, the columns are functions of one
another and not copies), looked for in the first 200,000 rows; it is the validation that then
looks better than the model will do on new groups, and the frequency counts of the derived
features below are not tried (this part also holds with a group column).
With a group column, the check of the derived features that count rows (the frequencies of
categories, of pairs and of repeated numbers) counts, for the rows of each validation fold, only
the rows of the other groups, so that the number of rows a group has (the rows of a customer up
to an event) does not tell its rows' labels; the model's own cross-validation scores read the
counts of all the training rows, and a notice says so when such a group is kept.

A group column and a time column can be used together (see "Data that follows time").

## Choosing the algorithms, weighting rows, constraining the model

The training form, `start_training` and the REST API take these settings.

- **Algorithms to leave out** (`exclude_algorithms`), or only those to search (`algorithms`, not on
  the form; one of the two at most): `Linear`, `LightGBM`, `XGBoost`, `CatBoost`, `RandomForest`,
  `ExtraTrees`, `DeepLearning`, `TextEmbedding`.
- **Row weight column** (`weight_column`): numbers of 0 or more that say how much each row counts
  (2: as two rows; 0: not at all). It is not an input. Rows are weighted in training, and a
  validation row counts in the scores about as often as its weight over the mean weight (a row
  of far less than the mean may count in none, and then has no kept prediction). It cannot be
  used with extra training data.
- **Monotone constraints** (`monotone_constraints`, such as `{"price": -1, "quality": 1}`): with 1
  the prediction never falls when the column rises, with -1 it never rises. For number columns, in
  a regression or with two classes; with two classes it is the probability of the class that
  comes second when the two names are sorted (of `stay` for `churn` and `stay`, of `yes` for
  `no` and `yes`). Only the boosting models that hold to them are searched, and no derived
  feature is added, so the score can be lower.
- **Each input on its own** (`additive`): no two inputs meet in the model, so it is a sum of one
  curve per input (in log-odds for classes, in log(1 + value) with a log target), and no input
  changes how another acts on that sum. The **Explain** tab draws predictions, not the sum: for
  classes, for a log target, or where a prediction is kept from going below 0 or rounded, the
  curve of an input can still differ from row to row. Only LightGBM is searched, no derived
  feature is added, and with classes the one best model is kept in place of an ensemble, so the
  score can be lower.

## Predicting several columns

In the training form (**View: Detailed**), choose more columns under **Also predict** to train up
to 10 columns at once. Each column gets its own training job and model with the same settings (the
run time is per job), and the columns to predict are left out of one another's inputs. The
prediction type and the score, when left automatic, are decided for each column. A time order,
group column or row weight column applies to every job and cannot be a column to predict.
**Learn the difference from**, the monotone constraints and the logarithm of the target are
offered with one column to predict only. All jobs are checked first: if one column cannot be
trained, no job is queued. The inputs the form leaves unchecked, and its notes and tips, are for
the first column chosen: a checked input may give away another column to predict, and that
column's training run warns of the inputs it finds doing so. With `start_training` or the REST API, queue one job per column and
name the other columns to predict in `ignored_columns`.

## Extra training data

More rows of the same kind often help more than any setting: older data, another store's
history, a public data set of the same task. Joining them to the training data would make them
part of the validation, and the score would be measured on rows that are not like the ones to
predict. Give them as extra data instead (`extra_dataset_ids` in the API, the MCP tool
`start_training` and the SDK's `train`, other `train` datasets of the project): the models learn
from them in every fold and in the final fit, and they are never validated, so every score, the
out-of-fold predictions and the leaderboard count the rows of the main dataset alone.

- The extra datasets need the target column and every column the model reads (columns left in
  `ignored_columns` are not needed). Their values are read as the main dataset's columns are; a
  value that cannot be, or a class the main dataset lacks, is refused (a class only the extra
  rows hold could not be validated).
- A row whose inputs equal those of a row of the main dataset is left out, since the validation
  would find it learned. Near copies are not found: leave them out of the extra data.
- `extra_weight` (in the training configuration, 1 by default) weights the extra rows against the
  main rows in training; lower it for rows that are less alike (say, labelled by a proxy). Scores
  are never weighted.
- With a group column (`cv_group_column`), extra rows that have the column are left out of the
  folds that validate their group; extra rows without it are learned from in every fold, and a
  notice says so.
- The class shares that `decision` `balanced` corrects for are those of all the rows learned
  from, extra rows included. Not with `time_column` or `event_column`.
- The derived features are judged on the main rows, but the target rates of values (the smoothed
  rate, or mean, of the target among the rows that share a value) are read from the extra rows
  too, as in the models. The exact value of a number is then also tried when at least half of
  all the rows are on values that 5 or more of them share, however many other values occur once.
- The search time is shared, and every fold fits the extra rows too: a large extra data set means
  fewer trials, the proposal's run time does not count it, and the folds are repeated by the number
  of all rows (see "Repeating the cross-validation"), so a large one is validated on one split.
  Give a run with extra rows a longer `max_runtime_secs`, and read the leaderboard to see that the
  family that suits the data (the text model, for text) had more than its first trial. The limits
  on the size of the text and one-hot views (see the known limitations) count all rows.

## Derived features

Fione builds *derived features*, most of which never read the target, and chooses among them by
validation (the "Add derived features" option, `feature_engineering` in the API, on by default).
With a time column the choice validates later rows after earlier ones (the part count of the
search, not its `time_window`), with the time column's trend left out of the models. The groups
that read the target (the rates of values of a column, of numbers and of texts, and the models per
value) are not tried then, since they would read the rates from rows of the future; the groups
that combine numbers or dates leave out the time column and what moves with it. With fewer than 20
different times the choice is not made, and a notice says so. The groups are:

- text columns: the common words (letter runs, so `C85` gives `c`) as 0/1 flags, plus length,
  word count, share of digits and capitals and the first number; for running text (a median
  of five words or more, or the titles described under Text columns) also 32 *topics*, the main directions of word use found by an SVD of
  the word weights (TF-IDF);
- notations (a column of values without spaces described under Text columns, such as a protein
  or DNA sequence or a molecule; up to six of them): the value's length and the share of each of
  the 40 characters most frequent in the training rows, the rarer ones and a character not seen
  in training in one share, `other`. This group is tried right after the topics;
- lists of numbers (a column whose values are JSON lists, `[0.5, 2, 7]` or lists of lists such as
  `[[-8.61, 41.14], [-8.62, 41.15]]`, the kind "Number list"; up to six of them), tried right
  after the notations: a list of at most 32 numbers, all of one length, gives each number; a
  longer or ragged one its length, mean, spread, lowest, highest, first and last number. Lists of
  lists of k numbers each (the frames of an audio embedding, the points of a path) give the mean
  and spread of each of the first 128 positions over the lists, their lowest and highest when k is
  32 or less, the count of lists, and each number when there are 32 numbers or fewer in all. A
  `null` in a list is a missing number: it keeps its place, and the statistics leave it out. A
  value that is no such list gives missing features. Such a column is not read as text (no text
  model and no word features read it);
- pairs of text columns: with two or more text columns, for each pair among three of them
  (running texts first), such as a question and its candidate duplicate or a title and a
  description: how many words they share, their share of all the words and of the shorter text,
  the difference and ratio of the word counts, whether the first word, the last word, the
  numbers or all the words are the same, the cosine of their TF-IDF word weights (fitted on the
  training texts, so a rare word shared counts more than a common one) and the share of their
  three-letter pieces in common (so a word spelt slightly differently still counts);
- pairs of running texts, read by a language model: with TextEmbedding in the search and two
  or more columns of running text, for each pair among three of them, the cosine of their
  language-model vectors (the vectors TextEmbedding reads, from the same cache), each dimension
  first standardised by the training texts, so two texts that say the same thing in other words
  are found alike (a model that keeps these features reads the texts' vectors at every
  prediction, from the cache or the backend, whichever of its models predict);
- categories: how common each is, and how common each pair is; with two or more columns that
  have more than 50 distinct values and where at least 30 % of the rows share their value with
  another row (a customer number, a surname, a balance that repeats with the customer), how
  common each pair of the three with the most values is, which counts how often one entity
  occurs even when no single column does (these counts, and how common each repeated number is,
  are not tried when three or more number columns take the same values on the same groups of
  rows, as the features of a team or a place joined onto its rows do: the size of a group then
  tells the label in training and says nothing about a new group; see "Keeping related rows
  together");
- integer codes: a numeric column of whole numbers with more than 30 distinct values and at least
  3 rows per value on average (an account, a department number) is read also as a category when
  its values' target means differ beyond noise and the numeric order of the values explains at
  most 30 % of that difference (an age or a price, whose neighbours are alike, stays a number
  only). At most 10 columns, the ones the order explains least, get how common each value is, and
  CatBoost and LinearWide read the value itself as a category. This is judged on the sampled
  rows by that order, not by the validation, and is skipped with a group column for validation;
- identifiers: a string column (two of them at most) with at least 12 distinct values and no
  spaces, whose values (the first 1,000 non-missing ones are judged) split by `_`, `/`, `-`, `:`
  or `.` into the same two to four fields on at least 95 % of them (`0001_01`, `B/0/P`), gets
  one feature per field, the number for a numeric field and how common the value is otherwise,
  and the number of training rows that share the first field (the size of a group). A value not
  seen in training gives a missing feature, not zero. This group is tried last;
- codes: a string column (two of them at most) with more than 200 distinct values that is not
  structured text (letters mixed with digits, several words, identifier fields) and whose values
  (the first 1,000 non-missing ones are judged) have, on at least 99 % of them, the same length
  of 3 to 32 characters, none of them with a space (`QJIFGKBCCD`), gets the character at each of its first 16 positions as a number (its rank among the characters of the
  training rows), the number of distinct characters, and how often the most repeated character
  occurs. A character not seen in training, a value of another length and a missing value give
  missing features. This group is tried right after the words and shapes of text columns;
- rows: the number of missing values and of zeros; with 10 number columns or more also the
  mean, median, maximum and standard deviation of the row's numbers that are neither zero nor
  missing, after a signed log so that columns of different scales weigh alike; and, as a group of
  its own, the mean of the row's numbers as they are (zeros too, missing ones left out), which for
  columns of one scale (ratings, amounts of one currency) is their total divided by how
  many there are;
- sets of alike columns (cards, dice, lottery numbers, ratings on one scale): three to twelve number
  columns of whole numbers with the same lowest and highest value, less than 40 apart (at most
  three such sets, the ones with the most useful column first), give for each row how many
  distinct values it has, how often the commonest and the second commonest value occur, the range,
  and the values in order, none of which depends on which column holds which value (pairs, flushes
  and runs of cards show in them). A row with a missing value in the set gets missing features;
- dates: hour, minute, quarter, weekend, and the seconds between date
  columns;
- numbers: sums, differences, products and ratios of the few most useful number columns, their
  means within each of the three most useful small categories (and the difference from it),
  how common each repeated value is, and k-means clusters with the distance to the cluster
  centre.
- per-value model scores (a group that reads the target): a
  whole-number or text column with at least 30 values and 30 rows per value on average (a
  machine, a store, a sensor) that selects which of the number columns tell the classes apart
  gets, for a binary target, the log likelihood ratio of class 1 to class 0 under a regularised
  quadratic discriminant (a Gaussian per class, its covariance shrunk towards a multiple of the
  identity) fitted on the number columns for each value of the column alone; the share of each
  class among the rows of a value is not part of it. A training row's score comes from the model
  of its value fitted on the other folds of the training rows, any other row's from the model
  fitted on all of them, and a value the training rows hold too few rows of gets no score. A cheap
  screen on a sample of the values keeps a column only when the cross-fitted scores of a model
  per value reach an AUC of 0.55 and beat those of one model for all the rows by 0.05. The gate
  then keeps the group at once when its loss falls by at least 5% on its sample and again on other
  folds; a group that gains less is judged last on more rows, with the usual thresholds, and can
  still be kept. The fitted models are kept with the model: all such groups of a table together
  take at most about 160 MB, so a table of many values and columns uses fewer columns (and a
  fit holds at most 300 million cells). The importance of the group is shared among its source
  columns.
- target rates of number values (a group that reads the target): of the twelve most useful number
  columns, the whole part, the fraction in hundredths and the value itself (to six decimals) that
  repeat (at least 20 different ones, 5 rows each on average) give the smoothed rate of the target
  among the rows that share them (as log-odds; the mean for a number target). For a target of
  three to ten classes each gives the rate of every class but the most frequent, a feature each,
  at most 72 features and 500,000 rates kept with the model, the most useful columns first;
  with more classes the group is not tried. Training rows get ordered rates, as for text values
  below, and the group is judged last, on 100,000 rows (up to 300,000 when the time covers them);
  not tried with a group column for validation;
- target rates of text values (a group that reads the target): a text or category column of at
  least 1,000 different values (the models' own category handling covers fewer) and 5 rows per
  value on average (a code, a group, a store; a value per row is an identifier and running text
  is not a key) whose values' target rates differ beyond noise gets, for a binary or number
  target, the smoothed rate of the target among the rows that share the value (as log-odds for a
  binary target). At most six columns are encoded, the ones whose rates differ most first, and
  500,000 values in all, since the rates are kept with the model. A training row gets the rate
  among the rows of its value that come before it in a random order (so the rate holds none of the
  row's own target), any other row the rate of all the training rows, and a value the training rows
  do not have, or no value, the overall rate. CatBoost, which reads such a column as text, and the
  one-hot levels of the linear model are given a constant in place of its rate: a model that can
  tell the value apart would read the targets of the rows it is validated on out of it. A quick look at all the rows of each column decides
  whether it is a candidate. When the rates differ strongly the group is judged first, before the
  other groups, on 50 rows for each value of the column with most values (at least the gate's own
  rows, at most 100,000, and up to 300,000 when the time covers them: a sample holds too few rows
  of each value to show the gain), and this may use part of the time that is left for the other
  groups. It is kept when its loss falls by at least 5 % on one repeat of the folds and passes on
  two other repeats; otherwise it is judged last, with the usual thresholds. The judgment times its
  first repeat and goes on only when the time left covers the rest; it is never kept on fewer
  repeats. The group is not built for a target of three classes or more, or with a group column
  for validation. The validation cannot see the risk of a column whose values the data to predict
  does not share (rows of people, shops or items that the training rows do not hold): the rate
  then falls back to the overall one, and the model has learnt to lean on the column.

A column of a comma-delimited CSV in which every value is a number written with thousands
separators (`16,853`, `-1,234.5`; plain digits may be mixed in, and at least one value must have
a separator) is read as a number on upload. A column with any other value stays text, such as
`0,123`, `1,23`, `1,23,456`, `(1,234)` or `$1,234`, or `007` next to separated numbers, and so
does every column of a file delimited by `;`, a tab or `|`, where a comma may be a decimal one.
In a file of any delimiter, a column that the reader would take for text because of a `?`, a
missing marker with blanks around it (`" NA"`) or a cell with blanks it does not accept, but whose
other values are numbers once the blanks are trimmed (`" 35"`, `"12 "`, `".5"`, `"+5"`,
`"1.5E+10"`), is read as a number, and its `?` cells, its empty or blank-only cells and its
missing markers (`NA`, `N/A`, `null`, `NaN`) are missing. It stays text when a value is a word or
has a leading zero (`007`), when a whole number is beyond 64 bits or, in a column with fractions,
beyond what a float64 holds exactly, and when there is no number at all; a `?` in a column that
stays text is a value like any other. In the rows to predict, a `?` in a column the model reads as
numbers is missing too.

Date features need a column of dates. ISO dates are detected on upload; a column of other date
strings (`25-12-2024 09:00`, `Mar 5, 2024`) is recognised when a model is trained, and its
dates are read with the day first when some first field is above 12 and no second field is
(`02-10-2012` is then the 2nd of October), otherwise with the month first. A two-digit year more than a year after today is read as the previous century (`5/1/68` is 1968; a model keeps the day it was trained on for this), and `d/m/yy` dates are recognised only when a day above 12 is in a quarter of the values. Independently of
this option, the linear model and the neural network log-transform non-negative numbers
that are strongly skewed. A training run names the columns it leaves out because they hold one value, or none, on every
training row. A text column in which nearly every value is a number and a unit of
time (`2 years`, `3 weeks`, `10 days`, with at least three different values) is read by the
models as a number of days.

Each group is tried on a small LightGBM over rows it samples (the frequencies of categories, of pairs and
of repeated numbers, and the search for columns that name an entity, read all the training rows, so
that a sample does not thin out the repeats), and kept only if the loss drops
over paired cross-validation folds by more than three standard errors and by 0.1 % on average,
with at least 70 % of the folds improving, and the kept groups together pass a last check on
other folds of the same rows. The gate gets 15 % of the run time (a short run gives it 30 seconds, but never more than 30 % of the run); when that is not enough for every group, it stops judging in time for the last check of the groups it has kept, and the groups it did not reach are marked as not judged, and the notice names them. The groups tried,
their gains and why each was kept or not are on the model (`features`) and in a `features`
notice. On a table of more than 1,000 input columns the quick model reads only the 300 most
useful ones (by its own ranking on the sample) and every feature of the groups, so that a wide
table is judged as fast as a narrow one, though a group that sums up the columns it does not
read can look better than it is; a table of 1,000 columns or fewer is judged on all of them. A table of more than 5,000 columns that the run keeps (constant columns do not count) gets
no derived features: reading so many columns for every repeat of the folds takes longer than the
time the gate has, and a `notice` says so.

## Stop, back up, upgrade

Stop (the data stays in the Docker volumes `fione_fione-data` and `fione_seaweed-data`):

```sh
docker compose -f docker/compose.yaml --env-file docker/.env down
```

`down -v` would delete the volumes, and with them every project, model and user.

Back up while it is stopped, into two archives in the current directory (if your `FIONE_IMAGE_TAG`
is not `20.0.0`, use your tag in place of `20.0.0` in these commands and the ones to restore):

```sh
docker run --rm -u 0 -v fione_fione-data:/data:ro --entrypoint tar ghcr.io/codelibs/fione:20.0.0 czf - -C /data . > fione-data.tgz
docker run --rm -u 0 -v fione_seaweed-data:/data:ro --entrypoint tar ghcr.io/codelibs/fione:20.0.0 czf - -C /data . > seaweed-data.tgz
```

`fione-data.tgz` holds the database and the secret key: keep it private. `docker/.env` is not
in the archives; keep it with them, or create a new one with the `printf` and `echo` commands of step 1.

To restore into empty volumes (for example on a new machine, before the first start), download
the images, restore, then start as usual (Compose warns that the volumes already exist; that
is expected):

```sh
docker compose -f docker/compose.yaml --env-file docker/.env pull
docker run --rm -i -u 0 -v fione_fione-data:/data --entrypoint tar ghcr.io/codelibs/fione:20.0.0 xzf - -C /data < fione-data.tgz
docker run --rm -i -u 0 -v fione_seaweed-data:/data --entrypoint tar ghcr.io/codelibs/fione:20.0.0 xzf - -C /data < seaweed-data.tgz
docker compose -f docker/compose.yaml --env-file docker/.env up -d --no-build --wait
```

To upgrade, back up, check out the tag of the new version and set `FIONE_IMAGE_TAG` in
`docker/.env` to its number (`X.Y.Z` below). If you changed `docker/compose.yaml`, set the change
aside with `git stash` first and bring it back with `git stash pop` after the checkout, before
you start the new version.

```sh
git fetch --tags
git checkout vX.Y.Z
docker compose -f docker/compose.yaml --env-file docker/.env pull
docker compose -f docker/compose.yaml --env-file docker/.env up -d --no-build --wait
docker pull ghcr.io/codelibs/fione-serving:X.Y.Z
```

The data stays. Models trained by an older version are not guaranteed to load in a newer one
(they are pickles of Fione's code), so retrain the models you rely on after an upgrade; a
model that cannot be loaded says so. Until then, serve their bundles with the serving image of
the tag that trained them. If you build the images yourself, set a different `FIONE_IMAGE_TAG`
for each version.
