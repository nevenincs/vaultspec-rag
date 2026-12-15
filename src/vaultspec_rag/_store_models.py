"""Point schemas and payload builders for the Qdrant vault store.

Split out of ``store_runtime.py`` to keep the store runtime focused on collection and
point operations. These dataclasses and typed payload builders are the shape
contract between the indexer and the on-disk points; they stay light
(stdlib + ``store_schema`` + the pure ``_domain`` classifier, no qdrant or
torch) so spawn workers can import ``CodeChunk`` without pulling heavy deps.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, cast

from ._domain import classify_domain
from ._job_errors import JobError, JobErrorKind

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from . import store_schema
    from ._markdown_passages import Passage

__all__ = [
    "ROOT_COLLECTION_PREFIX_RE",
    "VAULT_CHUNK_ONLY_PAYLOAD_KEYS",
    "VAULT_STRUCTURAL_PAYLOAD_KEYS",
    "CodeChunk",
    "DocumentChunk",
    "DocumentLocator",
    "DocumentMetadata",
    "DocumentPayload",
    "VaultChunk",
    "VaultDocument",
    "_code_chunk_payload",
    "_vault_chunk_payload",
    "root_collection_prefix",
    "vault_indexed_metadata",
    "vault_metadata_digest",
]

#: How a document locator addresses its unit. Declared once: the preprocess
#: schema and the server model each carried their own copy, one of them
#: under a second name.
DocumentLocatorKind = Literal["byte", "page", "sheet", "line", "char", "none"]

#: Bytes of blake2b digest in a root prefix. Six render as twelve hex chars.
_ROOT_PREFIX_DIGEST_BYTES = 6

#: Matches the root prefix at the head of a collection name.
#:
#: Two modules recognised the prefix by compiling ``r[0-9a-f]{12}_`` for
#: themselves, which restates the writer's digest size as a hex-digit count in
#: a place nothing connects to it. Widening the digest would have left both
#: readers matching a prefix the writer no longer produces - and the failure is
#: a silent one, because an unmatched name simply looks like it belongs to no
#: root. Built from the same constant the builder hashes with, so the two
#: cannot disagree.
ROOT_COLLECTION_PREFIX_RE = re.compile(
    r"^(r[0-9a-f]{" + str(_ROOT_PREFIX_DIGEST_BYTES * 2) + r"}_)"
)


@dataclass(frozen=True, slots=True)
class DocumentLocator:
    """Native address of one extracted unit inside its source document."""

    kind: DocumentLocatorKind
    value: int | str
    end: int | str | None = None

    def __post_init__(self) -> None:
        value = cast("object", self.value)
        end = cast("object", self.end)
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("document locator value must be an integer or string")
        if isinstance(end, bool) or (
            end is not None and not isinstance(end, (int, str))
        ):
            raise TypeError("document locator end must be an integer, string, or None")


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    """Canonical immutable metadata emitted at document and unit scope."""

    canonical_json: str = "{}"

    def __post_init__(self) -> None:
        decoded = json.loads(self.canonical_json)
        if not isinstance(decoded, dict):
            raise TypeError("document metadata must encode a JSON object")
        canonical = json.dumps(
            decoded,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        if canonical != self.canonical_json:
            raise ValueError("document metadata is not canonically encoded")

    @classmethod
    def from_mapping(cls, values: dict[str, object]) -> DocumentMetadata:
        """Copy caller JSON metadata into sorted immutable storage."""
        try:
            canonical = json.dumps(
                values,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise TypeError("document metadata must be JSON-compatible") from exc
        return cls(canonical)

    def materialize(self) -> dict[str, object]:
        """Return a fresh JSON-compatible mapping for storage or transport."""
        thawed: object = json.loads(self.canonical_json)
        if not isinstance(thawed, dict):
            raise TypeError("invalid canonical document metadata")
        mapping = cast("dict[object, object]", thawed)
        return {str(key): value for key, value in mapping.items()}


@dataclass(frozen=True, slots=True)
class DocumentPayload:
    """Document-native payload fields independent from vector-store syntax."""

    source_path: str
    unit_ordinal: int
    content_fingerprint: str
    content: str
    title: str | None = None
    section: str | None = None
    anchor: str | None = None
    locator: DocumentLocator | None = None
    document_metadata: DocumentMetadata = DocumentMetadata()
    unit_metadata: DocumentMetadata = DocumentMetadata()
    extractor_id: str | None = None
    extractor_version: str | None = None

    def __post_init__(self) -> None:
        if not self.source_path:
            raise ValueError("document source_path must not be empty")
        if self.unit_ordinal < 0:
            raise ValueError("document unit_ordinal must be non-negative")
        if not self.content_fingerprint:
            raise ValueError("document content_fingerprint must not be empty")
        if not self.content:
            raise ValueError("document content must not be empty")


@dataclass(slots=True)
class DocumentChunk:
    """One independently owned document chunk destined for document storage."""

    id: str
    payload: DocumentPayload
    vector: list[float] = field(default_factory=list)
    sparse_indices: list[int] = field(default_factory=list)
    sparse_values: list[float] = field(default_factory=list)


def root_collection_prefix(root_dir: pathlib.Path | str) -> str:
    """Return the stable per-root collection prefix for server mode.

    One shared qdrant server hosts every root's data, so each root's
    collections are namespaced by a short hash of the resolved root
    path. The hash input is case-normalised (Windows paths are
    case-insensitive) and resolved (``./project`` and ``project``
    collide deliberately) so the same root always lands in the same
    collections across processes and sessions. Windows extended-length
    prefixes (``\\\\?\\`` and ``\\\\?\\UNC\\``) are stripped before
    resolution: ``Path.resolve()`` does not reliably collapse them, so
    without the strip an aliased spelling of an already-registered root
    mints a duplicate namespace for the same project.

    Naming a root never requires reaching it. A root that is
    unreachable rather than absent - an offline share, an unplugged
    drive - makes ``resolve()`` raise instead of falling back to its
    lexical result, because Windows reports those as network and device
    errors rather than as not-found. Resolution failure therefore falls
    back to lexical normalisation, which agrees with ``resolve()`` for
    any absolute link-free path, so a root keeps the namespace it had
    while it was reachable.

    Args:
        root_dir: Workspace root directory.

    Returns:
        A prefix of the form ``r{12-hex}_``.
    """
    raw = str(root_dir)
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    try:
        normalized = str(pathlib.Path(raw).resolve())
    except OSError:
        normalized = str(pathlib.Path(os.path.abspath(raw)))
    resolved = os.path.normcase(normalized)
    digest = hashlib.blake2b(
        resolved.encode("utf-8"), digest_size=_ROOT_PREFIX_DIGEST_BYTES
    ).hexdigest()
    return f"r{digest}_"


@dataclass
class VaultDocument:
    """Schema for a single vault document in the vector store.

    Attributes:
        id: Document stem used as the primary key.
        path: Relative path within the docs directory.
        doc_type: Document type string.
        feature: Feature tag without the leading #.
        date: ISO date string parsed from the document frontmatter.
        tags: List of frontmatter tags.
        related: List of related wiki-link strings.
        title: H1 heading extracted from the document body.
        status: ADR lifecycle status parsed from the H1 (e.g. ``accepted``,
            ``superseded``); empty for legacy no-marker ADRs and non-ADR types.
        content: Full markdown body text.
        body_line: 1-based file line on which ``content`` begins, so offsets
            into the body map back to lines of the file.
        vector: Dense embedding vector.
        sparse_indices: Sparse vector indices (SPARSEUP).
        sparse_values: Sparse vector values (SPARSEUP).
    """

    id: str
    path: str
    doc_type: str
    feature: str
    date: str
    tags: list[str]
    related: list[str]
    title: str
    content: str
    status: str = ""
    body_line: int = 1
    vector: list[float] = field(default_factory=list)
    sparse_indices: list[int] = field(default_factory=list)
    sparse_values: list[float] = field(default_factory=list)


@dataclass
class VaultChunk:
    """One heading-aware chunk of a vault document.

    Each chunk becomes one Qdrant point in ``vault_docs``. The parent
    document's metadata is flattened onto every chunk so filters work
    unchanged; ``doc_id`` groups chunks back into documents at search
    time. The ordinal-0 chunk additionally carries ``doc_content``
    (the full document body) so ``get_by_id`` can return the exact
    original text without reassembling chunks.

    Attributes:
        doc_id: Parent document stem (the pre-chunking point identity).
        ordinal: Zero-based chunk position within the document.
        chunk_count: Total chunks the parent document produced.
        text: This chunk's markdown text (stored as point ``content``).
        path: Parent document's relative path.
        doc_type: Parent document type string.
        feature: Parent feature tag without the leading ``#``.
        date: Parent ISO date string.
        tags: Parent frontmatter tags.
        related: Parent related wiki-link strings.
        title: Parent document title.
        status: Parent ADR status (empty for non-ADR and legacy headings).
        doc_content: Full parent body; populated only on ordinal 0.
        body_line: 1-based file line the parent body begins on.
        line_start: 1-based file line of the chunk's first non-blank text.
        line_end: 1-based file line of the chunk's last non-blank text.
        section: Section path the chunk opens under (``""`` above every
            heading).
        passages: The chunk's answer-sized passages, their offsets relative
            to ``text``.
        vector: Dense embedding vector.
        sparse_indices: Sparse vector indices (SPARSEUP).
        sparse_values: Sparse vector values (SPARSEUP).
    """

    doc_id: str
    ordinal: int
    chunk_count: int
    text: str
    path: str
    doc_type: str
    feature: str
    date: str
    tags: list[str]
    related: list[str]
    title: str
    status: str = ""
    doc_content: str | None = None
    body_line: int = 1
    line_start: int = 1
    line_end: int = 1
    section: str = ""
    passages: tuple[Passage, ...] = ()
    vector: list[float] = field(default_factory=list)
    sparse_indices: list[int] = field(default_factory=list)
    sparse_values: list[float] = field(default_factory=list)

    @property
    def point_key(self) -> str:
        """Stable string identity for this chunk's Qdrant point."""
        return f"{self.doc_id}#c{self.ordinal}"


@dataclass
class CodeChunk:
    """Schema for a source code chunk in the vector store.

    Attributes:
        id: Unique chunk ID.
        path: File path relative to project root.
        language: Programming language string.
        content: The actual source code text of the chunk.
        line_start: Starting line number in the source file.
        line_end: Ending line number in the source file.
        node_type: AST node type of the primary node (e.g. "function_definition").
        function_name: Dotted path of the functions this chunk belongs to
            below its innermost class, outermost first (``outer.inner`` for
            a nested function), if any.
        class_name: Dotted path to the innermost enclosing class (class,
            struct, impl, interface, trait, object), outermost first and
            including any function it is defined in, if any.
            ``class_name.function_name`` is the full qualified name.
        module_path: Path of the enclosing module: the file's own module or
            package plus any enclosing namespaces, if any. Dotted where the
            language imports by name, slash-separated where it imports by
            path.
        signature: Opening line(s) of the enclosing definition when this
            chunk continues it without containing them, if any. Context
            only; ``content`` stays the exact source slice.
        part: 1-based position of this chunk among the chunks of its
            definition when the definition is split, else ``None``.
        part_count: How many chunks the split definition has, else ``None``.
        previous_part: 1-based ``"start-end"`` line range of the previous
            chunk of the same split definition, if any.
        next_part: 1-based ``"start-end"`` line range of the next chunk of
            the same split definition, if any.
        vector: Dense embedding vector.
        sparse_indices: Sparse vector indices (SPARSEUP).
        sparse_values: Sparse vector values (SPARSEUP).
        source_path: For a chunk produced by a preprocess hook, the original
            source file path (e.g. a PDF). ``None`` for ordinary code chunks.
        preprocessor_id: The id of the preprocessor that produced this chunk,
            if any (#185 document-preprocessing hooks).
        anchor: A deep-link into the source's own addressing scheme
            (e.g. ``doc.pdf#page=12``), if any.
        locator_kind: The locator kind (``page``/``sheet``/``line``/...), if any.
        locator_value_int: Numeric locator value (page/line/byte/char), if any.
        locator_value_str: String locator value (e.g. a sheet name), if any.
        locator_end_int: Numeric end of a range locator (e.g. pages 1-3), if any.
        locator_end_str: String end of a range locator, if any.
    """

    id: str
    path: str
    language: str
    content: str
    line_start: int
    line_end: int
    node_type: str | None = None
    function_name: str | None = None
    class_name: str | None = None
    module_path: str | None = None
    signature: str | None = None
    part: int | None = None
    part_count: int | None = None
    previous_part: str | None = None
    next_part: str | None = None
    vector: list[float] = field(default_factory=list)
    sparse_indices: list[int] = field(default_factory=list)
    sparse_values: list[float] = field(default_factory=list)
    source_path: str | None = None
    preprocessor_id: str | None = None
    anchor: str | None = None
    locator_kind: str | None = None
    locator_value_int: int | None = None
    locator_value_str: str | None = None
    locator_end_int: int | None = None
    locator_end_str: str | None = None


#: Vault payload keys that address a point rather than describe its document.
#: They are derived from the document's identity, its body and its chunk
#: partition, all decided by the body digest and the chunk boundary, plus the
#: body's starting line, which the metadata subset carries as ``body_line``;
#: so they carry no independent metadata a digest could miss.
VAULT_STRUCTURAL_PAYLOAD_KEYS: Final = frozenset(
    {
        "doc_id",
        "chunk_ordinal",
        "chunk_count",
        "line_start",
        "line_end",
        "section",
        "passages",
    }
)

#: Structural keys that describe one chunk rather than its document, dropped
#: when a head chunk's payload is read back as the document it opens.
VAULT_CHUNK_ONLY_PAYLOAD_KEYS: Final = VAULT_STRUCTURAL_PAYLOAD_KEYS - {"doc_id"}

#: Digest width for the metadata subset. Sixteen bytes render as thirty-two hex
#: characters, which keeps the per-document sidecar entry small while leaving
#: accidental collision far outside anything a vault can reach.
_METADATA_DIGEST_BYTES: Final = 16


def vault_indexed_metadata(doc: VaultDocument) -> dict[str, str | int | list[str]]:
    """Return the frontmatter-derived subset that enters vault point payloads.

    This is the contract change detection digests, and it lives here - beside
    the payload builders below - because the two must never drift apart. A
    field added to a vault payload but not to this mapping would be refreshed
    by nothing: its stored value would go stale silently, because no digest
    covering it means no run ever classifies its change as a change.

    The volatile ``modified:`` stamp is excluded by construction rather than by
    an exclusion list: it is not a :class:`VaultDocument` field at all, so it
    cannot be named here, and a stamp refresh over a byte-identical body
    therefore produces an identical digest.

    ``body_line`` is here because the frontmatter's length sets it: a field
    added to or dropped from the frontmatter moves every stored line span of
    an unchanged body, and only a metadata delta rebuilds them.
    """
    return {
        "path": doc.path,
        "doc_type": doc.doc_type,
        "feature": doc.feature,
        "date": doc.date,
        "tags": doc.tags,
        "related": doc.related,
        "title": doc.title,
        "status": doc.status,
        "body_line": doc.body_line,
    }


def _canonical_metadata(doc: VaultDocument) -> str:
    """Canonicalise the indexed subset into one digestible string.

    Surrounding whitespace is stripped from every scalar and every list
    element, so a re-quoted or re-wrapped frontmatter block that parses to the
    same values digests identically - which is the point: canonicalisation
    churn is not a semantic change and must not cost an encode.

    List order is preserved rather than sorted. Order is payload-visible, so a
    reordered ``tags:`` block genuinely changes what the store holds and must
    read as a metadata delta, not as no change at all.
    """
    canonical: dict[str, object] = {}
    for key, value in vault_indexed_metadata(doc).items():
        if isinstance(value, str):
            canonical[key] = value.strip()
        elif isinstance(value, int):
            canonical[key] = value
        else:
            canonical[key] = [str(item).strip() for item in value]
    return json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def vault_metadata_digest(doc: VaultDocument) -> str:
    """Digest the canonicalised indexed-frontmatter subset of *doc*."""
    return hashlib.blake2b(
        _canonical_metadata(doc).encode("utf-8"),
        digest_size=_METADATA_DIGEST_BYTES,
    ).hexdigest()


def _vault_chunk_payload(chunk: VaultChunk) -> store_schema.VaultChunkPayload:
    """Build a ``vault_docs`` chunk point payload from a chunk.

    ``doc_content`` is added only on the ordinal-0 chunk (it is ``NotRequired``
    in the schema), so retrieval-by-id stays exact while the per-chunk payload
    carries just its own text.
    """
    payload: store_schema.VaultChunkPayload = {
        "doc_id": chunk.doc_id,
        "chunk_ordinal": chunk.ordinal,
        "chunk_count": chunk.chunk_count,
        "path": chunk.path,
        "doc_type": chunk.doc_type,
        "feature": chunk.feature,
        "date": chunk.date,
        "tags": chunk.tags,
        "related": chunk.related,
        "title": chunk.title,
        "status": chunk.status,
        "content": chunk.text,
        "body_line": chunk.body_line,
        "line_start": chunk.line_start,
        "line_end": chunk.line_end,
        "section": chunk.section,
        "passages": [
            {
                "start": passage.start,
                "end": passage.end,
                "line_start": passage.line_start,
                "line_end": passage.line_end,
                "section": passage.section,
            }
            for passage in chunk.passages
        ],
    }
    if chunk.ordinal == 0 and chunk.doc_content is not None:
        payload["doc_content"] = chunk.doc_content
    return payload


def _code_chunk_payload(chunk: CodeChunk) -> store_schema.CodeChunkPayload:
    """Build a ``codebase_docs`` chunk point payload from a code chunk.

    The document-preprocessing hook fields are ``None`` for ordinary code
    chunks; they carry the preprocessed source's own addressing scheme when
    present.
    """
    return {
        "chunk_id": chunk.id,
        "path": chunk.path,
        "language": chunk.language,
        "content": chunk.content,
        "line_start": chunk.line_start,
        "line_end": chunk.line_end,
        "node_type": chunk.node_type,
        "function_name": chunk.function_name,
        "class_name": chunk.class_name,
        "module_path": chunk.module_path,
        "signature": chunk.signature,
        "part": chunk.part,
        "part_count": chunk.part_count,
        "previous_part": chunk.previous_part,
        "next_part": chunk.next_part,
        "source_path": chunk.source_path,
        "preprocessor_id": chunk.preprocessor_id,
        "anchor": chunk.anchor,
        "locator_kind": chunk.locator_kind,
        "locator_value_int": chunk.locator_value_int,
        "locator_value_str": chunk.locator_value_str,
        "locator_end_int": chunk.locator_end_int,
        "locator_end_str": chunk.locator_end_str,
        # Path-derived noise domain, computed once here so the stored label and
        # the query-time fallback share one source of truth (`_domain.py`).
        "domain": classify_domain(chunk.path),
    }


#: File holding the per-root pointer a build before the canonical-collection
#: layout wrote to name the code collection it served. Nothing writes it any
#: more; its absence resolves to the derived name, which is the only code
#: collection a reset recreates.
SERVED_CODE_POINTER_FILE = "code_served_collection.json"
_GENERATION_TOKEN_MAX_LENGTH = 16


def code_collection_matches_derived(collection: str, derived_name: str) -> bool:
    """Accept the derived name or one historical generation name minted from it.

    A historical generation is the derived name, ``_g``, and one alphanumeric
    token of at most sixteen characters. Anything else that merely starts with
    the derived name is not this root's code collection.
    """
    if collection == derived_name:
        return True
    prefix = derived_name + "_g"
    if not collection.startswith(prefix):
        return False
    token = collection[len(prefix) :]
    return 0 < len(token) <= _GENERATION_TOKEN_MAX_LENGTH and token.isalnum()


def root_code_collection_names(root_dir: pathlib.Path | str) -> tuple[str, str]:
    """Derive the local and shared-backend code names without routing metadata."""
    from . import store_schema

    return (
        store_schema.CODE_COLLECTION,
        root_collection_prefix(root_dir) + store_schema.CODE_COLLECTION,
    )


def _root_owned_code_collection(
    root_dir: pathlib.Path | str,
    collection: str,
    derived_name: str,
) -> bool:
    return derived_name in root_code_collection_names(
        root_dir
    ) and code_collection_matches_derived(collection, derived_name)


def served_code_pointer_path(root_dir: pathlib.Path | str) -> pathlib.Path:
    """Return the path of *root_dir*'s served-collection pointer."""
    from .config._settings import get_config

    cfg = get_config()
    return pathlib.Path(root_dir) / cfg.data_dir / SERVED_CODE_POINTER_FILE


class ServedPointer(NamedTuple):
    """What a root's served-collection pointer says, and whether it was verified.

    The two ``None`` cases are not the same fact and must never be collapsed.
    ``collection is None`` with ``verifiable`` true means no pointer exists, so
    the derived name is authoritative. ``verifiable`` false means the pointer
    is unreadable, malformed, or names an unowned collection, so which
    collection the root serves is not established.

    Reading matters little: both fall back to the derived name, which is the
    safe direction. Deletion matters entirely. A consumer that treats an
    unreadable pointer as "nothing points here" would take a live served
    collection for an unreferenced one, so a reset or an archive refuses on it
    and a donor lookup skips it. The one exception is a pointer naming this
    root's code collection under the other backend, which
    :func:`other_backend_code_pointer` recognises: every such consumer takes the
    derived name, and only a reset retires the pointer.
    :func:`established_served_code_collection` applies both rules.
    """

    collection: str | None
    verifiable: bool


def _pointer_name(path: pathlib.Path) -> tuple[bool, str | None]:
    """Return whether the pointer file exists and the name it holds.

    The name is ``None`` when the file is unreadable, malformed, or holds no
    string ``collection``; only the first element proves absence.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError) as exc:
        logger.debug("served-collection pointer %s unreadable: %s", path, exc)
        return True, None
    if not isinstance(raw, dict):
        return True, None
    name = cast("dict[str, object]", raw).get("collection")
    return True, name if isinstance(name, str) else None


def read_served_pointer(
    root_dir: pathlib.Path | str,
    derived_name: str | None = None,
) -> ServedPointer:
    """Read a root-owned pointer for the configured or explicitly named backend."""
    path = served_code_pointer_path(root_dir)
    present, name = _pointer_name(path)
    if not present:
        return ServedPointer(collection=None, verifiable=True)
    if derived_name is None:
        from .config._settings import get_config

        derived_name = root_code_collection_names(root_dir)[
            bool(get_config().qdrant_url)
        ]
    if name is not None and _root_owned_code_collection(root_dir, name, derived_name):
        return ServedPointer(collection=name, verifiable=True)
    logger.debug("served-collection pointer %s has an unowned or invalid name", path)
    return ServedPointer(collection=None, verifiable=False)


def other_backend_code_pointer(
    root_dir: pathlib.Path | str,
    derived_name: str,
) -> str | None:
    """Return the pointer's name when it names this root's other-backend code.

    A backend migration before the canonical layout could leave the pointer
    naming the code collection this root owned under the backend it migrated
    away from. That name lives in the other backend's storage, so for the
    backend *derived_name* belongs to the pointer says nothing about which
    collection is served: reads already fall back to the derived name, and
    a reset of this backend may retire the pointer without touching the
    named collection. Any other unverifiable pointer returns ``None`` and
    keeps refusing deletion.
    """
    names = root_code_collection_names(root_dir)
    if derived_name not in names:
        return None
    other = names[1] if derived_name == names[0] else names[0]
    _present, name = _pointer_name(served_code_pointer_path(root_dir))
    if name is not None and code_collection_matches_derived(name, other):
        return name
    return None


class ServedPointerUnverifiableError(JobError):
    """Which code collection a root serves cannot be established.

    The root's served-collection pointer is unreadable, malformed, or names a
    collection this root does not own under either backend. Anything that
    would delete, archive, or donate code on that reading refuses instead,
    so nothing is touched.
    """

    pointer_path: str

    def __init__(self, pointer_path: str) -> None:
        self.pointer_path = pointer_path
        super().__init__(
            JobErrorKind.SERVED_POINTER_UNVERIFIABLE,
            f"no verifiable served pointer at {pointer_path}: it is unreadable "
            "or names a collection this project does not own",
        )

    def __reduce__(self) -> tuple[type[ServedPointerUnverifiableError], tuple[str]]:
        # The message carries the kind prefix; rebuild from the path instead.
        return type(self), (self.pointer_path,)


def established_served_code_collection(
    root_dir: pathlib.Path | str,
    derived_name: str,
) -> str:
    """Return the code collection *root_dir* serves under *derived_name*'s backend.

    For consumers that act on the answer: a reset, an archive, a donor
    lookup. An absent pointer, or one naming this root's code collection
    under the other backend, establishes the derived name; an owned
    historical pointer establishes the generation it names. Reading never
    changes the pointer.

    Raises:
        ServedPointerUnverifiableError: any other pointer, so what the root
            serves is not established.
    """
    pointer = read_served_pointer(root_dir, derived_name)
    if pointer.verifiable:
        return pointer.collection or derived_name
    if other_backend_code_pointer(root_dir, derived_name) is not None:
        return derived_name
    raise ServedPointerUnverifiableError(str(served_code_pointer_path(root_dir)))


def resolve_served_code_collection(
    root_dir: pathlib.Path | str,
    derived_name: str,
) -> str:
    """Return the collection code reads resolve to for *root_dir*.

    A root a build before the canonical layout left serving a generation keeps
    reading it until an explicit code reset of that root discards it; every
    other root, and any pointer that cannot be verified, reads the derived
    name. Publication proof, not this resolver, decides whether the contents
    are readable.
    """
    return read_served_pointer(root_dir, derived_name).collection or derived_name


def retire_served_code_pointer(root_dir: pathlib.Path | str) -> None:
    """Return *root_dir*'s code reads to the derived name.

    A reset discards every code collection the root owns and recreates only the
    derived one, so a pointer naming anything else would address a collection
    that no longer exists. Removing it is idempotent: an absent pointer already
    resolves to the derived name.
    """
    served_code_pointer_path(root_dir).unlink(missing_ok=True)
