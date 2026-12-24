# MCP

Fione serves tools to MCP clients (an AI tool such as Claude Code or Codex, or an editor that
speaks MCP): read-only tools, and tools that create projects, upload datasets, start jobs and
predict (see below). The client's own language model decides what to call; the tools, the
proposed training configuration and Join included, are Fione's own computations, so MCP needs no
language model in Fione and works with the [assistant](assistant.md) off. The endpoint is `/mcp`
on Fione's own port, for example `http://127.0.0.1:8080/mcp`.

**Behind a reverse proxy, block `/mcp` unless you want MCP clients outside your network.** The
Compose stack publishes Fione on `127.0.0.1` only.

## On and off

MCP is **on by default**, with the tools that change things. Nothing answers without a token:
an API token, which each person creates for themselves, or one that a client gets when its user
[signs in with OAuth](#connecting-with-oauth). A token never has more rights than its owner in
the REST API ([scopes and expiry](#token-scopes-and-expiry) limit it further). An administrator switches MCP, or only the tools that change things, off and on again on
the **System** page; the change applies to the next call, outstanding upload URLs included. The
server's settings set the limit: `FIONE_MCP_ENABLED=false` keeps MCP off and
`FIONE_MCP_WRITE_ENABLED=false` keeps the tools that change things off, whatever the System page
says (in `docker/.env` for Compose).

Each tool call the server runs is listed in the operation history, which administrators read on the
**Operation history** page: the tool, the user, the project and the arguments, without file
contents or rows.

## Connecting a client

A client connects with an API token, as here, or lets its user
[sign in](#connecting-with-oauth) instead.

1. Create an API token on the **Account** page.
2. Give the client the URL and the header `Authorization: Bearer <the token>`. Many clients take
   a configuration like this:

   ```json
   {"mcpServers": {"fione": {"type": "http", "url": "http://127.0.0.1:8080/mcp",
                             "headers": {"Authorization": "Bearer <your token>"}}}}
   ```

The client acts as the token's owner and sees the projects that person can read: it can list
projects, datasets and models and read their descriptions, results and explanations, and it can
get a proposed training configuration or Join back, which is not saved. With the tools that
change things off, it cannot start or change anything. It never receives example values. A token
acts as you, so keep it secret. At most two tool calls run at once.

## Connecting with OAuth

With OAuth a client needs only the address: the person who connects it signs in to Fione in a
browser and allows it, and no token is copied by hand. It follows the MCP authorization
specification; Fione is both the authorization server and the resource server.

1. Set `FIONE_PUBLIC_URL` to the address people and clients use, and restart. OAuth is off
   without it. It must be `https`, for example `https://fione.example.com`; plain `http` works
   only for `http://localhost:…` and `http://127.0.0.1:…`, for a client on the same machine
   (with Compose, `FIONE_PUBLIC_URL=http://127.0.0.1:8080` in `docker/.env`).
2. Give the client the URL `<FIONE_PUBLIC_URL>/mcp`, with no header. Use exactly that address
   (`localhost` and `127.0.0.1` are different ones): a client may refuse to sign in when the URL
   it was given differs from `FIONE_PUBLIC_URL`. The Account page shows it.
3. The client opens the browser. Sign in, check the name it gives itself and the address it
   returns to, choose what it may do, and select **Allow access**.

For Claude Code, add the server without a header and sign in:

```
claude mcp add --transport http fione https://fione.example.com/mcp
claude mcp login fione
```

For Codex, add the server to `~/.codex/config.toml` without a token and sign in:

```toml
[mcp_servers.fione]
url = "https://fione.example.com/mcp"
```

```
codex mcp login fione
```

On a machine without a browser, both `login` commands take `--no-browser`.

On the consent page, `write` and `train` can be unchecked ([scopes](#token-scopes-and-expiry);
`read` is always granted), and nobody grants more than their role allows. Fione cannot check a
client's name: allow only a connection you have just started yourself. The **Account** page
lists the connected clients and disconnects them. Changing or resetting a password disconnects
all of the user's clients, as it ends their sessions (API tokens keep working), and deleting
the user does too. A client of a user whose role is lowered can do no more than the new role.

The token a client gets this way opens `/mcp` only, never the REST API or the web pages. The
one-time upload URLs that its tools return work as they do with an API token.

For the authors of clients:

| | |
|---|---|
| Protected resource metadata (RFC 9728) | `/.well-known/oauth-protected-resource/mcp` (and without `/mcp`); a 401 of `/mcp` names it in `WWW-Authenticate` |
| Authorization server metadata (RFC 8414) | `/.well-known/oauth-authorization-server` |
| Registration (RFC 7591) | `/oauth/register`, public clients only (`token_endpoint_auth_method` `none`), up to 5 redirect URIs, `https` or `http` on `localhost`, `127.0.0.1` or `[::1]` |
| Authorization | `/oauth/authorize`: authorization code, PKCE with `S256` required; redirect URIs match exactly, but the port of an `http` loopback one may differ |
| Tokens | `/oauth/token`: a code lives 2 minutes and works once; an access token 1 hour; a refresh token 30 days and works once, returning the next one |
| Resource (RFC 8707) | `<FIONE_PUBLIC_URL>/mcp`; also assumed when a client names none |
| Scopes | `read`, `write`, `train`; a request without `scope` asks for all three |

A code or refresh token that is used a second time ends the whole connection, and the client has
to be connected again. A client that registers and is never allowed is forgotten after a day.
One address can register 20 clients an hour.

## Token scopes and expiry

A token has a set of scopes, chosen when it is created (on the **Account** page, or with
`POST /api/v1/tokens`); it has all of them unless some are left out. The same scopes apply to the
REST API, the [Python SDK](../sdk/README.md) and MCP. Scopes only take away: what a token may do
is also limited by its user's role and project access.

| Scope | What it allows |
|---|---|
| `read` | Looking at things, predictions that store nothing included. Every token has it. |
| `write` | Changing data: uploading, importing from a database, creating, deleting, running modules, batch prediction, explanation and export jobs, cancelling jobs, managing tokens. |
| `train` | Starting a training. `train_and_predict` needs `write` too. |

Creating or changing an account, uploading a Python module and importing a model need every
scope. A token that creates a token can give it no more scopes and no later expiry than its own.

Over MCP, a client is listed only the tools its token may call, and calling another one is
refused. The REST API answers 403 with the code `insufficient_scope`.

A token can be given an expiry (a date on the Account page, `expires_at` with a time zone in the
API); it is rejected from then on. The Account page and `GET /api/v1/tokens` show when each token
was last used, to within a minute. A one-time URL that a client got before its token expired or
was revoked keeps working for its own time limit.

## Claude Code

Claude Code takes the same URL and header:

```
claude mcp add --transport http fione http://127.0.0.1:8080/mcp \
  --header "Authorization: Bearer <your token>"
```

Codex reads the token from an environment variable:

```
export FIONE_TOKEN=<your token>
codex mcp add fione --url http://127.0.0.1:8080/mcp --bearer-token-env-var FIONE_TOKEN
```

## Starting jobs from an MCP client

While the tools that change things are on, the client also gets the tools below, as the
token's user. `create_project` (and `train_and_predict` without a `project_id`) needs the role of
an editor or an administrator; `train_and_predict`, `upload_dataset`,
`create_upload_url`, `import_from_database`, `start_training`, `retrain_model`,
`start_batch_predict`, `run_module`, `cancel_job` and `set_model_alias` need
write access to the project (an owner or editor, as for the REST API); the others need only read
access:

| Tool | What it does |
|---|---|
| `train_and_predict` | Returns one shell command that sends a training file and a file to predict, trains, and saves the predictions as a file (see below). |
| `create_project` | Creates a project the user owns and returns its `project_id`. |
| `upload_dataset` | Adds a dataset (type `train`, `test` or `predict`) from CSV text (or JSON Lines) sent inline, at most 512 KiB of UTF-8. |
| `create_upload_url` | Returns a one-time URL for a CSV, JSON, Excel (`.xlsx`) or Parquet file, as it is or compressed with gzip, or a ZIP of documents (one row per document: `path`, `folder`, `text`; `skipped` in the answer counts the files not read; not a ZIP of images, which is uploaded on the screen or with the REST API), of any size up to `FIONE_MAX_UPLOAD_BYTES`, counted unpacked (a JSON array up to 200 MB). |
| `import_from_database` | Queues a job that makes a dataset from one `SELECT` on a database of a [configured connection](configuration.md#importing-from-a-database); without `connection` it returns the names of the connections the project can use. The finished job's result has the `dataset_id`; a failed one's database message is on its job page, as job messages are not sent over MCP. |
| `start_training`, `start_batch_predict`, `run_module` | Queue a job and return its `job_id`. `list_modules` gives each module's parameters. |
| `get_job`, `wait_for_job`, `list_jobs` | Show a job's status and, once finished, its result (`model_id` of a training, `dataset_id` of a batch prediction); the newest 50 jobs. |
| `cancel_job` | Cancels a queued or running job. |
| `retrain_model` | Trains on another training dataset with the settings a model was trained with and returns its `job_id`; names stay where they are. |
| `set_model_alias` | Points a name such as `production` at a model; the model it left is kept to go back to. `list_models` shows each model's names, and `predict` and `start_batch_predict` take `model_alias` instead of `model_id`. |
| `predict` | Predicts 1 to 1000 rows now, given as objects; a number can come with its range, `predict_lower` to `predict_upper`: on rows like the training ones, about 9 in 10 true values fall inside it. |
| `search_inputs` | Searches for input values that make a model's prediction as high or as low as possible, or close to a value. |
| `get_predictions` | Reads the predictions of a finished batch prediction, in pages. |

They delete nothing, and no tool returns example values. Fione cannot ask a person to confirm, so the
client's own approval step is the only one: the tools are marked as changing things so that a
client asks. For a client that must not start a training, use a token without the `train`
scope; for one that must not change anything, a token with only `read`.

**Training and predicting in one command.** A client that has a shell and two CSV files, one
with the answers and one to predict, needs only `train_and_predict`: it takes the `target`
column, the file names and, optionally, `sort_metric`, `positive_class`, `time_column`, `ignored_columns`,
`id_columns`, `project_id` and `max_runtime_secs` (the training time, 120 seconds by default,
30 to 3600; a command that runs over 5 minutes makes a client with a 5-minute prompt cache pay for its context again), and returns a `command` for a POSIX shell with `curl`. The predictions file has the columns `predict`, then `p_<class>` of each class (a classification) or `predict_lower` and `predict_upper` (a number with a range), then the id columns (`id_columns`, or the ids Fione finds; every column of the file to predict when there are none); the summary names them. The files go as they are: a date column gives its weekday and month (and its hour, when it has a time of day) and, when the rows to predict are later, the time order; ids, empty and constant columns are left out. One run is enough; its warnings say how far the scores hold (the summary leaves out the advice of the warning that the test rows differ from the training rows, to leave a column out). A `time_column` that cannot order the rows, and names in `ignored_columns` or `id_columns` that the files lack, do not stop the run: it goes on without them (with the ids Fione finds, when none of the `id_columns` is in the file) and the summary has a `note:` line for each. With a time order, the summary says that later rows were validated after earlier ones. A target of several values goes as it is: the predictions have `p_<class>` for each class, and the summary gives the AUC of each class against the others (for up to 20 classes). `positive_class` names the value the goal asks for: the summary then says its AUC and its column first. The command sends both
files to a one-time URL, waits, saves the predictions as CSV (`predict`, `p_<class>` for
classification or the range of a number, and the id columns) and prints the validation scores, the columns used and left
out, and any warnings. It fails when the run does; running it again waits for the same run.
The tool is listed with `_meta` `anthropic/alwaysLoad`, so a client that defers tool schemas, such as Claude Code, has it without a search first.
The server's `instructions` give the steps as commands: call `train_and_predict` before opening any file; run the command and, in the same shell call, create the files the request asks for, only when its output has the line `validation on the training data:` (the scores are taken from it); finish with that one shell call.
The file to predict is stored as `test` data, so the proposed configuration leaves out the
columns it lacks or holds no value in. The id columns (at most 10, named or not) are, unless named, the columns only that
file has and the ids it has. The files are read as an upload URL reads them (gzip included). Rows and predictions go between the files and Fione; they do not
pass through the client's model. The URL takes the files for 15 minutes and once (a request
that starts no training does not use it up) and then reads that run's result for the training
time and an hour; both files together must fit `FIONE_MAX_UPLOAD_BYTES`. It needs no
credentials, so keep it private; as with upload URLs, redact paths that start with
`/api/v1/runs/` in a proxy's access log.

**Waiting for a job.** `wait_for_job` waits up to `timeout_secs` (default 10, at most 15) and
returns the job with `done` set to whether it has finished; call it again while `done` is
false. A waiting call holds one of the two MCP slots, which is why the wait is short. A job's
`message` is not sent over MCP: it is `null` and `message_hidden` is `true`; the status and
`get_training_events` tell what happened.

**Uploading a dataset.** `upload_dataset` is for small files. For a larger one, a client that
has a shell calls `create_upload_url` and sends the file with the `example` command it returns,
`curl -T file.csv '<url>'` (an HTTP PUT of the raw file; no credentials are needed, so keep the
URL private). The URL is valid for 15 minutes and for one successful upload: a failed upload (a
file that does not parse, a file over the limit) does not use it up. It begins with
`FIONE_PUBLIC_URL` when that is set, otherwise with the address of the request; behind a
reverse proxy set `FIONE_PUBLIC_URL`, so that the URL is the public one. The URL carries the
token: Fione's own logs and its access log hide it, but a proxy's access log records it, so
redact paths that start with `/api/v1/uploads/` there.

**What a batch prediction noticed.** For a batch prediction, `get_job` and `wait_for_job` add
`notices` when the rows to predict differ from the training rows: `columns_emptier` (columns
mostly empty that the training rows had filled in), `inputs_outside` (numbers outside the
training range), `categories_unseen` (values never trained on) and `rows_shifted` (a classifier
can tell the rows from the training rows, with its `auc`). Each names columns, with shares of the
rows where it has them, never a value. The result page shows the same.

**Predicting.** `predict` takes `rows`, each an object with a value for every column the model
reads (other keys are ignored; `null` is a missing value, and so is `""` in a text column unless
the training rows held `""`), and returns one prediction per row in order: `predict` and, for
classification, `p_<class>` for each class. A row unlike the training rows also has `warnings`,
a list of `{"column", "problem"}`: `unseen_value` (a text value the training rows never held, in a
column whose values repeat) or `outside_range` (a number below the least or above the greatest
training value). No value is named. The rows are not stored. The result must fit in
32 KiB; a larger request is refused with about how many rows fit, and for more rows you
upload a `predict` dataset, run `start_batch_predict` and read the result with
`get_predictions`. `get_predictions` returns `predict` and `p_<class>` only (not the range of a
number, and never the input values), `limit` rows at a time from `offset`; when the page is cut to fit 32 KiB, `truncated` is true
and the next page starts at `offset` plus the rows returned.

**Searching inputs.** (In the browser: **Search inputs** on a model's page.) `search_inputs` takes `vary`, the columns to search, each with a range
(`{"min": 0, "max": 10}`, with `"integer": true` for whole numbers) or with `{"choices": [...]}`
(at most 50 columns and 100 choices each), and `goal`: `maximize`, `minimize` or `closest` (with
`value`). For a classification, `class_name` names the class whose probability counts. Every
other column holds its value in `fixed`, else that of row `row` (from 0) of `dataset_id`, else a
typical value of the training rows (the most frequent category, else the median). It tries at
most `trials` rows (200 by default, up to 1000) within 10 seconds, and returns up to
`candidates` distinct inputs (5 by default, up to 20), the best first, each with the varied
values and the prediction; the values the other columns held are not sent over MCP. `warnings`
name a range, choice or held value that goes outside the training rows, where the model could not
be validated, and a column whose training range the model does not keep (a date, a duration or a
time). A candidate is what the model predicts for those values: it does not show that setting
them would have that effect. The REST API takes the same fields, without `project_id`, at
`POST /api/v1/models/{model_id}/input-search` (read access), and also returns the held values as
`held`.

The same step by step, for a client with a shell such as Claude Code:

1. `create_project` with a name.
2. `create_upload_url` for that project (`name`, type `train`), then `curl -T train.csv '<url>'`
   in the shell. The answer describes the dataset.
3. `describe_dataset`, then `propose_training_config` with the `target` column.
4. `start_training` with the proposed `config`, then `wait_for_job` with the returned `job_id`
   until `done` is true; the finished job's result has the `model_id`.
5. `get_leaderboard`, then `predict` with `rows` as objects,
   one value for each column the model reads.

An example with Claude Desktop, which has no shell: the same steps, but in step 2 call
`upload_dataset` with the CSV text in `csv_text` (at most 512 KiB). For more rows than `predict`
takes, call `upload_dataset` with type `predict`, `start_batch_predict`, `wait_for_job`, and then
`get_predictions` with the result `dataset_id`.

The result of `propose_join` has the keys `proposal` (`true`), `kind` (`join`), `config` (the
parameters of the Join module), `warnings` and `rationale`, with the warnings as below. Given
`time` and `other_time` (with `summarize`, and optionally `span`), `config` has them too, and
each row is then summarized from the other dataset's earlier rows only (see
[Joining datasets](quickstart.md#joining-datasets)).
`propose_first_join` takes the project and `target`, the column to predict, and has the same
keys and `dataset_id`, the base dataset it chose.

The result of `propose_training_config` has the keys `proposal` (`true`), `config`,
`ignored_suggestions`, `warnings` and `rationale`. Each warning is an object `{code, message, params}`: `message` is an English
sentence, and `code` with `params` name the warning in a form any language can be built from. Each entry of
`ignored_suggestions` is `{column, reason, code}`, with `reason` in English too.
