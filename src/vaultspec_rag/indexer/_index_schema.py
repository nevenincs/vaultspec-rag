"""Canonical point and embedding-input schema identities."""

import json
from typing import Final

CODE_EMBED_SCHEMA: Final = 2
DOCUMENT_EMBED_SCHEMA: Final = 1
VAULT_POINT_SCHEMA: Final = 3

__all__ = [
    "CODE_EMBED_SCHEMA",
    "DOCUMENT_EMBED_SCHEMA",
    "VAULT_POINT_SCHEMA",
    "embedding_schema_identity",
    "recorded_model_identity",
]


def recorded_model_identity(*, sparse_enabled: bool) -> str:
    """Return the identity of the models that encode points in this process.

    The identity names each model's repository and the commit its weights are
    loaded at. A same-named model moved to other weights produces different
    vectors, so a proof recorded under one commit cannot vouch for points the
    other would encode. A ``None`` revision means no commit is named and the
    hub's default is loaded, which is recorded as such rather than guessed.
    """
    from ..config._settings import dense_model_repo, sparse_model_repo

    dense = dense_model_repo()
    sparse = sparse_model_repo() if sparse_enabled else None
    return json.dumps(
        {
            "dense": dense.repo,
            "dense_revision": dense.revision,
            "sparse": sparse.repo if sparse is not None else None,
            "sparse_revision": sparse.revision if sparse is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def embedding_schema_identity(
    model_identity: str, dense_dimensions: int, embedding_schema: int | str
) -> str:
    """Return the proof's embedding identity for one model, width and layout."""
    return f"{model_identity}:{dense_dimensions}:{embedding_schema}"
