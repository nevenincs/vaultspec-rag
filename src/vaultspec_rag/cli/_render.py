"""Output rendering: JSON envelopes, backend-contract rows, and human output.

Holds the shared ``--json`` envelope helpers plus the renderers for
search results and install/uninstall reports. Renderers read
``console`` from the package namespace at call time, which keeps this
module out of the import cycle an import-time binding of ``_core``
would create.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NoReturn, cast

import typer
from rich.text import Text

import vaultspec_rag.cli as _cli

from .._job_values import mapping
from .._operator_commands import (
    SERVICE_NOT_RUNNING_MESSAGE,
    server_start_command,
    server_status_command,
    server_stop_command,
)
from ..commands._models import SYNC_COUNTERS, InstallReport, UninstallReport
from ..operator_state._installation import ComputeCapability
from ..operator_state._service import ServiceLifecycle
from ..torch_config._constants import TorchConfigAction
from ._cli_format import _counted_unit

if TYPE_CHECKING:
    from .._store_locks import VaultStoreLockedError
    from ..commands._provision import ProvisionOutcome
    from ..serviceclient._compat import ServiceVersionVerdict

__all__ = [
    "BAD",
    "COMMAND",
    "GOOD",
    "HEADING",
    "MUTED",
    "WARN",
    "Segment",
    "_display_port_unreachable_error",
    "_display_search_results",
    "_display_service_error",
    "_display_service_not_running",
    "_display_service_version_error",
    "_emit_json",
    "_emit_json_error_and_exit",
    "_format_local_index_busy_message",
    "_heading",
    "_plain",
    "_plain_line",
    "_print_next_action",
    "_render_install_report",
    "_render_provisioning_outcome",
    "_render_uninstall_report",
    "_styled",
    "lifecycle_style",
]

# The presentation vocabulary the vaultspec CLIs share, so vaultspec-rag and
# vaultspec-core read as one product. Only ANSI-named styles: the operator's
# terminal theme picks the actual colours. Every state a style marks is also
# spelled out in the words, so piped, captured and NO_COLOR output lose nothing.
HEADING: Final = "bold"
MUTED: Final = "dim"
GOOD: Final = "green"
WARN: Final = "yellow"
BAD: Final = "red"
COMMAND: Final = "cyan"

#: One piece of a styled line: literal text, or literal text with a style.
Segment = str | tuple[str, str]


def _styled(*segments: Segment, soft_wrap: bool | None = None) -> None:
    """Print one operator line assembled from literal, optionally styled, segments.

    The styled counterpart of :func:`_plain`. Each segment is appended to a
    :class:`rich.text.Text` as literal text, so a bracketed path or command is
    never read as markup and the printed characters are exactly the segments
    joined. Styles reach a colour terminal only; captured and piped output is
    the same plain line :func:`_plain` would have printed.
    """
    line = Text()
    for segment in segments:
        if isinstance(segment, str):
            line.append(segment)
        else:
            text, style = segment
            line.append(text, style=style)
    _cli.console.print(line, highlight=False, soft_wrap=soft_wrap)


def _heading(text: str) -> None:
    """Print a block heading at column 0."""
    _styled((text, HEADING), soft_wrap=True)


def lifecycle_style(state: object) -> str:
    """Mark a service lifecycle state: serving, on its way, or failed."""
    if state == ServiceLifecycle.RUNNING:
        return GOOD
    if state in (ServiceLifecycle.STARTING, ServiceLifecycle.STOPPED):
        return WARN
    return BAD


def _plain(text: str, *, soft_wrap: bool | None = None) -> None:
    """Print one literal operator line: no Rich markup, no auto-highlighting.

    Operator output is data - paths, ids, commands, service messages - so Rich
    must not read a bracketed substring as markup or restyle numbers and paths
    inside it. That made ``markup=False, highlight=False`` the standing idiom on
    nearly two hundred call sites; naming it once keeps a new line from
    acquiring styling by simply forgetting them.

    ``soft_wrap`` defaults to ``None`` rather than ``False`` so an unspecified
    call defers to the console's own setting, exactly as omitting it does.
    The console is read at call time, so a test that swaps
    ``vaultspec_rag.cli.console`` still observes the substitution.
    """
    _cli.console.print(text, markup=False, highlight=False, soft_wrap=soft_wrap)


def _plain_line(text: str) -> None:
    """Print one operator line that a live progress region may be open around.

    Lines emitted from inside a reporting block cannot use ``typer.echo``:
    Rich erases its own frame before a line only when the line arrives through
    its console, and a raw stream write is invisible to that bookkeeping, so
    the frame erases it instead. Soft wrapping is what keeps a long path or
    command from being folded mid-token on a narrow terminal.

    Result tables rendered after the block closes have no such constraint;
    this is for the lines that do.
    """
    _plain(text, soft_wrap=True)


def _emit_json(
    ok: bool,
    command: str,
    *,
    data: object | None = None,
    error: str | None = None,
    message: str | None = None,
    **extra: object,
) -> None:
    """Write one envelope-wrapped JSON document to stdout.

    The envelope is `{"ok": bool, "command": str, "data" | "error" +
    "message", **extra}`. Every ``--json`` invocation emits exactly
    one document. We bypass the Rich ``console`` entirely so no
    formatting bytes leak - ``json.dumps`` plus one trailing
    newline, written directly to ``sys.stdout``.
    """
    envelope: dict[str, object] = {"ok": ok, "command": command}
    if data is not None:
        envelope["data"] = data
    if error is not None:
        envelope["error"] = error
    if message is not None:
        envelope["message"] = message
    envelope.update(extra)
    sys.stdout.write(json.dumps(envelope, default=str) + "\n")
    sys.stdout.flush()


def _emit_json_error_and_exit(
    command: str,
    error: str,
    message: str,
    code: int,
    /,
    **extra: object,
) -> None:
    """Emit an `{"ok": false, ...}` envelope, then raise `typer.Exit`.

    The named parameters are positional-only so a forwarded service field
    that shares a name with one of them, such as a job outcome's ``code``,
    travels in ``extra`` instead of colliding with the exit code.

    Centralises the JSON error path so every command's failure
    branches converge on one shape. Used by the new `--json` wiring
    on every CLI command and by the JSON-mode branches of
    ``_display_service_error`` / ``_display_port_unreachable_error``.
    """
    _emit_json(
        False,
        command,
        error=error,
        message=message,
        **extra,
    )
    raise typer.Exit(code=code)


def exit_with_error(
    command: str,
    error: str,
    message: str,
    code: int,
    *,
    json_mode: bool,
) -> NoReturn:
    """Report one refusal as the JSON envelope or a plain ``Error:`` line, then exit."""
    if json_mode:
        _emit_json_error_and_exit(command, error, message, code)
    _plain(f"Error: {message}")
    raise typer.Exit(code=code)


def _print_next_action(command: object) -> None:
    """Print the operator's "Next action:" hint, or nothing for a falsy command."""
    if command:
        _styled(("Next action:", HEADING), soft_wrap=True)
        _styled("  ", (str(command), COMMAND), soft_wrap=True)


def address_line(port: object) -> str:
    """Return the operator's "Address:" line for a loopback service port.

    One template with sixteen callers. Eight of them used to build the string
    inline, so the label, the host rendering, and the scheme were a rename
    away from disagreeing across the CLI's own output.
    """
    return f"Address: http://127.0.0.1:{port}"


def _display_service_not_running(port: int | None = None) -> None:
    if port is not None:
        _plain(address_line(port))
    _plain(SERVICE_NOT_RUNNING_MESSAGE)


def _format_local_index_busy_message(action: str) -> str:
    """Return operator-facing text for local index lock failures."""
    return (
        f"Error: Cannot {action} because the local index is busy.\n\n"
        "Another vaultspec-rag command, the background service, or an automatic "
        "index update is using this workspace.\n\n"
        "Next actions:\n"
        "  1. Check current work: vaultspec-rag server status\n"
        "  2. If a service is running, send concurrent work through it with --port.\n"
        "  3. Retry after the current index operation finishes."
    )


def handle_vaultstore_locked_error(
    exc: VaultStoreLockedError, json_mode: bool
) -> NoReturn:
    if exc.held_in_process:
        # The lock table proves the blocker: a store this same process opened
        # earlier in the run is still open, not a foreign holder to wait out.
        if json_mode:
            _emit_json_error_and_exit(
                "search",
                "local_store_locked",
                (
                    f"The local search index at {exc.db_path} is busy. "
                    "This command already opened it earlier in this run, and "
                    "a local store cannot be opened twice from the same "
                    "process. Send the search through the running service "
                    "instead, for example with --port 8766."
                ),
                1,
                db_path=str(exc.db_path),
                routing_mode="direct_local_search",
                remediation=[
                    "vaultspec-rag search ... --port 8766",
                    "Rerun the command.",
                ],
            )
        _plain(
            f"Error: The local search index at {exc.db_path} is busy.\n\n"
            "  This command already opened it earlier in this run, and a "
            "local store cannot be opened twice from the same process.\n\n"
            "  Next actions:\n"
            "    1. Send this search through a running "
            "service on a port, e.g.:\n"
            "         vaultspec-rag search ... --port 8766\n"
            "    2. Rerun the command."
        )
        raise typer.Exit(code=1) from exc
    if json_mode:
        _emit_json_error_and_exit(
            "search",
            "local_store_locked",
            (
                f"The local search index at {exc.db_path} is busy. "
                "This command tried to search the index directly, but another "
                "vaultspec-rag command, the background service, or an automatic "
                "index update is using this workspace. Send the search through "
                "the running service instead, for example with --port 8766."
            ),
            1,
            db_path=str(exc.db_path),
            routing_mode="direct_local_search",
            remediation=[
                "Wait for the other command or update to finish.",
                "vaultspec-rag search ... --port 8766",
                server_status_command(),
                server_stop_command(),
                "Stop any orphaned Python process that is still using this workspace.",
            ],
        )
    _plain(
        f"Error: The local search index at {exc.db_path} is busy.\n\n"
        "  This command tried to search the index directly, but another "
        "vaultspec-rag command, the background service, or an automatic index "
        "update is using this workspace.\n\n"
        "  Only one local command can use this index directly at a time. "
        "For concurrent searches, send requests through one running "
        "vaultspec-rag service.\n\n"
        "  Next actions:\n"
        "    1. Wait for the other command or update to finish.\n"
        "    2. Send this search through a running "
        "service on a port, e.g.:\n"
        "         vaultspec-rag search ... --port 8766\n"
        "    3. Check the service:\n"
        f"         {server_status_command()}\n"
        "    4. Stop the running service:\n"
        f"         {server_stop_command()}\n"
        "    5. If no vaultspec-rag process is alive, look for an "
        "orphaned Python process using the index and stop it manually."
    )
    raise typer.Exit(code=1) from exc


#: The keys this entry point authors on the envelope it emits. Everything else
#: the service published is forwarded.
#:
#: This is deliberately an exclusion rather than an allowlist. An allowlist
#: drops by default, so each field the service learned to send was discarded
#: until someone remembered to widen the list - which is how a service that had
#: explicitly said a failure was retryable reached operators as a bare error,
#: and how the controller block travelled to the CLI boundary and stopped.
_ENTRY_POINT_OWNED_ERROR_KEYS: Final = frozenset({"ok", "command", "error", "message"})


def _display_service_error(
    payload: dict[str, object],
    *,
    json_mode: bool = False,
    command: str = "service",
    exit_code: int = 1,
) -> None:
    """Render a structured error returned by the search service fast path.

    When ``json_mode`` is True the helper emits the envelope and
    raises ``typer.Exit(exit_code)`` so callers don't have to thread
    the exit themselves. The Rich path retains its original behaviour
    (no exit; caller decides).
    """
    error = str(payload.get("error", "service_error"))
    message = str(payload.get("message", "Search service returned an error."))
    if json_mode:
        extra: dict[str, object] = {
            key: value
            for key, value in payload.items()
            if key not in _ENTRY_POINT_OWNED_ERROR_KEYS and value is not None
        }
        _emit_json_error_and_exit(
            command,
            error,
            message,
            exit_code,
            **extra,
        )
        return
    _plain(f"Error: {message}")
    _plain(f"Code: {error}")
    db_path = payload.get("db_path")
    if db_path:
        _plain(f"Index data: {db_path}")
    # A service that called its own failure transient has told the caller what
    # to do next. Dropping that leaves an operator deciding between waiting and
    # escalating with the one fact that answers it removed.
    if payload.get("retryable") is True:
        _plain("This is temporary; the same request should succeed on retry.")
    remediation = payload.get("remediation")
    if isinstance(remediation, list) and remediation:
        _cli.console.print("Next actions:")
        for item in cast("list[object]", remediation):
            _cli.console.print(f"  - {item}")


def _display_search_results(
    results: list[dict[str, object]],
    search_type: str,
    via: Literal["service", "in-process"] = "service",
    *,
    show_scores: bool = False,
    root: Path | None = None,
) -> None:
    """Display search results as stable, readable records.

    Each record shows where the result is, then the labels that say what it
    is - a vault document's frontmatter, or the code definition a chunk
    belongs to and its part of a split definition - set apart from the
    indexed text below them.

    Args:
        results: Serialized search results, as the search service returns
            them.
        search_type: Search source label retained for API compatibility
            (e.g. ``vault``, ``code``).
        via: Transport path indicator retained for API compatibility
            (e.g. ``service``, ``in-process``).
        show_scores: Include numeric relevance scores after the rank.
        root: Workspace root used to read full source lines when a
            result includes a local relative path and line range.

    """
    _ = search_type, via
    for rank, result in enumerate(results, start=1):
        location = _search_result_location(result)
        head: list[Segment] = [(f"{rank}. {location}", HEADING)]
        disk_tag = _search_result_disk_tag(result)
        if disk_tag is not None:
            head.append(disk_tag)
        if show_scores:
            head.append((f" (score {_search_result_score(result):.4f})", MUTED))
        _styled(*head, soft_wrap=True)
        for label_line in _search_result_label_lines(result):
            _styled("   ", (label_line, MUTED), soft_wrap=True)
        for text_line in _search_result_text_lines(result, root=root):
            _plain(f"   {text_line}", soft_wrap=True)


def _search_result_disk_tag(result: dict[str, object]) -> Segment | None:
    """Say on the head line when a hit's file is not known to match the index."""
    check = result.get("file_on_disk")
    if check == "changed_since_index":
        label, style = "file changed since indexed", WARN
    elif check == "not_checked":
        label, style = "file not checked", MUTED
    else:
        return None
    reason = _non_empty_result_string(result, "file_on_disk_reason")
    detail = label if reason is None else f"{label}: {reason}"
    return f" [{detail}]", style


def _result_part(result: dict[str, object], key: str) -> dict[str, object]:
    """Return one named structure of a serialized result, empty when absent."""
    value = result.get(key)
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _search_result_label_lines(result: dict[str, object]) -> list[str]:
    """Render what the result is, each fact named, above its text."""
    lines: list[str] = []
    meta_line = _search_result_meta_line(result)
    if meta_line is not None:
        lines.append(meta_line)
    symbol_line = _search_result_symbol_line(result)
    if symbol_line is not None:
        lines.append(symbol_line)
    split = _result_part(result, "split_definition")
    signature = _non_empty_result_string(split, "definition_signature")
    if signature is not None:
        first, *rest = signature.splitlines() or [""]
        lines.append(f"continues: {first.strip()}{' ...' if rest else ''}")
    return lines


def _search_result_meta_line(result: dict[str, object]) -> str | None:
    """Render the vault frontmatter line: type, feature, status, date, related.

    Surfaces the pipeline context that turns a hit into an orientation entry
    point - especially ``status`` (so a superseded ADR is visible as such) and
    the ``related`` lineage edges - then the section the shown text sits
    under. A hit without a vault record shows only its section, and a codebase
    hit, which has neither, gains no line at all.
    """
    record = _result_part(result, "vault_record")
    section = _non_empty_result_string(_result_part(result, "location"), "section")
    doc_type = _non_empty_result_string(record, "doc_type")
    if doc_type is None:
        return None if section is None else f"section: {section}"
    parts: list[str] = [doc_type]
    feature = _non_empty_result_string(record, "feature")
    if feature is not None:
        parts.append(f"feature: {feature}")
    status = _non_empty_result_string(record, "status")
    if status is not None:
        parts.append(f"status: {status}")
    date = _non_empty_result_string(record, "date")
    if date is not None:
        parts.append(date)
    related = record.get("related")
    if isinstance(related, list) and related:
        related_items = cast("list[object]", related)
        shown = ", ".join(str(x) for x in related_items[:5])
        suffix = ", ..." if len(related_items) > 5 else ""
        parts.append(f"related: {shown}{suffix}")
    if section is not None:
        parts.append(f"section: {section}")
    return " | ".join(parts)


def _search_result_symbol_line(result: dict[str, object]) -> str | None:
    """Render the code definition a chunk belongs to and its part, if any.

    Reads ``in method a.b.C.run | part 2 of 3 (previous 10-40, next 81-95)``:
    the kind and qualified name come from the parsed source, never from the
    chunk's text.
    """
    parts: list[str] = []
    symbol = _result_part(result, "enclosing_symbol")
    name = _non_empty_result_string(symbol, "qualified_name")
    if name is not None:
        kind = _non_empty_result_string(symbol, "kind") or "definition"
        parts.append(f"in {kind.replace('_', ' ')} {name}")
    split = _result_part(result, "split_definition")
    part = _result_int(split, "part")
    part_count = _result_int(split, "part_count")
    if part is not None and part_count is not None:
        neighbours = [
            f"{label} {span}"
            for label, key in (
                ("previous", "previous_part_lines"),
                ("next", "next_part_lines"),
            )
            if (span := _line_span(_result_part(split, key))) is not None
        ]
        detail = f" ({', '.join(neighbours)})" if neighbours else ""
        parts.append(f"part {part} of {part_count}{detail}")
    variants = result.get("collapsed_locale_variants")
    if isinstance(variants, list) and variants:
        shown = ", ".join(str(x) for x in cast("list[object]", variants))
        parts.append(f"locale variants: {shown}")
    return " | ".join(parts) if parts else None


def _line_span(lines: dict[str, object]) -> str | None:
    line_start = _result_int(lines, "line_start")
    if line_start is None:
        return None
    line_end = _result_int(lines, "line_end")
    if line_end is None or line_end <= line_start:
        return str(line_start)
    return f"{line_start}-{line_end}"


def _display_text_lines(value: object) -> list[str]:
    return [line.rstrip() for line in str(value).splitlines()]


def _search_result_text_lines(
    result: dict[str, object], *, root: Path | None
) -> list[str]:
    """Show the file's own lines at the hit, while they still hold the preview.

    A file edited since it was indexed no longer says what the hit matched,
    and printing its current lines would show different text from the JSON
    form of the same search; the indexed preview excerpt is shown instead.
    """
    preview = _non_empty_result_string(_result_part(result, "text"), "preview_excerpt")
    if result.get("file_on_disk") == "changed_since_index":
        return _display_text_lines(preview or "")
    source_lines = _source_line_text_lines(result, root=root)
    if source_lines and (preview is None or preview.strip() in "\n".join(source_lines)):
        return source_lines
    return _display_text_lines(preview or "")


def _source_line_text_lines(
    result: dict[str, object], *, root: Path | None
) -> list[str]:
    location = _result_part(result, "location")
    path_text = _non_empty_result_string(location, "path")
    line_start = _result_int(location, "line_start")
    if path_text is None or line_start is None:
        return []
    line_end = _result_int(location, "line_end")
    end = line_end if line_end is not None and line_end >= line_start else line_start
    path = Path(path_text)
    if not path.is_absolute():
        path = (root or Path.cwd()) / path
    try:
        # Decoded with replacement rather than strictly: a source file that is
        # not valid UTF-8 is still worth showing, and a strict decode raises
        # UnicodeDecodeError - a ValueError, which the OSError arm below does
        # not catch - so one such file aborted the whole search rather than
        # costing its own preview.
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[line_start - 1 : end]


def _search_result_score(result: dict[str, object]) -> float:
    raw_score = result.get("score", 0.0)
    if isinstance(raw_score, (int, float, str)):
        try:
            return float(raw_score)
        except ValueError:
            return 0.0
    return 0.0


def _search_result_location(result: dict[str, object]) -> str:
    """Return the best stable locator already present on a result."""
    location = _result_part(result, "location")
    anchor = _non_empty_result_string(location, "anchor")
    if anchor is not None:
        return anchor
    path = (
        _non_empty_result_string(location, "path")
        or _non_empty_result_string(result, "id")
        or "location-not-reported"
    )
    span = _line_span(location)
    if span is not None:
        return f"{path}:{span}"
    native = _result_part(location, "native_locator")
    kind = _non_empty_result_string(native, "kind")
    value = _non_empty_result_string(native, "value")
    if kind is not None and value is not None:
        end = _non_empty_result_string(native, "end")
        return f"{path} ({kind} {value}{f'-{end}' if end is not None else ''})"
    return path


def _non_empty_result_string(
    result: dict[str, object],
    key: str,
) -> str | None:
    value = result.get(key)
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _result_int(result: dict[str, object], key: str) -> int | None:
    value = result.get(key)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        try:
            parsed = int(value)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def _display_port_unreachable_error(
    port: int,
    *,
    command: str,
    json_mode: bool = False,
    local_fallback_available: bool = True,
) -> None:
    """Render the standard remediation when ``--port`` is dead.

    Mirrors the lock-error UX so users see consistent guidance whether
    the resident service refused the connection or refused parallel
    access. Callers that cannot safely fall back locally set
    ``local_fallback_available`` to ``False``.

    When ``json_mode`` is True the helper emits a ``port_unreachable``
    envelope and exits with code 1; the prose path is unchanged.
    """
    unreachable = f"Service on port {port} is unreachable."
    safe_condition = (
        "Local indexing requires a borrower lease and a verified safe service "
        "condition."
    )
    if local_fallback_available:
        message = (
            f"Service on port {port} is unreachable. "
            f"The CLI will not silently run {command} locally; "
            "start the service or re-run with "
            f"--allow-fallback (one local user only)."
        )
        remediation = [
            server_status_command(),
            server_start_command(),
            "rerun with --allow-fallback (one user only)",
        ]
    else:
        message = f"{unreachable} {safe_condition}"
        remediation = [server_status_command(), server_start_command()]

    if json_mode:
        _emit_json_error_and_exit(
            command,
            "port_unreachable",
            message,
            1,
            port=port,
            remediation=remediation,
        )
        return
    if local_fallback_available:
        _plain(
            f"{message}\n"
            f"Next actions:\n"
            f"  1. Check status:  {server_status_command()}\n"
            f"  2. Start service: {server_start_command()}\n"
            "  3. Or run locally anyway: re-run with "
            "--allow-fallback (one user only)."
        )
        return
    _plain(
        f"{unreachable}\n"
        f"{safe_condition}\n"
        "Next actions:\n"
        f"  1. Check status:  {server_status_command()}\n"
        f"  2. Start service: {server_start_command()}"
    )


def _display_service_version_error(
    verdict: ServiceVersionVerdict,
    *,
    command: str,
    json_mode: bool,
) -> None:
    """Refuse to send *command* to a daemon of a different release.

    The CLI half of the release gate the MCP applies in its port precondition.
    Both read the same verdict, so the error code, the diagnosis and the
    remediation are the verdict's - only the presentation differs, which is what
    keeps one condition from acquiring two contracts.

    Refusing rather than proceeding is the point: an unrecognised request field
    is dropped by the daemon rather than rejected, so continuing would answer
    over a different candidate set with no sign anything was lost.
    """
    # Plain ``server status`` omits the release; only its verbose view shows it.
    confirm = server_status_command(verbose=True)
    remediation = [*verdict.remediation(), confirm]
    if json_mode:
        _emit_json_error_and_exit(
            command,
            verdict.error_code() or "service_version_mismatch",
            f"Refusing to {command} against the running service: {verdict.reason()}.",
            1,
            version=verdict.to_dict(),
            remediation=remediation,
        )
        return
    steps = [*verdict.remediation(), f"Confirm the release: {confirm}"]
    numbered = "\n".join(f"  {n}. {step}" for n, step in enumerate(steps, start=1))
    _plain(
        f"Refusing to {command} against the running service.\n"
        f"{verdict.reason().capitalize()}.\n"
        f"A daemon from another release drops request fields it does not know "
        f"rather than rejecting them, so the answer would be computed over a "
        f"different candidate set with nothing to show it.\n"
        f"Next actions:\n{numbered}"
    )


def _action_label(action: object) -> str:
    labels = {
        "applied": "applied",
        "already": "already configured",
        "conflict": "needs review",
        "absent": "not found",
        "removed": "removed",
        "disabled": "disabled",
        "not_applicable": ComputeCapability.NOT_APPLICABLE.label,
        "dry_run": "preview only",
        "declined": "declined",
        "skipped": "not changed",
        "skipped-non-tty": "needs confirmation",
        "skipped-eof": "needs confirmation",
        "error": "error",
    }
    text = str(action)
    return labels.get(text, text.replace("_", " ").replace("-", " "))


def _render_sync_summary(added: int, updated: int, removed: int) -> None:
    parts: list[str] = []
    if added:
        parts.append(f"added {added}")
    if updated:
        parts.append(f"updated {updated}")
    if removed:
        parts.append(f"removed {removed}")
    if parts:
        _plain(f"tool integrations: {', '.join(parts)}")


def _render_provider_outcome(provider: str, outcome: dict[str, object]) -> None:
    parts = [
        f"{label} {outcome[label]}"
        for label in SYNC_COUNTERS
        if isinstance(outcome.get(label), int) and outcome[label]
    ]
    summary = ", ".join(parts) if parts else "no changes"
    _plain(f"{provider.capitalize()} MCP: {summary}")
    for label in ("warnings", "errors"):
        messages = outcome.get(label)
        if isinstance(messages, list):
            for message in cast("list[object]", messages):
                _plain(f"  {label[:-1]}: {message}")


def _render_provider_sync(report: object) -> None:
    """Render the same per-provider MCP outcomes exposed by report JSON."""
    to_dict = getattr(report, "to_dict", None)
    raw_data: object = to_dict() if callable(to_dict) else {}
    data = mapping(raw_data)
    providers = data.get("sync_providers")
    if isinstance(providers, dict):
        for provider, raw_outcome in cast("dict[object, object]", providers).items():
            if isinstance(provider, str) and isinstance(raw_outcome, dict):
                _render_provider_outcome(
                    provider, cast("dict[str, object]", raw_outcome)
                )
    top_level_errors = data.get("mcp_errors")
    if isinstance(top_level_errors, list):
        for error in cast("list[object]", top_level_errors):
            _plain(f"MCP lifecycle error: {error}")


def _warning_text(warning: str) -> str:
    if warning == (
        "dry-run: core sync_provider not invoked (would propagate "
        "seeded files to .mcp.json and provider dirs)"
    ):
        return "dry-run preview: would update tool integration files"
    if warning == (
        "dry-run: core sync_provider not invoked (would propagate "
        "removal to .mcp.json and provider dirs)"
    ):
        return "dry-run preview: would remove tool integration files"
    if warning.startswith("core sync failed:"):
        return warning.replace("core sync", "tool integration sync", 1)
    return warning


def _print_warning_or_note(warning: object) -> None:
    text = _warning_text(str(warning))
    prefix = "Note" if text.startswith("dry-run preview:") else "Warning"
    _plain(f"{prefix}: {text}")


def _render_mcp_extra(report: InstallReport | UninstallReport) -> None:
    """Render the structured MCP optional-dependency lifecycle result."""
    action = report.mcp_extra_action
    if action == "skipped":
        return
    # Only the uninstall report carries a location for the mcp extra: install
    # never removes from more than one place, so InstallReport has no field.
    location = report.mcp_extra_location if isinstance(report, UninstallReport) else ""
    suffix = f" ({location})" if location else ""
    _plain(f"MCP optional dependency: {_action_label(action)}{suffix}")


def _render_provider_and_torch_sections(
    report: InstallReport | UninstallReport,
) -> None:
    """Render the sections install and uninstall report identically.

    Provider sync, the MCP extra, and the whole PyTorch block read the same
    fields and print the same lines in both reports. The pair is meant to be
    symmetric - an operator should see one condition described one way
    whether they installed or removed - and two copies of the section is how
    that stops being true without anything failing. Each report then
    continues differently, which is why only the shared part moved.

    Every field this function reads is declared on both dataclasses, so it
    reads them directly; ``_render_mcp_extra`` is the one exception, since
    ``mcp_extra_location`` exists only on ``UninstallReport``.
    """
    _render_provider_sync(report)
    _render_mcp_extra(report)
    tc_action = report.torch_config_action
    # An installation whose torch no project declaration configures has no
    # torch configuration, so it is told nothing about one. The line said
    # "not found", which reads as something missing that ought to be there.
    if tc_action is not TorchConfigAction.ABSENT:
        _plain(f"PyTorch configuration: {_action_label(tc_action)}")
    td_action = report.torch_direct_dep_action
    if td_action not in ("skipped",):
        td_location = report.torch_direct_dep_location
        suffix = f" ({td_location})" if td_location else ""
        _plain(f"PyTorch dependency: {_action_label(td_action)}{suffix}")
    for conflict in report.torch_config_conflicts:
        _plain(f"  conflict: {conflict}")


# What each repair outcome means to an operator reading install output. The
# transaction never mutates anything, so none of these is a success or a
# failure of the install itself - they say whether this environment can run
# the GPU stack, and what to run if it cannot.
_TOOL_REPAIR_HEADINGS = {
    "not_applicable": None,
    "already_ready": None,
    "cuda_unverified": "Tool environment GPU check inconclusive",
    "dry_run": "Tool environment needs a CUDA repair (preview)",
    "handoff_required": "Tool environment needs a CUDA repair",
    "holder_detected": "Tool environment needs a CUDA repair",
    "repaired": "Tool environment CUDA repair applied",
    "repair_failed": "Tool environment CUDA repair did not succeed",
}


def _render_tool_torch_repair(outcome: object) -> None:
    """Render a tool-environment repair outcome for a human reader.

    The detail is already written as operator-facing lines - one per holder,
    each naming the remediation its relation needs - so it is emitted as
    written rather than re-wrapped into a paragraph that would bury the pids
    and the command underneath it.

    A healthy or inapplicable environment prints nothing: an install that had
    no tool problem should not grow a section saying so.
    """
    if outcome is None:
        return
    action = getattr(outcome, "action", None)
    heading = _TOOL_REPAIR_HEADINGS.get(str(getattr(action, "value", action)))
    if heading is None:
        return
    _plain(heading)
    for line in str(getattr(outcome, "detail", "")).splitlines():
        if line.strip():
            _plain(f"  {line}" if not line.startswith(" ") else line)
    steps = getattr(outcome, "steps", ())
    if isinstance(steps, tuple):
        for step in cast("tuple[object, ...]", steps):
            _plain(f"  {step}", soft_wrap=True)


#: What the run was, for a sentence that has to name it without claiming it
#: happened. The past-tense titles beside this one are outcomes; these are
#: the run itself, which is all a refusal can honestly report.
_INSTALL_ACTION_NOUNS = {
    "install": "install",
    "upgrade": "upgrade",
    "dry_run": "install preview",
}


def _render_refused_install(report: InstallReport) -> None:
    """Render a run that stopped before its first step.

    Nothing ran, so nothing is reported as having run: no sync summary, no
    provisioning rows, and no "PyTorch configuration" line, each of which
    would otherwise print the default of a step that was never reached. The
    repair section carries the detail and the commands, and it is printed
    once.
    """
    noun = _INSTALL_ACTION_NOUNS.get(report.action, "install")
    _heading(f"vaultspec-rag {noun} refused - nothing was changed")
    _plain(f"Target: {report.target}")
    _plain(f"Reason: {report.refused}")
    _render_tool_torch_repair(report.tool_torch_repair)
    for warning in report.warnings:
        _print_warning_or_note(warning)


def _render_install_report(report: InstallReport) -> None:
    """Render an install report as plain CLI lines."""
    if report.refused:
        _render_refused_install(report)
        return
    title = {
        "install": "vaultspec-rag installed",
        "upgrade": "vaultspec-rag upgraded",
        "dry_run": "vaultspec-rag install (dry-run)",
    }.get(report.action, "vaultspec-rag install")
    dry_run = report.action == "dry_run"
    _heading(title)
    _plain(f"Target: {report.target}")
    if report.created_dirs:
        verb = "would create" if dry_run else "created"
        _cli.console.print(
            f"{verb} "
            f"{_counted_unit(len(report.created_dirs), 'directory', 'directories')}"
        )
    if report.seeded:
        verb = "would seed" if dry_run else "seeded"
        _cli.console.print(
            f"{verb} {_counted_unit(len(report.seeded), 'bundled file')}:"
        )
        for rel, action in report.seeded:
            _plain(f"  {action} {rel}")
    sync_added = sum(getattr(r, "added", 0) for r in report.sync_results)
    sync_updated = sum(getattr(r, "updated", 0) for r in report.sync_results)
    sync_pruned = sum(getattr(r, "pruned", 0) for r in report.sync_results)
    _render_sync_summary(sync_added, sync_updated, sync_pruned)
    _render_provider_and_torch_sections(report)
    tsync = getattr(report, "torch_sync_action", "skipped")
    if tsync not in ("skipped",):
        _plain(f"uv sync --reinstall-package torch: {tsync}")
    _render_provisioning_outcome(getattr(report, "provision_outcome", None))
    _render_tool_torch_repair(getattr(report, "tool_torch_repair", None))
    for warning in report.warnings:
        _print_warning_or_note(warning)


# Human labels for the heterogeneous provisioning steps. The torch step
# is the only two-phase one: a ``created``/``updated`` torch result with
# ``sync_pending`` reads as "configured, sync pending", distinct from a
# fetched binary that is terminally "downloaded"/"unchanged". Driven by a
# flat table so the renderer stays a single bounded loop.
_PROVISION_STEP_LABELS = {
    "torch": "PyTorch",
    "models": "Models",
    "qdrant": "Qdrant binary",
    "monitor": "Monitor",
}
_PROVISION_ACTION_LABELS = {
    "created": "downloaded",
    "updated": "updated",
    "unchanged": "already present",
    "skipped": "skipped",
    "failed": "failed",
    "dry_run": "preview only",
}


def _provision_step_label(step: object) -> str:
    text = str(step)
    return _PROVISION_STEP_LABELS.get(text, text)


def _provision_action_phrase(step: dict[str, object]) -> str:
    """Phrase one provisioning step honestly, surfacing torch's two phases.

    A ``created``/``updated`` torch step carries ``sync_pending=True`` and
    must read as "configured, sync pending" - the half-done state the front
    door must communicate - rather than a binary's terminal "downloaded".
    """
    action = str(step.get("action", ""))
    if step.get("sync_pending") and action in ("created", "updated"):
        return "configured, sync pending"
    return _PROVISION_ACTION_LABELS.get(action, action.replace("_", " "))


def _render_provisioning_outcome(outcome: ProvisionOutcome | None) -> None:
    """Render the heterogeneous per-dependency provisioning outcome.

    Bounded and honest: one line per considered dependency through the
    shared sync vocabulary, the torch two-phase "configured, sync
    pending" wording kept distinct from a binary's "downloaded", and the
    detail appended so a ``skipped`` step always carries its reason.
    Reads the JSON-serialisable ``to_dict`` view so the human and JSON
    reports describe exactly the same outcome.
    """
    if outcome is None:
        return
    data = outcome.to_dict()
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        return
    _plain(f"Provisioning: {data.get('status', 'unchanged')}")
    for step in cast("list[object]", steps):
        if not isinstance(step, dict):
            continue
        step_map = cast("dict[str, object]", step)
        label = _provision_step_label(step_map.get("step", ""))
        phrase = _provision_action_phrase(step_map)
        detail = str(step_map.get("detail", "")).strip()
        suffix = f" ({detail})" if detail else ""
        _plain(f"  {label}: {phrase}{suffix}")
    backend = data.get("backend")
    if isinstance(backend, dict):
        # Only an install has a part in saving the backend choice. It says
        # whether it did, because the next plain start depends on it.
        saved = cast("dict[str, object]", backend)
        _plain(f"  Backend choice: {saved.get('detail', '')}", soft_wrap=True)


def _render_uninstall_report(report: UninstallReport) -> None:
    """Render an uninstall report as plain CLI lines."""
    title = {
        "uninstall": "vaultspec-rag uninstalled",
        "dry_run": "vaultspec-rag uninstall (dry-run; use --force to apply)",
    }.get(report.action, "vaultspec-rag uninstall")
    dry_run = report.action == "dry_run"
    _heading(title)
    _plain(f"Target: {report.target}")
    if report.removed:
        verb = "would remove" if dry_run else "removed"
        _cli.console.print(
            f"{verb} {_counted_unit(len(report.removed), 'bundled source file')}:"
        )
        for rel in report.removed:
            _plain(f"  - {rel}")
    if report.data_removed:
        verb = "would remove" if dry_run else "removed"
        _cli.console.print(f"{verb} .vault/data/ index data")
    sync_pruned = sum(getattr(r, "pruned", 0) for r in report.sync_results)
    if sync_pruned:
        _render_sync_summary(0, 0, sync_pruned)
    _render_provider_and_torch_sections(report)
    for warning in report.warnings:
        _print_warning_or_note(warning)
