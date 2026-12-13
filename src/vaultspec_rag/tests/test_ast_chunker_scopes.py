"""The code chunker emits exact, scope-attributed slices for every grammar.

Every test runs the production chunker on real source through the real
tree-sitter grammar. Chunking is pure text manipulation, so nothing here
touches the service, the store or a model.
"""

from __future__ import annotations

import itertools

import pytest

from ..indexer._ast_chunker import ASTChunker, ChunkRecord, source_module_path

pytestmark = [pytest.mark.unit]


def _rows(source: str, line_start: int, line_end: int) -> str:
    """The source's own text for a 1-based inclusive line range."""
    return "\n".join(source.split("\n")[line_start - 1 : line_end])


def _assert_exact_slices(source: str, records: list[ChunkRecord]) -> None:
    assert records, "the chunker produced no chunks; nothing below is asserted"
    for record in records:
        assert record.text == _rows(source, record.line_start, record.line_end), (
            f"lines {record.line_start}-{record.line_end} are not an exact slice "
            f"of the source: {record.text[:80]!r}"
        )


_DOC_LINES = "\n".join(
    f"    Paragraph {index} explains how the registry calculation contract "
    "routes this binding."
    for index in range(60)
)
_BODY_LINES = "\n".join(
    f"    value_{index} = compute(snapshot, inputs, position={index})"
    for index in range(40)
)
#: Shaped like the defect report: a long signature, a docstring several
#: budgets long, a long body, then an unrelated function.
LONG_FUNCTION = (
    "import os\n"
    "\n"
    "\n"
    "def calculate(\n"
    "    snapshot,\n"
    "    *,\n"
    "    inputs,\n"
    ") -> Result:\n"
    '    """Evaluate all computed formulas for a registry snapshot.\n'
    "\n" + _DOC_LINES + "\n"
    '    """\n' + _BODY_LINES + "\n"
    "    return Result(values)\n"
    "\n"
    "\n"
    "def install_saved(observations):\n"
    "    return list(observations)\n"
)
_CALCULATE_FIRST = 4
_CALCULATE_LAST = LONG_FUNCTION.split("\n").index("    return Result(values)") + 1


def _long_function_records() -> list[ChunkRecord]:
    return ASTChunker().chunk(LONG_FUNCTION, "python", "pkg.runtime")


class TestLongPythonFunction:
    """A function several budgets long stays whole in meaning when split."""

    def test_every_chunk_is_an_exact_slice_of_the_source(self) -> None:
        """Mutation: made ``_Lines.text`` re-join the slice's stripped lines.

        That reconstructs text from its parts, as joining sibling nodes did.
        Observed this fail on the exact-slice assertion for lines 4-26, the
        signature's indentation gone; restored, it passed.
        """
        _assert_exact_slices(LONG_FUNCTION, _long_function_records())

    def test_every_piece_of_a_long_function_carries_its_name(self) -> None:
        """Mutation: packed an opened definition in the enclosing scope.

        That is ``_Packer(self, scope, lead)`` in ``emit_definition``, which
        drops the function from its pieces as the defect did. Observed this
        fail on the function_name assertion at the first piece; restored, it
        passed.
        """
        pieces = [
            record
            for record in _long_function_records()
            if _CALCULATE_FIRST <= record.line_start <= _CALCULATE_LAST
        ]
        assert len(pieces) >= 4, "the fixture must span several budgets"
        for record in pieces:
            assert record.function_name == "calculate", record
            assert record.module_path == "pkg.runtime", record
            assert record.class_name is None, record
            assert record.node_type == "function_definition", record

    def test_signature_travels_with_the_first_body_piece(self) -> None:
        first = next(
            record
            for record in _long_function_records()
            if record.function_name == "calculate"
        )
        assert first.line_start == _CALCULATE_FIRST
        assert first.text.startswith("def calculate(\n")
        assert '    """Evaluate all computed formulas' in first.text

    def test_docstring_splits_on_lines_without_delimiter_only_chunks(self) -> None:
        records = _long_function_records()
        for record in records:
            assert len(record.text) <= ASTChunker().chunk_size, record.line_start
            assert any(ch.isalnum() for ch in record.text), (
                f"delimiter-only chunk at line {record.line_start}: {record.text!r}"
            )
        closing = LONG_FUNCTION.split("\n").index('    """') + 1
        holder = next(r for r in records if r.line_start <= closing <= r.line_end)
        assert holder.line_start < closing, "the closing quotes were left alone"

    def test_every_non_blank_line_is_covered(self) -> None:
        covered = {
            line
            for record in _long_function_records()
            for line in range(record.line_start, record.line_end + 1)
        }
        lines = LONG_FUNCTION.split("\n")
        missing = [
            number
            for number, text in enumerate(lines, start=1)
            if text.strip() and number not in covered
        ]
        assert missing == []

    def test_following_function_keeps_its_own_identity(self) -> None:
        assert _long_function_records()[-1] == ChunkRecord(
            "def install_saved(observations):\n    return list(observations)",
            _CALCULATE_LAST + 3,
            _CALCULATE_LAST + 4,
            "function_definition",
            "install_saved",
            None,
            "pkg.runtime",
        )


class TestScopeBoundaries:
    """Packing never carries one symbol's identity onto another's text."""

    def test_small_neighbours_keep_their_own_identity(self) -> None:
        """Mutation: stopped treating module-level definitions as units.

        Small siblings then pack into one module-level chunk holding both
        functions and the constant between them. Observed this fail on the
        list equality at index 0; restored, it passed.
        """
        source = "def a():\n    return 1\n\nLIMIT = 3\n\ndef b():\n    return 2\n"
        assert ASTChunker().chunk(source, "python", "pkg") == [
            ChunkRecord(
                "def a():\n    return 1", 1, 2, "function_definition", "a", None, "pkg"
            ),
            ChunkRecord("LIMIT = 3", 4, 4, None, None, None, "pkg"),
            ChunkRecord(
                "def b():\n    return 2", 6, 7, "function_definition", "b", None, "pkg"
            ),
        ]

    def test_module_statements_after_a_long_function_are_not_attributed_to_it(
        self,
    ) -> None:
        source = LONG_FUNCTION + "\nREGISTRY = build()\n"
        last = ASTChunker().chunk(source, "python", "pkg.runtime")[-1]
        assert last == ChunkRecord(
            "REGISTRY = build()",
            _CALCULATE_LAST + 6,
            _CALCULATE_LAST + 6,
            None,
            None,
            None,
            "pkg.runtime",
        )

    def test_leading_comment_travels_with_its_definition(self) -> None:
        source = (
            "X = 1\n\n# Builds the box.\n# Never empty.\ndef build():\n    return 1\n"
        )
        assert ASTChunker().chunk(source, "python") == [
            ChunkRecord("X = 1", 1, 1, None, None, None, None),
            ChunkRecord(
                "# Builds the box.\n# Never empty.\ndef build():\n    return 1",
                3,
                6,
                "function_definition",
                "build",
                None,
                None,
            ),
        ]

    def test_a_line_longer_than_the_budget_is_the_only_mid_line_cut(self) -> None:
        source = "VALUE = '" + "x" * 50 + "'\nOTHER = 1\n"
        records = ASTChunker(chunk_size=20).chunk(source, "python")
        long_line = source.split("\n")[0]
        assert [r.text for r in records if r.line_start == 1] == [
            long_line[0:20],
            long_line[20:40],
            long_line[40:60],
        ]
        assert records[-1] == ChunkRecord("OTHER = 1", 2, 2, None, None, None, None)

    def test_crlf_rows_exclude_the_carriage_return(self) -> None:
        source = "def a():\r\n    return 1\r\n"
        assert ASTChunker().chunk(source, "python") == [
            ChunkRecord(
                "def a():\r\n    return 1", 1, 2, "function_definition", "a", None, None
            )
        ]

    def test_text_between_an_opened_nodes_children_is_kept(self) -> None:
        """A string's content around its escape sequences is not in a child."""
        script = "\n".join(f"    print('step {index}\\n')" for index in range(30))
        source = f'SCRIPT = """\n{script}\n"""\n'
        records = ASTChunker(chunk_size=200).chunk(source, "python")
        _assert_exact_slices(source, records)
        covered = {
            line for r in records for line in range(r.line_start, r.line_end + 1)
        }
        assert set(range(1, 33)) <= covered

    def test_else_if_chains_stay_within_the_budget(self) -> None:
        branches = "".join(
            f"  }} else if (kind === {index}) {{\n"
            f"    handle(kind, {index}, 'branch number {index} of the dispatch');\n"
            for index in range(60)
        )
        source = f"function route(kind) {{\n  if (kind === -1) {{\n{branches}  }}\n}}\n"
        records = ASTChunker(chunk_size=400).chunk(source, "javascript")
        _assert_exact_slices(source, records)
        assert max(len(r.text) for r in records) <= 400
        assert {r.function_name for r in records} == {"route"}

    def test_symbol_only_content_is_not_mistaken_for_a_delimiter(self) -> None:
        rows = "".join(f'    "{chr(0x1F600 + index)}",\n' for index in range(40))
        source = f"EMOJI = [\n{rows}]\n"
        records = ASTChunker(chunk_size=100).chunk(source, "python")
        _assert_exact_slices(source, records)
        assert max(len(r.text) for r in records) <= 100
        assert len(records) > 1


def _chunks(source: str, grammar: str, module_path: str | None = None):
    records = ASTChunker().chunk(source, grammar, module_path)
    _assert_exact_slices(source, records)
    return [
        (
            r.line_start,
            r.line_end,
            r.module_path,
            r.class_name,
            r.function_name,
            r.node_type,
        )
        for r in records
    ]


class TestLanguageAttribution:
    """Each grammar yields module > class > function for its own constructs."""

    def test_python_nested_class_method(self) -> None:
        source = (
            "import os\n\nclass Outer:\n    class Inner:\n"
            "        def method(self):\n            return 1\n\n"
            "    def other(self):\n        return 2\n"
        )
        assert _chunks(source, "python", "pkg.mod") == [
            (1, 1, "pkg.mod", None, None, None),
            (3, 3, "pkg.mod", "Outer", None, "class_definition"),
            (4, 4, "pkg.mod", "Outer.Inner", None, "class_definition"),
            (5, 6, "pkg.mod", "Outer.Inner", "method", "function_definition"),
            (8, 9, "pkg.mod", "Outer", "other", "function_definition"),
        ]

    def test_python_decorated_class_method(self) -> None:
        source = (
            "@dataclass\nclass Config:\n    name: str = 'x'\n\n"
            "    @property\n    def label(self):\n        return self.name\n"
        )
        assert _chunks(source, "python") == [
            (1, 3, None, "Config", None, "class_definition"),
            (5, 7, None, "Config", "label", "function_definition"),
        ]

    def test_java_nested_class_and_package(self) -> None:
        source = (
            "package com.acme;\n\npublic class Outer {\n  private int a;\n\n"
            "  /** Runs. */\n  static class Inner {\n    void run() {\n"
            "      int x = 1;\n    }\n  }\n\n  Outer() { a = 1; }\n}\n"
        )
        assert _chunks(source, "java") == [
            (1, 1, "com.acme", None, None, None),
            (3, 4, "com.acme", "Outer", None, "class_declaration"),
            (6, 7, "com.acme", "Outer.Inner", None, "class_declaration"),
            (8, 10, "com.acme", "Outer.Inner", "run", "method_declaration"),
            (13, 13, "com.acme", "Outer", "Outer", "constructor_declaration"),
        ]

    def test_rust_mod_impl_method(self) -> None:
        source = (
            "mod geo {\n    pub struct P {\n        x: i32,\n    }\n\n"
            "    impl<T> Display for Wrap<T> {\n        fn fmt(&self) {\n"
            "            todo!()\n        }\n    }\n}\n"
        )
        assert _chunks(source, "rust", "shapes") == [
            (1, 1, "shapes.geo", None, None, "mod_item"),
            (2, 4, "shapes.geo", "P", None, "struct_item"),
            (6, 6, "shapes.geo", "Wrap", None, "impl_item"),
            (7, 9, "shapes.geo", "Wrap", "fmt", "function_item"),
        ]

    def test_go_method_receiver_and_package(self) -> None:
        source = (
            "package app\n\ntype Box struct {\n\tn int\n}\n\n// Get returns n.\n"
            "func (b *Box) Get() int {\n\treturn b.n\n}\n\nfunc Top() {}\n"
        )
        assert _chunks(source, "go") == [
            (1, 1, "app", None, None, None),
            (3, 5, "app", "Box", None, "type_spec"),
            (7, 10, "app", "Box", "Get", "method_declaration"),
            (12, 12, "app", None, "Top", "function_declaration"),
        ]

    def test_cpp_namespace_class_method_and_out_of_class_definition(self) -> None:
        source = (
            "namespace app::geom {\nclass Shape {\n public:\n"
            "  int area() const {\n    return 1;\n  }\n};\n}\n\n"
            "int Shape::perimeter() {\n  return 2;\n}\n"
        )
        assert _chunks(source, "cpp") == [
            (1, 1, "app.geom", None, None, "namespace_definition"),
            (2, 3, "app.geom", "Shape", None, "class_specifier"),
            (4, 6, "app.geom", "Shape", "area", "function_definition"),
            (10, 12, None, "Shape", "perimeter", "function_definition"),
        ]

    def test_typescript_namespace_class_method_and_exported_arrow(self) -> None:
        source = (
            "namespace NS.Inner {\n  export class K {\n    m(): void {\n"
            "      run();\n    }\n  }\n}\n\n"
            "export const handler = (a: number) => {\n  return a;\n};\n"
        )
        expected = [
            (1, 1, "NS.Inner", None, None, "internal_module"),
            (2, 2, "NS.Inner", "K", None, "class_declaration"),
            (3, 5, "NS.Inner", "K", "m", "method_definition"),
            (9, 11, None, None, "handler", "arrow_function"),
        ]
        assert _chunks(source, "typescript") == expected
        assert _chunks(source, "tsx") == expected

    def test_javascript_class_method_and_bound_function(self) -> None:
        source = (
            "class K {\n  m() {\n    return 1;\n  }\n}\n\n"
            "export function f() {\n  return 2;\n}\n"
        )
        assert _chunks(source, "javascript") == [
            (1, 1, None, "K", None, "class_declaration"),
            (2, 4, None, "K", "m", "method_definition"),
            (7, 9, None, None, "f", "function_declaration"),
        ]

    def test_ruby_module_class_methods(self) -> None:
        source = (
            "module Outer\n  class Inner < Base\n    def run\n      1\n    end\n\n"
            "    def self.build\n      new\n    end\n  end\nend\n"
        )
        assert _chunks(source, "ruby") == [
            (1, 1, "Outer", None, None, "module"),
            (2, 2, "Outer", "Inner", None, "class"),
            (3, 5, "Outer", "Inner", "run", "method"),
            (7, 9, "Outer", "Inner", "build", "singleton_method"),
        ]

    def test_kotlin_object_function_and_package(self) -> None:
        source = (
            "package com.acme.app\n\nobject Registry {\n"
            "  fun lookup(k: String): Int {\n    return 1\n  }\n}\n"
        )
        assert _chunks(source, "kotlin") == [
            (1, 1, "com.acme.app", None, None, None),
            (3, 3, "com.acme.app", "Registry", None, "object_declaration"),
            (4, 6, "com.acme.app", "Registry", "lookup", "function_declaration"),
        ]

    def test_csharp_file_scoped_namespace_class_method(self) -> None:
        source = (
            "namespace A.B;\n\npublic class C\n{\n    public void M()\n    {\n"
            "        var x = 1;\n    }\n}\n"
        )
        assert _chunks(source, "csharp") == [
            (1, 1, "A.B", None, None, None),
            (3, 4, "A.B", "C", None, "class_declaration"),
            (5, 8, "A.B", "C", "M", "method_declaration"),
        ]

    def test_c_typedef_struct_and_pointer_function(self) -> None:
        source = (
            "typedef struct {\n  int a;\n} Pt;\n\n"
            "static int *mk(void) {\n  return 0;\n}\n"
        )
        assert _chunks(source, "c") == [
            (1, 3, None, "Pt", None, "struct_specifier"),
            (5, 7, None, None, "mk", "function_definition"),
        ]

    def test_bash_function(self) -> None:
        source = "set -e\n\nbuild() {\n  echo hi\n}\n"
        assert _chunks(source, "bash") == [
            (1, 1, None, None, None, None),
            (3, 5, None, None, "build", "function_definition"),
        ]


class TestSourceModulePath:
    @pytest.mark.parametrize(
        ("rel_path", "grammar", "expected"),
        [
            (
                "src/cadrumo/domain/calculations/registry/formula_runtime.py",
                "python",
                "cadrumo.domain.calculations.registry.formula_runtime",
            ),
            ("pkg/sub/__init__.py", "python", "pkg.sub"),
            ("tools\\gen.py", "python", "tools.gen"),
            ("crates/geo/src/shapes/mod.rs", "rust", "geo.shapes"),
            ("crates/geo/src/shapes/circle.rs", "rust", "geo.shapes.circle"),
            ("crates/geo/src/lib.rs", "rust", "geo"),
            ("src/lib.rs", "rust", "crate"),
            ("tests/smoke.rs", "rust", "tests.smoke"),
            ("src/monitor/api/search.ts", "typescript", "monitor/api/search"),
            ("src/monitor/api/index.ts", "typescript", "monitor/api"),
            ("src/index.ts", "typescript", "index"),
            ("web/src/App.test.tsx", "tsx", "App.test"),
            ("lib/util.js", "javascript", "lib/util"),
            ("src/geo/shape.c", "c", "geo/shape"),
            ("include/geo/shape.hpp", "cpp", "geo/shape"),
            ("scripts/deploy.sh", "bash", "scripts/deploy"),
            ("lib/acme/widget.rb", "ruby", "acme/widget"),
            ("internal/server/routes.go", "go", "internal/server"),
            ("main.go", "go", None),
            ("src/main/java/com/acme/App.java", "java", "com.acme.App"),
        ],
    )
    def test_module_path_from_location(
        self, rel_path: str, grammar: str, expected: str | None
    ) -> None:
        assert source_module_path(rel_path, grammar) == expected

    def test_package_declaration_outranks_the_location(self) -> None:
        records = ASTChunker().chunk("package com.acme;\n", "java", "ignored")
        assert records[0].module_path == "com.acme"


def _module_paths(source: str, rel_path: str, grammar: str) -> set[str | None]:
    records = ASTChunker().chunk(source, grammar, source_module_path(rel_path, grammar))
    _assert_exact_slices(source, records)
    return {record.module_path for record in records}


class TestModulePathForEveryLanguage:
    """Every grammar yields a module: the path, combined with declarations."""

    @pytest.mark.parametrize(
        ("rel_path", "grammar", "source", "expected"),
        [
            (
                "src/monitor/api/search.ts",
                "typescript",
                "export async function executeSearch(q: string) {\n  return q;\n}\n",
                "monitor/api/search",
            ),
            (
                "src/ui/Panel.tsx",
                "tsx",
                "export function Panel() {\n  return <div />;\n}\n",
                "ui/Panel",
            ),
            (
                "lib/util.js",
                "javascript",
                "function pad(s) {\n  return s;\n}\n",
                "lib/util",
            ),
            (
                "src/geo/shape.c",
                "c",
                "int area(int w) {\n  return w * w;\n}\n",
                "geo/shape",
            ),
            (
                "scripts/deploy.sh",
                "bash",
                "deploy() {\n  echo up\n}\n",
                "scripts/deploy",
            ),
            (
                "crates/geo/src/lib.rs",
                "rust",
                "pub fn area() -> u32 {\n    1\n}\n",
                "geo",
            ),
        ],
    )
    def test_path_names_the_module_without_a_declaration(
        self, rel_path: str, grammar: str, source: str, expected: str
    ) -> None:
        assert _module_paths(source, rel_path, grammar) == {expected}

    def test_cpp_namespace_qualifies_the_path_module(self) -> None:
        source = "namespace geo {\nint area(int w) {\n  return w * w;\n}\n}\n"
        records = ASTChunker().chunk(
            source, "cpp", source_module_path("src/geo/shape.cpp", "cpp")
        )
        assert {r.module_path for r in records if r.function_name == "area"} == {
            "geo/shape.geo"
        }

    def test_typescript_namespace_qualifies_the_path_module(self) -> None:
        source = "namespace Api {\n  export function call() {\n    return 1;\n  }\n}\n"
        records = ASTChunker().chunk(
            source, "typescript", source_module_path("src/net/client.ts", "typescript")
        )
        assert {r.module_path for r in records if r.function_name == "call"} == {
            "net/client.Api"
        }

    def test_go_package_matching_its_directory_is_the_directory(self) -> None:
        source = "package server\n\nfunc Run() int {\n\treturn 1\n}\n"
        assert _module_paths(source, "internal/server/run.go", "go") == {
            "internal/server"
        }

    def test_go_package_differing_from_its_directory_qualifies_it(self) -> None:
        source = "package main\n\nfunc main() {\n}\n"
        assert _module_paths(source, "cmd/tool/main.go", "go") == {"cmd/tool.main"}

    def test_go_package_at_the_project_root_is_the_package(self) -> None:
        source = "package main\n\nfunc main() {\n}\n"
        assert _module_paths(source, "main.go", "go") == {"main"}

    def test_ruby_module_qualifies_the_path_module(self) -> None:
        source = "module Acme\n  def self.build\n    1\n  end\nend\n"
        records = ASTChunker().chunk(
            source, "ruby", source_module_path("lib/acme/widget.rb", "ruby")
        )
        assert {r.module_path for r in records if r.function_name == "build"} == {
            "acme/widget.Acme"
        }

    def test_csharp_block_namespace_names_the_module_alone(self) -> None:
        source = (
            "namespace Acme.Billing {\n"
            "  class Invoice {\n"
            "    int Total() { return 1; }\n"
            "  }\n"
            "}\n"
        )
        records = ASTChunker().chunk(
            source, "csharp", source_module_path("src/Billing/Invoice.cs", "csharp")
        )
        assert {r.module_path for r in records if r.function_name == "Total"} == {
            "Acme.Billing"
        }

    def test_java_default_package_falls_back_to_the_path(self) -> None:
        source = "class App {\n  void run() {}\n}\n"
        assert _module_paths(source, "src/main/java/tools/App.java", "java") == {
            "tools.App"
        }


def _statements(prefix: str, count: int) -> str:
    return "\n".join(
        f"    {prefix}_{row} = compute(snapshot, position={row}, label='{prefix}')"
        for row in range(count)
    )


#: Two blank-separated statement groups, together just over a 600-character
#: budget: a greedy fill cuts the second group and leaves a scrap of a tail.
BALANCED = (
    "def settle(snapshot):\n"
    + _statements("load", 5)
    + "\n\n"
    + _statements("apply", 5)
    + "\n    return snapshot\n"
)
_LOAD_LAST = 6
_APPLY_FIRST = 8


class TestContinuity:
    """A split definition cuts where its code pauses and says what it continues."""

    def test_split_falls_on_the_blank_line_between_statement_groups(self) -> None:
        # Mutation proof: summing ``-size * size`` instead of ``size * size``
        # in ``_Packer._partition`` rewards lopsided pieces; this assertion
        # then failed with spans [(1, 1), (2, 13)]. Restored, it passes.
        records = ASTChunker(chunk_size=600).chunk(BALANCED, "python")
        _assert_exact_slices(BALANCED, records)
        spans = [(r.line_start, r.line_end) for r in records]
        assert spans == [(1, _LOAD_LAST), (_APPLY_FIRST, 13)], spans

    def test_a_block_that_fits_the_budget_stays_whole(self) -> None:
        loop = "    for item in snapshot.items:\n" + "\n".join(
            f"        item.slot_{row} = resolve(item, slot={row}, strict=True)"
            for row in range(5)
        )
        source = (
            "def sweep(snapshot):\n"
            + _statements("prepare", 4)
            + "\n"
            + loop
            + "\n"
            + _statements("finish", 4)
            + "\n"
        )
        records = ASTChunker(chunk_size=600).chunk(source, "python")
        _assert_exact_slices(source, records)
        assert len(records) > 1
        loop_first, loop_last = 6, 11
        holders = [
            r for r in records if r.line_start <= loop_last and r.line_end >= loop_first
        ]
        assert len(holders) == 1, [(r.line_start, r.line_end) for r in holders]
        assert holders[0].line_start <= loop_first and holders[0].line_end >= loop_last

    def test_continuation_carries_the_multi_line_signature(self) -> None:
        # Mutation proof: attaching the signature only when ``last <
        # signature_rows[0]`` (pieces above the definition) instead of
        # whenever the piece omits the signature's first row left every
        # continuation's ``signature`` None; the loop's assertion then failed
        # on part 2. Restored, it passes.
        records = [
            r for r in _long_function_records() if r.function_name == "calculate"
        ]
        expected = _rows(LONG_FUNCTION, _CALCULATE_FIRST, _CALCULATE_FIRST + 4)
        assert records[0].signature is None
        assert len(records) > 2
        for record in records[1:]:
            assert record.signature == expected, record
            assert record.text == _rows(
                LONG_FUNCTION, record.line_start, record.line_end
            )

    def test_brace_signature_keeps_its_opening_row(self) -> None:
        body = "\n".join(
            f"  const value{row} = await fetchRecord(query, {{ page: {row} }});"
            for row in range(30)
        )
        source = (
            "export async function executeSearch(query: string): Promise<void> {\n"
            + body
            + "\n}\n"
        )
        records = ASTChunker(chunk_size=600).chunk(source, "typescript")
        _assert_exact_slices(source, records)
        assert len(records) > 1
        assert records[0].signature is None
        assert {r.signature for r in records[1:]} == {source.split("\n")[0]}

    def test_bound_arrow_signature_starts_at_its_name(self) -> None:
        body = "\n".join(
            f"  const value{row} = await fetchRecord(request, {{ page: {row} }});"
            for row in range(30)
        )
        source = (
            "export const handler = async (request: Request) => {\n" + body + "\n};\n"
        )
        records = ASTChunker(chunk_size=600).chunk(source, "typescript")
        assert {r.signature for r in records[1:]} == {source.split("\n")[0]}

    def test_parts_number_each_split_definition_and_link_neighbours(self) -> None:
        source = BALANCED + "\n\n" + BALANCED.replace("settle", "replay")
        records = ASTChunker(chunk_size=600).chunk(source, "python")
        for name in ("settle", "replay"):
            parts = [r for r in records if r.function_name == name]
            assert [r.part for r in parts] == list(range(1, len(parts) + 1))
            assert {r.part_count for r in parts} == {len(parts)}
            for left, right in itertools.pairwise(parts):
                assert left.next_part == f"{right.line_start}-{right.line_end}"
                assert right.previous_part == f"{left.line_start}-{left.line_end}"
            assert parts[0].previous_part is None and parts[-1].next_part is None

    def test_a_definition_in_one_chunk_has_no_parts_or_signature(self) -> None:
        records = ASTChunker().chunk("def tiny():\n    return 1\n", "python")
        assert [(r.part, r.part_count, r.signature) for r in records] == [
            (None, None, None)
        ]

    def test_pieces_of_an_oversized_decorator_carry_the_signature(self) -> None:
        cases = "\n".join(
            f"        ('case_{row}', compute(position={row}, label='decorated')),"
            for row in range(20)
        )
        source = (
            "@pytest.mark.parametrize(\n"
            "    ('name', 'value'),\n"
            "    [\n" + cases + "\n    ],\n)\n"
            "def test_values(name, value):\n"
            "    assert value\n"
        )
        records = ASTChunker(chunk_size=600).chunk(source, "python")
        _assert_exact_slices(source, records)
        def_line = source.split("\n").index("def test_values(name, value):") + 1
        before = [r for r in records if r.line_end < def_line]
        assert before, "the decorator no longer splits; nothing below is tested"
        assert {r.signature for r in before} == {"def test_values(name, value):"}
        holder = next(r for r in records if r.line_start <= def_line <= r.line_end)
        assert holder.signature is None

    def test_a_long_signature_is_never_cut_from_its_first_row(self) -> None:
        # Sized so that everything after the ``def`` row fits the 600 budget
        # exactly: the cheapest cut by size alone is inside the signature.
        # Mutation proof: dropping the in-signature penalty from
        # ``_Packer._partition`` split this as [(1, 1), (2, 18)] and the
        # assertion failed. Restored, it passes.
        source = (
            "def construct_admitted_project_slot_for_root(\n"
            "    self,\n"
            "    resolved,\n"
            "    *,\n"
            "    pin,\n"
            ") -> Slot:\n"
            '    """Construct and publish a slot."""\n'
            "    released = False\n"
            "    try:\n"
            + "\n".join(
                f"        slot_{row} = admit(resolved, pin=pin, position={row})"
                for row in range(6)
            )
            + "\n        tail = '"
            + "x" * 56
            + "'\n    finally:\n        released = True\n"
        )
        records = ASTChunker(chunk_size=600).chunk(source, "python")
        _assert_exact_slices(source, records)
        assert len(records) > 1
        assert records[0].line_end >= 6, [(r.line_start, r.line_end) for r in records]


def _padded(template: str) -> str:
    return "\n".join(template.format(row) for row in range(6))


def _labels(source: str, grammar: str) -> list[tuple[int, int, str | None, str | None]]:
    records = ASTChunker(chunk_size=500).chunk(source, grammar)
    _assert_exact_slices(source, records)
    return [(r.line_start, r.line_end, r.class_name, r.function_name) for r in records]


class TestNestedQualification:
    """Nested definitions carry their full qualified scope in every grammar."""

    def test_python_closure_inside_a_method(self) -> None:
        # Guard: replacing ``functions = (*functions, definition.name)`` in
        # ``_Scope.enter`` with ``functions = (definition.name,)`` labels the
        # closure ``cut_penalty`` alone, which this assertion rejects.
        source = (
            "class Packer:\n"
            "    def partition(self, units):\n"
            + _padded("        value_{} = prepare(units, stage='before the closure')")
            + "\n        def cut_penalty(index):\n"
            + _padded("            step_{} = weigh(index, stage='inside the closure')")
            + "\n            return index\n"
            "        return cut_penalty\n"
        )
        labels = _labels(source, "python")
        assert (9, 16, "Packer", "partition.cut_penalty") in labels, labels

    def test_python_class_inside_a_function_and_its_method(self) -> None:
        source = (
            "def build(config):\n"
            + _padded(
                "    value_{} = prepare(config, stage='building the local class')"
            )
            + "\n    class Local:\n"
            "        def run(self):\n"
            + _padded(
                "            step_{} = execute(self, config, stage='inside the method')"
            )
            + "\n    return Local\n"
        )
        labels = _labels(source, "python")
        assert (9, 15, "build.Local", "run") in labels, labels
        assert (8, 8, "build.Local", None) in labels, labels

    def test_typescript_inner_function_and_bound_arrow(self) -> None:
        source = (
            "export function outer(config: Config) {\n"
            + _padded(
                "  const value{} = prepare(config, "
                "'stage for the outer function body');"
            )
            + "\n  function inner(x: number) {\n"
            + _padded(
                "    const step{} = execute(x, 'inside the inner function body here');"
            )
            + "\n  }\n  const bound = (y: number) => {\n"
            + _padded(
                "    const more{} = execute(y, 'inside the bound arrow function body');"
            )
            + "\n  };\n  return inner;\n}\n"
        )
        labels = _labels(source, "typescript")
        assert (8, 15, None, "outer.inner") in labels, labels
        assert (16, 23, None, "outer.bound") in labels, labels

    def test_rust_fn_inside_fn(self) -> None:
        source = (
            "fn outer(config: &Config) -> u32 {\n"
            + _padded(
                '    let value_{} = prepare(config, "stage for the outer function");'
            )
            + "\n    fn inner(x: u32) -> u32 {\n"
            + _padded(
                '        let step_{} = execute(x, "inside the inner function body");'
            )
            + "\n        x\n    }\n    inner(1)\n}\n"
        )
        assert (8, 16, None, "outer.inner") in _labels(source, "rust")

    def test_go_func_literal_bound_to_a_name(self) -> None:
        source = (
            "package sample\n\nfunc Outer(config Config) int {\n"
            + _padded(
                '\tvalue{} := prepare(config, "stage for the outer function body")'
            )
            + "\n\thandler := func(x int) int {\n"
            + _padded('\t\tstep{} := execute(x, "inside the bound func literal body")')
            + "\n\t\treturn x\n\t}\n\treturn handler(1)\n}\n"
        )
        assert (10, 18, None, "Outer.handler") in _labels(source, "go")

    def test_kotlin_local_function(self) -> None:
        source = (
            "package sample\n\nfun outer(config: Config): Int {\n"
            + _padded(
                '    val value{} = prepare(config, "stage for the outer function body")'
            )
            + "\n    fun inner(x: Int): Int {\n"
            + _padded(
                '        val step{} = execute(x, "inside the local function body here")'
            )
            + "\n        return x\n    }\n    return inner(1)\n}\n"
        )
        assert (10, 18, None, "outer.inner") in _labels(source, "kotlin")

    def test_enclosing_parts_link_around_the_nested_chunk(self) -> None:
        source = (
            "def outer(config):\n"
            + _padded(
                "    value_{} = prepare(config, stage='before the nested function')"
            )
            + "\n    def inner(x):\n"
            + _padded(
                "        step_{} = execute(x, stage='inside the nested function')"
            )
            + "\n        return x\n"
            "    return inner(config)\n"
        )
        records = ASTChunker(chunk_size=500).chunk(source, "python")
        _assert_exact_slices(source, records)
        outer = [r for r in records if r.function_name == "outer"]
        assert [(r.line_start, r.line_end) for r in outer] == [(1, 7), (16, 16)]
        assert (outer[0].part, outer[0].part_count, outer[0].next_part) == (
            1,
            2,
            "16-16",
        )
        assert (outer[1].part, outer[1].previous_part) == (2, "1-7")
        assert outer[1].signature == "def outer(config):"
        [inner] = [r for r in records if r.function_name == "outer.inner"]
        assert (inner.part, inner.signature) == (None, None)
