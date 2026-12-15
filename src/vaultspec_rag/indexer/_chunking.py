"""Text splitting and the shared language map for indexing.

Houses the structure-aware ``TextSplitter`` fallback chunker plus the
language extension map that selects a tree-sitter grammar for
:class:`~vaultspec_rag.indexer._ast_chunker.ASTChunker`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from typing import BinaryIO

logger = logging.getLogger(__name__)

__all__ = [
    "CONVENTIONAL_SOURCE_EXTENSIONS",
    "LANGUAGE_MAP",
    "_MAX_FILE_SIZE",
    "ParserSelection",
    "TextSplitter",
    "_is_binary",
    "locate_pieces",
    "select_parser",
]


class TextSplitter:
    """Structure-aware text splitter for code and markdown.

    Recursively splits text using language-specific separators (e.g. class
    and function boundaries for code, headings for markdown). Falls back to
    character-level splitting when no structural separator is found. Supports
    configurable chunk size and overlap.
    """

    def __init__(
        self,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
        language: str = "text",
    ) -> None:
        """Initialize the text splitter.

        Args:
            chunk_size: Maximum number of characters per chunk.
            chunk_overlap: Number of characters to overlap between
                consecutive chunks for context continuity.
            language: Language hint used to select structural
                separators (e.g. ``"python"``, ``"markdown"``).
        """
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.language = language

        # Language-specific separators (order matters: most structural first)
        self.separators = {
            "python": ["\nclass ", "\ndef ", "\n\n", "\n", " ", ""],
            "rust": [
                "\nfn ",
                "\nimpl ",
                "\ntrait ",
                "\nstruct ",
                "\nenum ",
                "\n\n",
                "\n",
                " ",
                "",
            ],
            "markdown": [
                "\n# ",
                "\n## ",
                "\n### ",
                "\n#### ",
                "\n\n",
                "\n",
                " ",
                "",
            ],
            "text": ["\n\n", "\n", " ", ""],
        }.get(language, ["\n\n", "\n", " ", ""])

    def split_text(self, text: str) -> list[str]:
        """Split text into chunks based on separators and chunk size.

        Args:
            text: The input text to split.

        Returns:
            List of text chunks, each at most ``chunk_size`` characters.
        """
        # This is a simplified version of RecursiveCharacterTextSplitter logic
        if not text:
            return []
        return self._recursive_split(text, self.separators)

    def _force_split(self, remaining_text: str) -> list[str]:
        step = max(1, self.chunk_size - self.chunk_overlap)
        return [
            remaining_text[i : i + self.chunk_size]
            for i in range(0, len(remaining_text), step)
        ]

    def _merge_splits(self, splits: list[str], separator: str) -> list[str]:
        """Rejoin *splits* into chunks that still reconstruct the source.

        Every element is carried, including the empty strings ``str.split``
        yields between consecutive separators. Dropping those collapses a run
        of separators - four spaces of indentation become one - and the
        rejoined chunk is then no longer a substring of the text it came from.
        Callers locate each chunk by searching for it verbatim, so a collapsed
        run either fails that search outright or silently matches further along
        and drops the intervening bytes from the index.
        """
        final_chunks: list[str] = []
        current_chunk = ""
        started = False

        for s in splits:
            if not started:
                current_chunk = s
                started = True
            elif len(current_chunk) + len(separator) + len(s) <= self.chunk_size:
                current_chunk += separator + s
            else:
                final_chunks.append(current_chunk)
                overlap_start = max(0, len(current_chunk) - self.chunk_overlap)
                current_chunk = current_chunk[overlap_start:] + separator + s

        if started:
            final_chunks.append(current_chunk)
        return final_chunks

    def _recursive_split(
        self,
        remaining_text: str,
        seps: list[str],
    ) -> list[str]:
        if len(remaining_text) <= self.chunk_size:
            return [remaining_text]

        if not seps or seps[0] == "":
            return self._force_split(remaining_text)

        separator = seps[0]
        splits = remaining_text.split(separator)
        final_chunks = self._merge_splits(splits, separator)

        processed: list[str] = []
        for c in final_chunks:
            if len(c) > self.chunk_size:
                processed.extend(self._recursive_split(c, seps[1:]))
            else:
                processed.append(c)
        return processed


def locate_pieces(source: str, pieces: list[str], *, label: str) -> list[int]:
    """Return the offset of each zero-overlap splitter piece within *source*.

    Pieces are found verbatim, in order, each at or after the end of the one
    before, which is what makes line numbers and passage spans derivable from
    them. A piece absent from that position means the splitter no longer
    reproduces its input, and every span computed from it would be wrong.

    Raises:
        RuntimeError: When a piece is not found verbatim after its predecessor.
    """
    offsets: list[int] = []
    cursor = 0
    for piece in pieces:
        offset = source.find(piece, cursor)
        if offset == -1:
            raise RuntimeError(
                "zero-overlap TextSplitter returned a chunk absent from "
                f"{label} at or after offset {cursor}"
            )
        offsets.append(offset)
        cursor = offset + len(piece)
    return offsets


# ---------------------------------------------------------------------------
# Language extension mapping (shared by ASTChunker and CodebaseIndexer)
# ---------------------------------------------------------------------------

#: Maps file extensions to (language_name, tree_sitter_grammar_name).
#: Grammar name is None for formats where AST chunking adds no value.
LANGUAGE_MAP: dict[str, tuple[str, str | None]] = {
    ".py": ("python", "python"),
    ".rs": ("rust", "rust"),
    ".md": ("markdown", None),
    ".js": ("javascript", "javascript"),
    ".jsx": ("javascript", "javascript"),
    ".ts": ("typescript", "typescript"),
    ".tsx": ("typescript", "tsx"),
    ".go": ("go", "go"),
    ".java": ("java", "java"),
    ".c": ("c", "c"),
    ".h": ("c", "c"),
    ".cpp": ("cpp", "cpp"),
    ".hpp": ("cpp", "cpp"),
    ".cc": ("cpp", "cpp"),
    ".cs": ("csharp", "csharp"),
    ".rb": ("ruby", "ruby"),
    ".sh": ("shell", "bash"),
    ".bash": ("shell", "bash"),
    ".yaml": ("yaml", None),
    ".yml": ("yaml", None),
    ".toml": ("toml", None),
    ".json": ("json", None),
    ".html": ("html", None),
    ".css": ("css", None),
    ".kt": ("kotlin", "kotlin"),
    # Plain-text tails (#185 adjacent ask): no useful AST, handled by the
    # TextSplitter. XML/XSD keep a distinct language label so they stay
    # queryable as `lang:xml` even though they fall back to text separators.
    ".txt": ("text", None),
    ".properties": ("text", None),
    ".xml": ("xml", None),
    ".xsd": ("xml", None),
}


# Path-agnostic source admission is intentionally narrower than parser
# capability. Document, schema, and general configuration formats remain
# available to explicitly routed content without becoming code by default.
CONVENTIONAL_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".bash",
        ".c",
        ".cc",
        ".cpp",
        ".cs",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".py",
        ".rb",
        ".rs",
        ".sh",
        ".ts",
        ".tsx",
    }
)


class ParserSelection(NamedTuple):
    """Parser capability selected only after content admission."""

    language: str
    grammar: str | None


def select_parser(suffix: str) -> ParserSelection:
    """Return parser capability for an admitted suffix.

    Explicitly routed decodable text may use the generic splitter even when
    its extension is not in the capability registry.
    """
    language, grammar = LANGUAGE_MAP.get(suffix.lower(), ("text", None))
    return ParserSelection(language, grammar)


# Maximum file size for indexing (10 MB).
_MAX_FILE_SIZE = 10 * 1024 * 1024


def _is_binary(stream: BinaryIO, sample_size: int = 8192) -> bool:
    """Return True if the file appears to be binary (contains null bytes)."""
    return b"\x00" in stream.read(sample_size)
