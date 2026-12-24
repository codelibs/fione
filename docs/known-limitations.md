# Known limitations

What this release does not do, or does with a catch. Japanese summary at the end.

## Security and accounts

- **Sessions cannot be revoked on the server.** A session cookie is signed and holds no server
  state. Signing out deletes the cookie in that browser only; a copied cookie stays valid
  until it expires (`FIONE_SESSION_MAX_AGE_SECS`, 7 days by default). Changing a password ends
  every session of that user (sessions are bound to the password).
- **A password reset by an administrator keeps the user's API tokens** (connected MCP clients
  are disconnected). Revoke them as well
  if the account is compromised; the user can do so on the Account page, and an administrator
  can through the API (`DELETE /api/v1/tokens/{id}`). There is no screen for an administrator
  to manage other users' tokens. Deleting the user removes their tokens, but is refused while
  they own projects or jobs.
- **Uploaded Python modules are not sandboxed.** They run in the job worker with the server's
  privileges and can read its secret key and environment. Only administrators can upload
  them, after confirming a warning. Built-in modules are not affected.
- **Replacing a module affects queued jobs.** A job that is still waiting runs the module's
  source as it is when the job starts, not as it was when the job was queued.
- **Error messages shown to non-administrators lose file paths, but not URLs or host
  names** (for example `seaweedfs:8333` in a storage error).
- **CSV downloads keep values as they are for programs.** In a browser, the download puts a `'`
  before a text or column name that starts with `=`, `+`, `-`, `@`, a tab or a carriage return
  (plain signed numbers excepted), so that a spreadsheet does not run it as a formula. Downloads
  with an API token (the SDK among them) and the predictions of `train_and_predict` are
  unchanged: do not open those in a spreadsheet when the data comes from people you do not trust.
- **The first-administrator setup token is in the log** until an administrator exists (unless
  you set `FIONE_SETUP_TOKEN`).
- **The S3 credentials are visible** in the containers' environment (`docker inspect`,
  `docker exec`) to anyone who can use Docker on the host.
- **API tokens do not expire unless you give them an expiry date**, and one has every scope
  unless you leave some out. Scopes are coarse: `write` covers every change the user's role
  allows, in every project they can reach, and a token cannot be limited to one project. The
  time a token was last used is kept to within a minute.
  Revoke tokens you no longer need on the Account page.
- **The operation history does not cover everything.** It lists the changes of signed-in
  users and the tool calls of MCP clients. Reads and downloads through the web UI, the REST API
  or a one-time URL are not listed, nor are computations that store nothing (Try other values, the
  input search, contributions and partial dependence on request), refused sign-ins and other requests
  without a valid sign-in or token, predictions of Fione Serving, or what a job does after it is
  queued.
  Administrators can read it, not edit it; anyone with access to the database file can.
  A row for deleting a user holds the user's number, not the name, and one for connecting or
  disconnecting an MCP client does not name the client.
- **Fione Serving asks for no key unless you set `FIONE_SERVING_API_KEY`** (one shared key, no
  per-caller keys or expiry). It takes at most 16 prediction requests at once (503 beyond that)
  but has no limit per second or per caller; set those on a reverse proxy. A body that has not
  fully arrived within 30 seconds gets 408. Requests for contributions are capped
  (2 at once by default, then 503), but each one holds the model while it runs, so plain
  predictions wait for it, and can take about 100 MiB of memory at the largest request body. The
  command the UI shows, `docker run --rm -p 8081:8080 …`, publishes it on every network
  interface of the host; use `-p 127.0.0.1:8081:8080` to keep it on that machine, and a reverse
  proxy with TLS to serve others, since the server speaks plain HTTP.
- **Imported models** that were not made by this installation load only if an administrator
  ticks the trust option on import; the model is then marked "Imported, unverified". Loading
  a model file runs code, so trust only files you know.
  A model export comes back as trusted only if this installation wrote a mark of trust under
  its signature when it exported a trusted model; editing the files cannot add the mark. An
  export signed here without the mark (of an unverified model, or made without it) is imported
  as unverified. An installation that does not know the mark refuses an export that has it.
- **A model's diagnostics hold training values.** They keep the class labels and, for
  regression, up to 2,000 actual target values sampled from the training rows, with the
  model's predictions for them. Every reader of the project sees them (the Metrics tab and
  `GET /api/v1/models/{id}/diagnostics`), they go into the model's export, and they stay when
  the training dataset is deleted. The stored explanation likewise keeps category levels and
  class labels after the dataset is gone (it is not exported). The model file and the serving
  bundle carry no diagnostics.
- **Installs from before model diagnostics existed refuse exports that carry them**
  ("unexpected fields"). Both are version 20.0.0, so the version does not tell them apart.
- **Model imports are stricter than before.** A record with a number that is not finite or an
  integer beyond the range of a float anywhere in it, diagnostics included, or with diagnostics
  that have unknown fields or nest deeper than training writes them, is refused. Exports never
  hold such values.

## Jobs and data

- **Cancelling a running job can take up to 10 seconds**: the worker gets that long to stop
  before it is killed, and the cancel request waits for it.
- **Jobs that belong to no project are not listed** by `GET /api/v1/jobs`; administrators can
  still read them by id.
- **Deleting a project or a dataset removes its record first and its files second.** If the
  storage fails in between, files can be left behind in the bucket.
- **A model's export carries neither its description nor the names (such as `production`)
  that point at it**; set them again after an import.
- **The MLflow export of a model** (`GET /api/v1/models/{id}/export/mlflow`, **Export (MLflow)**
  on the model page) holds the code, the model files and the Python and library versions of the
  server, for the `python_function` flavour: install its `requirements.txt` with that Python
  version (LightGBM also needs the system's OpenMP library). It takes a table with the model's
  input columns and returns `predict` and, for classification, `p_<class>`, or for a number with
  a range, `predict_lower` and `predict_upper`; it has no signature.
  The server verifies the model's signature and hash before writing it. Loading it runs code from the directory and only checks the model file against its hash, not
  who made it, so load only exports you made or trust. It cannot be imported back into Fione.
  A model trained with a text embedding backend is not exported this way.
- **Only the latest export of all models is kept** per project; a new export replaces it.
  Anyone who can read the project can start an export.
- **A data fingerprint is of the stored file.** Equal fingerprints mean the same data, but
  the same table can get another one when it arrives in another format (CSV or Parquet, for
  example) or is stored by another version of Fione. Datasets and models stored without a
  fingerprint show none, and data without one has no lineage line.
- **A batch prediction compares its rows with the training rows only while the training dataset
  exists** (not for fewer than 100 rows, imported models, Fione Serving or `predict`). The check reads a sample
  of both, over the model's number and category columns that no other notice of the job named,
  and says which columns tell the two apart. It does not stop the prediction, and a notice does not mean the predictions are wrong: it
  is expected, for example, when later rows of a time series are predicted. When the check itself
  fails, it is only logged.
- **Excel uploads read the first sheet only**, and a formula as the value saved with it (a
  workbook written by a program that saves no values gives empty cells). A workbook is read in
  the web process and takes far longer than a CSV of the same table. A Parquet text column
  stays text even where every value is a number, as the file says it is text. A list column of
  texts stored as `DELTA_BYTE_ARRAY` is refused unless it is small, as its size cannot be told
  before it is read. A file of many large `DELTA_BYTE_ARRAY` text columns is read a few rows at a
  time and can take about a minute for a million rows.
- **The upload limit also bounds the table an upload becomes.** The empty cells that fill out a
  short CSV or Excel row count toward it, so a very wide table with mostly short rows can be
  refused although its file is far smaller than the limit.
- **A ZIP of documents** gives the text of each document and nothing else. PDF: the text layer
  only (no OCR, so a scanned page gives nothing), in the order the file stores it, which in a layout
  of several columns or a table may not be the reading order. Word: the body of a `.docx` only (no
  headers, footers, footnotes or comments; `.doc` is not read). Images are not read. A file that is
  not read is counted by reason but not named. Files the system or an editor adds (`__MACOSX`,
  names starting with `.`, `~$` lock files, `Thumbs.db`, `desktop.ini`) are left out without being
  counted. Limits: 10,000 files; 100 MiB a PDF or Word file (20 MiB for the XML of a Word body);
  10 MiB of text a document; 2,000 pages and 60 seconds a PDF; 4 minutes for the whole ZIP; and
  both the unpacked documents (by the size each declares) and their text within the upload limit.
  Two ZIP files of documents are read at a time; a third is refused until one ends. Only stored and deflated entries are unpacked. A PDF that needs a password to open is not read;
  one that only restricts printing or copying is. The rows of PDFs
  come after those of the other documents. The upload request stays open while the documents are
  read, so a reverse proxy may give up first (raise its read timeout).
- **A ZIP of images** gives 384 features of each picture (DINOv2 ViT-S/14, its class token) and
  nothing else: no captions, file dates or text in the picture. Only the centre square of a
  picture is looked at (shortest edge to 256 pixels, centre 224 by 224), so what is near the ends of
  a wide or tall one is not seen. JPEG and PNG only (30 MiB and 50 megapixels a picture, 10,000
  files a ZIP); a ZIP with any document in it is read as documents instead, and its pictures are
  left out. The job reads a few pictures a second to a few dozen, on two threads of the CPU. A
  one-time upload URL, a run URL (`train_and_predict`) and `upload_dataset` do not take images.
  Images are not read on an Intel Mac, which ONNX Runtime has no build for.
  Fione Serving has no image model: it takes the feature columns. The `image_` columns say
  nothing by themselves in explanations.
- **PDFs are parsed in a separate process**, with a time limit for each file and, on Linux only,
  a limit of 2 GiB of address space (macOS does not enforce one, so there a crafted PDF can take
  more memory). The ZIP itself, text files and Word files are read in the web process. Each of the
  (at most two) ZIP files being read has a process of its own.
- **A database import's account is the real boundary.** The query is one statement in a
  read-only transaction with a time limit, which does not stop functions with side effects or
  file access by a privileged account: give each connection a read-only account. A query's
  text, and the database's message about it, are visible to everyone who can read the project.
  An import holds one of the short-job slots while its query runs (up to `timeout_secs`), so
  several long queries make predictions and explanations wait. Rows are read in batches, but
  one row is received whole before it is refused: a single huge value (up to about 1 GB on
  PostgreSQL, `max_allowed_packet` on MySQL) takes that much memory, in each import running.
- **An administrator can point Fione at any host the server reaches** by adding a database
  connection and testing it. The passwords added that way are encrypted in Fione's database,
  with a key derived from the secret key: whoever has both the database and that key (a copy of
  the data volume has both) can read them.
- **Datasets are loaded whole into memory** for training, batch prediction and Python modules
  (there is no out-of-core processing). Measured on a 16-core Mac, a training job peaked at about
  1.9 GB of memory for a 150 MB CSV (200,000 rows × 42 columns) and 2.5 GB for a 750 MB CSV
  (1,000,000 × 42); roughly 1.5–1.7 GB of that does not grow with the data (the libraries). Plan
  for at least 4 GB of RAM, and more for wider data or larger files. Linear, TextLinear and
  DeepLearning work on a one-hot encoded copy (up to 15 columns per text column, 8 bytes each, copied again
  per fold); when that copy would pass 100 million cells they are left out of the run, with a
  notice.
- **Cross-validation scores are slightly optimistic.** Boosting models stop early on their
  validation fold, and the ensemble's weights are chosen on the same out-of-fold predictions it
  is scored on. The leaderboard's ensemble row and the star rating inherit this; test data held
  back from training gives the honest number. On a few hundred rows the score can be much too high, and the same fit
  repeated can differ by about as much; a notice says so.
- **A date that cannot be read is treated as missing, without a notice**, in every prediction:
  What if, contributions, batch predictions, the MCP `predict` tool and Fione Serving.
- **The range of a regression prediction is not a guarantee.** On rows like the training ones,
  about 9 in 10 true values fall between `predict_lower` and `predict_upper`; the width is the
  same for every row, so it is too wide where a value is easy to predict and too narrow where it
  is hard. It is measured on the cross-validation predictions that also picked the settings and
  the ensemble, so it can be a little narrow, and with few rows the share inside differs much
  from one training to the next. It does not cover rows unlike the training ones, such as later
  periods or new groups of related rows when no `time_column` or `cv_group_column` names them,
  and `get_predictions` over MCP does not return it. There is no range for classification, a
  quantile, a survival score, `rounded_qwk`, a model with a `time_column` (how far off it is
  changes over time), or fewer than 9 training rows or groups of `cv_group_column`.
- **The engine uses about two thirds of the maximum run time** in practice (search and final
  refit leave budget unused). For data with text columns, the late TextLinear candidates
  (TextLinearWide, TextLinearChar, TextLinearPlain) run after the other families, in 15% of the
  search time kept for them (taken from the other families, not TextLinear) plus what the others leave unused, so a very short run may not try
  them; they are scheduled within the search time and do not use the time kept for the final
  refit, except that a fold fit already running when the search time ends is not interrupted
  (as for every family). For a regression ranked by MAE, MEDAE or SMAPE the median variants of the
  boosting families (LightGBM_L1, XGBoost_L1, CatBoost_L1) are late candidates too and share
  that time, so LinearWide may be skipped on a short run. LinearBoost (a linear model with small
  trees boosted from its margin) is a late candidate of every table, so these 15% are kept for it
  also where there is no text; it runs after the text candidates and LinearWide, before the median variants, and takes what they leave. LinearOpen (LinearBoost on numbers that are not clipped; the other linear models clip each number to 5 standard deviations, which flattens the line where a target follows a number with outliers) is a late candidate of a regression on a table that has a number past that clip; it runs right after LinearBoost. LinearValues (LinearBoost whose linear model also has a 0/1 column for every value of the categorical columns and of the numbers whose values repeat) is a late candidate of a table with a number that has 3 to 20,000 values and on average 20 rows or more for each (not counting a column of up to 30 whole numbers or one read as a code, which are read value by value already, nor a date written as a number, the time column or a column that moves with it); it runs after those two with a share about as large as LinearBoost's, so where it applies LinearBoost gets noticeably less time. LinearSpline (a linear model with a piecewise linear curve for each number that has many values) is a late candidate of the tables that have such numbers; it runs after those and takes what is left, except for a regression ranked by MAE, MEDAE or SMAPE, where the median variants follow it and it gets a very small share of that time. TextLinearChar is left out for more than about 5 million characters of
  text and for a text column without spaces, TextLinearPlain when no derived feature was added,
  and a late candidate whose model would be over the size limit is not run.
  For a regression whose target is 0 or more and often exactly 0, the
  Tweedie variants of the boosting families (LightGBM_Tweedie, XGBoost_Tweedie, CatBoost_Tweedie)
  are late candidates too: they share that time, so on a short run some of them, or of the other
  late candidates, may not be tried.
  After them an extra candidate runs: LightGBM_Extra, LightGBM whose trees cut at random thresholds. It has no time kept for it and takes only the search time still left when it comes, so a run that used its search time before it does not run it. Then, while search time is left, the families that have a model (not Linear or the text models) are searched again, up to three more passes, each with other seeds; the best trial of a pass joins the candidates as the next `Family#N`. A table on which every family stops by itself after about 20 trials without gain therefore uses its search time instead of a third of it, and a run takes longer. With a `cv_group_column` there are no further passes: the score over groups can vary much with which groups are held out, so more candidates chosen on it can score better in validation and worse on new groups.
- **LightGBM_Levels takes half of LightGBM's search time** wherever the table has a column of 3
  to 100 different whole numbers, also where reading it as a category does not help, as is
  likely on a small table. Where the search time runs short, LightGBM is then tried less.
- **On a heavily loaded machine the time budget buys fewer boosting rounds**; CatBoost is
  affected most.
- **Each model of the ensemble is kept to about 40 MB, and all of them to 90 MB.** A forest
  over that is cut to its first trees and a boosting model (LightGBM, XGBoost, CatBoost,
  LinearBoost, LinearOpen, LinearValues) to its first rounds, at least a fifth of them; its CV scores are then measured
  again with its fold models cut the same way, and the ensemble's weights chosen again. A model
  that cannot be cut so is dropped, with a notice. With many classes a boosting model grows one
  tree per class each round, so a long search on a large table may end with a cut model. On a table
  of more than 10 classes, a boosting family (LightGBM, its Levels variant, XGBoost, CatBoost) is
  not run after an earlier one whose fits were all cut by their time limit, when it would get no
  more time than that one had; the run says so (notice `family_skipped`), and the time goes to the
  families after it.
- **Extra training data costs every fold.** Each fold fits the extra rows too, so a large extra
  data set leaves time for fewer trials (the later candidates, such as the character n-grams, may
  not get a first trial); the proposal's run time and the check on the size of the views count
  the rows of the main dataset or all rows as noted in [Extra training
  data](quickstart.md#extra-training-data). Near copies of the main rows are not found, only
  exact ones.
- **TextEmbedding needs the vectors where it trains and predicts.** The `torch_lm` backend runs
  where torch, transformers and the model are (not in Fione's own container); elsewhere the cache
  must hold the vectors of every text, or training stops at the start and a prediction for other
  texts fails. The vectors of all rows stay in memory during a fit (a 2,560-wide layer takes
  about 5 KB a row as 16-bit numbers on disk and 10 KB as 32-bit numbers in the fit), and its
  trials are slow on many rows. Each model of `embedding_extra` adds its own vectors to the fit. One model is
  in memory at a time, so a prediction for texts that are not in the cache loads each model in
  turn, every time. It is a setting of the engine (`TrainConfig`, which the REST API passes
  through), not yet of the training form or the assistant.
- **Training and engine messages are in English** in the Japanese UI.

## Forecasting several periods ahead

- **The `forecast_rows` module reads the dates, the series columns, the target and the columns
  named in `known`.** A column in `known` must be settled before the date it describes (a price
  list, a planned promotion, a calendar). A value only measured afterwards (the number of
  customers) makes the score far too good, and is not there for the periods to forecast. The
  training screen and the proposed training configuration leave out a `known` column that
  repeats the target, and only such a column is reported as repeating it (on the data page, to
  the assistant and by the REST profile); one that only follows it closely
  (a multiple of it) stays in, with at most a warning. Other columns are left out. The series
  columns in `by` must never change within a series: one that does splits the series.
- **Dates must be whole days, evenly spaced, and one per period of each series.** There is no
  hourly forecast and no time counted in numbers. Data of working days only is read as daily:
  the weekends are empty periods, and they are forecast too.
- **One spacing for the whole table.** The period is the smallest step between two dates. A
  series with two or more dates needs two of them one period apart, so a weekly series among
  daily ones is refused, and so is a series that never has two periods in a row. A table where
  fewer than one step in ten is one period long is refused too (a stray date, or values too
  rare). A series of one date is forecast from it and adds no rows to learn from.
- **Set the time column when training.** The module cannot set it, and without it the score is
  far too good. Do not set a group column with it.
- **Cross-validation is somewhat optimistic for the later steps.** A validation part is
  predicted by models that learned from every value before its first date, which for a row
  several periods ahead includes values after what that row knew. Forecasting periods held out
  of the history gives the honest number.
- **Tree models do not predict beyond the values they learned from**, so a series that keeps
  rising to new heights may be forecast too low.
- **The rows to learn from number about the rows of the history times the horizon**, so a long
  horizon on a long history makes a large training dataset that takes long to train; a result
  over the module cell limit is refused.

## Explanations and leak warnings

- **Contributions of a calibrated model** are those of the probabilities before the
  temperature, with what the temperature changes shared among the columns in proportion to the
  size of their contributions. They still add up to the prediction.
- **A calibrated model needs this version.** An older installation refuses to import it (it does
  not know the setting), and an older serving image loads it without a warning and gives the
  probabilities without the temperature.
- **Contributions are approximations.** Each row's contributions (on the result page, through
  the API, in batch predictions and from Fione Serving) add up to the prediction (before it is
  rounded, for a model that predicts whole numbers), to rounding,
  in probability for classification and in the target's units for regression, not in log-odds.
  They start from each library's own TreeSHAP (LightGBM, XGBoost, CatBoost), from Saabas
  path contributions for RandomForest and ExtraTrees, from the exact coefficient times the
  distance from the training mean for Linear, LinearSpline and TextLinear (and for the linear part of LinearBoost, LinearOpen and LinearValues, whose trees use TreeSHAP; the values of a column summed too) (the words of a text column summed
  into one value per row) and from integrated gradients along the path from
  the training mean for DeepLearning, and are then converted to probabilities and combined over
  the ensemble; exact Shapley values exist only for each booster on its own, before that
  conversion. With more than two classes the conversion is a numerical path integral whose
  small remainder is shared out so that the sum stays exact.
- **Derived features** (see [Derived features](quickstart.md#derived-features)) count
  for the columns they read: a feature built from several columns (a sum, a missing-value count)
  splits its contribution and importance equally among them. Partial dependence is unaffected,
  because it varies the input column and recomputes every feature.
- **The choice of derived features uses the same rows as the cross-validation**, on different
  folds and with a strict rule, so the scores of a run are slightly optimistic, like the
  diagnostics. On small data a real but small gain (about 1 % of the loss) often does not clear
  the rule and the feature is left out. When the time for the choice is short, the search stops
  judging groups once what is left only covers the last check of the groups it has kept, and the
  groups it did not reach are listed as not judged; if the time runs out in the middle of the
  last check, the groups that passed but were not yet confirmed are dropped, unless they saved
  5 % of the loss or more, so short runs may add none. The gate judges on a sample of at most 20,000 rows and a
  small LightGBM, so a feature that only a neural network or a linear model would use is not
  found; target encoding and categorical crosses as categories are not built. The group size of
  an identifier counts training rows only, so a row of a training group counts itself and a new
  row does not, and rows that arrive later are not counted.
- **A text column with more than 200 distinct values is read by the models as how often each
  value occurs** (its share of the training rows); a name, a code or an id that is nearly unique
  therefore carries almost no signal by itself. Its parts and its text are read only through the
  derived features (and TextLinear for running text), when the choice of them keeps them. A value
  not seen in training gets the share of the rarest value in training, so new rows stay inside
  the range the models were fitted on.
- **Extra seeds make a model bigger and slower to predict.** Time left after the final refits
  buys up to four more refits of each boosting or forest member (with a time column of a
  DeepLearning one too); their predictions, importances and contributions are averaged, so each costs that many times more (the size limits still
  hold). Linear and TextLinear are deterministic and are not repeated.
- **One output is explained per row**: with two classes the second one (the last `p_` column),
  with more the predicted class (the API takes a `class_index` for another), for regression
  the value. Batch predictions and Fione Serving have no option for every class.
- **Explanations need a dataset.** The explain job (queued after each training unless
  `FIONE_EXPLAIN_AFTER_TRAINING` is `false`) and the curves computed on request use the
  model's training data. An imported model, or one whose training data was deleted, has none:
  choose a dataset with the model's columns under **Compute the explanation** on the
  **Explain** tab. Until then the web pages show only curves already stored for it.
- **What the explain job stores**: importance from the contributions of at most 1,000 rows
  (fewer for models with many classes × columns), sampled by class, and the partial dependence
  of the 10 most important columns. Each curve takes its grid from a 10,000-row sample and
  averages over 300 of those rows (fewer for wide models). A result above 1 MiB, which only
  very wide models or very long names reach, is trimmed: the least important columns beyond
  1,000 first, then the single-row (ICE) lines, then whole curves. Nothing marks a trimmed
  result.
- **Partial dependence grids** run from the 2nd to the 98th percentile, so a long tail (for
  example Adult's capital gains above about 15,000) is not shown. Numeric grids have no point
  for missing values; category grids do. Times with a time zone are shown in UTC. Category
  levels the model never saw in training can take places on a grid, and count as unknown
  there. A curve computed on request (a column without a stored curve, or the API) takes its
  grid as well as its rows from at most 300 rows (fewer for wide models), so its points can
  differ from those of a stored curve.
- **Long texts lower the number of rows an explanation reads**, since the features of a text
  cost by its length: about 4 million characters of values longer than 100 characters in one
  explanation. Partial dependence then averages over fewer rows (every grid point reads each row
  again), the explain job takes its importance from fewer rows, the rules are made from fewer
  (at least 21) and the result page explains fewer of its first rows.
  `POST /api/v1/models/{id}/contributions` answers 422 with the number of rows it takes. No text
  is cut. Where even the fewest rows hold over about 16 million such characters (partial
  dependence reads one row once per grid point, so a row of under a million can be too long), the
  web pages and the API refuse (422 in the API); the explain job reads them all the same. The
  rules have no job, so none are made from such data.
- **The rules of a very wide table come from a sample**: at most 10 million values of rows ×
  inputs (a column of categories counts once per category), but at least 20 rows.
- **The web process now loads models.** Before explanations, it never loaded a model file.
  Now it loads trusted models to explain on request: the reasons for the first 5 rows when a
  prediction's result page is opened, contributions of up to 100 rows, and the partial
  dependence of one column. Viewers can ask for these. Up to 2 models and 512 MiB of model
  files stay loaded.
- **Explanations asked for on the spot are computed one at a time** for the whole server.
  While one runs, up to four more wait, for 15 s at most; any others get a "busy" answer (HTTP
  503) at once, so one busy reader can delay everyone's. Models whose file is over 512 MiB
  (409), imports not vouched for (409), and models with too many rows × classes × columns
  for the request (422) are refused there and explained only by the explain job, which needs
  write access. The rows for one partial dependence curve come from the start of up to 8 parts
  of the dataset file; on a dataset with thousands of columns that read alone can take a few
  hundred MiB.
- **Explain jobs are listed with the other jobs**, but the dashboard's recent jobs leave them
  out.
- **Contribution columns in batch predictions** (**Explain each prediction** on the
  prediction form, `include_contributions` in the API): a `contrib_<column>` per model input,
  then `contrib_bias` (`contrib_bias_2` when an input is named `bias`), then `reason_1` to
  `reason_3` (the inputs that moved the row most, fewer for a model with fewer inputs) each with
  `reason_<i>_effect` (an effect of 0 means that input did not move the row); an input column whose name is taken is kept as `input_<name>`. Each row
  gains one float64 column per input plus one, and the reasons, so 100,000 rows of a 2,000-column model make about
  1.6 GB of output. At most 100,000 rows; the work runs on at most 4 threads (not Linear, TextLinear and
  DeepLearning, which use the numerical library's own), in chunks of at most 5,000 rows, and is
  much slower than a plain prediction.
- **Diagnostics** (the Metrics tab) come from the ensemble's out-of-fold predictions, so they
  are slightly optimistic, like the cross-validation scores. Above 200,000 rows they come from
  a random sample. A model has none when it was trained before they existed or imported
  without them, or when they could not be computed or took more than 256 KiB.
- **Only exact leaks are unchecked.** A column identical to the column to predict, whose
  value determines it, or whose values are paths under a folder named by it (the `path` of a ZIP
  of documents when `folder` is predicted), is left out of the EasyML defaults and of the assistant's training proposal
  (row IDs stay unchecked as IDs; of a `forecast_rows` table only its `known` columns are left out
  so). A column that only scores high stays checked, with a warning: one that predicts
  the answer on its own, one whose order or gaps follow the answer, one with a
  near-perfect correlation (|r| ≥ 0.99), and one that holds nothing (or one value) on most rows
  and its other values on rows of one answer only, at least 20 rows and 10% of that answer's
  rows but not all of them (who helped, filled in once the answer was known).
- **Leak scores are warnings and can be wrong both ways.** A strong legitimate column can be
  flagged, and a leak can be missed; no warning does not mean no leak. A column is flagged at a
  single-column AUC of 0.95 (R² 0.90 for regression) and 0.10 above the best column under
  that line, or at 0.99 in any case. So beside a column that already scores 0.89-0.95, only a
  score of 0.99 warns: a copy of the answer with 1% of its values wrong (0.987, measured beside
  the breast cancer dataset's columns) goes unreported. A column that is zero for every row of one class
  and for some rows of the other (an amount filled in for 80% of the positives) scores at most
  0.90, and is flagged by its values instead, as above; one whose values mark under 10% of a
  class (a sparse number on a few rows) is not. Regression leaks are mostly missed below about
  5,000 rows.
  Targets with more than 100 classes get no score at all, and the screens do not say so; only
  the exact checks run. Scores use at most 10,000 rows, datasets under 200 rows are not
  scored, and after 3 s the check stops and says that some columns were not scored.
- **A number computed from other columns is named, not left out.** For a number to predict that
  is above 0, the training proposal and the analysis page look for a number column and one or
  two category columns (of 2 to 300 values, 20 rows per combination on average) such that, within
  each combination of the categories, the target is nearly a fixed multiple of the column (an
  amount times the rate of its currency and period). They warn that the target looks like the
  column times a rate that depends on the categories when the categories explain 99% or more of
  the variation of the target's logarithm once the column's is taken off, and 90% or more of the
  variation of that ratio itself (so a column that is the target but for noise is not it), while
  the categories alone explain at most 90% of the target. One category is named if it is enough,
  else the best pair of the 8 best, if it leaves less than half of what the best one leaves. They
  try the 15 number columns most correlated with the target in logarithms, read at most 50,000
  rows and stop after a second: a search cut by its time budget is not kept in the cache, and a
  very wide table may go unchecked. They do not see a difference or a sum (see below), a rate with
  noise of 20% or more, or a target computed from three categories; they add nothing to
  `ignored_columns` (unchecking the columns in the analysis page removes the note), and name a target that is
  really a unit price times a quantity known at prediction time too. A training run does not look.
- **A target that two columns fix together is named, not left out.** For a target of 2 to 20
  values, the proposal and the analysis page look at the 12 columns of 2 to 10 values that leave
  the target least uncertain (a missing value counts as one) and warn that the target looks fixed
  by two of them when, in combinations of 20 rows or more that hold a single target value, they
  hold 99% or more of the rows of every target value (a rare value too), while neither column
  fixes it on every row alone (a match that needs both sides to say yes; a column that does so
  is named by the exact checks). They read at most 100,000 rows and stop after a second; they see no
  triple of columns, a combination with fewer than 20 rows, or a rule with noise, and add nothing
  to `ignored_columns`. A training run does not look.
- **A number target that two number columns multiply or divide to is named, not left out.** When
  the target varies (more than 20 values, at most half of the rows within 5% of its median), the
  proposal and the analysis page pair the 15 number columns most correlated with it in logarithms
  and warn that it looks like one column times the other, or one divided by the other (times a
  fixed number, so units do not matter), when 90% or more of the rows that hold all three above 0
  are within 5% of that, on 1,000 rows or more that differ in the three values (a price per area
  recorded on a third of the sales is enough). Up to 3 such pairs are named; a column that is a
  fixed multiple of the target alone (on half of those rows or more) is left to the exact checks. They read at most 50,000 rows and
  stop after a second; they do not see a sum (see the next item), a product of three columns or
  one with noise of 5% or more, add nothing to `ignored_columns`, and name a pair that is known
  at prediction time too (an amount as a quantity times a unit price). The analysis page notes a pair while both of
  its columns are checked. A training run does not look.
- **A number target that is the sum or difference of two number columns is named, not left out.**
  For a target of more than 20 values, the proposal and the analysis page warn when it is one
  number column plus or minus another (plus a fixed number) on 99% or more of the rows that hold
  all three, to within 0.1% of the target's standard deviation plus one and a half steps of the
  rounding of the recorded values, on 1,000 rows or more that differ in the two columns. They look
  at the first 60 number columns, read at most 20,000
  rows and stop after a second, name up to 3 pairs, add nothing to `ignored_columns`, and name a
  pair that is known at prediction time too. A training run does not look.
- **A training run names the columns the same check flags**, in a notice before the search:
  at most 5 of them, with the reason, and it never stops the run. The check runs on at most
  10,000 rows of the columns the models will read, within 5% of the time and 3 s, so on a table
  of thousands of columns the last ones may not be checked, and without a warning. A column
  named there is not named again by the notice for a near-perfect score.
- **A regression run scores its most target-like column as a prediction**, in a notice after the
  fit: the numeric column most correlated with the target, used as it is, scored with the metric
  that ranks the models, beside the model's score, on the validated rows where the column has a
  value. It is told when that column was named as a leak suspect (a copy of the target at an
  earlier time is one) or when the model does not beat it. A column whose squared error is half
  the target's variance or more is not on its scale and is not scored; a classification, a
  quantile and a survival fit get none.

## Deployment

- **One process only.** Run the `fione` service with one worker and do not scale it (see
  [Configuration](configuration.md#one-worker-process)).
- **The images are large**: about 1.65 GB (`fione`) and 1.7 GB (`fione-serving`), mostly the
  machine-learning libraries.
- **Release images are amd64 only.** On a version tag the release workflow publishes the
  `fione` and `fione-serving` images; on other platforms, build them from the repository. The
  workflow does not wait for the tests of the tagged commit: tag only commits whose CI has passed.
- **On Linux, XGBoost brings NVIDIA's NCCL library** (`nvidia-nccl-cu13`, about 350 MB of the
  `fione` and `fione-serving` images), although Fione trains on CPUs only. Its package metadata
  declares the licence `LicenseRef-NVIDIA-Proprietary`, while the licence file inside the
  wheel is a BSD-3-Clause-style text; the licence check reports it for review rather than as
  allowed. Review it before redistributing the images. The CPU-only `xgboost-cpu` package
  (Apache-2.0, no NCCL) has no macOS wheels, so it is not used.
- **Base images are pinned by tag, not by digest**, so a rebuild can pick up a patched base
  image.
- **Models are tied to the image tag.** Fione Serving loads only models trained by an image of
  the same tag, and a model trained by an older version is not guaranteed to load in a newer
  one.
- **Starlette is pinned below 1.11**: the upload handling uses Starlette internals that must be
  checked before allowing a newer version.

## The assistant and MCP

- **The assistant is off by default.** It needs a language model (`FIONE_LLM_PROVIDER`); MCP
  clients bring their own and need none in Fione.
- **Answers can be wrong.** The default Ollama model is small. Check results you rely on; a training
  it suggests runs only after a person confirms it.
- **Names, statistics and cell values reach the language model server.** Dataset and column
  names, statistics and example values (the most frequent values of a column, class labels,
  job messages) are sent with each question to the configured model; MCP clients never
  receive example values. A server outside this machine needs an administrator's one-time
  consent, and every chat user is warned.
- **Text from the data can steer what the assistant says, not what it does.** The assistant can only
  read and propose, and a proposal starts nothing until a person confirms it.
- **Calls to a real model's tools are checked only by an opt-in test.** The tests of the
  default suite use a fake server (`tests/llm` runs against a real one, by hand).
- **MCP takes an API token or an [OAuth](mcp.md#connecting-with-oauth) access token** (the same
  scopes and at most the user's rights as in the REST API), runs at most two tool calls at once
  and has no other rate limit. It is on by default, with the tools that change things;
  an administrator switches either off on the System page.
- **Signing in from an MCP client has limits.** It needs `FIONE_PUBLIC_URL` (`https`, or `http`
  on `localhost` or `127.0.0.1`). A client has to register itself (RFC 7591): Client ID Metadata
  Documents, which the specification also describes, are not supported (Fione fetches nothing
  from a client), and there are no clients with a secret or set up by hand. A client's name is
  whatever it says, and any program on the user's computer can ask with a loopback address.
  Fione has no token revocation endpoint (RFC 7009), so signing out in a client does not tell
  Fione; disconnect it on the Account page. A connection has no maximum age: it ends after 30
  days without a refresh. A client whose processes refresh with the same token at once ends its
  own connection. An administrator has no screen for other users' connections (resetting the
  password or deleting the user ends them). A client that lacks a scope is not asked to sign in
  again for it: connect it again to grant more. A web page of another origin cannot use it
  (Fione sends no CORS headers).
- **MCP cannot ask a person to confirm.** While its tools that change things are on, a client that holds a
  token with write access can queue training, prediction and module jobs, which use the server's
  CPU, create projects, add datasets (also from a query on a configured database), and cancel other users' running jobs in a project they
  can write to; asking for approval is up to the client (the tools say they change things).
  Text in names that the read tools return could push a client towards them, so keep that
  approval on. Give a client that
  must not start a training a token without the `train` scope, and one that must not change
  anything a token with only `read`. A one-time upload URL from `create_upload_url` is a credential for 15 minutes:
  anyone who holds it can add one dataset to that project, also after the token that asked for it
  has expired or been revoked (or its client disconnected), and a reverse proxy's access log
  records it (redact `/api/v1/uploads/` and `/api/v1/runs/` paths there). The one-time URL of `train_and_predict` is a credential too: for 15 minutes it takes one training file and one file to predict, and for the training time and an hour more it gives anyone who holds it that run's summary and predictions. MCP uploads of CSV text are limited to
  512 KiB, `predict` to 1000 rows and 32 KiB of result, and `wait_for_job` to 15 seconds per
  call; job messages are not sent over MCP.
- **A long conversation is shortened silently.** Only the newest part of it fits the model's
  context, so the assistant may not remember what was said earlier; start a new conversation for a
  new topic. A server whose real context is smaller than `FIONE_LLM_CONTEXT_TOKENS` cuts the
  prompt on its own, which Fione cannot see.
- **An answer that is running when Fione restarts is lost** (it ends as interrupted).
- **In Docker on macOS, Ollama runs on the CPU only**, so the provider's default address is the
  Ollama app on the host, which Compose reaches as `host.docker.internal`.
- **The Ollama image is about 3.8 GB and the default model about 8 GB.**
- **Conversations are stored unencrypted** in the database, and not even administrators can
  see them in Fione.
- **Abandoned requests to a misbehaving model server can hold connections** of the shared
  pool (about 100) until the server's own timeout; see [Configuration](configuration.md).
- **A server name without dots counts as local**, but a resolver's search domain can make it
  reach a remote host; see `FIONE_LLM_BASE_URL` in [Configuration](configuration.md).
- **The context warning on the System page appears only while the model is loaded**, because
  Ollama reports the context length of a loaded model only.

## Browser

- **Dark mode needs Chrome or Edge 123+, Firefox 120+ or Safari 17.5+** (CSS `light-dark()`);
  older browsers get the light theme only. There is no "follow the system" setting once the
  theme was switched by hand (clear the site data to reset it).
- **Japanese line breaking by phrase** (`word-break: auto-phrase`) needs Chrome or Edge 119+;
  other browsers wrap normally.
- **Sign-in needs JavaScript.**
- **The simple / detailed view is remembered per browser** (a cookie), not per user.

## 日本語の要約

- サーバー側でセッションを無効にできません（ログアウトはそのブラウザの Cookie を消すだけ。パスワード変更で全セッションが終了）。
- 管理者がパスワードを再設定しても、そのユーザーの API トークンは残ります。管理者用のトークン管理画面はありません。自分で作ったトークンは、有効期限を指定しない限り期限切れになりません。
- アップロードした Python モジュールはサンドボックスなしで、サーバーと同じ権限で動きます（アップロードは管理者のみ）。待機中のジョブは、実行時点のモジュールのソースで動きます。
- 管理者以外に見せるエラーメッセージからファイルのパスは消えますが、URL やホスト名は残ります。
- ブラウザからの CSV ダウンロードは、数式とみなされる文字（`=`、`+`、`-`、`@` など）で始まる文字列の前に `'` を付けます。API トークン（SDK）での取得と `train_and_predict` の予測結果は値を変えないので、信頼できない人のデータは表計算ソフトで開かないでください。
- 管理者ができるまで、セットアップトークンがログに残ります。S3 の認証情報は `docker inspect` で見えます。
- 実行中のジョブのキャンセルには最大 10 秒かかります。プロジェクトに属さないジョブは `GET /api/v1/jobs` に出ません。削除中にストレージが失敗すると、ファイルが残ることがあります。
- 全モデルのエクスポートは、プロジェクトごとに最新の 1 つだけ残ります。
- 3〜100 種類の整数の列がある表では、それらをカテゴリとしても読む LightGBM_Levels が、LightGBM の探索時間の半分を使います。小さい表などカテゴリとして読んでも効かない場合も同じで、時間が足りないと LightGBM の試行が減ります。
- エンジンは実際には最大実行時間の約 3 分の 2 を使います。文章の列があるデータでは、後発候補（TextLinearWide、TextLinearChar、TextLinearPlain）を、他のファミリーの後に、探索時間の 15%（TextLinear 以外のファミリーから取り分けます）と他のファミリーが使い残した分でだけ試します（最終リフィット用の時間には入り込みませんが、探索時間の終わりに実行中の分割の学習は中断されません）。TextLinearChar は文章が約 500 万文字を超えるときと、空白のない文章の列があるときは試さず、TextLinearPlain は派生特徴量が採用されなかったときは試さず、モデルがサイズ上限を超える候補も試しません。目的変数が 0 以上で 0 が多い回帰では、ブースティング系の Tweedie 版（LightGBM_Tweedie、XGBoost_Tweedie、CatBoost_Tweedie）も後発候補として同じ時間を使うため、短い実行では一部の後発候補が試されないことがあります。MAE、MEDAE、SMAPE で順位を付ける回帰では、ブースティング系の中央値版（LightGBM_L1、XGBoost_L1、CatBoost_L1）も後発候補として同じ時間を使うため、短い実行では LinearWide が試されないことがあります。LinearBoost（線形モデルの予測から小さな木をブーストする候補）はどの表でも後発候補なので、文章がない表でも探索時間の 15% がその分取り分けられます。文章用の候補と LinearWide の後、中央値版の前に実行され、それらが残した時間を使います。LinearOpen（数値を切り詰めない LinearBoost。他の線形モデルは各数値を 5 標準偏差で切り詰めるため、外れ値を持つ数値に目的変数が追従する場合は直線が頭打ちになります）は、その範囲を超える数値がある表の回帰の後発候補で、LinearBoost の直後に実行されます。LinearValues（線形モデルが、カテゴリの列と値が繰り返される数値の値ごとの 0/1 列も持つ LinearBoost）は、値が 3〜20,000 種類で 1 つの値あたり平均 20 行以上ある数値を持つ表の後発候補です（もともと値ごとに読まれる 30 種類以下の整数の列やコードとして読む列、数値で書かれた日付、時間の列とそれに連動する列は数えません）。この 2 つの後に実行されます。取り分は LinearBoost と同じくらいなので、当てはまる表では LinearBoost の時間がかなり減ります。LinearSpline（値の種類が多い数値ごとに折れ線の曲線を持つ線形モデル）は、そうした数値がある表の後発候補で、これらの後に実行され、残った時間を使います（MAE、MEDAE、SMAPE で順位を付ける回帰では中央値版が後に続くため、取り分はごくわずかです）。その後に追加候補の LightGBM_Extra（木の分割点をランダムに選ぶ LightGBM）が、探索時間が残っているときだけ、その残りの時間で実行されます（取り分は設けないので、探索時間を使い切った実行では試されません）。学習やエンジンのメッセージは日本語画面でも英語です。
- 追加の学習データは、すべての fold の学習に使うため時間がかかります。大きいと試行の数が減り、後発候補（文字 n-gram など）は最初の試行に届かないことがあります。提案の実行時間は追加データの行を数えません。主データの行とほぼ同じ内容の行は、完全に一致するものしか見つけられません。
- TextEmbedding は、学習と予測をする場所にテキストのベクトルが必要です。`torch_lm` バックエンドは torch、transformers、モデルがある場所（Fione のコンテナの中ではありません）で動き、それ以外ではキャッシュにすべてのテキストのベクトルがなければ、学習は最初に止まり、キャッシュにないテキストの予測は失敗します。学習中はすべての行のベクトルがメモリに載り（幅 2,560 の層で 1 行あたりディスクで約 5 KB、学習中は 32 ビットで約 10 KB）、行が多いと試行が遅くなります。`embedding_extra` のモデルを増やすと、その分のベクトルが学習中のメモリに載ります。メモリに置くモデルは一度に 1 つなので、キャッシュにないテキストの予測では、予測のたびに各モデルを順に読み込みます。設定はエンジン（`TrainConfig`。REST API はそのまま渡します）にあり、学習フォームとアシスタントにはまだありません。
- 複数期間先の予測（`forecast_rows` モジュール）は、日付の列、系列を識別する列、予測する数値の列と、`known` に指定した列を使います。`known` には、その日付より前に値が決まる列（価格表、予定している販促、暦など）だけを指定してください。後から測る値（来客数など）を指定するとスコアが大幅に高く出て、予測する期間の値もありません。目的の列の値を繰り返す `known` の列は学習画面と学習設定の提案で外します。目的の列の値を繰り返すと報告するのも（データの画面、アシスタント、REST のプロファイル）この `known` の列だけです。強く連動するだけの列（定数倍など）は入力に残り、警告が出るにとどまります（出ないこともあります）。そのほかの列は使いません。`by` の列は系列の中で値が変わらないものにしてください（変わると系列が分かれます）。日付は時刻のない日で、系列ごとに 1 期間 1 行、全系列で同じ間隔（日次、週次、暦の月次など）が必要です。間隔は日付の差の最小値です。日付が 2 つ以上ある系列は、その間隔で隣り合う日付が必要です（日次の中の週次の系列や、連続する 2 期間が一度もない系列は拒否します）。その間隔の差が全体の 1 割未満の表も拒否します。日付が 1 つの系列は予測だけして、学習用の行は作りません。時間単位の予測はできません。営業日だけのデータは日次として読み、土日は空の期間になって予測もされます。学習では必ず「行の時間順」（`time_column`）に日付の列を指定し、グループの列は指定しないでください（指定がないとスコアが大幅に高く出ます）。先の期間ほど交差検証はやや楽観的なので、直近の期間を除いた履歴から予測して実績と比べるのが正確です。木のモデルは学習した値を超える予測をしないため、伸び続ける系列は低めに予測されることがあります。学習用の行数はおよそ「履歴の行数 × 予測期間」になり、モジュールのセル数の上限を超える結果は拒否します。
- 確率を較正したモデルの寄与度は、較正前の確率の寄与度に、較正で変わる分を各列の寄与度の大きさに比例して配分したものです。合計は予測値に一致します。
- 確率を較正したモデルは、古いインストールではインポートできません（設定を認識できないため）。古いサービングイメージは警告なしに読み込みますが、較正前の確率を返します。
- 寄与度は近似です。各行の寄与度は予測値（整数を予測するモデルでは丸める前の値。分類では確率、回帰では目的変数の単位。log-odds ではありません）に丸め誤差の範囲で一致しますが、各ライブラリの TreeSHAP（RandomForest と ExtraTrees は Saabas、Linear と LinearSpline と TextLinear（と LinearBoost、LinearOpen、LinearValues の線形部分。木の部分は TreeSHAP。値ごとの列は元の列にまとめます）は係数×平均からの差、DeepLearning は平均からの積分勾配）を確率に変換してアンサンブルで合成したもので、厳密な Shapley 値ではありません。説明するのは 1 行につき 1 つの出力です（2 クラスでは 2 番目のクラス、それ以上では予測したクラス、回帰では値）。
- 交差検証のスコアは、数百行のデータではかなり高く出ることがあります。同じ学習を繰り返しても同程度ずれることがあり、その場合は通知でお知らせします。
- 派生特徴量（文字列の語と話題、件数、和・比、グループ平均など）は、元の列にまとめて寄与度・重要度を数えます。複数の列から作る特徴量は、それらの列に等分します。このバージョンで学習したモデルは、派生特徴量の有無にかかわらず、それより前のインストールで使わないでください（警告なしに読み込めますが、予測や説明が正しくなくなります）。派生特徴量を採用するかの判定は、交差検証と同じ行を（別の分割と厳しい基準で）使うため、学習のスコアはやや楽観的です。小さいデータでは損失の 1% 程度の本物の改善でも基準を満たさず、採用されないことがあります。
- 説明には学習データが必要です。インポートしたモデルや学習データを削除したモデルは、「説明」タブの「説明を計算」で、列のそろったデータセットを選んでください。説明ジョブが保存するのは、最大 1,000 行の寄与度による重要度と、上位 10 列の部分依存です。曲線のグリッドは 1 万行のサンプルから作り、そのうち 300 行（列の多いモデルではもっと少なく）で平均します。1 MiB を超える結果は、目印なしで削られます。
- テキストが長いと、説明が読む行数は少なくなります（テキストの特徴量は長さに応じて時間がかかるため）。1 回の説明で読むのは、100 文字を超える値の合計で約 400 万文字までです。部分依存はより少ない行で平均し（グリッドの点ごとに各行を読み直します）、説明ジョブの重要度とルールはより少ない行（ルールは最低 21 行）から作り、結果画面は先頭の行のうち少ない行だけに理由を付けます。`POST /api/v1/models/{id}/contributions` は、受け付ける行数を示して 422 を返します。テキストを途中で切ることはありません。最も少ない行数でも約 1,600 万文字を超える場合（部分依存は 1 行をグリッドの点の数だけ読むため、1 行が 100 万文字未満でも超えることがあります）、画面と API は断ります（API は 422）。説明ジョブはそのまま読みます。ルールにはジョブがないため、そのようなデータからは作れません。列が非常に多い表のルールはサンプルから作ります（行 × 入力で 1,000 万まで。カテゴリ列は値ごとに数えます。最低 20 行）。
- この環境が署名していないモデルを管理者が信頼して取り込むと、未確認の印が付きます。モデルのエクスポートが信頼済みとして戻るのは、このインストールが、信頼済みのモデルをエクスポートするときに署名の対象として信頼の印を書いた場合だけです。ファイルを編集しても印は付けられません。このインストールが署名した印のないエクスポート（未確認のモデルのもの、印なしで作ったもの）は、未確認として取り込みます。この印を知らないインストールは、印のあるエクスポートを拒否します。
- 部分依存のグリッドは 2〜98 パーセンタイルまでで、数値の列には欠損値の点がありません。時刻は UTC です。学習で見なかったカテゴリもグリッドに入ることがあります。その場で計算する曲線はグリッドも平均も最大 300 行から作るので、保存した曲線と点が少し違うことがあります。
- Web プロセスがモデルを読み込むようになりました（閲覧者の操作でも）。結果画面での先頭 5 行の理由、最大 100 行の寄与度、1 列の部分依存を、サーバー全体で 1 件ずつ計算します。待てるのは 4 件まで、最大 15 秒で、それ以外はすぐに「混雑」（HTTP 503）になります。読み込んだままにするのは 2 モデル・512 MiB までです。ファイルが 512 MiB を超えるモデル、信頼を確認していないインポート、行 × クラス × 列が多すぎるモデルはそこでは断り、書き込み権限が必要な説明ジョブでだけ説明します。列が数千あるデータセットでは、部分依存 1 回の読み込みだけで数百 MiB 使うことがあります。説明ジョブはジョブ一覧に出ますが、ダッシュボードの最近のジョブには出ません。
- バッチ予測で「各予測の内訳を含める」を選ぶと付く列は `contrib_<列>` と `contrib_bias`（入力に `bias` という列があると `contrib_bias_2`）で、その後ろに、行の予測を大きく動かした入力の名前 `reason_1`〜`reason_3`(入力が 3 未満のモデルではその数まで)と大きさ `reason_<i>_effect` が付きます(大きさが 0 の入力は、その行の予測を動かしていません)。名前がぶつかる入力列は `input_<名前>` になります。1 行あたり入力の列数 + 1 個の float64 の列が増え（2,000 列のモデルで 10 万行なら約 1.6 GB）、最大 10 万行、4 スレッドまで（Linear、TextLinear、DeepLearning は数値ライブラリ任せ）で計算するので、通常の予測よりかなり遅くなります。
- 診断（指標タブ）は学習時の out-of-fold 予測から作るため、CV のスコアと同じくやや楽観的です。20 万行を超えるとランダムサンプルから作ります。
- モデルの診断には学習データの値が含まれます（クラスのラベルと、回帰では学習行から抜き出した最大 2,000 件の実際の値とその予測値）。プロジェクトを読めるすべての人に見え、モデルのエクスポートにも入り、学習データを削除しても残ります。保存した説明も、カテゴリやクラスのラベルをデータセット削除後も保持します（エクスポートはされません）。モデルファイルとサービング用ファイルには診断は入りません。
- 診断を持つエクスポートは、診断の機能より前のインストールでは読み込めません（どちらもバージョン 20.0.0 で区別できません）。インポートは、有限でない数や float の範囲を超える整数（診断の中も含め、どこにあっても）、未知の項目や深すぎる入れ子を持つ診断を拒否するようになりました。
- リークとして既定でチェックを外す（アシスタントの学習の提案でも除外する）のは完全なもの（予測する列と同じ列、値で答えが決まる列、予測する列の値と同じ名前のフォルダーを含むパスの列（文書の ZIP で `folder` を予測するときの `path`））だけです（行の ID の列はこれまでどおり ID としてチェックを外します）。スコアによる疑い（単独で答えをよく当てる列、並び順や欠損が答えに沿う列、相関 |r| ≥ 0.99 の列。相関の列は以前はチェックを外していました）は注意を出すだけで、チェックされたままです。
- リークのスコアは注意であり、どちらの向きにも間違えます。強い正当な列が疑われることも、リークを見逃すこともあります。すでに 0.89〜0.95 の列がある場合は 0.99 以上だけが注意になり、値の 1% が違う答えのコピー（0.987）は報告されません。一方のクラスで常に 0 の列（もう一方の 80% だけ値がある金額など）は最大 0.90 で、報告されません。回帰のリークは約 5,000 行未満ではほとんど見逃します。101 クラス以上の目的変数にはスコアがなく、画面にもそう表示されません。200 行未満のデータセットは採点せず、3 秒で打ち切ると、採点しなかった列があることを表示します。
- 予測する数値が、ある数値の列に、いくつかのカテゴリ列で決まる率を掛けたものに見える場合（通貨と期間で決まる率を掛けた金額など）は、提案と分析画面が注意を出します（0 より大きい数値の目的変数、カテゴリは 2〜300 種類で組み合わせごとに平均 20 行以上、カテゴリが比の変動の 90% 以上、目的変数の対数の変動の 99% 以上を説明し、カテゴリだけでは 90% 以下しか説明しない場合）。目的変数と相関の高い数値列から 15 列、最大 5 万行を 1 秒まで探し、時間で打ち切った結果は保存しません（非常に列の多い表は調べないことがあります）。差や和、ノイズが 20% 以上の率、3 列で決まる率は見つけません。列は自動では除外されず、分析画面でチェックを外すと注意が消えます。学習の実行中は調べません。
- 予測する数値が、2 つの数値の列の積や比（の一定倍）に見える場合（面積あたりの価格に面積を掛けた価格など）は、提案と分析画面が注意を出します（値が 21 種類以上あり、中央値の 5% 以内の行が半分以下の目的変数で、3 つとも 0 より大きい行の 90% 以上が 5% 以内に収まり、その 3 つの値の組み合わせが 1,000 通り以上ある場合。単位は問いません）。目的変数と対数で相関の高い数値列から 15 列を組にし、最大 3 組を挙げます。最大 5 万行を 1 秒まで探します。どちらかの列だけで目的変数の一定倍に見える組（その行の半分以上）は挙げません。和や 3 列の積、ノイズが 5% 以上のものは見つけません。列は自動では除外されず、予測時にも分かる組（数量と単価から求めた金額など）も挙げます。分析画面では、組の両方の列がチェックされている間だけ注意を出します。学習の実行中は調べません。
- 予測する数値が、2 つの数値の列の和や差（に一定の値を足したもの）に見える場合も、提案と分析画面が注意を出します（値が 21 種類以上ある目的変数で、3 つとも値のある行の 99% 以上が「目的変数の標準偏差の 0.1% に、記録された値の丸めの刻みの 1.5 倍を足した幅」以内に収まり、2 つの列の値の組み合わせが 1,000 通り以上ある場合。先頭 60 列の数値の列を、最大 20,000 行、1 秒まで調べます）。`ignored_columns` には何も加えず、予測の時点で分かる組も挙げます。学習の実行では調べません。
- 学習は、同じチェックで疑われた列を、探索の前の通知で挙げます（最大 5 列、理由つき）。学習は止めません。チェックは、モデルが読む列の最大 10,000 行を、時間の 5%（最大 3 秒）以内で調べます。数千列の表では、後ろの列を警告なしに調べないことがあります。ここで挙げた列は、ほぼ満点のスコアの通知では重ねて挙げません。
- データの指紋は保存したファイルの指紋です。指紋が同じならデータは同じですが、同じ表でも、取り込む形式（CSV と Parquet など）や保存した Fione のバージョンが違うと指紋が変わることがあります。指紋を持たずに保存されたデータセットとモデルには、指紋も作成元も表示されません。
- バッチ予測は、学習データセットが残っている場合に限り、予測する行を学習の行と比べます（100 行未満の予測、インポートしたモデル、Fione Serving、`predict` は対象外）。両方のサンプルを、モデルが読む数値とカテゴリの列（同じジョブの他の通知が挙げた列を除く）で調べ、見分けるのに使った列を挙げます。予測は止めません。注意が出ても予測が誤りとは限りません（時系列の後の期間を予測する場合などは出ます）。確認そのものが失敗した場合は、ログに残すだけです。
- 負荷の高いマシンでは、同じ時間予算で学習できるブースティングの回数が減ります。いちばん影響を受けるのは CatBoost です。
- API トークンは、有効期限を指定しない限り期限切れにならず、スコープを外さない限りすべてのスコープを持ちます。最後に使われた日時は 1 分単位の精度で記録します。不要なトークンは無効にしてください。スコープは大まかで、`write` はユーザーのロールで行えるすべての変更を対象にします。トークンを 1 つのプロジェクトに限定することはできません。
- 操作履歴に残るのは、サインインしたユーザーの変更操作と、MCP クライアントのツール呼び出しです。画面・REST API・一度だけの URL での閲覧とダウンロード、何も保存しない計算(値を変えて試す、入力の探索、その場で計算する寄与度と部分依存)、失敗したサインインなど認証のない要求、Fione Serving の予測、ジョブを積んだ後の処理は残りません。データベースのファイルを扱える人は書き換えられます。ユーザーの削除の行に残るのは番号だけで名前はなく、MCP クライアントの接続と切断の行にはクライアント名がありません。
- Fione Serving は `FIONE_SERVING_API_KEY` を設定しない限りキーを求めません（キーは共有の 1 つだけで、呼び出し元ごとのキーや期限はありません）。予測のリクエストは同時に 16 件まで（それ以上は 503）ですが、1 秒あたりや呼び出し元ごとの制限はないので、必要ならリバースプロキシで設定してください。本文が 30 秒以内に届ききらないリクエストは 408 になります。寄与度を求めるリクエストだけは同時に 2 件まで（それ以上は 503）ですが、計算中はモデルを占有するので、通常の予測はその間待たされます。最大のリクエストでは約 100 MiB のメモリを使います。画面に出る `-p 8081:8080` はすべてのネットワークインターフェースで公開するので、このマシンだけで使うなら `-p 127.0.0.1:8081:8080` にしてください。サーバーは平文の HTTP なので、他のマシンに提供するときは TLS のリバースプロキシを前に置いてください。
- Excel のアップロードは先頭のシートだけを読み、数式は保存されている値として読みます（値を保存しないプログラムが書いたブックでは空のセルになります）。ブックの読み込みは Web プロセスで行い、同じ表の CSV よりずっと時間がかかります。Parquet の文字列の列は、すべての値が数でも文字列のままです（ファイルがそう宣言しているためです）。`DELTA_BYTE_ARRAY` で保存した文字列のリストの列は、読むまで大きさが分からないため、小さいもの以外は受け付けません。大きな `DELTA_BYTE_ARRAY` の文字列の列が多いファイルは数行ずつ読むため、100 万行で 1 分ほどかかることがあります。
- アップロードの上限は、アップロードから作られる表の大きさにも適用されます。短い CSV や Excel の行を埋める空のセルも数えるため、列がとても多く、ほとんどの行が短い表は、ファイルが上限よりずっと小さくても受け付けないことがあります。
- 文書の ZIP から取り出すのは各文書のテキストだけです。PDF はテキスト層のみ（OCR はしないので、スキャンしたページからは何も取れません）で、順序はファイルに保存されたとおりです。Word は `.docx` の本文のみ（ヘッダー・フッター・脚注・コメントは読まず、`.doc` は読めません）。画像は読みません。読まなかったファイルは理由ごとの件数だけを示し、名前は示しません。OS やエディターが加えるファイル（`__MACOSX`、`.` で始まる名前、`~$` のロックファイル、`Thumbs.db`、`desktop.ini`）は数えずに除きます。上限は、1 万ファイル、PDF と Word は 1 ファイル 100 MiB（Word 本文の XML は 20 MiB）、1 文書のテキストは 10 MiB、PDF は 1 ファイル 2,000 ページ・60 秒、ZIP 全体で 4 分、展開した文書とそのテキストはそれぞれアップロードの上限までです。展開するのは無圧縮と Deflate の項目だけです。開くのにパスワードが必要な PDF は読みません（印刷やコピーだけを制限したものは読みます）。PDF の行は他の文書の行の後に並びます。読み取りの間はアップロードのリクエストが開いたままなので、リバースプロキシが先に打ち切ることがあります（読み取りのタイムアウトを延ばしてください）。
- PDF は別のプロセスで解析し、1 ファイルごとの時間の上限と、Linux では 2 GiB のアドレス空間の上限を設けます（macOS は上限を適用しないため、細工した PDF がそれ以上のメモリを使うことがあります）。ZIP の展開、テキストと Word の読み取りは Web プロセスで行います。文書の ZIP は同時に 2 つまで読み込み、3 つ目はどれかが終わるまで受け付けません。
- 画像の ZIP（`.jpg`・`.jpeg`・`.png`。文書が 1 つでもあれば文書の ZIP として読み、画像は除きます）は、1 枚を 1 行にし、学習済みのネットワーク（DINOv2 ViT-S/14）が読み取る 384 個の数値だけを列にします。画像は中央の正方形だけを見るため（短辺を 256 ピクセルにして中央の 224×224）、横長や縦長の画像の端は見ません。上限は 1 枚 30 MiB と 5,000 万画素、ZIP あたり 1 万ファイルです。読み込みは CPU の 2 スレッドで行うジョブです。一度きりのアップロード URL、実行用 URL（`train_and_predict`）、`upload_dataset` は画像を受け付けません。Fione Serving は画像を読まず、特徴量の列を受け取ります。Intel Mac では ONNX Runtime がないため画像を読めません。
- データベースからの取り込みでは、接続に使うデータベースのアカウントが本当の境界です。クエリは 1 文だけで、読み取り専用トランザクションと制限時間のもとで実行しますが、副作用のある関数や、権限の強いアカウントによるファイルの読み書きは防げません。接続には読み取り専用のアカウントを使ってください。クエリの文面と、それに対するデータベースのメッセージは、プロジェクトを読める全員に見えます。取り込みはクエリの実行中（最長 `timeout_secs`）短いジョブの枠を 1 つ使うので、長いクエリが重なると予測や説明が待たされます。行はまとめて読みますが、1 行は丸ごと受け取ってから拒否するため、非常に大きな値（PostgreSQL で約 1 GB、MySQL では `max_allowed_packet` まで）が 1 つあると、実行中の取り込みごとにその分のメモリを使います。
- 学習・バッチ予測・Python モジュールはデータセット全体をメモリに読み込みます。16 コアの Mac で、150 MB の CSV（20 万行 × 42 列）で最大約 1.9 GB、750 MB の CSV（100 万行 × 42 列）で約 2.5 GB でした（うち約 1.5〜1.7 GB はデータの大きさによらない分）。メモリは 4 GB 以上を目安にしてください。Linear と DeepLearning は文字列列を最大 15 列に展開したコピー（分割ごとにさらにコピー）を使うため、そのコピーが 1 億セルを超えるときは、通知を出してこの 2 種類を実行から外します。
- CV のスコアはやや楽観的です（早期終了とアンサンブルの重みが同じ fold の予測で決まるため）。正直な数値は、学習に使わないテストデータで確かめてください。
- 数値の予測の幅（`predict_lower`〜`predict_upper`）は保証ではありません。学習データと同じような行では、実際の値の約 9 割がこの幅に入ります。幅はどの行でも同じで、当てやすい行には広すぎ、難しい行には狭すぎます。設定とアンサンブルを選んだのと同じ交差検証の予測から測るため少し狭めになることがあり、行が少ないと幅に入る割合は学習ごとに大きく変わります。学習データと違う行（`time_column` や `cv_group_column` を指定していない場合の、後の期間や新しいグループ）には当てはまりません。MCP の `get_predictions` は幅を返しません。分類、分位点、生存のスコア、`rounded_qwk`、`time_column` を指定したモデル（外れ方が時間とともに変わります）、学習の行や `cv_group_column` のグループが 9 未満のモデルには幅がありません。
- Linux では XGBoost が NVIDIA の NCCL ライブラリ（`nvidia-nccl-cu13`、イメージ内で約 350 MB）を取り込みます。パッケージのメタデータはライセンスを `LicenseRef-NVIDIA-Proprietary` としており、ホイール内のライセンス文は BSD-3-Clause 型です。イメージを再配布する前に確認してください（CPU 専用の `xgboost-cpu` は macOS 用のホイールがないため使っていません）。
- 1 プロセス・1 ワーカーで動かしてください。イメージは約 1.65 GB / 1.7 GB で、バージョンのタグで公開するのは amd64 版だけです（ほかの環境ではリポジトリからビルドしてください。タグは CI が通ったコミットにだけ付けてください）。ベースイメージはタグ固定で、ダイジェスト固定ではありません。
- 日付として読めない値は、どの予測（What if、寄与度、バッチ予測、MCP の `predict`、Fione Serving）でも通知なしに欠損として扱います。
- モデルはイメージのタグに結び付いています。古い版のモデルが新しい版で読み込める保証はありません。
- ダークモードは Chrome / Edge 123 以降、Firefox 120 以降、Safari 17.5 以降が必要です。ログインには JavaScript が必要です。簡易・詳細の表示はブラウザごとに記憶されます。
- アシスタントと MCP：アシスタントは既定でオフで、使うには言語モデル（`FIONE_LLM_PROVIDER`）が要ります。MCP クライアントは自分の言語モデルを使うので、Fione 側には要りません。答えは間違うことがあります（Ollama の既定のモデルは小さい）。学習の提案は人が確認して初めて動きます。名前、統計、セルの値の例は設定した言語モデルのサーバーに届きます（MCP には値の例を渡しません）。このマシンの外のサーバーには管理者の一度だけの許可が必要です。データ内の文章はアシスタントの発言を左右できても、動作は左右できません。実モデルでのツール呼び出しは opt-in のテストでしか確かめていません。MCP は API トークンか OAuth のアクセストークンを使い、同時 2 呼び出しまでで、他のレート制限はありません。MCP クライアントからのサインインには `FIONE_PUBLIC_URL`（`https`、または `localhost`・`127.0.0.1` の `http`）が要ります。クライアントは自分で登録します（RFC 7591）。Client ID Metadata Documents、クライアントシークレット、手動登録には対応しません。クライアント名は自己申告です。トークン失効のエンドポイント（RFC 7009）はないので、切断はアカウント画面で行ってください。接続に最長期限はなく、30 日間更新がなければ終わります。同じリフレッシュトークンを同時に使うと接続が終了します。管理者が他のユーザーの接続を扱う画面はありません（パスワードの再設定かユーザーの削除で終了します）。別のオリジンの Web ページからは使えません（CORS ヘッダーを送りません）。既定でオンで、変更するツールも使えます。管理者は システムページでどちらもオフにできます。変更するツールがオンのとき、書き込み権限のあるトークンを持つクライアントは学習・予測・モジュール実行のジョブを積めます（サーバーの CPU を使います）。また、プロジェクトの作成、データセットの追加（設定されたデータベースへのクエリからの追加を含む）、書き込める共有プロジェクトでの他のユーザーの実行中ジョブのキャンセルもできます。人への確認は MCP からはできず、クライアント側の承認に任されます（読み取りツールが返す名前の文章がクライアントを誘導しうるので、承認は有効のままにしてください）。学習を始めさせたくないクライアントには `train` スコープのないトークンを、何も変更させたくないクライアントには `read` だけのトークンを渡してください。`create_upload_url` の一度だけのアップロード URL は 15 分間は認証情報と同じで、持っている人はそのプロジェクトにデータセットを 1 つ追加できます（発行に使ったトークンが期限切れや無効になった後も同じです）。リバースプロキシのアクセスログにも記録されるので、`/api/v1/uploads/` と `/api/v1/runs/` のパスは伏せてください。`train_and_predict` の一度だけの URL も認証情報です。15 分間は学習用ファイルと予測用ファイルを 1 組受け取り、その後は学習時間と 1 時間のあいだ、持っている人にその実行の要約と予測を渡します。MCP で送れる CSV の文章は 512 KiB まで、`predict` は 1000 行・結果 32 KiB まで、`wait_for_job` は 1 回 15 秒までです。ジョブのメッセージは MCP では送られません。長い会話は古い部分から黙って省かれます（新しい話題は新しい会話で）。回答中の再起動でその回答は失われます。macOS の Docker では Ollama は CPU だけで動くため、ollama の既定のアドレスはホストの Ollama アプリです。Ollama のイメージは約 3.8 GB、モデルは約 8 GB です。会話は暗号化せずに保存され、管理者にも見えません。異常なモデルサーバーへの放棄された要求は、サーバーのタイムアウトまで共有の接続プール（約 100）を占めることがあります。ドットのないサーバー名は「ローカル」とみなされますが、リゾルバーの検索ドメインでリモートに届くことがあります。システムページのコンテキスト警告はモデルがロードされている間だけ出ます。
