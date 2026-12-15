---
tags:
  - '#adr'
  - '#search-result-shape'
date: '2026-12-13'
modified: '2026-12-13'
body_schema: 'body-v2'
body_hash: 'sha256:4dbb1b315a21244df73e4f3fad0070151cf19cd6c039e650ab3e09cf720df301'
related:
  - "[[2026-09-23-vault-result-evidence-adr]]"
  - '[[2026-12-13-search-result-shape-audit]]'
---

# `search-result-shape` adr: `group search result labels into named structures, apart from the text` | (**status:** `accepted`)

## Problem Statement

A blind agent searching this repository read a TSX story chunk whose text contains the
fixture values `class_name: "IndexPipeline"`, `function_name: "run"` and reported the
chunk itself as labelled `IndexPipeline.run`, part 2 of 3. The real labels (module only)
sat as flat sibling keys - `function_name`, `class_name`, `module_path`, `signature`,
`part`, `part_count`, `previous_part`, `next_part` - beside `content` and `snippet`,
spelled exactly the way indexed code spells them, and most of them `null`. Flat,
code-like key names next to code text invite exactly that confusion, on every surface
that serves a hit: CLI `--json`, MCP and HTTP. The locale-dedup step also appended
a `[locale variants: ...]` tag into the snippet text itself. The user authorised changing the
public result shape on 2026-12-13, and approved this decision, including the
generated-types commitment and the reconciliation of the older vault-evidence
record, on the same day.

## Considerations

- Agents read a hit's keys and its text in one JSON object; nothing but naming and
  nesting tells them which is a label and which is file content.
- A code hit's identity had to be assembled by the reader from three dotted fragments
  (`module_path`, `class_name`, `function_name`); no field named the definition kind.
- Every surface already serialised one model (`SearchResultItem`, a field-for-field
  pydantic mirror of the `SearchResult` dataclass), so the mirror was a second
  definition of the same shape.
- The stored point payload is a storage contract with its own versioning; changing it
  would force a reindex for a presentation problem.
- `2026-09-23-vault-result-evidence-adr` names the vault fields `snippet`,
  `line_start`, `line_end` and `section`; its passage-selection commitments are
  unaffected, only the names it uses for them change.

## Considered options

- **Keep the flat shape, rename keys with prefixes** (`scope_class_name`, ...): still a
  spray of nullable siblings beside the text, and still no kind or full name. Rejected.
- **Add nested structures alongside the flat keys for a transition**: two shapes for one
  meaning, which drift; a compatibility layer the canonical-code rule forbids. Rejected.
- **Group by meaning into named structures, omit what does not apply, one model**:
  chosen.
- **Frontend keeps hand-written result types checked against the models**: a second
  definition of the shape and its semantics, kept in step only by a test. Rejected in
  favour of types generated from the models' schema.

## Constraints

- One definition of the result shape: the pydantic models in
  `src/vaultspec_rag/search/_models.py`. The pipeline builds them, and every adapter
  serialises them with `model_dump(mode="json")`. No mirror model, alias or flat key
  survives.
- A structure or field that does not apply, or whose value is unknown, is absent from
  the wire form; the wire never carries `null`.
- No consumer restates the shape or its semantics. The models publish a JSON Schema of
  one hit (`search_hit_json_schema` in `src/vaultspec_rag/search/_models.py`),
  generated into `src/vaultspec_rag/search/search_hit.schema.json` by
  `dev/generate_search_schema.py` and held current by the `search-schema` lint gate.
  The schema states the no-null rule: optional fields are not `required` and carry no
  `null` type. The monitor generates its result types from that file with an existing
  schema-to-TypeScript dependency; it does not hand-maintain them.
- Labels never enter the indexed text, and the text never carries labels.
- The stored payload, the chunk semantics version and the index are unchanged; no
  reindex is required. Search filters and query tokens that name the stored fields
  (`func:`, `class:`, `nodetype:`, `--function-name`, `--class-name`, the MCP
  `function_name` / `class_name` / `node_type` inputs) keep their names and meaning.

## Implementation

We will serve every hit as these groups:

- top level: `id`, `source` (`vault`, `codebase`, `document`), `title`, `score`,
  `file_on_disk`, and `file_on_disk_reason` when the check did not match or did not run;
- `location`: `path`, `line_start`, `line_end`, `section` (vault and document),
  `language` (code), `anchor`, and `native_locator` (`kind`, `value`, `end`);
- `text`: `preview_excerpt` (a short display excerpt; for a vault hit the passage that
  best answers the query) and `indexed_chunk_text` (the full indexed source text of the
  chunk);
- `enclosing_symbol` (code): `kind` (`module`, `namespace`, `class`, `function`,
  `method`, `nested_function`), a ready-to-read `qualified_name`, and its parts
  `module`, `class_path`, `function_path`, `syntax_node_type`;
- `split_definition` (code): `part`, `part_count`, `definition_signature`, and
  `previous_part_lines` / `next_part_lines` as `{line_start, line_end}`;
- `preprocessed_source` (code): `original_path`, `preprocessor_id`;
- `collapsed_locale_variants` (code): the locale-variant paths folded into the hit,
  replacing the tag that was appended to the snippet;
- `vault_record` (vault): `doc_type`, `feature`, `date`, `status`, `related`;
- `extraction` (document): `extractor_id`, `extractor_version`, `document_metadata`,
  `unit_metadata`.

The kind and qualified name are derived from the stored class and function paths at
shaping time (`src/vaultspec_rag/search/_result_shaping.py`, `symbol_kind` and
`qualified_name`); a module named by path is set off from the symbol path with `:`.
The code result's display locator becomes the structured `native_locator` that document
results already carried. The MCP search tools type `results` with these models, so
their output schema documents every field, and each tool description ends with one
shared field guide. The human CLI view names the definition and part above the text.

### Names that cannot be confused

Two different facts were both called `freshness`: whether a hit's file still holds what
was indexed, and whether a source's served index generation has caught up with the
desired one. A reader seeing the word twice in one reply could not tell which meant what.
Each now names its subject:

- per hit, `file_on_disk`: `matches_index` (the file's lines still hold the indexed
  text), `changed_since_index` (the file changed or vanished; the hit is still served),
  or `not_checked` (the check could not run). `file_on_disk_reason` says why:
  `content_changed`, `file_missing` or `range_out_of_bounds` for `changed_since_index`;
  `file_unreadable`, `file_too_large`, `verification_budget_exceeded`,
  `root_unavailable`, `missing_path`, `invalid_path`, `missing_content` or
  `missing_line_range` for `not_checked`. It is absent on `matches_index`.
- per readiness source and in the aggregate, `index_freshness`: `current`, `updating`,
  `unverifiable` or `rebuild_required`, with the meaning
  `2026-09-08-search-readiness-contract-adr` gives it.

No result or readiness field is named bare `freshness`. Request-side names for the
bounded wait (the freshness wait policy and `freshness_wait_timeout`) keep their names:
they only ever mean index freshness.

## Rationale

Grouping makes ownership legible: `enclosing_symbol.class_path` cannot be mistaken for
a `class_name` written inside the chunk, and `text.indexed_chunk_text` says what it is.
Omitting inapplicable structures removes the null spray that made every code-like key
look plausible on every hit. A single model ends the mirror that let the wire form and
the pipeline drift. Deriving kind and qualified name from fields already stored keeps
the change at the presentation boundary, with no reindex.

## Consequences

- Breaking change for every JSON consumer of search: CLI `--json`, MCP structured
  content and the HTTP `/search` response. Scripts reading `path`, `snippet`,
  `content`, `line_start` or the code scope keys must move to the new paths
  (`docs/automation.md` documents them).
- The monitor frontend follows this contract in a separate change, replacing its
  hand-written result types with types generated from the schema file; until it does,
  its result types disagree with the service. The test that checked the hand-written
  types against the models is removed with them.
- Older records that described served result fields were reworded to this shape with
  their commitments unchanged: `2026-09-23-vault-result-evidence-adr`,
  `2026-06-10-preprocess-hooks-adr`, `2026-05-30-cli-json-output-adr`,
  `2026-06-24-vault-pipeline-search-adr`, `2026-06-12-service-concurrency-adr`,
  `2026-09-08-search-readiness-contract-adr` and `2026-10-26-stale-search-hits-adr`.
  Records naming stored payload fields or filter inputs are unaffected, since neither
  changed.
- Reconsider if a consumer needs a stable key set across domains more than the absence
  of nulls; `jq`'s `//` covers that today.
