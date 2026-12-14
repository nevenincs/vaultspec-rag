import type { Meta, StoryObj } from "@storybook/react-vite";
import type { SearchExecutionResult, SearchHit } from "../api/search";
import { SearchResults } from "./SearchResults";

const PROJECT_ROOT = "X:/code/workspaces/main/frontend";

/** A codebase chunk shows its opening text as the excerpt. */
function chunkText(indexed: string): SearchHit["text"] {
  return {
    preview_excerpt: indexed.slice(0, 200),
    indexed_chunk_text: indexed,
  };
}

const SPLIT_NESTED_FUNCTION: SearchHit = {
  id: "src/vaultspec_rag/indexer/_ast_chunker.py:2:61-66",
  source: "codebase",
  title: "src/vaultspec_rag/indexer/_ast_chunker.py",
  score: 0.96,
  file_on_disk: "matches_index",
  location: {
    path: "src/vaultspec_rag/indexer/_ast_chunker.py",
    line_start: 61,
    line_end: 66,
    language: "python",
  },
  text: chunkText(
    "        for boundary in boundaries:\n            if boundary.depth == 0:\n                continue\n            penalty += boundary.depth * weight\n            weight *= decay\n        return penalty",
  ),
  enclosing_symbol: {
    kind: "nested_function",
    qualified_name:
      "vaultspec_rag.indexer._ast_chunker._Packer._partition.cut_penalty",
    module: "vaultspec_rag.indexer._ast_chunker",
    class_path: "_Packer",
    function_path: "_partition.cut_penalty",
    syntax_node_type: "function_definition",
  },
  split_definition: {
    part: 2,
    part_count: 3,
    definition_signature:
      "def cut_penalty(\n    boundaries: Sequence[Boundary], decay: float\n) -> float:",
    previous_part_lines: { line_start: 48, line_end: 60 },
    next_part_lines: { line_start: 67, line_end: 82 },
  },
  project_root: PROJECT_ROOT,
};

const MODULE_CHUNK: SearchHit = {
  id: "src/vaultspec_rag/_limits.py:1:1-6",
  source: "codebase",
  title: "src/vaultspec_rag/_limits.py",
  score: 0.82,
  file_on_disk: "changed_since_index",
  file_on_disk_reason: "content_changed",
  location: {
    path: "src/vaultspec_rag/_limits.py",
    line_start: 1,
    line_end: 6,
    language: "python",
  },
  text: chunkText(
    '"""Bounds shared by the indexing lanes."""\n\nfrom __future__ import annotations\n\nMAX_BATCH = 64\nMAX_QUEUE_DEPTH = 8',
  ),
  enclosing_symbol: {
    kind: "module",
    qualified_name: "vaultspec_rag._limits",
    module: "vaultspec_rag._limits",
  },
  project_root: PROJECT_ROOT,
};

const VAULT_RESULT: SearchHit = {
  id: "adr/gpu-owner-example",
  source: "vault",
  title: "GPU single owner decision",
  score: 0.78,
  file_on_disk: "matches_index",
  location: {
    path: "adr/gpu-owner-example.md",
    line_start: 7,
    line_end: 7,
    section: "Constraints",
  },
  text: {
    preview_excerpt:
      "One process per machine owns the GPU, and every model load asks it first.",
    indexed_chunk_text:
      "# GPU Single Owner Decision\n\n## Constraints\n\nOne process per machine owns the GPU, and every model load asks it first.\n\n- Load torch through the single centralized loader.\n- Hold the GPU lock across forward calls only.",
  },
  vault_record: {
    doc_type: "adr",
    feature: "gpu-owner",
    date: "2026-01-15",
    status: "accepted",
    related: ["gpu-owner-research-example"],
  },
  project_root: PROJECT_ROOT,
};

const DOCUMENT_RESULT: SearchHit = {
  id: "8f14e45f-ceea-4e7a-9c1b-2d5b6a7c8d90",
  source: "document",
  title: "Operations handbook",
  score: 0.74,
  file_on_disk: "not_checked",
  file_on_disk_reason: "file_too_large",
  location: {
    path: "docs/reference/operations-handbook.pdf",
    anchor: "docs/reference/operations-handbook.pdf#page=12",
    native_locator: { kind: "page", value: 12 },
  },
  text: chunkText(
    "Restart the indexing service only after the queue has drained. A drained queue shows no pending work on the status page.",
  ),
  extraction: {
    extractor_id: "pdf-text",
    extractor_version: "1.2.0",
    document_metadata: { author: "Operations team" },
    unit_metadata: { page_label: "12" },
  },
  project_root: PROJECT_ROOT,
};

const SAMPLE_RESULT: SearchExecutionResult = {
  summary: "Found 4 results across 1 root.",
  durationSeconds: 1.42,
  searchedRoots: [PROJECT_ROOT],
  warnings: [],
  results: [SPLIT_NESTED_FUNCTION, MODULE_CHUNK, VAULT_RESULT, DOCUMENT_RESULT],
};

const meta: Meta<typeof SearchResults> = {
  title: "Search/SearchResults",
  component: SearchResults,
  parameters: {
    layout: "padded",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const WithResults: Story = {
  args: {
    loading: false,
    result: SAMPLE_RESULT,
    showProjectBadge: true,
  },
};

export const Mobile: Story = {
  args: {
    loading: false,
    result: SAMPLE_RESULT,
    showProjectBadge: true,
  },
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};

export const Loading: Story = {
  args: {
    loading: true,
    result: null,
  },
};
