"""CLI coverage for the search service-safety and fallback contract."""

from __future__ import annotations

import json
import os
import re
import typing

import pytest

from ._cli_helpers import (
    _assert_no_table_borders,
    _assert_record,
    _empty_search_contract_server,
    _expected_code_search_request,
    _invoke_search_contract,
    _plain_lines,
    _search_output_contract_server,
    _slow_search_contract_server,
    _sparse_search_output_contract_server,
    app,
    invoke_timed_out_search,
    runner,
    search_records,
    store_locked_by_another_process,
)

if typing.TYPE_CHECKING:
    import http.server
    import threading
    from pathlib import Path


def _search_body(output: str) -> str:
    lines = _plain_lines(output)
    advisory = (
        "Filter with --type code --language python, --type vault --doc-type adr, "
        "or --type document; verify source/doc_type in --json (all: --type combined)."
    )
    assert lines[0] == advisory
    # Duplicating guidance in a child-process renderer override failed this
    # count assertion (exit 1); the unmodified renderer passed (exit 0).
    assert lines.count(advisory) == 1
    return "\n".join(lines[1:])


class TestSearchSafetyContract:
    """Fail-hard fast path + path indicator + tqdm suppression."""

    @pytest.mark.unit
    def test_search_port_dead_default_fails_hard(self, tmp_path: Path):
        """--port unreachable + no --allow-fallback exits non-zero."""
        (tmp_path / ".vaultspec").mkdir()
        result = runner.invoke(
            app,
            [
                "--target",
                str(tmp_path),
                "search",
                "anything",
                "--limit",
                "3",
                "--port",
                "1",
            ],
        )
        # Mutation evidence: forcing `_local_search_mandated` to return True
        # made this default request run locally and failed the nonzero-exit
        # assertion below (exit 1); restoration passed (exit 0).
        assert result.exit_code != 0
        normalized = " ".join(result.output.split())
        assert "unreachable" in normalized.lower()
        assert "allow-fallback" in normalized.lower()
        # The refusal has to say it declined to run locally, not merely that
        # the service is down: an operator who reads only the first clause
        # would otherwise assume the search had silently fallen back.
        assert "run search locally" in normalized
        assert "one user only" in normalized
        assert "agents waiting" not in normalized
        assert "single-agent" not in normalized
        assert "Qdrant lock" not in normalized
        assert "in-process" not in normalized

    @pytest.mark.unit
    def test_search_port_dead_with_allow_fallback_no_warning(self, tmp_path: Path):
        """--allow-fallback does NOT emit the legacy fallthrough warning."""
        (tmp_path / ".vaultspec").mkdir()
        result = runner.invoke(
            app,
            [
                "--target",
                str(tmp_path),
                "search",
                "anything",
                "--port",
                "1",
                "--allow-fallback",
            ],
        )
        normalized = " ".join(result.output.split())
        assert "falling back to in-process" not in normalized

    @pytest.mark.unit
    def test_index_exclude_warning_uses_running_service_language(self, tmp_path: Path):
        (tmp_path / ".vaultspec").mkdir()
        result = runner.invoke(
            app,
            [
                "--target",
                str(tmp_path),
                "index",
                "--type",
                "code",
                "--port",
                "1",
                "--exclude",
                "temp.py",
            ],
        )

        assert result.exit_code != 0
        normalized = " ".join(result.output.split())
        assert "--exclude is ignored when using the running service." in normalized
        assert "RAG service" not in normalized

    @pytest.mark.unit
    def test_search_command_renders_numbered_results_from_http_response(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vaultspec").mkdir()
        server, thread, requests = _search_output_contract_server()
        try:
            result = _invoke_search_contract(tmp_path, server.server_port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

        assert result.exit_code == 0, result.output
        expected = _expected_code_search_request(tmp_path, "service status")
        expected["freshness_policy"] = "immediate"
        assert requests == [expected]
        records = search_records(_search_body(result.output))
        assert [record["number"] for record in records] == [1, 2]
        _assert_record(
            records[0],
            number=1,
            location="src/search_ui.py:12",
            text="def render_search_results():\nreturn 'full service text'",
            disk_tag="file not checked: missing_line_range",
        )
        _assert_record(
            records[1],
            number=2,
            location="docs/ops.md#service-status",
            disk_tag="file not checked: missing_line_range",
            text="Use server status for service readiness and current work.",
        )
        lines = _plain_lines(_search_body(result.output))
        assert lines[0] == (
            "1. src/search_ui.py:12 [file not checked: missing_line_range]"
        )
        assert lines[1] == "def render_search_results():"
        assert lines[2] == "return 'full service text'"
        assert " - " not in lines[0]
        _assert_no_table_borders(result.output)

    @pytest.mark.unit
    def test_search_structure_filter_sends_service_node_type(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vaultspec").mkdir()
        server, thread, requests = _search_output_contract_server()
        try:
            result = _invoke_search_contract(
                tmp_path,
                server.server_port,
                "--structure",
                "function",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

        assert result.exit_code == 0, result.output
        expected = _expected_code_search_request(tmp_path, "service status")
        expected["freshness_policy"] = "immediate"
        expected["node_type"] = "function"
        assert requests == [expected]
        assert "--node-type" not in result.output

    @pytest.mark.unit
    def test_search_prefer_accepts_user_facing_value_alias(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vaultspec").mkdir()
        server, thread, requests = _search_output_contract_server()
        try:
            result = _invoke_search_contract(
                tmp_path,
                server.server_port,
                "--prefer",
                "production",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

        assert result.exit_code == 0, result.output
        expected = _expected_code_search_request(tmp_path, "service status")
        expected["freshness_policy"] = "immediate"
        expected["prefer"] = "prod"
        assert requests == [expected]

    @pytest.mark.unit
    def test_search_command_humanizes_missing_result_location(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vaultspec").mkdir()
        server, thread, requests = _sparse_search_output_contract_server()
        try:
            result = _invoke_search_contract(tmp_path, server.server_port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

        assert result.exit_code == 0, result.output
        expected = _expected_code_search_request(tmp_path, "service status")
        expected["freshness_policy"] = "immediate"
        assert requests == [expected]
        records = search_records(_search_body(result.output))
        _assert_record(
            records[0],
            number=1,
            location="location-not-reported",
            text="result text without a source location",
        )
        assert "<unknown>" not in result.output
        assert "unknown" not in result.output.lower()
        _assert_no_table_borders(result.output)

    @pytest.mark.unit
    def test_search_command_scores_flag_uses_plain_score_label(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vaultspec").mkdir()
        server, thread, _requests = _search_output_contract_server()
        try:
            result = _invoke_search_contract(tmp_path, server.server_port, "--scores")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

        assert result.exit_code == 0, result.output
        records = search_records(_search_body(result.output))
        _assert_record(
            records[0],
            number=1,
            location="src/search_ui.py:12",
            text="def render_search_results():\nreturn 'full service text'",
            score="0.8750",
            disk_tag="file not checked: missing_line_range",
        )
        _assert_no_table_borders(result.output)

    @pytest.mark.unit
    def test_empty_search_command_humanizes_service_diagnostics(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vaultspec").mkdir()
        server, thread, requests = _empty_search_contract_server()
        try:
            result = runner.invoke(
                app,
                [
                    "--target",
                    str(tmp_path),
                    "search",
                    "missing symbol",
                    "--type",
                    "code",
                    "--limit",
                    "2",
                    "--port",
                    str(server.server_port),
                ],
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

        assert result.exit_code == 0, result.output
        expected = _expected_code_search_request(tmp_path, "missing symbol")
        expected["freshness_policy"] = "immediate"
        assert requests == [expected]
        lines = _plain_lines(_search_body(result.output))
        assert lines[0].endswith("missing symbol")
        assert lines[1].startswith("Why:")
        assert "No indexed code items are available" in lines[1]
        count_match = re.fullmatch(r"Indexed source code sections: (\d+)\.", lines[2])
        assert count_match is not None
        assert int(count_match.group(1)) == 0
        assert "Project mismatch: requested project differs from indexed project." in (
            lines
        )
        assert "Requested project: current project" in lines
        assert "Indexed project: other project" in lines
        next_actions = lines[lines.index("Next actions:") + 1 :]
        assert next_actions == [
            "- vaultspec-rag index --type code --port 8766",
            "- vaultspec-rag server status",
        ]
        assert "index is for" not in result.output
        assert not any("=" in line for line in lines)

    # Local search claims the GPU first: beside a resident service that owns
    # it the search is refused before any index is read. The refusal this
    # asserts is only reachable from the lane that borrows the GPU.
    @pytest.mark.cuda
    def test_empty_local_fallback_search_is_actionable(self, tmp_path: Path) -> None:
        (tmp_path / ".vaultspec").mkdir()
        result = runner.invoke(
            app,
            [
                "--target",
                str(tmp_path),
                "search",
                "missing local symbol",
                "--type",
                "vault",
                "--limit",
                "1",
                "--port",
                "1",
                "--allow-fallback",
            ],
        )

        assert result.exit_code == 1, result.output
        normalized = " ".join(_plain_lines(result.output))
        compact = "".join(normalized.split())
        assert "".join(str(tmp_path).split()) in compact
        assert "Code: index_unavailable" in normalized
        assert "Readiness: unavailable / unverifiable / non_authoritative" in normalized
        assert "vault: unavailable, unverifiable, reason=index_not_built" in normalized
        assert "The index has not been built yet" in normalized
        assert "cannot establish that no matching content exists" in normalized
        assert "server jobs --state active --index vault" in normalized
        assert (
            "".join(f"--target {tmp_path} index --rebuild --type vault".split())
            in compact
        )
        assert "No vault results found" not in result.output
        _assert_no_table_borders(result.output)

    @pytest.mark.unit
    def test_suppress_hf_progress_sets_env(self, monkeypatch: pytest.MonkeyPatch):
        """_suppress_hf_progress sets the HF env vars idempotently."""
        from ..cli._search import _suppress_hf_progress

        monkeypatch.delenv("HF_HUB_DISABLE_PROGRESS_BARS", raising=False)
        monkeypatch.delenv("TRANSFORMERS_VERBOSITY", raising=False)
        _suppress_hf_progress()
        assert os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] == "1"
        assert os.environ["TRANSFORMERS_VERBOSITY"] == "error"

    # Local search claims the GPU first: beside a resident service that owns
    # it the search is refused before any index is read. The refusal this
    # asserts is only reachable from the lane that borrows the GPU.
    @pytest.mark.cuda
    def test_search_locked_store_raises_actionable_error(self, tmp_path: Path):
        """A store held by another process prints the routing-mode message.

        The lock is real and foreign. A ``VaultStore`` in this interpreter does
        not block a second open - the lock is per process - so a same-process
        holder proves nothing, and substituting the search proved only that the
        renderer can format an exception someone constructed by hand.

        Driving the real condition found a defect the substitution hid: the
        index counts taken before the search also open the store, and they sat
        outside the guard, so a genuinely busy store exited non-zero with no
        output at all and this message never reached the operator it was
        written for.

        Proven able to fail: dropping the holder lets the store open and the
        search returns an ordinary empty result on exit zero.
        """
        (tmp_path / ".vaultspec").mkdir()

        # Search is service-first: the local store is only opened under an
        # explicit local mandate, so --allow-fallback is required to reach the
        # in-process path that surfaces the locked-store message.
        with store_locked_by_another_process(tmp_path):
            result = runner.invoke(
                app,
                [
                    "--target",
                    str(tmp_path),
                    "search",
                    "anything",
                    "--allow-fallback",
                ],
            )
        assert result.exit_code != 0
        normalized = " ".join(result.output.split())
        assert "local search index" in normalized
        assert "background service" in normalized
        assert "automatic index update" in normalized
        assert "vaultspec-rag server status" in normalized
        assert "vaultspec-rag server stop" in normalized
        assert "orphaned Python process" in normalized
        assert "server mcp" not in normalized
        assert "MCP" not in normalized
        assert "direct local-store search" not in normalized
        assert "RAG service" not in normalized
        assert "file watcher" not in normalized

    # Local search claims the GPU first: beside a resident service that owns
    # it the search is refused before any index is read. The refusal this
    # asserts is only reachable from the lane that borrows the GPU.
    @pytest.mark.cuda
    def test_search_locked_store_json_mode(self, tmp_path: Path):
        """A store held by another process reports local_store_locked under --json.

        The lock is real and foreign. A ``VaultStore`` in this interpreter does
        not block a second open - the lock is per process - so a same-process
        holder proves nothing, and substituting the search proved only that the
        renderer can format an exception someone constructed by hand.

        Driving the real condition found a defect the substitution hid: the
        index counts taken before the search also open the store, and they sat
        outside the guard, so a genuinely busy store exited non-zero with no
        output at all and this message never reached the operator it was
        written for.

        Proven able to fail: dropping the holder lets the store open and the
        search returns an ordinary empty result on exit zero.
        """
        (tmp_path / ".vaultspec").mkdir()

        # Search is service-first: the local store is only opened under an
        # explicit local mandate, so --allow-fallback is required to reach the
        # in-process path that surfaces the locked-store message.
        with store_locked_by_another_process(tmp_path):
            result = runner.invoke(
                app,
                [
                    "--target",
                    str(tmp_path),
                    "search",
                    "anything",
                    "--allow-fallback",
                    "--json",
                ],
            )
        assert result.exit_code != 0
        data = typing.cast("dict[str, object]", json.loads(result.output.strip()))
        assert data["ok"] is False
        assert data["error"] == "local_store_locked"
        message = data["message"]
        assert isinstance(message, str)
        assert "local search index" in message
        assert "background service" in message
        assert "automatic index update" in message
        remediation_raw = data["remediation"]
        assert isinstance(remediation_raw, list)
        remediation = typing.cast("list[str]", remediation_raw)
        assert "vaultspec-rag server status" in remediation
        assert "vaultspec-rag server stop" in remediation
        assert not any("server mcp" in item.lower() for item in remediation)
        assert "direct local-store search" not in message
        assert "RAG service" not in message
        assert "file watcher" not in message

    @pytest.mark.unit
    def test_search_timeout_is_transport_only(self, tmp_path: Path):
        """A real stalled response reports only the transport failure."""
        from ..serviceclient._search_transport import try_http_search

        server, thread = _slow_search_contract_server()
        try:
            res = try_http_search(
                query="test",
                search_type="vault",
                top_k=5,
                port=server.server_address[1],
                project_root=str(tmp_path),
                timeout=0.01,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert isinstance(res, dict)
        assert res["ok"] is False
        assert res["error"] == "http_call_failed"
        msg = res["message"]
        assert isinstance(msg, str)
        assert "failed: TimeoutError:" in msg
        for client_diagnosis in (
            "diagnostics",
            "readiness",
            "retryable",
            "remediation",
        ):
            assert client_diagnosis not in res

    @pytest.mark.unit
    def test_search_timeout_human_output_is_plain_diagnostic(
        self, tmp_path: Path
    ) -> None:
        """Human output identifies a transport error without readiness guesses."""
        result, port = invoke_timed_out_search(tmp_path)

        assert result.exit_code == 1, result.output
        folded = " ".join(_plain_lines(result.output))
        assert f"Error: HTTP search on port {port} failed: TimeoutError:" in folded
        assert "Code: http_call_failed" in folded
        # Mutation evidence: restoring timeout health/jobs diagnosis added a
        # Service line and failed this exact assertion (exit 1); restoration
        # passed (exit 0), preserving server ownership of readiness facts.
        assert "Service:" not in result.output
        assert "Work:" not in result.output
        assert "Next actions:" not in result.output
        for forbidden in (
            "same_project_search_strategy",
            "Backend Contract",
            "Search Concurrency",
            "Cross-project Search",
            "Storage Process Model",
            "http_search_timeout",
            "┌",
            "│",
            "└",
        ):
            assert forbidden not in result.output

    @pytest.mark.unit
    def test_search_timeout_json_is_transport_only(self, tmp_path: Path) -> None:
        """JSON exposes the transport error without synthesized service facts."""
        result, _port = invoke_timed_out_search(tmp_path, "--json")

        assert result.exit_code == 1, result.output
        envelope = typing.cast("dict[str, object]", json.loads(result.output))
        assert envelope["ok"] is False
        assert envelope["command"] == "search"
        assert envelope["error"] == "http_call_failed"
        assert isinstance(envelope["message"], str)
        assert "failed: TimeoutError:" in envelope["message"]
        assert set(envelope) == {"ok", "command", "error", "message"}


def _shortfall_contract_server(
    *,
    shortfall: dict[str, object] | None,
    results: bool,
) -> tuple[http.server.HTTPServer, threading.Thread]:
    """Start a service returning one code search envelope.

    ``shortfall`` is placed on ``index_state`` exactly as the daemon places it,
    so the CLI under test reads a real wire payload rather than a hand-built
    object, and ``None`` reproduces a complete index.
    """
    import http.server
    import threading

    from ._http_stubs import QuietHandler

    index_state: dict[str, object] = {
        "source": "code",
        "indexed_count": 4,
        "indexed_target_root": "",
        "requested_target_root": "",
        "target_matches": True,
        "status": "available",
    }
    if shortfall is not None:
        index_state["shortfall"] = shortfall

    class _ShortfallHandler(QuietHandler):
        def do_POST(self):
            if self.path != "/search":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            payload: dict[str, object] = {
                "ok": True,
                "results": (
                    [
                        {
                            "id": "survivor",
                            "source": "codebase",
                            "title": "src/only_survivor.py",
                            "score": 0.9,
                            "location": {
                                "path": "src/only_survivor.py",
                                "line_start": 3,
                            },
                            "text": {
                                "preview_excerpt": "def survivor",
                                "indexed_chunk_text": "def survivor",
                            },
                            "file_on_disk": "not_checked",
                        }
                    ]
                    if results
                    else []
                ),
                "index_state": index_state,
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

    server = http.server.HTTPServer(("127.0.0.1", 0), _ShortfallHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class TestIncompleteIndexCannotAnswerSilently:
    """A search over a demonstrably truncated index must say so.

    The latch this guards against is a code collection holding a fraction of
    its corpus while answering normally: well-formed results, a plausible
    count, no error. Because semantic search is the grounding step before code
    is written, a confident answer over that fraction is a false negative to
    "does this already exist?", which is how duplicate implementations get
    written. These tests pin that the warning appears whenever the service
    reports a shortfall - with results and without - and never otherwise.

    Proven able to fail. Suppressing the CLI's shortfall branch (making
    ``_render_breadth_shortfall`` return before printing) fails
    ``test_shortfall_warns_over_returned_results`` and
    ``test_shortfall_warns_over_an_empty_answer`` on the missing-warning
    assertion each names, not on a setup or transport error; restoring returns
    both to green. Under that mutation the empty answer reads "No source code
    results found ... Indexed source code sections: 4", which is precisely the
    silent false negative these tests exist to prevent.

    The assertions name the figures, not just the word "warning": a bare
    substring match would pass on a warning that omitted the deficit, and the
    deficit is the part an operator acts on.
    """

    _SHORTFALL: typing.ClassVar[dict[str, object]] = {
        "published_count": 421,
        "live_count": 4,
        "missing_count": 417,
    }

    @pytest.mark.unit
    def test_shortfall_warns_over_returned_results(self, tmp_path: Path) -> None:
        """Results plus a shortfall must carry the warning and the figures."""
        (tmp_path / ".vaultspec").mkdir()
        server, thread = _shortfall_contract_server(
            shortfall=self._SHORTFALL, results=True
        )
        try:
            result = _invoke_search_contract(tmp_path, server.server_port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert result.exit_code == 0, result.output
        normalized = " ".join(_plain_lines(result.output))
        assert "holds 4 of the 421 sections it published" in normalized, normalized
        assert "417 are missing" in normalized, normalized
        assert "not evidence that no such code exists" in normalized, normalized
        assert "vaultspec-rag index --type code --full" in normalized, normalized

    @pytest.mark.unit
    def test_shortfall_warns_over_an_empty_answer(self, tmp_path: Path) -> None:
        """An empty answer over a truncated index is the dangerous case.

        A confident "no results" is exactly what a caller reads as proof of
        absence, so the warning matters more here than alongside results.
        """
        (tmp_path / ".vaultspec").mkdir()
        server, thread = _shortfall_contract_server(
            shortfall=self._SHORTFALL, results=False
        )
        try:
            result = _invoke_search_contract(tmp_path, server.server_port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert result.exit_code == 0, result.output
        normalized = " ".join(_plain_lines(result.output))
        assert "holds 4 of the 421 sections it published" in normalized, normalized
        assert "417 are missing" in normalized, normalized

    @pytest.mark.unit
    def test_complete_index_is_not_warned_about(self, tmp_path: Path) -> None:
        """No shortfall on the envelope means no warning.

        A sidecar silent on breadth also arrives as no shortfall, so warning
        here would fire on every root written by an older build and train the
        reader to ignore the warning entirely.
        """
        (tmp_path / ".vaultspec").mkdir()
        server, thread = _shortfall_contract_server(shortfall=None, results=True)
        try:
            result = _invoke_search_contract(tmp_path, server.server_port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert result.exit_code == 0, result.output
        normalized = " ".join(_plain_lines(result.output))
        assert "sections it published" not in normalized, normalized
        assert "are missing" not in normalized, normalized

    @pytest.mark.unit
    def test_json_mode_carries_the_shortfall_verbatim(self, tmp_path: Path) -> None:
        """JSON mode must carry the service's figures, not a rendered sentence.

        This is the field the MCP adapter passes through, so a JSON consumer
        has to receive the same conclusion the human warning is built from.
        """
        (tmp_path / ".vaultspec").mkdir()
        server, thread = _shortfall_contract_server(
            shortfall=self._SHORTFALL, results=True
        )
        try:
            result = _invoke_search_contract(tmp_path, server.server_port, "--json")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert result.exit_code == 0, result.output
        envelope = typing.cast("dict[str, object]", json.loads(result.output))
        data_raw = envelope["data"]
        assert isinstance(data_raw, dict)
        data = typing.cast("dict[str, object]", data_raw)
        index_state_raw = data["index_state"]
        assert isinstance(index_state_raw, dict)
        index_state = typing.cast("dict[str, object]", index_state_raw)
        assert index_state["shortfall"] == self._SHORTFALL


class TestOneUndecodableFileCannotAbortTheSearch:
    """A source that is not valid UTF-8 costs its own snippet, not the search.

    The line-fetch decoded strictly and caught only OSError. A strict decode
    raises UnicodeDecodeError, which is a ValueError and passes straight
    through that arm, so a single undecodable file anywhere in the results
    ended the whole search rather than degrading one snippet.
    """

    @staticmethod
    def _undecodable(tmp_path: Path) -> Path:
        """Write a file whose bytes are not valid UTF-8 under any decoding."""
        target = tmp_path / "latin1_source.py"
        # 0xFF is not a legal UTF-8 lead byte, so a strict decode must fail.
        target.write_bytes(b"first = 1\nsecond = '\xff\xfe'\nthird = 3\n")
        return target

    @pytest.mark.unit
    def test_the_lines_still_render_with_replacement(self, tmp_path: Path) -> None:
        """Mutation: dropped ``errors="replace"`` from the read.

        Observed this fail with UnicodeDecodeError escaping the call, before
        any assertion here ran - which is the defect, one file ending the
        search rather than losing its own snippet.
        """
        from ..cli._render import _source_line_text_lines

        source = self._undecodable(tmp_path)
        result: dict[str, object] = {
            "location": {"path": source.name, "line_start": 1, "line_end": 3}
        }

        lines = _source_line_text_lines(result, root=tmp_path)

        assert len(lines) == 3
        assert lines[0] == "first = 1"
        assert lines[2] == "third = 3"

    @pytest.mark.unit
    def test_a_missing_file_still_yields_no_lines(self, tmp_path: Path) -> None:
        """The OSError arm still absorbs an absent file rather than raising.

        Tolerating an undecodable file must not have cost the existing
        tolerance for one that is not there at all.

        Mutation: removed the ``except OSError`` arm. Observed this fail with
        FileNotFoundError escaping the call.
        """
        from ..cli._render import _source_line_text_lines

        result: dict[str, object] = {
            "location": {"path": "never_written.py", "line_start": 1, "line_end": 2}
        }

        assert _source_line_text_lines(result, root=tmp_path) == []


class TestRenderedTextMatchesTheSnippet:
    """The human view never shows text the search did not match."""

    @pytest.mark.unit
    def test_current_lines_render_while_they_hold_the_snippet(
        self, tmp_path: Path
    ) -> None:
        from ..cli._render import _search_result_text_lines

        (tmp_path / "notes.md").write_text(
            "intro\nThe passage the search matched.\noutro\n", encoding="utf-8"
        )
        result: dict[str, object] = {
            "location": {"path": "notes.md", "line_start": 2, "line_end": 2},
            "text": {"preview_excerpt": "The passage the search matched."},
        }

        assert _search_result_text_lines(result, root=tmp_path) == [
            "The passage the search matched."
        ]

    @pytest.mark.unit
    def test_an_edited_file_falls_back_to_the_indexed_snippet(
        self, tmp_path: Path
    ) -> None:
        from ..cli._render import _search_result_text_lines

        (tmp_path / "notes.md").write_text(
            "intro\nA line written after the index was built.\noutro\n",
            encoding="utf-8",
        )
        result: dict[str, object] = {
            "location": {"path": "notes.md", "line_start": 2, "line_end": 2},
            "text": {"preview_excerpt": "The passage the search matched."},
        }

        # Printing the file's current line here is the mismatch this rejects.
        assert _search_result_text_lines(result, root=tmp_path) == [
            "The passage the search matched."
        ]
