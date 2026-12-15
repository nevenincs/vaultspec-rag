"""Encode-seam donor vector reuse: adopt stored vectors instead of re-encoding.

One indexing run resolves at most one :class:`DonorReuseContext` (donor
discovery and eligibility are per-run decisions, never per-slice), and the
encode seam consults it before every slice encode: the slice's string point
ids are looked up in the eligible donor collections in rank order, each
fetched point's stored embedding evidence is compared byte-for-byte against the
canonical input this run would encode, and only verified hits adopt the donor's
dense and sparse vectors. Everything else - misses, verify failures, donor
read errors - degrades to the ordinary GPU encode. Payloads are always
rebuilt locally; vectors are the only thing reused.

Threading and GPU discipline: every donor call runs on the calling consumer
thread, strictly outside ``gpu_lock``; this module never imports torch and
never spawns a thread.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .._store_models import CodeChunk, DocumentChunk, VaultChunk
from ._donor_candidates import (
    DONOR_CANDIDATE_CAP,
    DONOR_INSPECTION_CAP,
    CollectionKind,
    evaluate_donor_eligibility,
    iter_donor_candidates,
)
from ._slicing import (
    code_embed_input,
    code_embed_text,
    vault_embed_input,
    vault_embed_text,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from ..store_runtime import DonorPoint, VaultStore

logger = logging.getLogger(__name__)

__all__ = [
    "FALLBACK_ENCODE_SECONDS_PER_CHUNK",
    "DonorReuseContext",
    "ReuseStats",
    "ReuseTelemetrySink",
    "resolve_donor_reuse",
]

#: Per-chunk encode-cost estimate used for the saved-GPU-seconds telemetry
#: when a run adopted every point and therefore produced no same-job encode
#: timing to derive the real rate from. Deliberately conservative (measured
#: rebuild-class jobs on the reference GPU average several times this per
#: chunk), and telemetry-only: no correctness decision reads it.
FALLBACK_ENCODE_SECONDS_PER_CHUNK = 0.02


@dataclass(slots=True)
class ReuseStats:
    """Mutable per-job reuse accounting, snapshotted into the job record.

    When donors are eligible, ``encode_seconds``/``encoded_chunks`` accumulate
    wall time for encoding misses. ``gpu_seconds_saved`` estimates avoided
    time from that per-chunk rate or the fallback rate for an all-hit run.
    Lookups and their failures count each donor request; a chunk can miss on
    one donor and still be adopted from another.
    """

    reuse_hits: int = 0
    reuse_misses: int = 0
    donor_absent: bool = False
    donor_collections: tuple[str, ...] = ()
    encode_seconds: float = 0.0
    encoded_chunks: int = 0
    point_lookups: int = 0
    lookup_miss_reasons: Counter[str] = field(default_factory=Counter)
    donor_rejections: Counter[str] = field(default_factory=Counter)
    on_snapshot: Callable[[dict[str, object]], None] | None = None

    def record_encode(self, seconds: float, chunks: int) -> None:
        """Accumulate one measured miss-encode span."""
        if chunks > 0 and seconds >= 0.0:
            self.encode_seconds += seconds
            self.encoded_chunks += chunks
            self.publish()

    def publish(self) -> None:
        """Publish a detached view from the thread accounting for this slice."""
        if self.on_snapshot is not None:
            self.on_snapshot(self.snapshot())

    @property
    def hit_rate(self) -> float:
        """Fraction of consulted points served from a donor (0.0 when none)."""
        consulted = self.reuse_hits + self.reuse_misses
        return self.reuse_hits / consulted if consulted else 0.0

    @property
    def gpu_seconds_saved(self) -> float:
        """Estimated encode time the adopted vectors avoided."""
        if self.encoded_chunks > 0:
            per_chunk = self.encode_seconds / self.encoded_chunks
        else:
            per_chunk = FALLBACK_ENCODE_SECONDS_PER_CHUNK
        return self.reuse_hits * per_chunk

    def snapshot(self) -> dict[str, object]:
        """Return the JSON-ready per-job telemetry block."""
        return {
            "reuse_hits": self.reuse_hits,
            "reuse_misses": self.reuse_misses,
            "point_lookups": self.point_lookups,
            "lookup_miss_reasons": dict(self.lookup_miss_reasons),
            "donor_rejections": dict(self.donor_rejections),
            "hit_rate": round(self.hit_rate, 4),
            "encoded_chunks": self.encoded_chunks,
            "encode_seconds": round(self.encode_seconds, 3),
            "gpu_seconds_saved": round(self.gpu_seconds_saved, 3),
            "donor_absent": self.donor_absent,
            "donor_collections": list(self.donor_collections),
        }


@runtime_checkable
class ReuseTelemetrySink(Protocol):
    """Optional progress-reporter capability for live donor telemetry."""

    def reuse_observed(self, reuse: dict[str, object]) -> None: ...


def _chunk_point_identity(
    chunk: CodeChunk | DocumentChunk | VaultChunk,
) -> tuple[str, str]:
    """Return one chunk's (string point id, expected donor evidence) pair.

    Code and vault chunks verify their complete canonical embedding input,
    including context that can change while body and point id remain equal.
    Document chunks retain their payload-content evidence contract.
    """
    if isinstance(chunk, CodeChunk):
        return chunk.id, code_embed_text(chunk)
    if isinstance(chunk, VaultChunk):
        return chunk.point_key, vault_embed_text(chunk)
    return chunk.id, chunk.payload.content


def _donor_evidence(
    chunk: CodeChunk | DocumentChunk | VaultChunk, payload: dict[str, object]
) -> str | None:
    """Rebuild, from a donor's stored payload, what its vectors were made from.

    Mirrors :func:`_chunk_point_identity`: code and vault evidence includes
    their canonical embedding context as well as the stored body.
    """
    content = payload.get("content")
    if not isinstance(content, str):
        return None
    if isinstance(chunk, CodeChunk):
        return _code_donor_evidence(payload, content)
    if isinstance(chunk, VaultChunk):
        title = payload.get("title")
        return vault_embed_input(title, content) if isinstance(title, str) else None
    return content


def _code_donor_evidence(payload: dict[str, object], content: str) -> str | None:
    """Rebuild code input only when every canonical context field is known."""
    scope_fields = ("module_path", "class_name", "function_name", "signature")
    if not {"path", "content", *scope_fields}.issubset(payload):
        return None
    path = payload["path"]
    if not isinstance(path, str):
        return None
    scope: list[str | None] = []
    for name in scope_fields:
        value = payload[name]
        if value is not None and not isinstance(value, str):
            return None
        scope.append(value)
    module_path, class_name, function_name, signature = scope
    return code_embed_input(
        path, (module_path, class_name, function_name), signature, content
    )


def _verify_and_adopt(
    chunk: CodeChunk | DocumentChunk | VaultChunk,
    point: DonorPoint,
    expected_content: str,
    *,
    sparse_required: bool,
) -> str | None:
    """Verify one donor point against a chunk and adopt its vectors on a hit.

    A hit requires the donor's evidence (see :func:`_donor_evidence`) to equal
    *expected_content* byte-for-byte AND (when the run writes sparse vectors)
    the donor point to carry a sparse vector. On a hit the chunk's dense and
    sparse vector fields are overwritten and the function returns ``None``.
    On a miss the chunk stays untouched and a reason is returned.
    """
    if _donor_evidence(chunk, point.payload) != expected_content:
        # Same point id, different stored bytes: the id scheme's residual
        # collision/staleness risk lands here and MUST read as a miss, never
        # an adoption.
        return "embedding_evidence_mismatch"
    if sparse_required and (
        point.sparse_indices is None or point.sparse_values is None
    ):
        return "sparse_vector_unavailable"
    chunk.vector = list(point.dense)
    if sparse_required and point.sparse_indices is not None:
        chunk.sparse_indices = list(point.sparse_indices)
        chunk.sparse_values = list(point.sparse_values or [])
    else:
        chunk.sparse_indices = []
        chunk.sparse_values = []
    return None


@dataclass(slots=True)
class _DonorAdoptionState:
    """Mutable per-slice state shared while consulting donor collections."""

    chunks: Sequence[CodeChunk | DocumentChunk | VaultChunk]
    identities: Sequence[tuple[str, str]]
    remaining: dict[str, int]
    adopted: list[bool]
    sparse_required: bool


@dataclass(slots=True)
class DonorReuseContext:
    """One run's resolved donor set plus its accounting.

    ``donor_collections`` is the consultation order (first verified hit
    wins per point). The context performs read-only store calls and chunk
    vector-field writes; it never encodes, upserts, or touches the GPU.
    """

    store: VaultStore
    donor_collections: tuple[str, ...]
    stats: ReuseStats = field(default_factory=ReuseStats)

    def adopt_verified_vectors(
        self,
        chunks: Sequence[CodeChunk | DocumentChunk | VaultChunk],
        *,
        sparse_required: bool,
    ) -> list[bool]:
        """Adopt donor vectors onto verified hits; return the per-chunk mask.

        A point is a hit only when a donor stores it under the identical
        string id AND its complete stored embedding evidence equals the chunk's
        expected evidence byte-for-byte AND (when this run writes sparse
        vectors) the donor point carries a sparse vector. Everything else,
        including a donor read failure, stays a miss for the caller to
        encode. The returned mask is index-aligned with ``chunks``.
        """
        identities = [_chunk_point_identity(chunk) for chunk in chunks]
        adopted = [False] * len(chunks)
        remaining: dict[str, int] = {}
        for index, (chunk_id, _content) in enumerate(identities):
            remaining.setdefault(chunk_id, index)
        for collection in self.donor_collections:
            if not remaining:
                break
            self._adopt_from_collection(
                collection,
                _DonorAdoptionState(
                    chunks=chunks,
                    identities=identities,
                    remaining=remaining,
                    adopted=adopted,
                    sparse_required=sparse_required,
                ),
            )
        hits = sum(adopted)
        self.stats.reuse_hits += hits
        self.stats.reuse_misses += len(chunks) - hits
        self.stats.publish()
        return adopted

    def _adopt_from_collection(
        self,
        collection: str,
        state: _DonorAdoptionState,
    ) -> None:
        """Consult one donor collection, adopting each verified hit in place.

        Reads the still-outstanding ids from *collection* in a single batch;
        a read failure is logged and degrades every outstanding id to a miss
        (the caller encodes them). Each verified hit clears its id from
        *remaining* and flips its index in *adopted*.
        """
        requested = len(state.remaining)
        self.stats.point_lookups += requested
        try:
            found = self.store.retrieve_donor_points(collection, list(state.remaining))
        except Exception:
            logger.warning(
                "Donor read against %s failed; encoding its misses instead",
                collection,
                exc_info=True,
            )
            self.stats.lookup_miss_reasons["read_failed"] += requested
            return
        missing = requested
        for chunk_id, point in found.items():
            index = state.remaining.get(chunk_id)
            if index is None:
                continue
            missing -= 1
            reason = _verify_and_adopt(
                state.chunks[index],
                point,
                state.identities[index][1],
                sparse_required=state.sparse_required,
            )
            if reason is None:
                state.adopted[index] = True
                del state.remaining[chunk_id]
            else:
                self.stats.lookup_miss_reasons[reason] += 1
        if missing:
            self.stats.lookup_miss_reasons["point_unavailable"] += missing


def resolve_donor_reuse(
    root: Path,
    kind: CollectionKind,
    store: VaultStore,
    *,
    expected_content_epoch: str,
) -> tuple[ReuseStats | None, DonorReuseContext | None]:
    """Resolve one run's donor context, exactly once per index run.

    Returns ``(None, None)`` when the reuse knob is off - the baseline path,
    with no donor consultation and no telemetry block on the job record.
    When the knob is on, the stats object is always returned so the job
    records reuse accounting even when no eligible donor exists
    (``donor_absent``); the context is ``None`` in that case.

    Discovery and every eligibility gate fail closed: any error here
    degrades to "no donors" and can never fail the indexing job.
    """
    from ..config._settings import get_config

    cfg = get_config()
    if not bool(cfg.index_reuse_enabled):
        return None, None
    stats = ReuseStats()
    backend = "server" if cfg.effective_server_mode() else "local"
    try:
        candidates = iter_donor_candidates(
            root,
            kind,
            backend=backend,
            cap=DONOR_INSPECTION_CAP,
            on_pointer_unavailable=lambda: stats.donor_rejections.update(
                ("pointer_unavailable",)
            ),
        )
    except Exception:
        logger.warning("Donor discovery failed; indexing without reuse", exc_info=True)
        stats.donor_rejections["discovery_failed"] += 1
        stats.donor_absent = True
        return stats, None
    eligible: list[str] = []
    for candidate in candidates:
        try:
            verdict = evaluate_donor_eligibility(
                candidate,
                kind=kind,
                expected_content_epoch=expected_content_epoch,
                donor_schema_probe=store.donor_vector_schema,
            )
            supported = verdict.eligible and store.supports_donor_reads(
                candidate.collection
            )
        except Exception:
            logger.warning(
                "Donor eligibility check failed for %s; skipping it",
                candidate.collection,
                exc_info=True,
            )
            stats.donor_rejections["eligibility_check_failed"] += 1
            continue
        if not verdict.eligible:
            stats.donor_rejections.update(reason.value for reason in verdict.reasons)
            logger.debug(
                "Donor %s ineligible: %s",
                candidate.collection,
                ",".join(reason.value for reason in verdict.reasons),
            )
            continue
        if not supported:
            stats.donor_rejections["read_unsupported"] += 1
            continue
        eligible.append(candidate.collection)
        if len(eligible) == DONOR_CANDIDATE_CAP:
            break
    if not eligible:
        stats.donor_absent = True
        return stats, None
    stats.donor_collections = tuple(eligible)
    return stats, DonorReuseContext(
        store=store,
        donor_collections=tuple(eligible),
        stats=stats,
    )
