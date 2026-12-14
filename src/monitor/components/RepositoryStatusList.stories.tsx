import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { toast } from "sonner";
import { pathBasename, type RepositoryRecord } from "../api/repositories";
import type {
  ServiceStatusSnapshot,
  StorageNamespaceSummary,
  StorageSummarySnapshot,
} from "../api/status";
import { SAMPLE_REPOSITORIES } from "./RepositoryFilterMenu.stories";
import { RepositoryStatusList } from "./RepositoryStatusList";

const SAMPLE_SERVICE_STATUS: ServiceStatusSnapshot = {
  runState: "running",
  serving: true,
  errorCount: 1,
  indexing24h: 18,
  searches24h: 64,
  searches24hHasMore: false,
  updatedAt: 1797157220000,
  schemaVersion: 2,
  nonconformingRoots: [],
  quarantinedPrefixes: [],
  expectedEmbeddingModel: "Qwen/Qwen3-Embedding-0.6B",
};

const NAMESPACES: StorageNamespaceSummary[] = [
  {
    prefix: "vaultspec_rag_main",
    root: "X:/code/vaultspec-rag",
    status: "live",
    collections: [
      "vaultspec_rag_main_codebase_docs",
      "vaultspec_rag_main_vault_docs",
    ],
    points: 42810,
    vaultPoints: 4920,
    codePoints: 37890,
    documentPoints: 0,
    pointsVerified: true,
    footprintBytes: 2_310_000_000,
    models: {
      vaultspec_rag_main_codebase_docs: "Qwen/Qwen3-Embedding-0.6B",
      vaultspec_rag_main_vault_docs: "Qwen/Qwen3-Embedding-0.6B",
    },
  },
  {
    prefix: "vaultspec_rag_frontend",
    root: "X:/code/workspaces/main/frontend",
    status: "live",
    collections: [
      "vaultspec_rag_frontend_codebase_docs",
      "vaultspec_rag_frontend_vault_docs",
    ],
    points: 30116,
    vaultPoints: 4855,
    codePoints: 25261,
    documentPoints: 0,
    pointsVerified: true,
    footprintBytes: 1_180_000_000,
    models: {
      vaultspec_rag_frontend_codebase_docs: "Qwen/Qwen3-Embedding-0.6B",
      vaultspec_rag_frontend_vault_docs: "Qwen/Qwen3-Embedding-0.6B",
    },
  },
  {
    prefix: "vaultspec_rag_indexing_fix",
    root: "X:/code/workspaces/main/indexing-fix",
    status: "live",
    collections: ["vaultspec_rag_indexing_fix_codebase_docs"],
    points: 0,
    vaultPoints: 0,
    codePoints: 0,
    documentPoints: 0,
    pointsVerified: true,
    footprintBytes: 327_000_000,
    models: {
      vaultspec_rag_indexing_fix_codebase_docs: "Qwen/Qwen3-Embedding-0.6B",
    },
  },
  {
    prefix: "vaultspec_rag_removed",
    root: "X:/code/workspaces/main/removed-branch",
    status: "orphaned",
    collections: [
      "vaultspec_rag_removed_codebase_docs",
      "vaultspec_rag_removed_vault_docs",
    ],
    points: 18420,
    vaultPoints: 2100,
    codePoints: 16320,
    documentPoints: 0,
    pointsVerified: true,
    footprintBytes: 890_000_000,
    models: {
      vaultspec_rag_removed_codebase_docs: "Qwen/Qwen3-Embedding-0.6B",
      vaultspec_rag_removed_vault_docs: "Qwen/Qwen3-Embedding-0.6B",
    },
  },
  {
    prefix: "vaultspec_rag_legacy",
    root: "X:/code/workspaces/main/legacy-v1",
    status: "live",
    collections: [
      "vaultspec_rag_legacy_codebase_docs",
      "vaultspec_rag_legacy_vault_docs",
    ],
    points: 14200,
    vaultPoints: 1800,
    codePoints: 12400,
    documentPoints: 0,
    pointsVerified: true,
    footprintBytes: 740_000_000,
    models: {},
  },
  {
    prefix: "vaultspec_core_main",
    root: "X:/code/vaultspec-core",
    status: "live",
    collections: [
      "vaultspec_core_main_codebase_docs",
      "vaultspec_core_main_vault_docs",
    ],
    points: 12503,
    vaultPoints: 2980,
    codePoints: 9523,
    documentPoints: 0,
    pointsVerified: true,
    footprintBytes: 910_000_000,
    models: {
      vaultspec_core_main_codebase_docs: "Qwen/Qwen3-Embedding-0.6B",
      vaultspec_core_main_vault_docs: "Qwen/Qwen3-Embedding-0.6B",
    },
  },
];

const SAMPLE_STORAGE: StorageSummarySnapshot = {
  available: true,
  liveAvailable: true,
  totalBytes: NAMESPACES.reduce((sum, ns) => sum + ns.footprintBytes, 0),
  byPrefix: Object.fromEntries(
    NAMESPACES.map((ns) => [ns.prefix, ns.footprintBytes]),
  ),
  byRoot: {},
  namespaces: NAMESPACES,
  byPrefixDetail: Object.fromEntries(NAMESPACES.map((ns) => [ns.prefix, ns])),
  byRootDetail: {},
};

const EXTENDED_REPOSITORIES: ReadonlyArray<RepositoryRecord> = [
  ...SAMPLE_REPOSITORIES,
  {
    root: "X:/code/workspaces/main/removed-branch",
    prefix: "vaultspec_rag_removed",
    enrolled: true,
    status: "orphaned",
    files_missing: true,
    repository_root: "X:/code/vaultspec-rag",
    git_common_dir: "X:/code/vaultspec-rag/.git",
    is_worktree: true,
    watching: false,
    resident: null,
    last_indexed: "2026-12-01T14:20:00Z",
    declared_collections: ["code", "vault"],
  },
  {
    root: "X:/code/workspaces/main/legacy-v1",
    prefix: "vaultspec_rag_legacy",
    enrolled: true,
    status: "live",
    storage_schema_version: 1,
    repository_root: "X:/code/vaultspec-rag",
    git_common_dir: "X:/code/vaultspec-rag/.git",
    is_worktree: true,
    watching: false,
    resident: null,
    last_indexed: "2026-10-12T09:00:00Z",
    declared_collections: ["code", "vault"],
  },
];

function InteractiveRepoStatusList({
  defaultCollapsedGroupIds = [],
}: {
  defaultCollapsedGroupIds?: string[];
}) {
  const [repos, setRepos] = useState<RepositoryRecord[]>(() => [
    ...EXTENDED_REPOSITORIES,
  ]);
  const [activeJobs, setActiveJobs] = useState<Set<string>>(() => new Set());

  return (
    <RepositoryStatusList
      repositories={repos}
      storage={SAMPLE_STORAGE}
      serviceStatus={SAMPLE_SERVICE_STATUS}
      activeJobRoots={activeJobs}
      defaultCollapsedGroupIds={defaultCollapsedGroupIds}
      onAddDetected={(record) => {
        const name = pathBasename(record.root);
        setRepos((prev) =>
          prev.map((item) =>
            item.root === record.root
              ? {
                  ...item,
                  enrolled: true,
                  watching: true,
                  last_indexed: new Date().toISOString(),
                }
              : item,
          ),
        );
        toast.success(`Added ${name}`, {
          description: "Included in search with live updates on.",
        });
      }}
      onUpdate={(record) => {
        setActiveJobs((prev) => new Set(prev).add(record.root.toLowerCase()));
      }}
      onRebuild={(record) => {
        setActiveJobs((prev) => new Set(prev).add(record.root.toLowerCase()));
      }}
      onRemove={(record) => {
        setRepos((prev) => prev.filter((item) => item.root !== record.root));
      }}
      onToggleLiveUpdates={(record, enabled) => {
        setRepos((prev) =>
          prev.map((item) =>
            item.root === record.root
              ? { ...item, enrolled: true, watching: enabled }
              : item,
          ),
        );
      }}
    />
  );
}

const meta: Meta<typeof InteractiveRepoStatusList> = {
  title: "Status/RepositoryStatusList",
  component: InteractiveRepoStatusList,
  parameters: {
    layout: "padded",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};

export const CollapsedProjects: Story = {
  args: {
    defaultCollapsedGroupIds: [
      "x:/code/vaultspec-rag",
      "x:/code/vaultspec-core",
    ],
  },
};

export const Mobile: Story = {
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
