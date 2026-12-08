"""The endpoint the persisted ranking-gate index is served on.

Every publication proof names the server's endpoint, so the cached index is
reusable only while each session serves it on the same ports. These pin that
the ports are a function of the cache path alone, and that a taken port moves
the server off the recorded endpoint - which makes the production incremental
run refuse the index - rather than starting it somewhere it cannot bind.
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING

import pytest

from ._frozen_corpus_evidence import frozen_corpus_server_ports

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_the_same_cache_is_served_on_the_same_ports(tmp_path: Path) -> None:
    cache = tmp_path / "frozen-corpus" / "c02c12cff950"

    first = frozen_corpus_server_ports(cache)

    assert frozen_corpus_server_ports(cache) == first
    assert first[1] == first[0] + 1


@pytest.mark.parametrize("held", [0, 1], ids=["http", "grpc"])
def test_a_taken_port_moves_the_server_off_the_recorded_endpoint(
    tmp_path: Path, held: int
) -> None:
    cache = tmp_path / "frozen-corpus" / "c02c12cff950"
    preferred = frozen_corpus_server_ports(cache)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", preferred[held]))
        holder.listen()
        fallback = frozen_corpus_server_ports(cache)

    # One port is held per case, so each case fails if that port goes unprobed.
    assert fallback[0] != preferred[0]
    assert preferred[held] not in fallback
