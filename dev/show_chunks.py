"""Print how the code chunker splits one source file.

Usage::

    uv run --no-sync python -m dev.show_chunks <file> [--grammar NAME]
        [--root DIR] [--chunk-size N]

Runs the production chunker directly on the file, with no service, store or
model involved, and prints every chunk's line range, its scope (module >
class > function), its part number and neighbours when its definition is
split, the signature it continues when it starts mid-body, and its exact
text. The grammar defaults to the one the
indexer maps the file's extension to. ``--root`` sets the directory the
module path is derived from, as the indexer derives it from the project
root; it defaults to the current directory.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dev.exit_codes import FAILED, OK


def main(argv: list[str] | None = None) -> int:
    """Chunk one file and print the chunks."""
    from vaultspec_rag.indexer._ast_chunker import ASTChunker, source_module_path
    from vaultspec_rag.indexer._chunking import select_parser

    parser = argparse.ArgumentParser(prog="python -m dev.show_chunks")
    parser.add_argument("file", type=Path)
    parser.add_argument("--grammar")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--chunk-size", type=int, default=ASTChunker().chunk_size)
    args = parser.parse_args(argv)

    path: Path = args.file.resolve()
    grammar = args.grammar or select_parser(path.suffix).grammar
    if grammar is None:
        print(f"no tree-sitter grammar maps to {path.suffix!r}", file=sys.stderr)
        return FAILED
    try:
        rel_path = path.relative_to(args.root.resolve()).as_posix()
    except ValueError:
        rel_path = path.name
    source = path.read_text(encoding="utf-8")
    chunks = ASTChunker(args.chunk_size).chunk(
        source, grammar, source_module_path(rel_path, grammar)
    )
    for index, chunk in enumerate(chunks):
        scope = " > ".join(
            part or "-"
            for part in (chunk.module_path, chunk.class_name, chunk.function_name)
        )
        print(
            f"=== #{index} lines {chunk.line_start}-{chunk.line_end} "
            f"[{len(chunk.text)} chars] {scope} ({chunk.node_type or 'module'})"
        )
        if chunk.part is not None:
            print(
                f"--- part {chunk.part}/{chunk.part_count}"
                f" previous {chunk.previous_part or '-'}"
                f" next {chunk.next_part or '-'}"
            )
        if chunk.signature is not None:
            print("--- continues:")
            print(chunk.signature)
            print("---")
        print(chunk.text)
    print(f"--- {len(chunks)} chunks, grammar {grammar}, module from {rel_path}")
    return OK


if __name__ == "__main__":
    sys.exit(main())
