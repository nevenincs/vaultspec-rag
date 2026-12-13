"""Query and result models for semantic search.

Holds :class:`ParsedQuery` (a query split into cleaned text plus extracted
metadata filters) and the result models every search surface returns:
:class:`SearchResult` for a vault or codebase hit and
:class:`DocumentSearchResult` for an extracted-document hit.

The result models are the one definition of the result shape. The search
pipeline builds and ranks them, and the HTTP route, the CLI ``--json``
output and the MCP tools serialize them with ``model_dump(mode="json")``.

A result groups what it says by meaning, so no key on it reads like
something written inside the indexed text: ``location`` says where the
result is, ``text`` holds what was indexed, ``enclosing_symbol`` and
``split_definition`` say which code definition a codebase chunk belongs to,
``vault_record`` carries a vault document's frontmatter, and ``extraction``
says how a document was extracted. A structure that does not apply to a
result is absent from its serialized form, as is every optional field whose
value is unknown or does not apply; the wire form never carries ``null``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .._store_models import DocumentLocatorKind

__all__ = [
    "DocumentExtraction",
    "DocumentSearchResult",
    "EnclosingSymbol",
    "LineRange",
    "NativeLocator",
    "ParsedQuery",
    "PreprocessedSource",
    "ResultLocation",
    "ResultPassage",
    "ResultText",
    "SearchHit",
    "SearchResult",
    "SplitDefinition",
    "SymbolKind",
    "VaultRecord",
    "search_hit_json_schema",
]


@dataclass
class ParsedQuery:
    """A parsed search query with extracted metadata filters.

    Holds the natural-language query text after filter tokens have been
    stripped, together with the structured filters extracted from those
    tokens.

    Attributes:
        text: Natural-language query text with filter tokens removed.
        filters: Mapping of canonical filter keys (e.g. ``"doc_type"``,
            ``"feature"``, ``"date"``) to their string values, extracted
            from tokens like ``type:adr`` or ``feature:rag``.
    """

    text: str
    filters: dict[str, str]


@dataclass(frozen=True, slots=True)
class ResultPassage:
    """One passage a vault result could show, with where it sits in the file.

    Attributes:
        text: The passage, verbatim from the indexed chunk.
        line_start: 1-based file line of the passage's first line.
        line_end: 1-based file line of the passage's last line.
        section: Heading path above the passage, ``" > "``-joined and without
            the document title; empty above every heading.
    """

    text: str
    line_start: int
    line_end: int
    section: str


def _absent(value: object) -> bool:
    return value is None


def _never_null(schema: dict[str, Any]) -> None:
    """Publish an optional field as absent-or-value, never ``null``.

    The wire form omits a ``None`` field, so a consumer generating types from
    the schema must see the value type alone and no default.
    """
    schema.pop("default", None)
    variants = schema.pop("anyOf", None)
    if not isinstance(variants, list):
        return
    kept = [
        variant
        for variant in cast("list[dict[str, Any]]", variants)
        if variant.get("type") != "null"
    ]
    if len(kept) == 1:
        schema.update(kept[0])
    else:
        schema["anyOf"] = kept


def _optional(description: str) -> Any:
    """Declare a field that is left out of the wire form when it is ``None``."""
    return Field(
        default=None,
        exclude_if=_absent,
        description=description,
        json_schema_extra=_never_null,
    )


def _optional_not_required(schema: dict[str, Any], model: type[Any]) -> None:
    """Drop the fields the wire form may omit from the schema's ``required``."""
    required = schema.get("required")
    if not isinstance(required, list):
        return
    names = cast("list[str]", required)
    omitted = {
        field.alias or name
        for name, field in cast("type[BaseModel]", model).model_fields.items()
        if field.exclude_if is not None
    }
    schema["required"] = [name for name in names if name not in omitted]


#: A key the shape does not declare is refused, so a reader validating a
#: payload learns of a renamed or misspelt field instead of losing it.
_RESULT_CONFIG = ConfigDict(
    extra="forbid",
    json_schema_serialization_defaults_required=True,
    json_schema_extra=_optional_not_required,
)


type SymbolKind = Literal[
    "module", "namespace", "class", "function", "method", "nested_function"
]


class LineRange(BaseModel):
    """An inclusive range of 1-based file lines."""

    model_config = _RESULT_CONFIG

    line_start: int = Field(description="First line of the range, 1-based.")
    line_end: int = Field(description="Last line of the range, inclusive.")


class NativeLocator(BaseModel):
    """Where a unit sits in its source's own addressing scheme."""

    model_config = _RESULT_CONFIG

    kind: DocumentLocatorKind = Field(
        description=("The addressing scheme: byte, page, sheet, line, char or none.")
    )
    value: int | str = Field(
        description="The address, e.g. page 12 or the sheet name Summary."
    )
    end: int | str | None = _optional(
        "Last address of a range (e.g. pages 3 to 5); absent for one address."
    )


class ResultLocation(BaseModel):
    """Where the result is: its file, lines and position inside the file."""

    model_config = _RESULT_CONFIG

    path: str = Field(
        description=(
            "File the result comes from, relative to the project root. For a "
            "document result, the extracted source document."
        )
    )
    line_start: int | None = _optional(
        "First file line of the shown text, 1-based. For a vault result, the "
        "first line of text.preview_excerpt. Absent when the index holds no "
        "line span for the result."
    )
    line_end: int | None = _optional(
        "Last file line of the shown text, inclusive. Absent with line_start."
    )
    section: str | None = _optional(
        "Heading path above the shown text, ' > '-joined (e.g. "
        "'Implementation > Migration'). Absent above every heading and for "
        "codebase results."
    )
    language: str | None = _optional(
        "Programming language of the file (e.g. 'python'). Codebase results only."
    )
    anchor: str | None = _optional(
        "Deep link into the source's own addressing scheme (e.g. "
        "'doc.pdf#page=12'). Absent when the source has none."
    )
    native_locator: NativeLocator | None = _optional(
        "Position of the result in its source's own addressing scheme (page, "
        "sheet, ...). Absent for plain files addressed by line."
    )


class ResultText(BaseModel):
    """The text the result matched, as it was indexed."""

    model_config = _RESULT_CONFIG

    preview_excerpt: str = Field(
        description=(
            "Short display excerpt, never the full text. For codebase and "
            "document results, the start of indexed_chunk_text cut to a few "
            "hundred characters. For a vault result, the passage that best "
            "answers the query, verbatim from the file at location.line_start "
            "to location.line_end; it can come from the document's runner-up "
            "chunk rather than from indexed_chunk_text."
        )
    )
    indexed_chunk_text: str = Field(
        description=(
            "The full indexed source text of the matched chunk, verbatim. It "
            "is file content: names and values written inside it describe the "
            "code or document it was taken from, never this result."
        )
    )


class EnclosingSymbol(BaseModel):
    """The code definition a codebase chunk belongs to.

    Read from the parsed source, never from the chunk's text. The parts read
    outermost to innermost: ``module``, then ``class_path``, then
    ``function_path``.
    """

    model_config = _RESULT_CONFIG

    kind: SymbolKind = Field(
        description=(
            "What the chunk belongs to. 'module': code at module level, "
            "outside every definition. 'namespace': a namespace or module "
            "block's own body. 'class': a class-like definition (class, struct, "
            "interface, trait, impl, ...) outside its methods. 'function': a "
            "function at module or namespace level. 'method': a function "
            "directly inside a class. 'nested_function': a function defined "
            "inside another function."
        )
    )
    qualified_name: str = Field(
        description=(
            "The full name of the definition, ready to read: module, class "
            "path and function path joined with '.' (e.g. "
            "'vaultspec_rag.indexer._ast_chunker._Packer._partition."
            "cut_penalty'). When the language names modules by path, the "
            "module is separated from the rest with ':' (e.g. "
            "'src/app/page:Page.render')."
        )
    )
    module: str | None = _optional(
        "The enclosing module: the file's module or package plus enclosing "
        "namespaces. Dotted where the language imports by name, "
        "slash-separated where it imports by path. Absent when unknown."
    )
    class_path: str | None = _optional(
        "Dotted path to the innermost enclosing class, outermost first and "
        "including any function the class is defined in (e.g. 'Outer.Inner', "
        "'build.Local'). Absent outside every class."
    )
    function_path: str | None = _optional(
        "Dotted path of the enclosing functions below the innermost class, "
        "outermost first (e.g. '_partition.cut_penalty'). Absent outside "
        "every function."
    )
    syntax_node_type: str | None = _optional(
        "Parser node type of the innermost enclosing definition (e.g. "
        "'function_definition'). Absent at module level."
    )


class SplitDefinition(BaseModel):
    """How a codebase chunk relates to a definition split into several chunks."""

    model_config = _RESULT_CONFIG

    part: int | None = _optional(
        "1-based position of this chunk among the definition's chunks. Absent "
        "only when the chunk lacks the definition's opening lines without the "
        "definition being split."
    )
    part_count: int | None = _optional(
        "How many chunks the definition is split into. Absent with part."
    )
    definition_signature: str | None = _optional(
        "Opening line(s) of the definition, taken from the file, when this "
        "chunk continues it without containing them. Absent when the chunk "
        "holds them itself."
    )
    previous_part_lines: LineRange | None = _optional(
        "File lines of the definition's previous chunk. Absent for the first."
    )
    next_part_lines: LineRange | None = _optional(
        "File lines of the definition's next chunk. Absent for the last."
    )


class PreprocessedSource(BaseModel):
    """The original file a preprocess hook turned into indexed text."""

    model_config = _RESULT_CONFIG

    original_path: str = Field(
        description="The original source file (e.g. a PDF) the text came from."
    )
    preprocessor_id: str | None = _optional(
        "Id of the preprocessor that produced the text. Absent when unknown."
    )


class VaultRecord(BaseModel):
    """A vault document's frontmatter facts."""

    model_config = _RESULT_CONFIG

    doc_type: str | None = _optional(
        "Vault document type (e.g. 'adr', 'plan'). Absent when not declared."
    )
    feature: str | None = _optional(
        "Feature tag of the document. Absent when not declared."
    )
    date: str | None = _optional(
        "ISO-8601 date from the frontmatter. Absent when not declared."
    )
    status: str | None = _optional(
        "ADR lifecycle status from its title (e.g. 'accepted', "
        "'superseded'). Absent for other documents and for ADRs without one."
    )
    related: list[str] = Field(
        default_factory=list[str],
        description="Stems of the documents its frontmatter links; may be empty.",
    )


class DocumentExtraction(BaseModel):
    """How an extracted document unit was produced, and its metadata."""

    model_config = _RESULT_CONFIG

    extractor_id: str | None = _optional(
        "Id of the extractor that produced the unit. Absent when unknown."
    )
    extractor_version: str | None = _optional(
        "Version of that extractor. Absent when unknown."
    )
    document_metadata: dict[str, object] = Field(
        default_factory=dict[str, object],
        description="Metadata the extractor reported for the whole document.",
    )
    unit_metadata: dict[str, object] = Field(
        default_factory=dict[str, object],
        description="Metadata the extractor reported for this unit.",
    )


type FileOnDiskCheck = Literal["matches_index", "changed_since_index", "not_checked"]

type FileOnDiskReason = Literal[
    "content_changed",
    "file_missing",
    "range_out_of_bounds",
    "file_unreadable",
    "file_too_large",
    "verification_budget_exceeded",
    "root_unavailable",
    "missing_path",
    "invalid_path",
    "missing_content",
    "missing_line_range",
]


class _RankedResult(BaseModel):
    """What every search result carries, whatever it was found in."""

    model_config = _RESULT_CONFIG

    id: str = Field(
        description=(
            "Stable result id: a vault document's id (e.g. 'adr/overview'), "
            "a codebase chunk's hash, or a document unit's point id."
        )
    )
    title: str = Field(
        description=(
            "Display title: a vault document's title, a document's title or "
            "source path, a codebase result's file path."
        )
    )
    score: float = Field(description="Final relevance score; higher ranks first.")
    location: ResultLocation = Field(description="Where the result is.")
    text: ResultText = Field(description="The indexed text the result matched.")
    file_on_disk: FileOnDiskCheck = Field(
        default="not_checked",
        description=(
            "Whether the file on disk still holds the text that was indexed: "
            "'matches_index' (it does), 'changed_since_index' (the file"
            " changed or vanished after indexing; the result still shows the "
            "indexed text), or 'not_checked' (the comparison was not made, "
            "so nothing is known either way)."
        ),
    )
    file_on_disk_reason: FileOnDiskReason | None = _optional(
        "Why file_on_disk is not 'matches_index'. With "
        "'changed_since_index': 'content_changed', 'file_missing' or "
        "'range_out_of_bounds' (the file no longer reaches the indexed "
        "lines). With 'not_checked': 'file_unreadable', 'file_too_large', "
        "'verification_budget_exceeded' (the time or byte allowance for "
        "checking this page of results ran out), 'root_unavailable' (the "
        "project directory could not be reached), 'missing_path' (the result "
        "names no file), 'invalid_path' (its path is not a safe path inside "
        "the project), 'missing_content' (it carries no indexed text to "
        "compare) or 'missing_line_range' (it has no line range, and no "
        "published record of the file's content was usable). Absent when "
        "file_on_disk is 'matches_index', and on a result no check was run "
        "on, as in a local in-process search."
    )
    rerank_text: str | None = Field(
        default=None,
        exclude=True,
        description="Full candidate content scored by the reranker; internal.",
    )


class SearchResult(_RankedResult):
    """A ranked vault document or codebase chunk."""

    source: Literal["vault", "codebase"] = Field(
        description="Which index the result comes from: 'vault' or 'codebase'."
    )
    vault_record: VaultRecord | None = _optional(
        "The vault document's frontmatter facts. Vault results only."
    )
    enclosing_symbol: EnclosingSymbol | None = _optional(
        "The code definition the chunk belongs to. Codebase results only; "
        "absent when the file was not parsed into definitions."
    )
    split_definition: SplitDefinition | None = _optional(
        "How the chunk relates to a definition split into several chunks. "
        "Codebase results only; absent when the chunk is not part of one."
    )
    preprocessed_source: PreprocessedSource | None = _optional(
        "The original file a preprocess hook turned into this text. Codebase "
        "results only; absent for ordinary source files."
    )
    collapsed_locale_variants: list[str] | None = _optional(
        "Paths of other locale variants of this file that were dropped as "
        "duplicates of it. Absent when none were."
    )
    passages: tuple[ResultPassage, ...] = Field(default=(), exclude=True)


class DocumentSearchResult(_RankedResult):
    """A ranked hit from the independently owned document collection."""

    source: Literal["document"] = Field(
        default="document",
        description="Which index the result comes from: always 'document'.",
    )
    extraction: DocumentExtraction = Field(
        default_factory=DocumentExtraction,
        description="How the unit was extracted, and its metadata.",
    )


#: One serialized hit, told apart by the index it came from.
type SearchHit = Annotated[
    SearchResult | DocumentSearchResult, Field(discriminator="source")
]


def search_hit_json_schema() -> dict[str, Any]:
    """The JSON Schema of one served hit, as every search surface emits it.

    Consumers generate their result types from this schema rather than
    restating the shape.
    """
    return TypeAdapter(SearchHit).json_schema(mode="serialization")
