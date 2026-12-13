import type { Meta, StoryObj } from "@storybook/react-vite";
import {
  normalizeSearchResultItem,
  type SearchExecutionResult,
} from "../api/search";
import { SearchResults } from "./SearchResults";

const SAMPLE_RESULT: SearchExecutionResult = {
  summary: "Found 5 results across 1 root.",
  durationSeconds: 1.42,
  searchedRoots: ["X:/code/workspaces/main/frontend"],
  warnings: [],
  results: [
    // v2 codebase chunk: full content slice + module_path + dotted nested class_name
    normalizeSearchResultItem(
      {
        id: "src/vaultspec_rag/_gpu_admission.py:3:44-54",
        path: "src/vaultspec_rag/_gpu_admission.py",
        title: "src/vaultspec_rag/_gpu_admission.py",
        score: 0.96,
        snippet:
          "def acquire_gpu_slot(timeout: float = 5.0) -> bool:\n    # Refuse instantly rather than reading a stale figure.\n    if not is_gpu_ready():\n        return False\n    return True",
        content:
          'def acquire_gpu_slot(timeout: float = 5.0) -> bool:\n    """Claim the single GPU admission slot within a bounded wait."""\n    # Refuse instantly rather than reading a stale figure.\n    if not is_gpu_ready():\n        return False\n    deadline = monotonic() + timeout\n    while monotonic() < deadline:\n        if _slot_lock.acquire(timeout=0.05):\n            return True\n    return False',
        source: "codebase",
        language: "python",
        line_start: 44,
        line_end: 54,
        node_type: "function_definition",
        module_path: "vaultspec_rag._gpu_admission",
        class_name: "GpuAdmission.SlotGuard",
        function_name: "acquire_gpu_slot",
        freshness: "current",
      },
      "X:/code/workspaces/main/frontend",
    ),
    // v2 vault result: short snippet preview + full markdown content + section
    normalizeSearchResultItem(
      {
        id: "adr/gpu-owner-example.md",
        path: "adr/gpu-owner-example.md",
        title: "GPU single owner decision",
        score: 0.89,
        snippet:
          "One process per machine owns the GPU, and every model load asks it first.",
        content:
          "# GPU Single Owner Decision\n\nOne process per machine owns the GPU, and every model load asks it first.\n\n## Constraints\n- Load torch through the single centralized loader.\n- Hold the GPU lock across forward calls only.\n- Never initialize CUDA inside spawn worker processes.",
        source: "vault",
        doc_type: "adr",
        feature: "gpu-owner",
        date: "2026-01-15",
        status: "accepted",
        section: "Constraints",
        freshness: "current",
      },
      "X:/code/workspaces/main/frontend",
    ),
    // Continuation of a split function: signature context, part and neighbours
    normalizeSearchResultItem(
      {
        id: "src/vaultspec_rag/indexer/_pipeline.py:2:61-66",
        path: "src/vaultspec_rag/indexer/_pipeline.py",
        title: "src/vaultspec_rag/indexer/_pipeline.py",
        score: 0.82,
        snippet: "    for batch in batches:\n        vectors = encode(batch)",
        content:
          "    for batch in batches:\n        vectors = encode(batch)\n        if not vectors:\n            continue\n        store.upsert(batch, vectors)\n        progress.advance(len(batch))\n",
        source: "codebase",
        language: "python",
        line_start: 61,
        line_end: 66,
        node_type: "function_definition",
        module_path: "vaultspec_rag.indexer._pipeline",
        class_name: "IndexPipeline",
        function_name: "run",
        signature:
          "def run(\n    self, batches: Iterable[list[CodeChunk]], progress: Progress\n) -> IndexResult:",
        part: 2,
        part_count: 3,
        previous_part: "32-60",
        next_part: "67-94",
        freshness: "current",
      },
      "X:/code/workspaces/main/frontend",
    ),
    // Module-level chunk: a module path with no class or function around it
    normalizeSearchResultItem(
      {
        id: "src/vaultspec_rag/_limits.py:1:1-6",
        path: "src/vaultspec_rag/_limits.py",
        title: "src/vaultspec_rag/_limits.py",
        score: 0.78,
        snippet: '"""Bounds shared by the indexing lanes."""',
        content:
          '"""Bounds shared by the indexing lanes."""\n\nfrom __future__ import annotations\n\nMAX_BATCH = 64\nMAX_QUEUE_DEPTH = 8',
        source: "codebase",
        language: "python",
        line_start: 1,
        line_end: 6,
        node_type: "module",
        module_path: "vaultspec_rag._limits",
        freshness: "current",
      },
      "X:/code/workspaces/main/frontend",
    ),
    // v1 legacy result: snippet only, no content, no module_path
    normalizeSearchResultItem(
      {
        id: "src/legacy/worker.py:1:10-16",
        path: "src/legacy/worker.py",
        title: "src/legacy/worker.py",
        score: 0.74,
        snippet: "def run_worker(queue):\n    return queue.get()",
        source: "codebase",
        language: "python",
        line_start: 10,
        line_end: 16,
        function_name: "run_worker",
      },
      "X:/code/workspaces/main/frontend",
    ),
  ],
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
