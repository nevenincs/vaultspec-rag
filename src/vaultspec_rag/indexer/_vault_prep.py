"""Vault document preparation and the shared :class:`IndexResult` type.

Reads markdown vault files, parses frontmatter via vaultspec-core, and
builds :class:`~vaultspec_rag._store_models.VaultDocument` instances ready for
embedding. Also defines the :class:`IndexResult` dataclass returned by
both indexers.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from vaultspec_core.vaultcore import (
    DocType,
    get_doc_type,
    parse_vault_metadata,
    scan_vault,
)

from .._markdown_passages import parse_markdown
from .._store_models import VaultChunk, VaultDocument
from ..job_control import NO_RUN_CONTROL
from ._chunking import TextSplitter, locate_pieces
from ._vault_identity import vault_document_id, vault_relative_path

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator, Mapping, Sequence

    from ..embeddings import EmbeddingModel
    from ..job_control import RunControl

logger = logging.getLogger(__name__)

__all__ = [
    "IndexResult",
    "IndexRunCounts",
    "IndexRunTelemetry",
    "_extract_feature",
    "_extract_status",
    "_extract_title",
    "finished_index_result",
    "index_run_started",
    "iter_vault_document_paths",
    "prepare_document",
    "split_document",
    "split_documents",
    "vault_document_from_text",
]

# Fan each worker's share out over several batches so one heavyweight
# document cannot serialize the tail of the pool behind a single task.
_SPLIT_BATCHES_PER_WORKER = 4

# ADR status lives in the H1 title, not frontmatter, in the canonical
# vaultspec-core form ``... | (**status:** `value`)``. The marker is optional
# (legacy ``# ADR: ...`` headings carry none) and the value may or may not be
# backtick-wrapped, so both patterns are tolerant of surrounding backticks and
# whitespace.
_STATUS_RE = re.compile(
    r"\(\s*\*\*status:\*\*\s*`?\s*([A-Za-z][A-Za-z-]*)\s*`?\s*\)",
    re.IGNORECASE,
)
_STATUS_SUFFIX_RE = re.compile(
    r"\s*\|\s*\(\s*\*\*status:\*\*.*?\)\s*$",
    re.IGNORECASE,
)


@dataclass
class IndexResult:
    """Result of an indexing operation.

    Attributes:
        total: Total number of items in the index after the operation.
        added: Number of newly indexed items.
        updated: Number of re-indexed (modified) items - items whose content
            was re-chunked and re-embedded.
        payload_updated: Number of items whose indexed metadata changed while
            their body did not, so their stored point payloads were rebuilt
            and their vectors left untouched. Reported separately from
            ``updated`` because the two cost different orders of magnitude:
            collapsing them would hide the difference between a run that
            reached the GPU and one that did not, which is the whole
            distinction the split fingerprint exists to draw.
        removed: Number of items removed from the index.
        duration_ms: Elapsed time for the operation in milliseconds, measured
            on the monotonic clock so a system clock step cannot skew it.
        device: Compute device used for embeddings (e.g. ``"cuda"``).
        files: Number of files processed (for codebase indexing).
        preprocess_ok: Number of files a document-preprocessing rule fed into
            the index this run (fresh runs and cache hits alike), surfaced so
            a working preprocess pipeline is positively observable and rule-fed
            content silently absent from the index is distinguishable from
            "no rules matched".
        preprocess_skipped: Number of files a document-preprocessing rule
            skipped this run (``on_error=skip``), surfaced so coverage gaps are
            never silent (#185).
        preprocess_failures: ``"rel_path: reason"`` for each skipped file.
        metadata_non_string: Per declared filterable metadata key, the
            document units this run indexed whose value of that key is not a
            string or a list of strings. They stay indexed but never match a
            filter on that key.
        reuse: Donor vector-reuse telemetry for this run (hit/miss counts,
            hit rate, estimated GPU seconds saved, donor availability), or
            ``None`` when reuse is disabled or the run never reached the
            encode pipeline.
        first_build: Whether an incremental request ran as this source's
            first full build, because the source had never been built. The
            one case in which the operation that ran exceeds the one asked
            for, so an in-process caller can report both rather than
            describing a full build as an update.
        drift: Source-drift telemetry for this run: the paths whose source
            moved while the run was recording them and had to be superseded,
            and any left stale for the next generation. Reported so drift
            volume is visible in its own right, because a run that remediates
            drift succeeds and therefore tells the circuit breaker nothing.
            ``None`` when the run never opened a generation.
    """

    total: int
    added: int
    updated: int
    removed: int
    duration_ms: int
    device: str
    payload_updated: int = 0
    files: int = 0
    preprocess_ok: int = 0
    preprocess_skipped: int = 0
    preprocess_failures: list[str] = field(default_factory=list)
    metadata_non_string: dict[str, int] = field(default_factory=dict)
    reuse: dict[str, object] | None = None
    drift: dict[str, object] | None = None
    first_build: bool = False


def index_run_started() -> float:
    """Return the start mark :func:`finished_index_result` measures from.

    Monotonic, because ``duration_ms`` is an elapsed time: a wall-clock step
    between start and finish would report a negative or inflated duration.
    """
    return time.monotonic()


@dataclass(frozen=True, slots=True)
class IndexRunCounts:
    """What one indexing run changed, in the units :class:`IndexResult` reports."""

    added: int = 0
    updated: int = 0
    removed: int = 0
    payload_updated: int = 0
    files: int = 0


@dataclass(frozen=True, slots=True)
class IndexRunTelemetry:
    """Observability one indexing run reports beside its change counts.

    ``drift`` stays ``None`` outside the code source: only code runs open a
    drift-tracking generation, so vault and document runs have no source
    drift supersession to report.
    """

    preprocess_ok: int = 0
    preprocess_failures: Sequence[str] = ()
    metadata_non_string: Mapping[str, int] = field(default_factory=dict[str, int])
    reuse: dict[str, object] | None = None
    drift: dict[str, object] | None = None


def finished_index_result(
    started: float,
    counts: IndexRunCounts,
    telemetry: IndexRunTelemetry,
    *,
    model: EmbeddingModel,
    total: int,
) -> IndexResult:
    """Build the result of an indexing run that started at *started*.

    Every indexer finishes through here so the duration, the device and the
    preprocess skip count are derived one way for every source.

    Args:
        started: The run's :func:`index_run_started` mark.
        counts: What the run changed.
        telemetry: What the run reports beside its counts.
        model: The embedding model the run encoded with.
        total: Items in the index after the run.

    Returns:
        The finished :class:`IndexResult`.
    """
    return IndexResult(
        total=total,
        added=counts.added,
        updated=counts.updated,
        removed=counts.removed,
        duration_ms=int((time.monotonic() - started) * 1000),
        device=model.device,
        payload_updated=counts.payload_updated,
        files=counts.files,
        preprocess_ok=telemetry.preprocess_ok,
        preprocess_skipped=len(telemetry.preprocess_failures),
        preprocess_failures=list(telemetry.preprocess_failures),
        metadata_non_string=dict(telemetry.metadata_non_string),
        reuse=telemetry.reuse,
        drift=telemetry.drift,
    )


def _first_h1(body: str) -> str:
    """Return the first H1 heading text (without the leading ``# ``), or ``""``."""
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def _extract_title(body: str) -> str:
    """Extract the first H1 heading, stripped of any trailing status marker.

    The canonical ADR heading carries a ``| (**status:** `value`)`` suffix; it
    is a status signal, not part of the title, so it is removed here (fixing
    the prior behaviour that leaked the marker into the displayed title).
    Non-ADR and legacy headings are returned unchanged.

    Args:
        body: Raw markdown text to scan.

    Returns:
        The cleaned heading text, or ``""`` if no H1 is found.
    """
    heading = _first_h1(body)
    if not heading:
        return ""
    return _STATUS_SUFFIX_RE.sub("", heading).strip()


def _extract_status(body: str) -> str:
    """Extract the ADR status encoded in the H1 title, lowercased.

    Returns the status value (e.g. ``"accepted"``, ``"superseded"``) when the
    ``(**status:** ...)`` marker is present, or ``""`` when absent (legacy
    ``# ADR: ...`` headings and every non-ADR document). Callers treat an empty
    status as ``unknown`` and active.

    Args:
        body: Raw markdown text to scan.

    Returns:
        The lowercased status value, or ``""`` when no marker is present.
    """
    heading = _first_h1(body)
    if not heading:
        return ""
    match = _STATUS_RE.search(heading)
    return match.group(1).lower() if match else ""


def _extract_feature(metadata_tags: list[str]) -> str:
    """Extract the feature tag (non-directory tag) from the tag list.

    Args:
        metadata_tags: List of frontmatter tag strings (e.g. ``["#plan", "#rag"]``).

    Returns:
        The feature tag value without the leading ``#``, or ``""`` if none found.
    """
    for tag in metadata_tags:
        if not DocType.from_tag(tag):
            return tag.lstrip("#")
    return ""


def split_document(
    doc: VaultDocument,
    chunk_chars: int,
) -> list[VaultChunk]:
    """Split a prepared document into heading-aware vault chunks.

    Uses the markdown-separator ``TextSplitter`` with no overlap so the
    chunks partition the body cleanly. A document whose body fits the
    budget (or is empty) still yields exactly one chunk, keeping every
    document findable by its title and metadata. The ordinal-0 chunk
    carries the full body so retrieval-by-id stays byte-exact.

    Each chunk also carries where it sits in the file - its line span and
    the section it opens under - and the answer-sized passages inside it,
    taken from one pass over the whole body so fence and heading state is
    known at every chunk boundary.

    Args:
        doc: Prepared document (vector fields are ignored).
        chunk_chars: Maximum characters per chunk.

    Returns:
        Ordered list of ``VaultChunk`` with empty vectors.
    """
    splitter = TextSplitter(
        chunk_size=max(1, chunk_chars),
        chunk_overlap=0,
        language="markdown",
    )
    split = splitter.split_text(doc.content)
    located = [
        (piece, offset)
        for piece, offset in zip(
            split, locate_pieces(doc.content, split, label=doc.path), strict=True
        )
        if piece.strip()
    ] or [(doc.content, 0)]
    structure = parse_markdown(doc.content, first_line=doc.body_line)
    chunks: list[VaultChunk] = []
    for ordinal, (piece, offset) in enumerate(located):
        end = offset + len(piece)
        passages = structure.clip(offset, end)
        lines = structure.span_lines(offset, end) or (doc.body_line, doc.body_line)
        chunks.append(
            VaultChunk(
                doc_id=doc.id,
                ordinal=ordinal,
                chunk_count=len(located),
                text=piece,
                path=doc.path,
                doc_type=doc.doc_type,
                feature=doc.feature,
                date=doc.date,
                tags=doc.tags,
                related=doc.related,
                title=doc.title,
                status=doc.status,
                doc_content=doc.content if ordinal == 0 else None,
                body_line=doc.body_line,
                line_start=lines[0],
                line_end=lines[1],
                section=passages[0].section if passages else structure.section_at(end),
                passages=passages,
            )
        )
    return chunks


def _split_document_batch(
    docs: list[VaultDocument],
    chunk_chars: int,
) -> list[VaultChunk]:
    """Split one ordered document batch (spawn-worker entry point).

    Runs inside CPU-only spawn workers: it must never construct an embedding
    model, touch CUDA, or pull a module-scope torch import onto this module's
    import chain.
    """
    return [chunk for doc in docs for chunk in split_document(doc, chunk_chars)]


def _plan_split_workers(docs: Sequence[VaultDocument]) -> int:
    """Decide the split worker count, gating auto mode on corpus size.

    Mirrors the code path's worker policy: ``index_chunk_workers`` ``0`` means
    auto (process CPU count) but engages the spawn pool only once the corpus
    crosses ``index_parallel_min_bytes`` - below that, worker startup cost
    outweighs the parallel split. An explicit positive value is honoured
    verbatim, clamped to the document count.
    """
    from ..config._settings import get_config

    cfg = get_config()
    configured = int(cfg.index_chunk_workers)
    workers = configured if configured > 0 else (os.process_cpu_count() or 1)
    workers = max(1, min(workers, len(docs)))
    if workers <= 1:
        return 1
    if configured > 0:
        return workers
    min_bytes = int(cfg.index_parallel_min_bytes)
    total = 0
    for doc in docs:
        total += len(doc.content)
        if total >= min_bytes:
            return workers
    return 1


def _split_documents_serial(
    docs: list[VaultDocument],
    chunk_chars: int,
    run_control: RunControl,
) -> list[VaultChunk]:
    """Split documents one at a time on the calling thread."""
    chunks: list[VaultChunk] = []
    for doc in docs:
        run_control.checkpoint()
        chunks.extend(split_document(doc, chunk_chars))
    run_control.checkpoint()
    return chunks


def split_documents(
    docs: list[VaultDocument],
    chunk_chars: int,
    *,
    run_control: RunControl = NO_RUN_CONTROL,
) -> list[VaultChunk]:
    """Split prepared documents into chunks, preserving document order.

    Whole-corpus markdown splitting is a pure-CPU stage that previously ran
    single-threaded for the entire corpus. Above the configured parallel byte
    gate it fans out across a ``spawn`` process pool whose workers do CPU-only
    work and never initialise CUDA. Output is identical to the serial path
    because workers run the same :func:`split_document` over contiguous,
    order-preserving batches.
    """
    from itertools import repeat

    workers = _plan_split_workers(docs)
    if workers <= 1:
        return _split_documents_serial(docs, chunk_chars, run_control)

    import multiprocessing
    from concurrent.futures.process import BrokenProcessPool

    from ._pool_guard import spawn_pool

    batch_size = max(
        1,
        -(-len(docs) // (workers * _SPLIT_BATCHES_PER_WORKER)),
    )
    batches = [
        docs[index : index + batch_size] for index in range(0, len(docs), batch_size)
    ]
    ctx = multiprocessing.get_context("spawn")
    chunks: list[VaultChunk] = []
    try:
        with spawn_pool(max_workers=workers, mp_context=ctx) as pool:
            for batch_chunks in pool.map(
                _split_document_batch,
                batches,
                repeat(chunk_chars),
            ):
                run_control.checkpoint()
                chunks.extend(batch_chunks)
    except BrokenProcessPool:
        logger.warning(
            "Document split process pool broke; splitting serially",
            exc_info=True,
        )
        return _split_documents_serial(docs, chunk_chars, run_control)
    run_control.checkpoint()
    return chunks


def iter_vault_document_paths(
    root_dir: pathlib.Path, *, run_control: RunControl = NO_RUN_CONTROL
) -> Iterator[pathlib.Path]:
    """Yield the typed corpus paths without reading bodies or opening the index."""
    for path in scan_vault(root_dir):
        run_control.checkpoint()
        if get_doc_type(path, root_dir) is not None:
            yield path
        run_control.checkpoint()


def prepare_document(
    path: pathlib.Path,
    root_dir: pathlib.Path,
    *,
    skip_read_errors: bool = True,
) -> VaultDocument | None:
    """Prepare a single vault document for indexing (without vector).

    Reads the file and delegates to :func:`vault_document_from_text`.

    Args:
        path: Absolute path to the markdown document file.
        root_dir: Workspace root directory used to compute the relative path.
        skip_read_errors: Whether unreadable sources may be omitted.

    Returns:
        A ``VaultDocument`` with an empty vector, or ``None`` if the file
        cannot be read or has no recognised doc type.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except Exception as e:
        if not skip_read_errors:
            raise
        logger.warning("Cannot read %s: %s", path, e)
        return None
    return vault_document_from_text(path, root_dir, text)


def vault_document_from_text(
    path: pathlib.Path,
    root_dir: pathlib.Path,
    content: str,
) -> VaultDocument | None:
    """Build a vault document from text already read off disk.

    Split out from :func:`prepare_document` so change detection can derive a
    document's fingerprint from the same parse that indexing would use. The
    two must agree: a fingerprint computed from a different reading of the
    frontmatter than the payload builder sees is a fingerprint that can miss a
    payload-visible change.

    Args:
        path: The document's path, used for doc-type and relative-path
            resolution only - it is not read here.
        root_dir: Workspace root directory used to compute the relative path.
        content: The document's full text, frontmatter included.

    Returns:
        A ``VaultDocument`` with an empty vector, or ``None`` when *path* has
        no recognised doc type.
    """
    metadata, body = parse_vault_metadata(content)
    doc_type_enum = get_doc_type(path, root_dir)

    if doc_type_enum is None:
        return None

    from ..config._settings import get_config

    docs_dir = root_dir / get_config().docs_dir
    rel_path = vault_relative_path(path, docs_dir, allow_basename=True)

    title = _extract_title(body)
    if not title:
        title = path.stem
    stripped = body.strip()

    feature = _extract_feature(metadata.tags)

    # Use relative path (without extension) as ID to avoid collisions
    # e.g., "adr/overview" instead of just "overview"
    doc_id = vault_document_id(rel_path)

    return VaultDocument(
        id=doc_id,
        path=rel_path,
        doc_type=doc_type_enum.value,
        feature=feature,
        date=metadata.date or "",
        tags=metadata.tags,
        related=metadata.related,
        title=title,
        status=_extract_status(body),
        content=stripped,
        body_line=_body_first_line(content, body, stripped),
        vector=[],  # filled during embedding step
    )


def _body_first_line(content: str, body: str, stripped: str) -> int:
    """Return the 1-based file line on which the stripped body begins.

    The body is the file's tail after the frontmatter, so its start is found
    from the end; a body that is not a suffix (a leading byte-order mark
    dropped by the parser) is located by search instead.
    """
    if content.endswith(body):
        start = len(content) - len(body) + (len(body) - len(body.lstrip()))
    else:
        start = max(content.find(stripped), 0)
    return content.count("\n", 0, start) + 1
