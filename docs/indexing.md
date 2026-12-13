# Indexing and retrieval internals

This page explains how vaultspec-rag turns vault documents and source files
into a searchable index, and why each part of the retrieval path is shaped the
way it is. This page is for operators who want to understand the trade-offs
behind the defaults, tune performance, or diagnose index health. For the
commands that drive indexing and search, see the
[search and index guide](search-and-index.md). If you have not run vaultspec-rag yet, start with the
[installation guide](installation.md) and the
[getting started tutorial](getting-started.md). For the vocabulary used here, see
the [glossary](glossary.md). For the system-level picture,
see the [architecture overview](architecture.md).

## Overview

Every indexed item is stored as two complementary vectors in
[Qdrant](https://qdrant.tech):

- A **dense** vector (1024 dimensions, float32) captures semantic meaning in a
  continuous space, so a query matches conceptually related text even when the
  words differ.
- A **sparse** vector (SPARSEUP vocabulary weights) captures term-level
  importance, so exact and rare terms stay discriminative the way keyword search
  expects.

Dense retrieval is strong on paraphrase and weak on rare tokens; sparse
retrieval is the inverse. Keeping both is what lets one query satisfy both kinds
of intent.

At query time vaultspec-rag encodes the query both ways, merges the two result
lists, and reorders the top of the merged list with a slower model. See
[hybrid search with fusion](#hybrid-search-with-fusion) for how that works.

## Indexing pipeline

The pipeline is shaped around two hard constraints: tree-sitter holds the GIL
(global interpreter lock), and the project has one GPU. Each of the following stages exists to honor one of those.

The vault indexer scans every `.md` file under `.vault/` through core's
`scan_vault`, reads the frontmatter and H1 heading, and embeds the title and
body together. It records each file's blake2b content hash in `index_meta.json`,
so an unchanged file is skipped on the next run by comparing hashes alone. A
writer lock serializes concurrent `full_index` and `incremental_index` calls,
because MCP, CLI, and the automatic-update watcher can all trigger indexing at
once and must not race each other's metadata snapshots.

Code and document discovery share one immutable, versioned policy snapshot. Ignore rules
win first. Ordered project rules can then explicitly assign a path to `code` or
`document`; otherwise the named source profile admits only its conventional source
formats. Directory names are not ownership signals, and parser capability alone does not
admit a file. This keeps arbitrary data and binary inputs out of `--type code` unless the
project deliberately routes extractor output there.

Where an admitted code format has a tree-sitter grammar, an AST (abstract syntax tree)
chunker splits source along its definitions, so a chunk never spans two functions or
classes. Each chunk is an exact run of whole source lines, and records where it sits:
`module_path`, `class_name` (the path to the innermost enclosing class, such as
`Outer.Inner`), and `function_name` (the path of functions below that class, such as
`_partition.cut_penalty` for a closure inside a method). Nested definitions are fully
qualified in every language: a class defined inside a function `build` reads
`build.Local`, and `class_name.function_name` is always the full qualified name. Every file has a `module_path`: its location read the way the
language imports it (`pkg.sub.mod` for Python, `crate.module` for Rust,
`monitor/api/search` for TypeScript, JavaScript, C, C++, Ruby and shell, the package
directory for Go), combined with any namespace the file declares. Java, Kotlin and C#
take the declared package or namespace and fall back to the path only when there is
none.

A function longer than the chunk budget splits into the fewest chunks that fit,
balanced in size and cut between whole statements, preferring blank lines between
statement groups over cuts inside a nested block. Each part records `part` of
`part_count` and the line ranges of its neighbours (`previous_part`, `next_part`), so
the adjacent piece can be fetched directly. A part that starts mid-body carries the
definition's opening lines in `signature`. That is context only, and the chunk text
stays an exact slice. The embedding of every part includes its module, class, function
and signature, so a piece from the middle of a long function is still found as part of
it. Classes and namespaces always split by member, so every method is its own chunk.
Search results present these stored labels as a hit's `enclosing_symbol` (with its
`kind` and ready-to-read `qualified_name`) and `split_definition`, set apart from the
chunk's text; [automation](automation.md#parse-a-search-with-jq) lists every field.
The `func:` and `class:` query tokens and the `--function-name` and `--class-name`
filters still match the stored `function_name` and `class_name`. Conventional text source
without a grammar uses a
structure-aware splitter. Extractor-owned document input bypasses the source decoder and
enters the independent document pipeline only after versioned output validation.

The policy names its source-admission behavior so upgrades cannot silently widen a scan:

| Source profile     | Admission without an explicit route                                |
| ------------------ | ------------------------------------------------------------------ |
| `conventional-v1`  | Known conventional source extensions enter the `code` domain       |
| `explicit-only-v1` | Nothing enters code or document unless the caller assigns an owner |

`conventional-v1` is the default, and it is the only profile a shipped install runs.
No environment variable, flag, or config key selects `explicit-only-v1`. The indexer
honours it only when a caller supplies a policy. The table describes the admission
contract the fingerprint records, not a choice available at the command line.

The fingerprint covers the selected profile, ordered routes, preprocessing targets and
versions, ignores, decoder policy, and schema versions. Code and document generations are
fingerprinted independently. Invalid profiles, targetless legacy rules, unknown targets,
or conflicting ownership fail before mutable index resources are opened.

Chunking runs in a spawn-based, CPU-only process pool because tree-sitter holds
the GIL for both parse and traverse, so threads give no speedup - separate
processes do. The workers import only the chunking modules and never initialise
torch or an accelerator, which keeps the selected device free for encoding and
avoids multi-second per-worker startup. In auto mode the pool only activates once the total source size crosses
8 MiB, the measured point where parallelism starts to pay for its process
overhead; below that, chunking stays in-process.

Encoding runs on a single accelerator consumer thread that owns the compute lock
and drains a bounded queue the chunk producers refill. One thread is correct
because a single selected device has no useful compute-to-compute overlap to
exploit here - a second consumer would only contend with the first. The real
parallelism is CPU-produce against accelerator-consume, and that is exactly what the
queue captures. Each content kind has independent metadata and generation identity over a
shared durable run ledger. A file is published as converged only after its chunks,
deletions, metadata, schema evidence, and generation finalization are durable. Interrupted
runs resume from the final unconfirmed unit; retryable extraction and decode/chunk
failures remain visible obligations instead of being hidden behind a content hash.

## Models

vaultspec-rag loads three models on the accelerator selected at startup: CUDA
when available, otherwise Apple silicon MPS. They do not all arrive at once. The
dense model loads when the embedder is built; the sparse model loads with it
unless sparse vectors are disabled, in which case it is never placed on the
device at all; and the reranker is lazy, loading on its first use.

Where that lands depends on how you run. The background service pays all three
at startup - it loads the encoders and then calls the reranker explicitly, which
is the `loading the reranker` stage its start spinner names - so searches after
that are uniformly warm. Run a command in-process instead, without a service,
and the reranker arrives on the first search that needs one, which is why that
search can take several seconds longer than the ones after it.

Once loaded they stay resident together and run their forward passes on that
device. CPU is never a placement or fallback target.

Each model below comes with the reason its bounds and toggles are set the way they
are. Pure tuning numbers live in the [configuration knobs](#configuration-knobs)
table.

### Dense encoder - `Qwen/Qwen3-Embedding-0.6B`

The dense encoder is
[`Qwen/Qwen3-Embedding-0.6B`](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B),
loaded through `sentence-transformers` on the selected accelerator in fp16. It produces
1024-dimensional, L2-normalized embeddings.

Documents and queries are encoded asymmetrically because the model was trained
that way. Document encoding calls `encode` with no prompt; query encoding calls
`encode` with the query prompt, which prepends the model's instruction prefix.
Using the matching representation on each side is what keeps query and document
vectors comparable.

Text is truncated to 8000 characters and the sequence length is capped at 2048
tokens before encoding. The cap is deliberate: it stops the model from
allocating its full 32k context window, which would inflate attention buffers
on a variable-length corpus and waste accelerator memory for no recall gain.

If `flash_attn` is installed, the model loads it as `flash_attention_2` for
faster attention; otherwise it falls back to standard attention with no loss of
correctness, so the dependency stays optional. An experimental ONNX backend
(`VAULTSPEC_RAG_DENSE_BACKEND=onnx`) exists for environments with a compatible onnxruntime
CUDA build, but it is opt-in and falls back to the torch implementation on any
load failure. The torch implementation is the supported default on both CUDA
and MPS; this model-backend fallback does not mean CPU inference.

### Sparse encoder - `Linkup-Platform/linkup-sparseup-embed-v1`

The sparse encoder is a public ModernBERT SPARSEUP model, pinned to revision
`08314498d4f6a3a205b930ab9f27001404ea94b8`. Its reviewed Transformers adapter
preserves the trained preprocessing and pooling, producing sparse weights over
a 50,370-entry folded vocabulary on the selected accelerator.

The model handles queries and documents differently: `encode_query` uses the
upstream query prefix and a 128-token limit; `encode_document` uses the document
prefix and a 512-token limit. The adapter keeps token preparation and CPU result
conversion outside the GPU forward lock.

Sparse model identity is part of index compatibility. A mismatch refuses search
and writes until the affected index is rebuilt. After upgrading to 0.6.0, restart
the host service and run this for each indexed repository:

```bash
vaultspec-rag --target <repository> index --rebuild --type all
```

The sparse channel can be turned off (`VAULTSPEC_RAG_SPARSE_ENABLED=false`). When it is off,
hybrid search degrades to dense-only retrieval rather than failing, so a
dense-only deployment is a supported configuration, not a broken one.

### Reranker - `BAAI/bge-reranker-v2-m3`

The reranker is
[`BAAI/bge-reranker-v2-m3`](https://huggingface.co/BAAI/bge-reranker-v2-m3),
loaded in fp16 with a sigmoid activation, so its scores lie in `[0, 1]` and read as
calibrated relevance rather than raw logits. It loads lazily on first use and is
shared across all searcher instances, because a second copy would duplicate the
model's accelerator allocation for no benefit.

The reranker scores the full candidate content, bounded by the model's own
tokenizer at the 1024-token `VAULTSPEC_RAG_RERANKER_MAX_LENGTH`, never a fixed-width display
snippet. Scoring real content is the point: a snippet would discard most of the
model's semantic capacity and bias ranking toward whatever happens to appear in
a candidate's opening characters. The reranker reads `(query, content)` pairs in
batches of 32; on a backend-classified out-of-memory error it halves the batch
and retries down to a minimum of 1, so a momentary memory spike degrades
throughput instead of aborting the search. Reranking can be turned off
(`VAULTSPEC_RAG_RERANKER_ENABLED=false`), in which case results are returned in
fusion order.

## Vector store

The store keeps three independent collections, regardless of backend:

- `vault_docs` - one point per vault chunk, heading-aware and capped at `VAULTSPEC_RAG_VAULT_CHUNK_CHARS`, so a document usually contributes several. Each chunk also records the file lines it covers, the section it opens under, and its answer-sized passages, from which a search picks the one to show
- `codebase_docs` - one point per source-code chunk
- `document_docs` - one point per extracted-document chunk

Each point carries both a `dense` named vector (cosine similarity) and a
`sparse` named vector (dot product). Payload indexes - per-field indexes Qdrant
uses to filter without scanning every point - back the common filters: `doc_type`,
`feature`, `date`, and `tags` on vault documents; `path`, `language`,
`function_name`, `class_name`, `node_type`, and `domain` on code chunks. A filtered search
hits the index instead of reading the whole collection.

### Hybrid search with fusion

Every search issues two Qdrant `Prefetch` sub-queries - one against the `dense`
vector and one against the `sparse` vector. The searcher asks the store for a
candidate window: `max(top_k * 4, 20)` results when the reranker is on, and
`top_k * 2` when it is off. Each prefetch retrieves four times that window so the
fusion step has enough material to work with. Metadata
filters are applied to each prefetch individually, because a filter set only at
the top level would not constrain the sub-queries. The top-level query merges
the two channels with `RrfQuery(Rrf(k=60))`, the reciprocal rank fusion blend.
The sparse vector is sometimes absent - sparse disabled, or a query that
produced a zero-weight sparse vector. In that case the query falls back to
dense-only retrieval automatically. It also falls back to dense-only if the hybrid
query itself errors, and logs a warning.

Vault searches then post-process the reranked candidates in order:

- Chunks group per document, so a document appears once.
- Graph reranking adds small tie-breaking nudges for documents that many others link to
  and for neighbors that share the `feature` filter's tag.
- The intent prior weights each result by document type and status. It caps any one
  document type at 4 results (`VAULTSPEC_RAG_VAULT_INTENT_TYPE_CAP`; `0` turns the cap
  off).
- A `status:` query marker filters by document status.
- Passage selection picks the answer-sized passage to show from each result's
  best-ranked chunks.

### Backends and store-layer locking

The store runs against either the managed Qdrant server or the embedded on-disk
store, selected from `VAULTSPEC_RAG_QDRANT_URL`. When a URL is present it connects
to that server; otherwise it opens the embedded store. The daemon sets this
variable to its supervised child automatically, so server mode is the path you
get without configuring anything. The [backends guide](backends.md) covers
choosing between the two and operating the managed server.

Locking is backend-aware. The embedded store takes one reentrant lock per
collection plus a lifecycle lock for open, close, and collection create or drop,
because the collections are independent and a single store-wide mutex would
serialize unrelated searches. A second writer to the embedded store hits an
exclusive file lock and raises rather than corrupting the index. Server mode
takes no point-operation locks at all. The remote server handles its own
concurrency, so client-side locking there only caps throughput.

On a shared server, per-root namespacing keeps each project's collections apart:
a collection prefix derived from a short blake2b hash of the resolved project
path, applied only in server mode, so two roots indexed against one server never
collide. Optional vector quantization (`scalar`, `turbo`, or `product`) trades
some recall for lower VRAM and disk.

## Reusing vectors across worktrees

Indexing a fresh git worktree of a branch you have already indexed does not have
to pay the accelerator cost a second time. Before the encoder runs, the indexer looks for
each chunk in the already-indexed sibling namespaces on the same machine and, on
a match, adopts that chunk's stored dense and sparse vectors instead of encoding
it again. For a near-identical fork the encode stage all but disappears, so the
run collapses to chunking, lookup, and upsert time - reindexing a new worktree of
an indexed branch is orders of magnitude cheaper than a full rebuild.

Reuse applies only within one machine's shared server-mode storage, only from
sibling roots that are already indexed, and only when the content matches
exactly. A donor must clear every eligibility gate first: same collection kind,
identical vector dimensions and layout, a matching embedding-schema marker, and
the same content epoch. Vectors produced under a different model or schema are
never adopted. The match itself is exact, never similarity-based: the candidate
point id must match, and the donor's stored content must verify byte-for-byte
against the chunk being indexed before its vectors are reused. Anything else counts as
a miss: a changed line, an absent donor, a failed gate. A miss encodes exactly as
it would have without reuse, so a run produces the same index either way.

Reuse is on by default and can be turned off end to end. Set
`VAULTSPEC_RAG_INDEX_REUSE` to `0`, `false`, `no`, or `off`, and every chunk encodes as before.
Boolean settings accept `1`/`0`, `true`/`false`, `yes`/`no`, and `on`/`off`, in any letter case. Any other word is rejected.
Through a config source the same switch is `index_reuse_enabled`, which is the one place
on this page where the two names do not line up by stripping the prefix - the
[configuration reference](configuration.md) lists these settings by environment
variable, so that is the name to search for there.
Each run records its reuse outcome - hits, misses, hit rate, estimated accelerator time
saved, and which donor collections were consulted - on the job record; see
[observing activity](service-mode.md#observe-activity) for how to read it.

## Incremental versus rebuild

Indexing is incremental by default: it hashes every file, skips the unchanged
ones, embeds new and modified content, and purges chunks for deleted files. This
is the right mode for everyday work - it touches only what moved and keeps the
accelerator idle the rest of the time.

A rebuild deletes the named index and builds it again in the same collection. No copy of
the old index is kept while it runs or after it finishes, and searches answer from the new
index as it grows. Reach for it
when incremental updates can't reconcile the index with reality: after a schema
change such as a new embedding dimension, or after a large-scale restructure
where content-hash bookkeeping no longer reflects the tree. A rebuild requires
naming the index type explicitly, so it cannot replace multiple collections by accident.
For the exact commands, see the [search and index guide](search-and-index.md).

When the resident service runs, a `watchfiles`-based watcher monitors `.vault/` and the
resolved code/document membership. It retains pending, retry, and circuit state per kind
under one writer and accelerator authority. A policy change schedules every affected kind;
destination points are published before old ownership is removed, so route changes and
restarts do not create a searchable gap. See [automation](automation.md) for watcher
operation.

## Diagnosing index health

Three surfaces carry the evidence when an index behaves unexpectedly.

`vaultspec-rag status` reports stored counts, storage location, device, and the
latest recorded indexing job per domain. See [Check index status](verification.md#check-index-status)
to interpret the report.

`vaultspec-rag server jobs` reports every index run and how it ended. A `failed`
run carries a stable `error_kind`; a run whose progress has not moved for five
minutes is flagged `stalled`; a run cut short by a dying process is restored as
`interrupted` on the next startup. Those three are the signals worth acting on.
One `error_kind` needs no action: `index_transition` means an explicit rebuild reset
the source while the run was writing, so the run stopped before writing into the new
index. Automatic updates retry on their own; resubmit a manual incremental run once the
rebuild finishes.

`stalled` is a report, not a verdict: it says nothing has moved for five minutes
and the run is still going. A second, longer clock ends it - the run fails once
progress has stopped for `VAULTSPEC_RAG_INDEX_NO_PROGRESS_TIMEOUT_SECONDS`, fifteen minutes by
default. So a job can sit at `stalled` for ten minutes and then finish, and a job
that is truly wedged shows `stalled` first and `failed` later.

A run that reused vectors carries a `reuse` block with hits, misses, hit rate,
and the donors it consulted. A hit rate near zero on a worktree you expected to
match usually means an eligibility gate rejected the donor rather than that the
content changed.

`vaultspec-rag server doctor` reports whether the models and the store are ready
at all, which separates "the index is wrong" from "nothing can index". For how to
read these surfaces, see the [service mode guide](service-mode.md).

## Configuration knobs

The knobs that shape this pipeline are the sparse channel toggle, the vault chunk
budget, the per-document truncation limit, the chunk worker count and its
activation threshold, the reuse switch, the reranker token bound, and vector
quantization. The [configuration reference](configuration.md) gives each one its
exact name, type, default, and precedence, which is the single place they are
maintained.

If accelerator memory is tight or indexing is slow, see
[tuning for memory and speed](configuration.md#tuning-for-memory-and-speed).

## Where to go next

If indexing or retrieval behaves unexpectedly, the
[backends guide](backends.md) covers backend selection and the managed server,
and the [configuration reference](configuration.md) lists every knob. For more
help, see [support and license](../README.md#support-and-license).
