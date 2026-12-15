# Scripting and automation

Pass `--json` to get machine-readable output instead of a formatted table. The
flag suppresses console formatting and writes exactly one JSON document to
stdout, newline-terminated. Log lines still go to stderr or the service log.
The default level is WARNING, so INFO lines appear only with `-v`. Add
`2>/dev/null` when you want stdout alone.

Every command accepts `--json` except `server warmup`.

Read `ok`, `error`, and the process exit code, plus any per-item results the
command returns. The [command reference](cli.md) lists each command's options.
This page lists the [exit codes](#exit-codes-and-error-strings).

Examples use the installed-tool form and call `vaultspec-rag` directly. If
vaultspec-rag is a project dependency, prefix each command with `uv run`; see
the [installation guide](installation.md) for lane selection, including the
standalone tool and no-install routes.

## Before you start

You need vaultspec-rag installed and a project indexed. See
[Installation](installation.md) for setup and
[Getting started](getting-started.md) for indexing your first project.

`search` and `index` talk to the running service. With `--port` unset, they
read the port from the discovery record (see
[Service discovery](service-discovery.md)); pass `--port N` to target a specific
service.
An unreachable service returns the `port_unreachable` error rather than
silently running the work in-process. Start the service with
`vaultspec-rag server start`. See [Service mode](service-mode.md) for the full
walkthrough and [Service discovery](service-discovery.md) for how the lookup
resolves.

## The envelope shape

Every `--json` response is one JSON object with `ok` and `command`, except
`install` and `uninstall`. Those two print the shared vaultspec envelope
(`schema`, `status`, `data`); see
[machine-readable output](installation.md#machine-readable-output). For every
other command, success includes `data`; failure includes `error` and `message`
and may retain partial results in `data`. Error envelopes may also carry `port`
or a `remediation` array.

`command` is an identifier for the operation rather than the command path you
typed, and it is not always the subcommand's name: `search` reports `search`,
but `server jobs` reports `service.jobs`. It is not stable across a single
command's outcomes either. `index` reports `index` on the dry-run envelope, and
one of its failure paths - an unreachable service port - reports `indexing`
instead. So match on it only against a value you have observed for the exact
command and outcome you are handling, and never assume the success and error
envelopes of one command agree.

Success, with most per-hit fields elided:

```json
{
  "ok": true,
  "command": "search",
  "data": {
    "request_id": "fccd0f1fb63343078dbc8f683aa314be",
    "results": [
      {
        "id": "audit/graph-embedding-round36-audit",
        "source": "vault",
        "title": "Round 36: Graph/Embedding Domain Audit",
        "score": 0.8315700888633728,
        "location": {
          "path": ".vault/audit/graph-embedding-round36-audit.md",
          "line_start": 41,
          "line_end": 52,
          "section": "Findings"
        },
        "text": {"preview_excerpt": "...", "indexed_chunk_text": "..."},
        "vault_record": {"doc_type": "audit", "feature": "gpu-rag-stack", "related": []},
        "file_on_disk": "matches_index"
      }
    ]
  }
}
```

`data` carries more than the hits, and two of its fields answer questions a
script would otherwise shell out for. `via` names what served the query, so a
run that quietly fell back to the local store is visible without checking the
service separately. `index_state` describes the index the query actually ran
against: `indexed_count`, the root it was built from, and `target_matches`,
which is false when the index belongs to a different tree than the one you
asked about. `search_type`, `query` and `summary` echo the request, and
`timing` breaks the run into phases.

Error. The capture below was taken against a service on port 8799, which is
not the default: an unreachable service on a stock install reports 8766.
The `port` field always echoes the port the CLI tried, so read it as the
one your own run used rather than as a number to copy.

```json
{
  "ok": false,
  "command": "search",
  "error": "port_unreachable",
  "message": "Service on port 8799 is unreachable. The CLI will not silently run search locally; start the service or re-run with --allow-fallback (one local user only).",
  "port": 8799,
  "remediation": [
    "vaultspec-rag server status",
    "vaultspec-rag server start",
    "rerun with --allow-fallback (one user only)"
  ]
}
```

## Parse a search with jq

With that shape in hand, a search reduces to one `jq` path:

```bash
vaultspec-rag search "graph rebuild race" --json \
  | jq -r '.data.results[].location.path'
```

`data.results` holds one object per hit, best first. Its keys are labels the
index attached to the hit, grouped by meaning; none of them is text found inside
the file, so a name such as `class_name` written in the indexed code never
reads as a label of the hit itself. Every hit carries:

- `id`, `source` (`vault`, `codebase` or `document`), `title` and `score`.
- `location`: where the hit is. `path` (relative to the project root),
  `line_start` and `line_end` (1-based, inclusive) of the shown text, `section`
  (the heading path, such as `Implementation > Migration`) for vault and
  document hits, `language` for code, and `anchor` and `native_locator`
  (`kind`, `value`, `end`: a page, a sheet) when the source has its own
  addressing.
- `text`: `preview_excerpt` is a short excerpt for display, and
  `indexed_chunk_text` is the full indexed source text of the matched chunk,
  verbatim, so you can judge relevance without opening the file.
- `file_on_disk`: whether the hit's file still holds the indexed text
  (`matches_index`, `changed_since_index` or `not_checked`), with
  `file_on_disk_reason` when it does not match or was not checked and the reason
  is known. See
  [check whether a returned hit still matches disk](search-and-index.md#check-whether-a-returned-hit-still-matches-disk).

Then the structures that apply to its domain:

- `enclosing_symbol` (code): the definition the chunk belongs to, read from the
  parsed source. `kind` is `module`, `namespace`, `class`, `function`, `method`
  or `nested_function`; `qualified_name` is the full name ready to read, such as
  `vaultspec_rag.indexer._ast_chunker._Packer._partition.cut_penalty`; `module`,
  `class_path` and `function_path` are its parts, and `syntax_node_type` the
  parser's node type. A module named by path is set off with `:`, as in
  `monitor/api/search:searchIndex`.
- `split_definition` (code): for a definition split across chunks, `part` of
  `part_count`, `definition_signature` (the definition's opening lines when this
  chunk lacks them), and `previous_part_lines` and `next_part_lines`
  (`{line_start, line_end}`) of its neighbours.
- `preprocessed_source` (code): `original_path` and `preprocessor_id` when a
  preprocess hook produced the text from another file.
- `collapsed_locale_variants` (code): locale variants of the file dropped as
  duplicates of this hit.
- `vault_record` (vault): `doc_type`, `feature`, `date`, `status` and `related`.
- `extraction` (document): `extractor_id`, `extractor_version`,
  `document_metadata` and `unit_metadata`.

A structure or field that does not apply, or whose value is unknown, is absent:
no field is ever `null`. Use `jq`'s `//` to default one, as in
`.enclosing_symbol.qualified_name // .location.path`.

The JSON Schema of one hit, with every field described, is
`src/vaultspec_rag/search/search_hit.schema.json`. It is generated from the
result models (`just gen-search-schema`), so generate client types from it
rather than restating the shape.

A code hit that continues a long function reads:

```json
{
  "id": "4f1c...",
  "source": "codebase",
  "title": "src/vaultspec_rag/indexer/_ast_chunker.py",
  "score": 0.71,
  "location": {
    "path": "src/vaultspec_rag/indexer/_ast_chunker.py",
    "line_start": 902,
    "line_end": 948,
    "language": "python"
  },
  "text": {"preview_excerpt": "        best = None ...", "indexed_chunk_text": "..."},
  "enclosing_symbol": {
    "kind": "nested_function",
    "qualified_name": "vaultspec_rag.indexer._ast_chunker._Packer._partition.cut_penalty",
    "module": "vaultspec_rag.indexer._ast_chunker",
    "class_path": "_Packer",
    "function_path": "_partition.cut_penalty",
    "syntax_node_type": "function_definition"
  },
  "split_definition": {
    "part": 2,
    "part_count": 3,
    "definition_signature": "        def cut_penalty(row: int) -> int:",
    "previous_part_lines": {"line_start": 880, "line_end": 901},
    "next_part_lines": {"line_start": 949, "line_end": 970}
  },
  "file_on_disk": "matches_index"
}
```

For a vault hit, `text.preview_excerpt` is the passage that best answers the
query, up to about 1,200 characters, and `location.line_start`/`line_end` give
the file lines that hold it. `indexed_chunk_text` is the record's best-ranked
chunk, and the excerpt can come from the next best one instead. Read those
lines, not the whole record:

```bash
vaultspec-rag search "why was an idle timeout rejected" --type vault --json \
  | jq -r '.data.results[].location | "\(.path):\(.line_start)-\(.line_end)  \(.section // "")"'
```

A vault index built before these fields existed reports `full_reindex_required`
until it is rebuilt with `vaultspec-rag index --rebuild --type vault`; until
then its hits carry no line span and an excerpt cut from the start of the chunk.

## Detect success vs error

`ok` is `true` on success and `false` on error. Gate further work on it:

```bash
out=$(vaultspec-rag search "graph rebuild race" --json)
if ! echo "$out" | jq -e '.ok' >/dev/null; then
  echo "$out" | jq -r '.error + ": " + .message' >&2
  exit 1
fi
```

That gate is right for the commands that answer a question, such as `search`
and `index`. It is not the whole verdict for the diagnostics. `server doctor`
sets `ok` from whether the dependencies and the service are ready, and the exit
code folds in every axis at the worse severity: not ready - no service running,
a dead or stale daemon, or any blocking dependency - exits `1`, and so does a
declared-versus-observed mode mismatch or a running daemon from another release;
a version floor violation exits `2`; only every axis ready exits `0`. So a host
whose dependencies are all ready and whose install mode has drifted reports
`ok: true` and still exits `1`. Gate a diagnostic on its exit code, and read
`ok` for what it says.

For index migration, a failed collection makes the command fail. Inspect
`data.results` to distinguish copied collections from skipped ones. See the
[migration result contract](cli.md#server-storage-migrate).

The `message` field is written for people and gets reworded. Branch on the
`error` code:

```bash
case $(echo "$out" | jq -r '.error // empty') in
  port_unreachable)   echo "service unreachable; retry or start it";;
  local_store_locked) echo "another process holds the lock, aborting"; exit 1;;
  stopped)            echo "service not running, start it first"; exit 3;;
  "")                 echo "ok";;
esac
```

`port_unreachable` is retryable and exits `1`. For `search` you can also pass
`--allow-fallback` to run in-process against the on-disk store under
`.vault/data/`. `index` has no `--allow-fallback` flag: an unreachable service
is a hard failure there, and its `remediation` array lists only `server status`
and `server start`. To index locally on purpose, use `index --borrow-gpu`. It
takes a borrower lease, pauses a compatible running service, and runs the work
in this process.

## Indexing returns when the job is admitted, not when it finishes

With a service running, `vaultspec-rag index` hands the work to the service as
a background job and returns immediately. `ok: true` means the job was
admitted. It does not mean anything has been indexed:

```json
{
  "ok": true,
  "command": "index",
  "data": {
    "via": "service",
    "source": "combined",
    "outcome": {"ok": true, "partial": false, "status": "queued", "domains": {}}
  }
}
```

Note `"status": "queued"`. A script that reads that response as "indexing
succeeded" will pass while indexing is still running, and will keep passing if
the job later fails.

To watch the work itself, poll `vaultspec-rag server jobs --json` and read
`data.jobs[]`, where each job carries `id`, `state`, and a `progress` object
with `step`, `completed`, and `total`. `progress` can be `null`, for example
before a job starts. To check the result instead, read the
index counts with `status`, as
[the CI example](#worked-example-gate-ci-on-index-health) does.

## Worked example: gate CI on index health

Fail the build when the code index is empty, which usually means misconfigured
ignore globs or source roots.

Ask `status` for the index counts. It reports what is stored, so it answers the
question `index` leaves open: did the work finish?

```bash
#!/usr/bin/env bash
set -euo pipefail

out=$(vaultspec-rag status --json)

if ! echo "$out" | jq -e '.ok' >/dev/null; then
  echo "status failed: $(echo "$out" | jq -r '.error')" >&2
  exit 1
fi

code_chunks=$(echo "$out" | jq '.data.code_count')

if [ "$code_chunks" -eq 0 ]; then
  echo "code index is empty; check ignore globs and source roots" >&2
  exit 1
fi
```

`status --json` also reports `vault_count` and `document_count`, the
`installation` (role, hardware and compute capability), the project's
`features`, and storage details. Gate on whichever domain your project
populates. A repository with no preprocessing hooks configured has
`document_count` at `0` legitimately, and `document_count` can be `null` when
the count is unavailable, so test for `null` before you compare it. The compute capability is a stable token
such as `ready`, `cpu_only_build` or `not_applicable`, so a script can tell a
broken GPU environment from a client that needs none.

## Exit codes and error strings

The exit code is the coarse signal; the `error` string names the specific
failure.

| Code | Meaning                                                    |
| ---- | ---------------------------------------------------------- |
| `0`  | success                                                    |
| `1`  | generic failure, including `port_unreachable`              |
| `2`  | usage error, such as an option the command does not accept |
| `3`  | service stopped                                            |
| `4`  | service crashed or divergent                               |
| `5`  | service starting: models loading, not yet serving          |

`install` and `uninstall` add one meaning to `2`: the run completed but
skipped a step it required consent for, such as the PyTorch configuration
patch nobody was there to approve. A failed install exits `1` like any other
failure. See [installation](installation.md#machine-readable-output).

An unattended install, or one run with `--yes`, never approves the MCP server's
launch. It completes, leaves the server unenrolled, and says so. Run
`vaultspec-rag install` once at a terminal to review and approve the launch;
later unattended installs then enroll it. To approve ahead of a first unattended
run, see [MCP](mcp.md#install-the-mcp-server).

Code `5` is retryable; wait and re-run. The `error` field carries a code such
as `port_unreachable`, `local_store_locked`, or `stopped`. The table above is
the list of exit codes. The [CLI reference](cli.md) lists each command's
options.

## Automatic re-indexing

A watcher keeps the index fresh, so a scripted pipeline does not need to call
`index` on every run. The running service re-indexes incrementally as files
change, and it is on by default. For headless or containerized deployments, set
`VAULTSPEC_RAG_WATCH_ENABLED=0` to run pull-only. Inspect and tune it with the
`vaultspec-rag server updates` verbs. See [Service mode](service-mode.md) for
the watcher in full and [Configuration](configuration.md) for the environment
variables.

## Where to go next

- [Getting started](getting-started.md) walks through indexing a project and running a first search.
- [Service mode](service-mode.md) covers running the background service and its watcher.
- [CLI reference](cli.md) lists every command and its flags.
- [Configuration](configuration.md) covers the environment variables and tuning knobs.

For anything else, see [Support and license](../README.md#support-and-license) in the
repo README.
