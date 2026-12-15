"""Hybrid search and query-builder helpers for the Qdrant vault store.

Split out of ``store_runtime.py`` as a mixin that
:class:`~vaultspec_rag.store_runtime.VaultStore` inherits. The methods own
dense/sparse query assembly, the RRF hybrid execution with its dense-only
fallback, filter construction, and result
mapping. They acquire the store's point locks exactly as before via the
``_point_lock`` guard the concrete store provides; the lifecycle/point-lock
design and its ordering stay in ``store_runtime.py``. Qdrant is imported function-local
so importing this module stays torch- and qdrant-free at module scope, matching
the rest of the local-mode store layer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from contextlib import AbstractContextManager

    from qdrant_client import QdrantClient
    from qdrant_client.http.models.models import (
        Condition,
        Filter,
        Prefetch,
        RecommendQuery,
        ScoredPoint,
        VectorInput,
    )

    from . import store_schema
    from ._source_types import IndexSource
    from .embeddings import SparseResult

logger = logging.getLogger(__name__)

__all__ = ["HybridSearchRequest", "_VaultSearchMixin"]


@dataclass(frozen=True, slots=True)
class HybridSearchRequest:
    """One dense/sparse store retrieval operation and its filters."""

    query_vector: list[float]
    query_text: str
    filters: dict[str, str] | None = None
    document_filters: Mapping[str, Sequence[str]] | None = None
    limit: int = 5
    sparse_vector: SparseResult | None = None
    like_ids: list[str | int] | None = None
    unlike_ids: list[str | int] | None = None
    exclude_domains: list[str] | None = None
    only_domains: list[str] | None = None
    within_paths: Sequence[str] | None = None
    outside_paths: Sequence[str] | None = None


@dataclass(frozen=True, slots=True)
class _HybridQuery:
    prefetch: list[Prefetch]
    dense_query: list[float] | RecommendQuery
    query_filter: Filter | None
    limit: int


class _VaultSearchMixin:
    """Search-side behaviour for ``VaultStore``.

    Depends on collection names, the Qdrant client, the ensure-collection
    entry points, the point-lock guard, and the stable-id hash - all provided
    by the concrete ``VaultStore`` this mixes into. The declarations below are
    type-checker-only shadows of those members; the runtime implementations
    live on ``VaultStore``.
    """

    if TYPE_CHECKING:
        TABLE_NAME: str
        CODE_TABLE_NAME: str
        DOCUMENT_TABLE_NAME: str
        _document_metadata_keys: tuple[store_schema.DeclaredMetadataKey, ...]

        @property
        def client(self) -> QdrantClient: ...

        def ensure_table(self) -> None: ...

        def ensure_code_table(self) -> None: ...

        def ensure_document_table(self) -> None: ...

        def _reconcile_for_read(
            self, collection: str, ensure: Callable[[], None]
        ) -> bool: ...

        def _point_lock(self, collection: str) -> AbstractContextManager[object]: ...

        @staticmethod
        def _stable_id(string_id: str) -> int: ...

    def hybrid_search(
        self,
        request: HybridSearchRequest,
    ) -> list[dict[str, Any]]:
        """Execute hybrid dense + sparse search with RRF on vault_docs.

        Args:
            request: Dense/sparse vectors, filters, result limit, and optional
                feedback values for this retrieval.

        Returns:
            List of result dicts with payload fields and
            ``_relevance_score``.

        Raises:
            UnexpectedResponse: Logged and caught internally;
                triggers dense-only fallback.
        """
        query_filter = self._build_filter(request.filters)
        dense_vec = request.query_vector
        dense_query: list[float] | RecommendQuery = self._build_dense_query(
            dense_vec,
            request.like_ids,
            request.unlike_ids,
            id_resolver=self._resolve_vault_feedback_id,
        )
        prefetch: list[Prefetch] = self._build_prefetch(
            dense_query, request.sparse_vector, query_filter, request.limit
        )
        scored_points = self._execute_hybrid_query(
            self.TABLE_NAME,
            "vault",
            _HybridQuery(prefetch, dense_query, query_filter, request.limit),
        )

        return self._points_to_dicts(scored_points, "doc_id")

    def hybrid_search_codebase(
        self,
        request: HybridSearchRequest,
    ) -> list[dict[str, Any]]:
        """Execute hybrid dense + sparse search with RRF on codebase_docs.

        Args:
            request: Dense/sparse vectors, filters, result limit, optional
                feedback values, and code-domain constraints for retrieval.

        Returns:
            List of result dicts with payload fields and
            ``_relevance_score``.

        Raises:
            UnexpectedResponse: Logged and caught internally;
                triggers dense-only fallback.
        """
        query_filter = self._build_code_filter(
            request.filters,
            exclude_domains=request.exclude_domains,
            only_domains=request.only_domains,
            within_paths=request.within_paths,
            outside_paths=request.outside_paths,
        )
        dense_vec = request.query_vector
        dense_query: list[float] | RecommendQuery = self._build_dense_query(
            dense_vec, request.like_ids, request.unlike_ids
        )
        prefetch: list[Prefetch] = self._build_prefetch(
            dense_query,
            request.sparse_vector,
            query_filter,
            request.limit,
        )
        scored_points = self._execute_hybrid_query(
            self.CODE_TABLE_NAME,
            "code",
            _HybridQuery(prefetch, dense_query, query_filter, request.limit),
        )

        return self._points_to_dicts(scored_points, "chunk_id")

    def hybrid_search_document(
        self,
        request: HybridSearchRequest,
    ) -> list[dict[str, Any]]:
        """Execute hybrid search against the independent document collection.

        A filter field mapped to a value list matches when any value matches.

        Raises:
            UnknownFilterKeyError: A filter field that is neither a document
                filter key nor a declared metadata field.
        """
        query_filter = self._build_document_filter(
            request.document_filters, self._document_metadata_keys
        )
        dense_query: list[float] = request.query_vector
        prefetch = self._build_prefetch(
            dense_query,
            request.sparse_vector,
            query_filter,
            request.limit,
        )
        scored_points = self._execute_hybrid_query(
            self.DOCUMENT_TABLE_NAME,
            "document",
            _HybridQuery(prefetch, dense_query, query_filter, request.limit),
        )
        return self._points_to_dicts(scored_points, "document_id")

    def document_extractor_ids(self, limit: int) -> tuple[str, ...]:
        """Return up to *limit* distinct ``extractor_id`` values, exactly counted.

        Reads a facet over the indexed field rather than scanning points, and
        takes the collection's point lock like any other read. An absent
        collection holds no extractor ids.
        """
        collection = self.DOCUMENT_TABLE_NAME
        if not self._reconcile_for_read(collection, self.ensure_document_table):
            return ()
        with self._point_lock(collection):
            response = self.client.facet(
                collection_name=collection,
                key="extractor_id",
                limit=limit,
                exact=True,
            )
        return tuple(str(hit.value) for hit in response.hits)

    def codebase_paths(self, limit: int) -> tuple[str, ...] | None:
        """Return every distinct indexed code path, or ``None`` past *limit*.

        Reads a facet over the keyword-indexed ``path`` field under the
        collection's point lock, like any other read. ``None`` means the
        collection holds more than *limit* distinct paths, so the listing would
        be partial and a caller must not treat it as the whole population. An
        absent collection holds no paths.
        """
        collection = self.CODE_TABLE_NAME
        if not self._reconcile_for_read(collection, self.ensure_code_table):
            return ()
        with self._point_lock(collection):
            response = self.client.facet(
                collection_name=collection,
                key="path",
                limit=limit,
                exact=True,
            )
        if len(response.hits) >= limit:
            return None
        return tuple(str(hit.value) for hit in response.hits)

    def _resolve_vault_feedback_id(self, doc_id: str) -> int:
        """Map a vault document id to an existing feedback point id.

        Vault documents are stored one point per chunk, so the natural
        feedback anchor is the head chunk. Stores written before
        chunking keep their point under the bare document id; probe
        both and use whichever exists so feedback works across layouts.

        Args:
            doc_id: Document stem from a prior search result.

        Returns:
            The integer point id to feed into the recommend query. Falls back
            to the head chunk when the collection is not there to probe -
            resolving an anchor must not be what brings it into being, and the
            search this anchors returns nothing either way.
        """
        head_id = self._stable_id(f"{doc_id}#c0")
        bare_id = self._stable_id(doc_id)
        try:
            if not self._reconcile_for_read(self.TABLE_NAME, self.ensure_table):
                return head_id
            with self._point_lock(self.TABLE_NAME):
                # Interactive search reads deliberately stay single-shot
                # rather than routing through the store's bounded retry:
                # a user-facing query should fail fast and fall back, not
                # spend seconds of backoff waiting for a backend to return.
                # Background index operations make the opposite trade.
                records = self.client.retrieve(
                    collection_name=self.TABLE_NAME,
                    ids=[head_id, bare_id],
                    with_payload=False,
                    with_vectors=False,
                )
        except (OSError, RuntimeError):
            logger.warning(
                "Could not resolve feedback id for %s; assuming the chunked head point",
                doc_id,
                exc_info=True,
            )
            return head_id
        existing = {record.id for record in records}
        return head_id if head_id in existing or bare_id not in existing else bare_id

    def _build_dense_query(
        self,
        dense_vec: list[float],
        like_ids: list[str | int] | None,
        unlike_ids: list[str | int] | None,
        id_resolver: Callable[[str], int] | None = None,
    ) -> list[float] | RecommendQuery:
        if not like_ids and not unlike_ids:
            return dense_vec

        from qdrant_client import models

        resolve = id_resolver or self._stable_id
        pos: list[VectorInput] = [dense_vec]
        if like_ids:
            pos.extend(resolve(i) if isinstance(i, str) else i for i in like_ids)
        neg: list[VectorInput] = (
            [resolve(i) if isinstance(i, str) else i for i in unlike_ids]
            if unlike_ids
            else []
        )
        return models.RecommendQuery(
            recommend=models.RecommendInput(
                positive=pos,
                negative=neg,
            )
        )

    def _build_prefetch(
        self,
        dense_query: list[float] | RecommendQuery,
        sparse_vector: SparseResult | None,
        query_filter: Filter | None,
        limit: int,
    ) -> list[Prefetch]:
        from qdrant_client import models

        prefetch: list[Prefetch] = [
            models.Prefetch(
                query=dense_query,
                using="dense",
                limit=limit * 4,
                filter=query_filter,
            ),
        ]

        if sparse_vector is not None:
            prefetch.append(
                models.Prefetch(
                    query=models.SparseVector(
                        indices=list(sparse_vector.indices),
                        values=list(sparse_vector.values),
                    ),
                    using="sparse",
                    limit=limit * 4,
                    filter=query_filter,
                ),
            )
        return prefetch

    def _execute_hybrid_query(
        self,
        collection_name: str,
        source: IndexSource,
        query: _HybridQuery,
    ) -> list[ScoredPoint]:
        from qdrant_client import models
        from qdrant_client.http.exceptions import (
            ResponseHandlingException,
            UnexpectedResponse,
        )

        if source == "code":
            ensure: Callable[[], None] = self.ensure_code_table
        elif source == "document":
            ensure = self.ensure_document_table
        else:
            ensure = self.ensure_table
        if not self._reconcile_for_read(collection_name, ensure):
            return []

        with self._point_lock(collection_name):
            dense_query = self._live_feedback_query(collection_name, query.dense_query)
            if dense_query is not query.dense_query:
                query = replace(
                    query,
                    dense_query=dense_query,
                    prefetch=[
                        item.model_copy(update={"query": dense_query})
                        if item.using == "dense"
                        else item
                        for item in query.prefetch
                    ],
                )
            if len(query.prefetch) < 2:
                results = self.client.query_points(
                    collection_name=collection_name,
                    query=query.dense_query,
                    using="dense",
                    limit=query.limit,
                    query_filter=query.query_filter,
                )
                return results.points

            try:
                results = self.client.query_points(
                    collection_name=collection_name,
                    prefetch=query.prefetch,
                    query=models.RrfQuery(rrf=models.Rrf(k=60)),
                    limit=query.limit,
                )
                return results.points
            except (
                UnexpectedResponse,
                ResponseHandlingException,
                ValueError,
            ) as exc:
                logger.warning(
                    "Hybrid search failed (%s), falling back to dense-only",
                    exc,
                )
                fallback = self.client.query_points(
                    collection_name=collection_name,
                    query=query.dense_query,
                    using="dense",
                    limit=query.limit,
                    query_filter=query.query_filter,
                )
                return fallback.points

    def _live_feedback_query(
        self, collection_name: str, query: list[float] | RecommendQuery
    ) -> list[float] | RecommendQuery:
        """Drop removed feedback anchors before either query execution path.

        A prior result can disappear when its source is changed or rebuilt.
        Both hybrid and dense fallback use the same recommendation, so retrying
        it unchanged cannot recover a missing point. The caller holds the point
        lock while resolving the exact requested IDs and executing the query.
        """
        from qdrant_client import models

        if not isinstance(query, models.RecommendQuery):
            return query
        feedback = query.recommend
        positive = feedback.positive or []
        negative = feedback.negative or []
        ids = list(
            dict.fromkeys(
                item for item in [*positive, *negative] if isinstance(item, (str, int))
            )
        )
        if not ids:
            return query
        records = self.client.retrieve(
            collection_name=collection_name,
            ids=ids,
            with_payload=False,
            with_vectors=False,
        )
        existing = {record.id for record in records}
        missing = set(ids) - existing
        if not missing:
            return query
        logger.warning(
            "Ignoring %s removed feedback anchors in %s", len(missing), collection_name
        )
        return models.RecommendQuery(
            recommend=feedback.model_copy(
                update={
                    "positive": [
                        item
                        for item in positive
                        if not isinstance(item, (str, int)) or item in existing
                    ],
                    "negative": [
                        item
                        for item in negative
                        if not isinstance(item, (str, int)) or item in existing
                    ],
                }
            )
        )

    @staticmethod
    def _points_to_dicts(
        scored_points: list[ScoredPoint], id_field: str
    ) -> list[dict[str, Any]]:
        """Convert Qdrant ScoredPoint list to result dicts.

        Args:
            scored_points: List of Qdrant ``ScoredPoint`` objects.
            id_field: Payload key that holds the string ID
                (e.g. ``"doc_id"`` or ``"chunk_id"``).

        Returns:
            List of dicts with payload fields, ``id``, and
            ``_relevance_score``.
        """
        results: list[dict[str, object]] = []
        for point in scored_points:
            row: dict[str, object] = dict(point.payload) if point.payload else {}
            if id_field not in row:
                logger.warning(
                    "Point %s missing id field '%s'",
                    point.id,
                    id_field,
                )
            row["id"] = row.pop(id_field, str(point.id))
            row["_relevance_score"] = point.score
            results.append(row)
        return results

    @staticmethod
    def _build_filter(
        filters: dict[str, str] | None,
    ) -> Filter | None:
        """Convert a filters dict into a Qdrant ``Filter``.

        Args:
            filters: Mapping of filter keys (``doc_type``,
                ``feature``, ``date``, ``tag``) to values.

        Returns:
            A ``qdrant_client.models.Filter`` instance, or ``None``
            if no valid conditions were produced.

        Raises:
            UnknownFilterKeyError: A key outside the vault filter keys.
        """
        if not filters:
            return None
        from qdrant_client import models

        from . import store_schema

        accepted = store_schema.VAULT_FILTER_KEYS
        conditions: list[Condition] = []
        for key, value in filters.items():
            if key not in accepted:
                _refuse_unknown_key(key, accepted, "vault")
            if not value:
                continue
            if key == "date":
                conditions.append(
                    models.FieldCondition(
                        key="date",
                        match=models.MatchValue(value=value),
                    ),
                )
            elif key == "tag":
                conditions.append(
                    models.FieldCondition(
                        key="tags",
                        match=models.MatchAny(any=[value]),
                    ),
                )
            elif key == "doc_type":
                # A comma-separated doc_type selects a union of pipeline kinds
                # (e.g. "adr,plan"); a single value stays an exact match.
                values = [v.strip() for v in value.split(",") if v.strip()]
                if len(values) == 1:
                    conditions.append(
                        models.FieldCondition(
                            key="doc_type",
                            match=models.MatchValue(value=values[0]),
                        ),
                    )
                elif values:
                    conditions.append(
                        models.FieldCondition(
                            key="doc_type",
                            match=models.MatchAny(any=values),
                        ),
                    )
            elif key == "feature":
                conditions.append(
                    models.FieldCondition(
                        key=key,
                        match=models.MatchValue(value=value),
                    ),
                )
        if not conditions:
            return None
        return models.Filter(must=conditions)

    @staticmethod
    def _build_code_filter(
        filters: dict[str, str] | None,
        *,
        exclude_domains: list[str] | None = None,
        only_domains: list[str] | None = None,
        within_paths: Sequence[str] | None = None,
        outside_paths: Sequence[str] | None = None,
    ) -> Filter | None:
        """Convert codebase filters into a Qdrant ``Filter``.

        Args:
            filters: Mapping of codebase filter keys (``language``,
                ``path``, ``node_type``, ``function_name``,
                ``class_name``) to exact-match values.
            exclude_domains: Noise domains to drop via a ``must_not``
                ``MatchAny`` on the ``domain`` payload field (pushdown).
            only_domains: When set, keep only chunks whose ``domain`` is
                in this set via a ``must`` ``MatchAny`` (pushdown).
            within_paths: When set, keep only chunks whose ``path`` is one of
                these indexed paths (pushdown of a resolved path scope).
            outside_paths: Drop chunks whose ``path`` is one of these indexed
                paths (pushdown of resolved path exclusions).

        Returns:
            A ``qdrant_client.models.Filter`` instance, or ``None``
            if no valid conditions were produced.

        Raises:
            UnknownFilterKeyError: A key outside the code filter keys.
        """
        from qdrant_client import models

        from . import store_schema

        # Re-listing these was how the document filter came to reject a key
        # the schema had indexed, silently returning unfiltered results.
        accepted = store_schema.CODE_FILTER_KEYS
        conditions: list[Condition] = []
        for key, value in (filters or {}).items():
            if key not in accepted:
                _refuse_unknown_key(key, accepted, "code")
            conditions.append(
                models.FieldCondition(
                    key=key,
                    match=models.MatchValue(value=value),
                ),
            )
        if only_domains:
            conditions.append(
                models.FieldCondition(
                    key="domain",
                    match=models.MatchAny(any=list(only_domains)),
                ),
            )
        if within_paths is not None:
            conditions.append(
                models.FieldCondition(
                    key="path",
                    match=models.MatchAny(any=list(within_paths)),
                ),
            )
        must_not: list[Condition] = []
        if exclude_domains:
            must_not.append(
                models.FieldCondition(
                    key="domain",
                    match=models.MatchAny(any=list(exclude_domains)),
                ),
            )
        if outside_paths:
            must_not.append(
                models.FieldCondition(
                    key="path",
                    match=models.MatchAny(any=list(outside_paths)),
                ),
            )
        if not conditions and not must_not:
            return None
        return models.Filter(must=conditions or None, must_not=must_not or None)

    @staticmethod
    def _build_document_filter(
        filters: Mapping[str, str | Sequence[str]] | None,
        declared: Sequence[store_schema.DeclaredMetadataKey] = (),
    ) -> Filter | None:
        """Build document filters on declared payload indexes only.

        A string value is an exact match. A value list matches when any value
        matches; one value stays an exact match and no values match nothing.
        Accepted fields are the document filter keys and the nested field of
        each metadata key in *declared*.

        Raises:
            UnknownFilterKeyError: A field that is neither.
        """
        if not filters:
            return None
        from qdrant_client import models

        from . import store_schema

        # The schema DECLARES which document payload keys carry an index, and
        # this filter may only use those. Re-listing them here meant a keyword
        # index added to the schema would be rejected as unknown, silently
        # dropping a legitimate filter and returning unfiltered results.
        accepted = (
            *store_schema.DOCUMENT_QUERY_FILTER_KEYS,
            *sorted(item.field for item in declared),
        )
        conditions: list[Condition] = []
        for key, value in filters.items():
            if key not in accepted:
                _refuse_unknown_key(key, accepted, "document")
            values = (value,) if isinstance(value, str) else tuple(value)
            match: models.MatchValue | models.MatchAny = (
                models.MatchValue(value=values[0])
                if len(values) == 1
                else models.MatchAny(any=list(values))
            )
            conditions.append(models.FieldCondition(key=key, match=match))
        return models.Filter(must=conditions)


def _refuse_unknown_key(
    key: str, accepted: Sequence[str], filter_kind: str
) -> NoReturn:
    from .search._validation import UnknownFilterKeyError

    raise UnknownFilterKeyError(key, accepted, filter_kind)
