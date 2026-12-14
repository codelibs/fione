# Fione plugin for Claude Code and Codex

A skill, `fione-predict`, that trains a model from your table and predicts new rows on your own
Fione server, over [MCP](../../docs/mcp.md). Create an API token on the **Account** page of Fione
first ([scopes and expiry](../../docs/mcp.md#token-scopes-and-expiry)).

## Claude Code

The plugin connects the server too. In a session:

```
/plugin marketplace add codelibs/fione
/plugin install fione@fione
```

It asks for the MCP URL (`http://127.0.0.1:8080/mcp` unless you run Fione elsewhere) and the API
token. Change them later with `/plugin configure fione@fione`.

To sign in with [OAuth](../../docs/mcp.md#connecting-with-oauth) instead, install from a shell
with `claude plugin install fione@fione` (after `claude plugin marketplace add codelibs/fione`):
without a token the plugin adds no server. Then add the server yourself as that section shows.

## Codex

The plugin holds the skill; add the server yourself:

```sh
codex plugin marketplace add codelibs/fione
codex plugin add fione@fione
export FIONE_TOKEN=<your token>
codex mcp add fione --url http://127.0.0.1:8080/mcp --bearer-token-env-var FIONE_TOKEN
```

## Use it

Ask in your own words, for example: "Using customers.csv, which of the customers in
new_customers.csv are likely to cancel? Use Fione."

The AI tool sends your files to your Fione server. What it reads from the files and from Fione's
results also goes to the model behind the tool.
