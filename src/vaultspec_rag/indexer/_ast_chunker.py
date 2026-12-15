"""tree-sitter AST-aware code chunker.

Chunk boundaries follow the syntax tree: every definition (function, method,
class, struct, impl, interface, trait, object, namespace, module) is a scope,
and a chunk never straddles two scopes. Within one scope, consecutive
statements are packed greedily up to a character budget; a construct larger
than the budget is opened and its children are packed instead, so the
signature of a long function travels with the first part of its body.

Every chunk is an exact, contiguous, line-aligned slice of the source. The
only exception is a single line longer than the whole budget, which is cut
into character slices because no line boundary exists to cut on.

Each chunk carries the scope it sits in: the module path (file module plus
enclosing namespaces), the qualified class path, and the innermost function.
A chunk that continues a definition without containing its opening lines
also carries that signature as context.

This module is pure text manipulation: source in, chunk records out. It must
stay free of the store, the embedding models and configuration, because it
runs inside the spawned chunk workers and in hand-run inspection tools.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tree_sitter import Node as TSNode

__all__ = [
    "GRAMMAR_SYMBOLS",
    "ASTChunker",
    "ChunkRecord",
    "GrammarSymbols",
    "source_module_path",
]

type SymbolKind = Literal["function", "class", "namespace"]


class ChunkRecord(NamedTuple):
    """One chunk of source text and the scope it belongs to.

    ``line_start`` and ``line_end`` are 1-based and inclusive. ``node_type``
    is the AST node type of the innermost enclosing definition, or ``None``
    at module level. ``module_path``, ``class_name`` and ``function_name``
    read outermost to innermost: module, then class, then function. Nested
    definitions are qualified: ``class_name`` is the dotted path to the
    innermost class (including functions it is defined in) and
    ``function_name`` the dotted path of functions below it, so
    ``class_name.function_name`` is the full qualified name.
    ``signature`` is the opening line(s) of the innermost enclosing
    definition when the chunk is part of it without containing its first
    line (a piece of its body, or of an oversized decorator above it), so
    the chunk still says what it belongs to; it is context, never part of
    ``text``.

    A definition split into several chunks numbers them: ``part`` of
    ``part_count``, with ``previous_part`` and ``next_part`` giving the
    neighbouring parts' 1-based line ranges as ``"start-end"``. All four
    are ``None`` for a chunk that is not part of a split definition.
    """

    text: str
    line_start: int
    line_end: int
    node_type: str | None
    function_name: str | None
    class_name: str | None
    module_path: str | None
    signature: str | None = None
    part: int | None = None
    part_count: int | None = None
    previous_part: str | None = None
    next_part: str | None = None


@dataclass(frozen=True)
class GrammarSymbols:
    """How one tree-sitter grammar spells its definitions.

    Attributes:
        functions: Node types that define a function or method.
        classes: Node types that define a class-like scope (class, struct,
            union, enum, impl, interface, trait, record, object).
        namespaces: Node types that open a named namespace or module scope.
            A namespace without a body is a declaration, not a scope.
        wrappers: Node types that take the identity of the single
            definition they wrap (decorators, ``export``, templates,
            single-binding declarations).
        bindings: Node types binding a name to a value, mapped to the field
            holding that name. The binding is a definition when its
            ``value`` is a function or class expression.
        function_values: Expression node types that make a binding a
            function.
        class_values: Expression node types that make a binding a class.
        file_namespaces: Top-level declarations naming the module of the
            whole file (package, file-scoped namespace).
        body_required: Class-like node types that are only a definition when
            they carry a body (C ``struct Foo x;`` names a type, it does not
            define one).
    """

    functions: frozenset[str] = frozenset()
    classes: frozenset[str] = frozenset()
    namespaces: frozenset[str] = frozenset()
    wrappers: frozenset[str] = frozenset()
    bindings: dict[str, str] = field(default_factory=dict[str, str])
    function_values: frozenset[str] = frozenset()
    class_values: frozenset[str] = frozenset()
    file_namespaces: frozenset[str] = frozenset()
    body_required: frozenset[str] = frozenset()


_C_RECORDS = frozenset({"struct_specifier", "union_specifier", "enum_specifier"})

_JS_FUNCTION_VALUES = frozenset(
    {
        "arrow_function",
        "function_expression",
        "function",
        "generator_function",
    }
)

_JAVASCRIPT = GrammarSymbols(
    functions=frozenset(
        {
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
        }
    ),
    classes=frozenset({"class_declaration", "class"}),
    wrappers=frozenset(
        {
            "export_statement",
            "lexical_declaration",
            "variable_declaration",
            "expression_statement",
        }
    ),
    bindings={"variable_declarator": "name", "field_definition": "property"},
    function_values=_JS_FUNCTION_VALUES,
    class_values=frozenset({"class"}),
)

_TYPESCRIPT = GrammarSymbols(
    functions=_JAVASCRIPT.functions,
    classes=_JAVASCRIPT.classes
    | {
        "abstract_class_declaration",
        "interface_declaration",
        "enum_declaration",
    },
    namespaces=frozenset({"internal_module", "module"}),
    wrappers=_JAVASCRIPT.wrappers | {"ambient_declaration"},
    bindings={"variable_declarator": "name", "public_field_definition": "name"},
    function_values=_JS_FUNCTION_VALUES,
    class_values=frozenset({"class"}),
)

_C = GrammarSymbols(
    functions=frozenset({"function_definition"}),
    classes=_C_RECORDS,
    body_required=_C_RECORDS,
)

#: Per-grammar definition tables. A grammar absent here is still chunked
#: line-aligned, with module-level identity only.
GRAMMAR_SYMBOLS: dict[str, GrammarSymbols] = {
    "python": GrammarSymbols(
        functions=frozenset({"function_definition"}),
        classes=frozenset({"class_definition"}),
        wrappers=frozenset({"decorated_definition"}),
    ),
    "rust": GrammarSymbols(
        functions=frozenset({"function_item"}),
        classes=frozenset(
            {"impl_item", "struct_item", "enum_item", "trait_item", "union_item"}
        ),
        namespaces=frozenset({"mod_item"}),
    ),
    "javascript": _JAVASCRIPT,
    "typescript": _TYPESCRIPT,
    "tsx": _TYPESCRIPT,
    "go": GrammarSymbols(
        functions=frozenset({"function_declaration", "method_declaration"}),
        classes=frozenset({"type_spec"}),
        wrappers=frozenset({"type_declaration", "var_declaration"}),
        bindings={"short_var_declaration": "left", "var_spec": "name"},
        function_values=frozenset({"func_literal"}),
        file_namespaces=frozenset({"package_clause"}),
    ),
    "java": GrammarSymbols(
        functions=frozenset({"method_declaration", "constructor_declaration"}),
        classes=frozenset(
            {
                "class_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "annotation_type_declaration",
            }
        ),
        file_namespaces=frozenset({"package_declaration"}),
    ),
    "c": _C,
    "cpp": GrammarSymbols(
        functions=_C.functions,
        classes=_C_RECORDS | {"class_specifier"},
        namespaces=frozenset({"namespace_definition"}),
        wrappers=frozenset({"template_declaration"}),
        body_required=_C_RECORDS | {"class_specifier"},
    ),
    "csharp": GrammarSymbols(
        functions=frozenset(
            {
                "method_declaration",
                "constructor_declaration",
                "destructor_declaration",
                "local_function_statement",
            }
        ),
        classes=frozenset(
            {
                "class_declaration",
                "struct_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
            }
        ),
        namespaces=frozenset({"namespace_declaration"}),
        file_namespaces=frozenset({"file_scoped_namespace_declaration"}),
    ),
    "ruby": GrammarSymbols(
        functions=frozenset({"method", "singleton_method"}),
        classes=frozenset({"class"}),
        namespaces=frozenset({"module"}),
    ),
    "bash": GrammarSymbols(functions=frozenset({"function_definition"})),
    "kotlin": GrammarSymbols(
        functions=frozenset({"function_declaration"}),
        classes=frozenset(
            {"class_declaration", "object_declaration", "companion_object"}
        ),
        file_namespaces=frozenset({"package_header"}),
    ),
}

_NO_SYMBOLS = GrammarSymbols()


@dataclass(frozen=True)
class _ModuleLayout:
    """How a grammar's file location names the module a file belongs to.

    Attributes:
        separator: Joins the path segments: ``.`` where the language imports
            by dotted name, ``/`` where it imports by path.
        roots: Directory names marking a source root. Everything up to and
            including the last one on the path is dropped.
        package_files: File stems that name their directory rather than a
            module of their own (``__init__``, ``index``, ``mod``).
        directory: The directory is the module and the file is only one part
            of it (Go).
        crate: The directory holding the source root names the crate, which
            prefixes every module in it (Rust).
        package_qualifies: A declared package qualifies the path module
            rather than replacing it (Go, where the path is the import path
            and the clause names the package).
        declaration_names_module: A package or namespace declared in the
            file is the module, and the path is only the fallback for a file
            that declares none (Java, Kotlin, C#).
    """

    separator: str
    roots: frozenset[str] = frozenset({"src"})
    package_files: frozenset[str] = frozenset()
    directory: bool = False
    crate: bool = False
    package_qualifies: bool = False
    declaration_names_module: bool = False


_PATH_MODULE = _ModuleLayout("/")

_MODULE_LAYOUTS: dict[str, _ModuleLayout] = {
    "python": _ModuleLayout(".", package_files=frozenset({"__init__"})),
    "rust": _ModuleLayout(
        ".", package_files=frozenset({"lib", "main", "mod"}), crate=True
    ),
    "javascript": _ModuleLayout("/", package_files=frozenset({"index"})),
    "typescript": _ModuleLayout("/", package_files=frozenset({"index"})),
    "tsx": _ModuleLayout("/", package_files=frozenset({"index"})),
    "go": _ModuleLayout("/", roots=frozenset(), directory=True, package_qualifies=True),
    "java": _ModuleLayout(
        ".", roots=frozenset({"src", "java"}), declaration_names_module=True
    ),
    "kotlin": _ModuleLayout(
        ".", roots=frozenset({"src", "kotlin"}), declaration_names_module=True
    ),
    "csharp": _ModuleLayout(".", declaration_names_module=True),
    "c": _ModuleLayout("/", roots=frozenset({"src", "include"})),
    "cpp": _ModuleLayout("/", roots=frozenset({"src", "include"})),
    "ruby": _ModuleLayout("/", roots=frozenset({"src", "lib"})),
    "bash": _PATH_MODULE,
}


def source_module_path(rel_path: str, grammar: str) -> str | None:
    """Return the module path a file's location gives it, if any.

    The path is cut at the last source root, the extension dropped, and the
    segments joined the way the language spells an import: dotted for
    Python, Rust, Java, Kotlin and C#, slash-separated for the languages
    that import by path. A package's own initialiser names its directory,
    a Go file names its directory, and a Rust crate's files are prefixed
    with the crate (the directory holding ``src``, or ``crate`` at the
    project root).
    """
    layout = _MODULE_LAYOUTS.get(grammar, _PATH_MODULE)
    parts = [part for part in rel_path.replace("\\", "/").split("/") if part]
    if not parts:
        return None
    parts[-1] = parts[-1].rsplit(".", 1)[0]
    roots = [index for index, part in enumerate(parts[:-1]) if part in layout.roots]
    crate: list[str] = []
    if roots:
        if layout.crate:
            crate = [parts[roots[-1] - 1] if roots[-1] > 0 else "crate"]
        parts = parts[roots[-1] + 1 :]
    if layout.directory or (
        parts[-1] in layout.package_files and (len(parts) > 1 or crate)
    ):
        parts = parts[:-1]
    return layout.separator.join(crate + parts) or None


def _file_module(
    grammar: str, path_module: str | None, declared: str | None, *, namespaced: bool
) -> str | None:
    """Combine the path module with what the file itself declares.

    *declared* is a file-level package or namespace declaration; *namespaced*
    says the file opens a namespace block at its top level, which then
    supplies the module where the declaration is what names it.
    """
    layout = _MODULE_LAYOUTS.get(grammar, _PATH_MODULE)
    if declared is None:
        if layout.declaration_names_module and namespaced:
            return None
        return path_module
    if layout.package_qualifies and path_module:
        last = path_module.rsplit(layout.separator, 1)[-1]
        return path_module if last == declared else f"{path_module}.{declared}"
    return declared


@dataclass(frozen=True)
class _Definition:
    kind: SymbolKind
    name: str
    #: Enclosing class names stated in the definition itself: a Go method's
    #: receiver, a C++ out-of-class ``Shape::area`` definition.
    qualifier: tuple[str, ...]
    #: The node that carries the identity. A wrapper and the node it wraps
    #: resolve to the same anchor, which is how a definition recognises
    #: itself while it is being opened.
    anchor: TSNode
    #: Where the definition's signature starts, when not at the anchor: a
    #: ``const name = () => ...`` binding names the function before its
    #: value begins.
    head: TSNode | None = None


@dataclass(frozen=True)
class _Scope:
    """Where a piece sits: module path, class path and function path.

    ``classes`` is the qualified path to the innermost class, including any
    functions it is nested in; ``functions`` is the path of functions below
    that class. Joined with a dot, the two always read as the full qualified
    name: ``_Packer`` + ``_partition.cut_penalty`` for a closure inside a
    method, ``build.Local`` + ``run`` for a method of a class defined inside
    the function ``build``.
    """

    modules: tuple[str, ...] = ()
    classes: tuple[str, ...] = ()
    functions: tuple[str, ...] = ()
    node_type: str | None = None
    #: First and last row of the innermost definition's signature.
    signature: tuple[int, int] | None = None

    def enter(
        self, definition: _Definition, node_type: str, signature: tuple[int, int]
    ) -> _Scope:
        modules, classes, functions = self.modules, self.classes, self.functions
        if definition.qualifier:
            classes, functions = (*classes, *functions, *definition.qualifier), ()
        if definition.kind == "namespace":
            modules = (*modules, definition.name)
        elif definition.kind == "class":
            classes, functions = (*classes, *functions, definition.name), ()
        else:
            functions = (*functions, definition.name)
        return _Scope(modules, classes, functions, node_type, signature)

    @property
    def identity(self) -> tuple[str | None, str | None, str | None]:
        return (
            ".".join(self.modules) or None,
            ".".join(self.classes) or None,
            ".".join(self.functions) or None,
        )


@dataclass
class _Piece:
    first: int
    last: int
    scope: _Scope


class _Lines:
    """Row geometry of a source, matching tree-sitter's ``\\n`` rows."""

    def __init__(self, source: str) -> None:
        self.source = source
        starts = [0]
        position = source.find("\n")
        while position != -1:
            starts.append(position + 1)
            position = source.find("\n", position + 1)
        self.starts = starts
        self.count = len(starts)

    def end(self, row: int) -> int:
        """Offset just past the row's last character, before its newline."""
        if row + 1 < self.count:
            return self.starts[row + 1] - 1
        return len(self.source)

    def cost(self, first: int, last: int) -> int:
        return self.end(last) - self.starts[first]

    def text(self, first: int, last: int) -> str:
        end = self.end(last)
        if end > self.starts[first] and self.source[end - 1] == "\r":
            end -= 1
        return self.source[self.starts[first] : end]

    def blank(self, row: int) -> bool:
        return not self.source[self.starts[row] : self.end(row)].strip()


def _first_row(node: TSNode) -> int:
    return node.start_point[0]


def _last_row(node: TSNode) -> int:
    """Last row holding any of the node's text.

    A node ending at column zero ends with a newline; its text stops on the
    row before.
    """
    end_row, end_column = node.end_point
    if end_column == 0 and end_row > node.start_point[0]:
        return end_row - 1
    return end_row


def _is_comment(node: TSNode) -> bool:
    return "comment" in node.type


def _same_node(left: TSNode, right: TSNode) -> bool:
    return (
        left.start_byte == right.start_byte
        and left.end_byte == right.end_byte
        and left.type == right.type
    )


def _body(definition_node: TSNode) -> TSNode | None:
    """The node holding a definition's statements or members, if any."""
    return definition_node.child_by_field_name("body") or next(
        (child for child in definition_node.named_children if "body" in child.type),
        None,
    )


def _single(node: TSNode | None) -> TSNode | None:
    """The node itself, or the only element of an expression list."""
    if node is None or node.type != "expression_list":
        return node
    elements = node.named_children
    return elements[0] if len(elements) == 1 else None


def _normalise_name(text: str) -> str:
    return text.strip().strip("\"'").replace("::", ".")


class _Resolver:
    """Resolve AST nodes to the definitions they introduce, per grammar."""

    def __init__(self, symbols: GrammarSymbols, source_bytes: bytes) -> None:
        self.symbols = symbols
        self.source_bytes = source_bytes

    def text(self, node: TSNode) -> str:
        return self.source_bytes[node.start_byte : node.end_byte].decode("utf-8")

    def field_text(self, node: TSNode, field_name: str) -> str | None:
        child = node.child_by_field_name(field_name)
        return None if child is None else _normalise_name(self.text(child))

    def child_text(self, node: TSNode, child_type: str) -> str | None:
        for child in node.named_children:
            if child.type == child_type:
                return _normalise_name(self.text(child))
        return None

    def resolve(self, node: TSNode) -> _Definition | None:
        """Return the definition *node* introduces, or ``None``.

        Anonymous constructs (lambdas, anonymous classes and namespaces) are
        not definitions: they have no name to attribute a chunk to, so their
        text stays with the enclosing scope.
        """
        if not node.is_named:
            return None
        symbols = self.symbols
        node_type: str = node.type
        if node_type in symbols.functions:
            definition = self._function(node)
        elif node_type in symbols.classes:
            definition = self._class(node)
        elif node_type in symbols.namespaces:
            definition = self._namespace(node)
        elif node_type in symbols.bindings:
            definition = self._binding(node, symbols.bindings[node_type])
        elif node_type == "type_definition":
            definition = self._type_definition(node)
        elif node_type in symbols.wrappers:
            definition = self._wrapped(node)
        else:
            definition = None
        return definition

    def _class(self, node: TSNode) -> _Definition | None:
        if node.type in self.symbols.body_required and (
            node.child_by_field_name("body") is None
        ):
            return None
        name = self._class_name(node)
        return None if name is None else _Definition("class", name, (), node)

    def _namespace(self, node: TSNode) -> _Definition | None:
        name = self.field_text(node, "name")
        if name is None or node.child_by_field_name("body") is None:
            return None
        return _Definition("namespace", name, (), node)

    def _function(self, node: TSNode) -> _Definition | None:
        node_type: str = node.type
        if node_type == "function_definition" and (
            node.child_by_field_name("declarator") is not None
        ):
            return self._c_function(node)
        if node_type == "function_declaration" and (
            node.child_by_field_name("name") is None
        ):
            name = self.child_text(node, "simple_identifier")
            return None if name is None else _Definition("function", name, (), node)
        name = self.field_text(node, "name")
        if name is None:
            return None
        qualifier: tuple[str, ...] = ()
        receiver = node.child_by_field_name("receiver")
        if receiver is not None:
            receiver_type = self._receiver_type(receiver)
            qualifier = () if receiver_type is None else (receiver_type,)
        return _Definition("function", name, qualifier, node)

    def _receiver_type(self, receiver: TSNode) -> str | None:
        """The type a Go method is declared on, without pointer or generics."""
        for parameter in receiver.named_children:
            type_node = parameter.child_by_field_name("type")
            while type_node is not None and type_node.type in {
                "pointer_type",
                "generic_type",
            }:
                inner = type_node.child_by_field_name("type")
                if inner is None:
                    inner = next(iter(type_node.named_children), None)
                type_node = inner
            if type_node is not None:
                return _normalise_name(self.text(type_node))
        return None

    def _c_function(self, node: TSNode) -> _Definition | None:
        """Name a C/C++ function through its declarator chain.

        ``int *Shape::area(void)`` nests the name under pointer and function
        declarators; a qualified name contributes its scope as the class.
        """
        declarator = node.child_by_field_name("declarator")
        while declarator is not None and declarator.child_by_field_name("declarator"):
            declarator = declarator.child_by_field_name("declarator")
        if declarator is None:
            return None
        qualifier: list[str] = []
        while declarator.type == "qualified_identifier":
            scope = declarator.child_by_field_name("scope")
            if scope is not None:
                qualifier.append(_normalise_name(self.text(scope)))
            inner = declarator.child_by_field_name("name")
            if inner is None:
                break
            declarator = inner
        name = _normalise_name(self.text(declarator))
        return _Definition("function", name, tuple(qualifier), node) if name else None

    def _class_name(self, node: TSNode) -> str | None:
        node_type: str = node.type
        if node_type == "impl_item":
            type_node = node.child_by_field_name("type")
            if type_node is None:
                return None
            if type_node.type == "generic_type":
                type_node = type_node.child_by_field_name("type") or type_node
            return _normalise_name(self.text(type_node))
        if node_type == "companion_object":
            return self.child_text(node, "type_identifier") or "Companion"
        name = self.field_text(node, "name")
        if name is None:
            name = self.child_text(node, "type_identifier")
        return name

    def _binding(self, node: TSNode, name_field: str) -> _Definition | None:
        """A name bound to a function or class expression.

        Go spells the sides as one-element expression lists
        (``handler := func() {...}``); a list binding several names defines
        none of them on its own.
        """
        value = _single(node.child_by_field_name("value")) or _single(
            node.child_by_field_name("right")
        )
        name_node = _single(node.child_by_field_name(name_field))
        if value is None or name_node is None:
            return None
        name = _normalise_name(self.text(name_node))
        if value.type in self.symbols.function_values:
            return _Definition("function", name, (), value, node)
        if value.type in self.symbols.class_values:
            return _Definition("class", name, (), value, node)
        return None

    def _type_definition(self, node: TSNode) -> _Definition | None:
        """C ``typedef struct {...} Name;`` defines the record ``Name``."""
        record = node.child_by_field_name("type")
        if (
            record is None
            or record.type not in self.symbols.classes
            or record.child_by_field_name("body") is None
        ):
            return None
        name = self.field_text(record, "name") or self.field_text(node, "declarator")
        return None if name is None else _Definition("class", name, (), record)

    def _wrapped(self, node: TSNode) -> _Definition | None:
        found: _Definition | None = None
        for child in node.named_children:
            if _is_comment(child) or child.type == "decorator":
                continue
            definition = self.resolve(child)
            if definition is None:
                continue
            if found is not None:
                return None
            found = definition
        return found

    def contains_definition(self, node: TSNode) -> bool:
        stack = list(node.named_children)
        while stack:
            child = stack.pop()
            if self.resolve(child) is not None:
                return True
            stack.extend(child.named_children)
        return False

    def file_namespace(self, root: TSNode) -> str | None:
        for child in root.named_children:
            if child.type not in self.symbols.file_namespaces:
                continue
            name = self.field_text(child, "name")
            if name is None:
                named = next(
                    (c for c in child.named_children if not _is_comment(c)), None
                )
                name = None if named is None else _normalise_name(self.text(named))
            if name:
                return name
        return None


@dataclass
class _Unit:
    first: int
    last: int
    comment: bool = False
    node: TSNode | None = None
    definition: _Definition | None = None
    #: How many opened constructs enclose the unit within its scope's node:
    #: a statement of a function body sits deeper than the signature, and a
    #: statement inside an opened ``if`` deeper still.
    depth: int = 0


class _Packer:
    """Pack consecutive row units of one scope into balanced pieces.

    Units accumulate until a nested definition or the end of the scope,
    then :meth:`flush` partitions them: the fewest pieces that fit the
    budget, cut where the code itself pauses.
    """

    def __init__(self, chunker: _ChunkRun, scope: _Scope, floor: int) -> None:
        self.run = chunker
        self.scope = scope
        #: Rows below this are already emitted by an earlier piece.
        self.floor = floor
        self.buffer: list[_Unit] = []

    def add(self, unit: _Unit) -> None:
        if unit.definition is not None and unit.node is not None:
            self._add_definition(unit.node, unit.definition)
            return
        first = max(unit.first, self.floor)
        if first > unit.last:
            return
        lines = self.run.lines
        if lines.cost(first, unit.last) <= self.run.budget:
            self._add_rows(_Unit(first, unit.last, unit.comment, depth=unit.depth))
            return
        for row in range(first, unit.last + 1):
            self._add_rows(_Unit(row, row, unit.comment, depth=unit.depth + 1))

    def _add_rows(self, unit: _Unit) -> None:
        """Append rows not already in the buffer.

        A unit starting on the buffer's last row already has that row in
        the buffer; only its later rows are new. Keeping the whole unit
        instead would chain ``} else if (...) {`` blocks into one unbounded
        unit.
        """
        buffer = self.buffer
        if buffer:
            buffer_last = buffer[-1].last
            if unit.last <= buffer_last:
                return
            if unit.first <= buffer_last:
                unit = _Unit(buffer_last + 1, unit.last, unit.comment, depth=unit.depth)
        self.buffer.append(unit)

    def _add_definition(self, node: TSNode, definition: _Definition) -> None:
        node_first = max(_first_row(node), self.floor)
        node_last = _last_row(node)
        if node_first > node_last:
            return
        lead = node_first
        while (
            self.buffer and self.buffer[-1].comment and self.buffer[-1].last >= lead - 1
        ):
            lead = min(lead, self.buffer.pop().first)
        while self.buffer and self.buffer[-1].last >= lead:
            tail = self.buffer[-1]
            if tail.first >= lead:
                self.buffer.pop()
            else:
                tail.last = lead - 1
                break
        self.flush()
        self.run.emit_definition(node, definition, self.scope, lead, node_first)
        self.floor = node_last + 1

    def flush(self) -> None:
        buffer = self.buffer
        for start, end in self._partition():
            self.run.pieces.append(
                _Piece(buffer[start].first, buffer[end].last, self.scope)
            )
        self.buffer = []
        if self.run.pieces:
            self.floor = max(self.floor, self.run.pieces[-1].last + 1)

    def _partition(self) -> list[tuple[int, int]]:
        """Split the buffer into the fewest in-budget runs, cut where it pauses.

        Among partitions with the fewest pieces, the one with the lowest sum
        of squared piece sizes wins, which balances the pieces rather than
        filling each to the brim and leaving a scrap of a tail. Each cut
        adds a penalty: off a blank line (mid-paragraph), deeper than the
        scope's own statements (inside an opened ``if`` or ``for``),
        heavily right after a comment, which introduces what follows it, and
        heavier still inside the definition's own signature.
        """
        units = self.buffer
        count = len(units)
        if not count:
            return []
        lines, budget = self.run.lines, self.run.budget
        base_depth = min(unit.depth for unit in units)
        #: best[end] is (pieces, score, start) for the first *end* units.
        best: list[tuple[int, int, int] | None] = [(0, 0, 0)] + [None] * count
        for end in range(1, count + 1):
            last = units[end - 1].last
            for start in range(end - 1, -1, -1):
                size = lines.cost(units[start].first, last)
                if size > budget and start < end - 1:
                    break
                previous = best[start]
                if previous is None:
                    continue
                score = previous[1] + size * size
                if start:
                    score += self._cut_penalty(start, base_depth)
                candidate = (previous[0] + 1, score, start)
                current = best[end]
                if current is None or candidate[:2] < current[:2]:
                    best[end] = candidate
        return _trace_runs(best)

    def _cut_penalty(self, index: int, base_depth: int) -> int:
        """Cost of cutting the buffer between unit *index* - 1 and *index*."""
        units, lines = self.buffer, self.run.lines
        step = (self.run.budget // 2) ** 2
        signature = self.scope.signature
        before, after = units[index - 1], units[index]
        penalty = step * (max(before.depth, after.depth) - base_depth)
        if signature is not None and signature[0] < after.first <= signature[1]:
            penalty += 8 * step
        if not (lines.blank(before.last) or lines.blank(after.first)):
            penalty += step
        if before.comment:
            penalty += 4 * step
        return penalty


def _trace_runs(best: list[tuple[int, int, int] | None]) -> list[tuple[int, int]]:
    """Walk the partition table back from its last entry into ordered runs."""
    runs: list[tuple[int, int]] = []
    end = len(best) - 1
    while end:
        entry = best[end]
        if entry is None:
            break
        runs.append((entry[2], end - 1))
        end = entry[2]
    runs.reverse()
    return runs


class _ChunkRun:
    """State of one ``ASTChunker.chunk`` call."""

    def __init__(self, lines: _Lines, resolver: _Resolver, budget: int) -> None:
        self.lines = lines
        self.resolver = resolver
        self.budget = budget
        self.pieces: list[_Piece] = []

    def units(
        self, node: TSNode, own_anchor: TSNode | None, depth: int = 0
    ) -> Iterator[_Unit]:
        """Yield *node*'s rows as packable units, opening oversized children.

        A child that resolves to *own_anchor* is part of the definition being
        opened (the class inside its decorator, the arrow function inside its
        ``const``) and is opened in place rather than treated as a new scope.
        Rows between children are yielded too: an opened node's text is not
        always all inside its children (a string's content around its escape
        sequences).
        """
        covered = _first_row(node) - 1
        for child in node.children:
            first, last = _first_row(child), _last_row(child)
            if first > covered + 1:
                yield _Unit(covered + 1, first - 1, depth=depth)
            yield from self._child_units(child, own_anchor, depth)
            covered = max(covered, last)
        node_last = _last_row(node)
        if node_last > covered:
            yield _Unit(covered + 1, node_last, depth=depth)

    def _child_units(
        self, child: TSNode, own_anchor: TSNode | None, depth: int
    ) -> Iterator[_Unit]:
        first, last = _first_row(child), _last_row(child)
        definition = self.resolver.resolve(child)
        if definition is not None:
            if own_anchor is None or not _same_node(definition.anchor, own_anchor):
                yield _Unit(first, last, node=child, definition=definition, depth=depth)
            else:
                yield from self.units(child, own_anchor, depth)
            return
        # The body of the definition being opened always opens: kept whole,
        # it would leave the signature alone in a piece of its own.
        own_body = None if own_anchor is None else _body(own_anchor)
        opens = child.child_count > 0 and (
            self.lines.cost(first, last) > self.budget
            or (own_body is not None and _same_node(child, own_body))
            or self.resolver.contains_definition(child)
        )
        if opens:
            yield from self.units(child, own_anchor, depth + 1)
        else:
            yield _Unit(first, last, comment=_is_comment(child), depth=depth)

    def pack(
        self, node: TSNode, scope: _Scope, floor: int, own_anchor: TSNode | None
    ) -> None:
        packer = _Packer(self, scope, floor)
        for unit in self.units(node, own_anchor):
            packer.add(unit)
        packer.flush()

    def signature_rows(self, definition: _Definition) -> tuple[int, int]:
        """Rows of a definition's signature: its head up to where its body opens.

        A body opening on a row that also holds signature text (``{`` after
        the parameters) keeps that row; a body starting on a row of its own
        (a Python block) does not. A signature longer than a third of the
        budget is cut to its leading rows, keeping at least the first.
        """
        head = definition.head or definition.anchor
        first = _first_row(head)
        body = _body(definition.anchor)
        last = first
        if body is not None:
            source_bytes = self.resolver.source_bytes
            row_start = source_bytes.rfind(b"\n", 0, body.start_byte) + 1
            opens_inline = bool(source_bytes[row_start : body.start_byte].strip())
            last = max(first, _first_row(body) - (0 if opens_inline else 1))
        while last > first and self.lines.cost(first, last) > self.budget // 3:
            last -= 1
        return first, last

    def emit_definition(
        self,
        node: TSNode,
        definition: _Definition,
        scope: _Scope,
        lead: int,
        node_first: int,
    ) -> None:
        """Emit one definition, whole when a function fits, else opened.

        Classes and namespaces are always opened so that every method is its
        own scope and carries its own name; their header and fields pack
        together under the class. *lead* is the first row of documentation
        comments directly above the definition, which travel with it.
        """
        inner = scope.enter(
            definition, definition.anchor.type, self.signature_rows(definition)
        )
        node_last = _last_row(node)
        if (
            definition.kind == "function"
            and self.lines.cost(lead, node_last) <= self.budget
        ):
            self.pieces.append(_Piece(lead, node_last, inner))
            return
        packer = _Packer(self, inner, lead)
        if lead < node_first:
            packer.add(_Unit(lead, node_first - 1, comment=True))
        for unit in self.units(node, definition.anchor):
            packer.add(unit)
        packer.flush()

    def records(self) -> list[ChunkRecord]:
        produced = [
            (piece.scope, record)
            for piece in _absorb_delimiters(self._trimmed(), self.lines)
            for record in self._piece_records(piece)
        ]
        records = [record for _, record in produced]
        # Pieces of one definition share its scope object; equal-valued
        # scopes of two same-named definitions are still distinct objects.
        parts: dict[int, list[int]] = {}
        for index, (scope, _) in enumerate(produced):
            if scope.node_type is not None:
                parts.setdefault(id(scope), []).append(index)
        for members in parts.values():
            if len(members) < 2:
                continue
            for position, index in enumerate(members):
                previous = records[members[position - 1]] if position else None
                following = (
                    records[members[position + 1]]
                    if position + 1 < len(members)
                    else None
                )
                records[index] = records[index]._replace(
                    part=position + 1,
                    part_count=len(members),
                    previous_part=_line_span(previous),
                    next_part=_line_span(following),
                )
        return records

    def _trimmed(self) -> list[_Piece]:
        lines = self.lines
        kept: list[_Piece] = []
        for piece in self.pieces:
            first, last = piece.first, piece.last
            while first <= last and lines.blank(first):
                first += 1
            while last >= first and lines.blank(last):
                last -= 1
            if first <= last:
                kept.append(_Piece(first, last, piece.scope))
        return kept

    def _piece_records(self, piece: _Piece) -> Iterator[ChunkRecord]:
        for first, last in self._bounded_spans(piece):
            text = self.lines.text(first, last)
            if first == last and len(text) > self.budget:
                # A single line longer than the budget has no line boundary
                # to cut on; character slices are the only way to bound it.
                for offset in range(0, len(text), self.budget):
                    part = text[offset : offset + self.budget]
                    if _meaningful(part):
                        yield self._record(part, first, last, piece)
            elif _meaningful(text):
                yield self._record(text, first, last, piece)

    def _bounded_spans(self, piece: _Piece) -> Iterator[tuple[int, int]]:
        """Split a piece holding an over-budget line around that line.

        Rows forced together because they share a line can carry a
        minified line of any length; the rows around it stay line-aligned
        and the long line alone is left to be cut.
        """
        lines = self.lines
        rows = range(piece.first, piece.last + 1)
        if piece.first == piece.last or all(
            lines.cost(row, row) <= self.budget for row in rows
        ):
            yield piece.first, piece.last
            return
        start: int | None = None
        for row in rows:
            if lines.cost(row, row) > self.budget:
                if start is not None:
                    yield start, row - 1
                    start = None
                yield row, row
            elif start is None:
                start = row
            elif lines.cost(start, row) > self.budget:
                yield start, row - 1
                start = row
        if start is not None:
            yield start, piece.last

    def _record(self, text: str, first: int, last: int, piece: _Piece) -> ChunkRecord:
        module_path, class_name, function_name = piece.scope.identity
        signature_rows = piece.scope.signature
        signature = None
        if signature_rows is not None and not first <= signature_rows[0] <= last:
            signature = self.lines.text(*signature_rows)
        return ChunkRecord(
            text,
            first + 1,
            last + 1,
            piece.scope.node_type,
            function_name,
            class_name,
            module_path,
            signature,
        )


def _line_span(record: ChunkRecord | None) -> str | None:
    return None if record is None else f"{record.line_start}-{record.line_end}"


#: Brackets, quotes and separators: a chunk of only these (and whitespace)
#: closes or opens a block and carries no meaning of its own.
_DELIMITER_CHARS = frozenset("{}()[]<>;,:'\"`")
#: Words that only close a block.
_CLOSING_WORDS = re.compile(r"\bend\b")


def _meaningful(text: str) -> bool:
    return any(
        not ch.isspace() and ch not in _DELIMITER_CHARS
        for ch in _CLOSING_WORDS.sub("", text)
    )


def _absorb_delimiters(pieces: list[_Piece], lines: _Lines) -> list[_Piece]:
    """Fold delimiter-only pieces into a same-scope neighbour, or drop them.

    A closing ``}``, ``end`` or ``\"\"\"`` alone means nothing to a reader or an
    embedding. It joins the piece before it, or else the piece after it,
    when that piece is in the same scope; the joined span stays one
    contiguous slice because the two are adjacent in emit order. A
    delimiter with no same-scope neighbour (a class's closing brace after
    its last method) is dropped.
    """
    kept: list[_Piece] = []
    carried: int | None = None
    for index, piece in enumerate(pieces):
        if carried is not None:
            piece = _Piece(carried, piece.last, piece.scope)
            carried = None
        if _meaningful(lines.text(piece.first, piece.last)):
            kept.append(piece)
            continue
        if kept and kept[-1].scope == piece.scope and kept[-1].last < piece.first:
            kept[-1] = _Piece(kept[-1].first, piece.last, piece.scope)
            continue
        following = pieces[index + 1] if index + 1 < len(pieces) else None
        if following is not None and following.scope == piece.scope:
            carried = piece.first
    return kept


class ASTChunker:
    """Structure-aware code chunker using tree-sitter ASTs."""

    def __init__(self, chunk_size: int = 1500) -> None:
        """Initialize the AST chunker.

        Args:
            chunk_size: Character budget per chunk. Constructs larger than
                this are opened and their parts packed separately.
        """
        self.chunk_size = chunk_size

    def chunk(
        self,
        source: str,
        grammar: str,
        module_path: str | None = None,
    ) -> list[ChunkRecord]:
        """Split source code into scope-attributed, line-aligned chunks.

        Args:
            source: Source code text.
            grammar: tree-sitter grammar name (e.g. ``"python"``).
            module_path: The module path the file's location gives it (see
                :func:`source_module_path`). A package declaration inside the
                file replaces or qualifies it, per grammar.

        Returns:
            Chunk records in source order.
        """
        from tree_sitter import Parser
        from tree_sitter_language_pack import get_language

        source_bytes = source.encode("utf-8")
        root = Parser(get_language(grammar)).parse(source_bytes).root_node
        resolver = _Resolver(GRAMMAR_SYMBOLS.get(grammar, _NO_SYMBOLS), source_bytes)
        file_module = _file_module(
            grammar,
            module_path,
            resolver.file_namespace(root),
            namespaced=any(
                (definition := resolver.resolve(child)) is not None
                and definition.kind == "namespace"
                for child in root.named_children
            ),
        )
        scope = _Scope(modules=(file_module,) if file_module else ())
        run = _ChunkRun(_Lines(source), resolver, self.chunk_size)
        run.pack(root, scope, 0, None)
        return run.records()
