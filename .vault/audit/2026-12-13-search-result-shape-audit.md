---
tags:
  - '#audit'
  - '#search-result-shape'
date: '2026-12-13'
modified: '2026-12-13'
body_schema: 'body-v2'
body_hash: 'sha256:de1faa0cbbc164cb5fe06107153dabe9cb60bcff1387498f96ce27060b2e373d'
related: []
---

# `search-result-shape` audit: `agents misread flat result labels as chunk content`

## Scope

How the search result shape served at commit `7351399f2` reads to an agent that has no
prior knowledge of it: the wire form built by `SearchResultItem` (then
`src/vaultspec_rag/server/_models.py`) from `SearchResult` (then
`src/vaultspec_rag/search/_models.py`), as served by CLI `--json`, MCP and HTTP.

## Findings

### flat-scope-keys-read-as-content | high | a chunk's own text was reported as its labels

A blind agent searching this repository read a TSX story chunk whose text contains the
fixture values `class_name: "IndexPipeline"` and `function_name: "run"`, and reported
the chunk itself as labelled `IndexPipeline.run`, part 2 of 3. The real labels for that
chunk were module-level only. They sat as flat sibling keys (`function_name`,
`class_name`, `module_path`, `signature`, `part`, `part_count`, `previous_part`,
`next_part`) beside `content` and `snippet`, named exactly as the indexed code names
them, and most were `null` on that hit, so nothing in the object separated label from
text.

### no-definition-kind-or-full-name | medium | the reader had to assemble a code hit's identity

No field named what kind of definition a chunk belongs to, and the qualified name had
to be joined by the reader from `module_path`, `class_name` and `function_name`, whose
split (class path including enclosing functions, function path below the innermost
class) is not obvious from the key names.

### label-text-inside-snippet | medium | locale dedup wrote a label into the text

Locale-variant collapse appended a `[locale variants: ...]` tag to the surviving hit's
`snippet` (`src/vaultspec_rag/search/_postprocess.py`), so the display text was no
longer verbatim file content.

### mirror-model | low | the wire shape had two definitions

`SearchResultItem` restated every `SearchResult` field for serialisation, a second
definition of one shape that could drift from the pipeline's.

## Recommendations

- For all four findings: a follow-on ADR must decide the public result shape - how
  labels are grouped and named apart from the text, whether inapplicable fields are
  absent or null, and whether one model defines the shape for every adapter.
