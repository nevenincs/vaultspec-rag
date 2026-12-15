import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { MagnifyingGlass, Pulse } from "@phosphor-icons/react";
import { toast } from "sonner";
import { pathBasename, type RepositoryRecord } from "../api/repositories";
import type {
  ServiceStatusSnapshot,
  StorageSummarySnapshot,
} from "../api/status";
import { AddWorkspaceRow } from "../components/AddWorkspaceRow";
import { AppShell } from "../components/AppShell";
import { HeaderStatusBar } from "../components/HeaderStatusBar";
import { QUEUE_ICONS } from "../components/iconography";
import type { NavSection } from "../components/navigation";
import { SAMPLE_REPOSITORIES } from "../components/RepositoryFilterMenu.stories";
import { RepositoryStatusList } from "../components/RepositoryStatusList";
import { ServiceOverviewCard } from "../components/ServiceOverviewCard";

const SECTIONS: NavSection[] = [
  {
    id: "primary",
    label: "Navigation",
    items: [
      { id: "search", label: "Search", icon: MagnifyingGlass },
      { id: "status", label: "Status", icon: Pulse },
      { id: "queue", label: "Queue", icon: QUEUE_ICONS.nav },
    ],
  },
];

const SAMPLE_STATUS: ServiceStatusSnapshot = {
  runState: "running",
  serving: true,
  errorCount: 0,
  indexing24h: 18,
  searches24h: 64,
  searches24hHasMore: false,
  updatedAt: 1797157220000,
  schemaVersion: 2,
  nonconformingRoots: [],
  quarantinedPrefixes: [],
  expectedEmbeddingModel: "Qwen/Qwen3-Embedding-0.6B",
};

const SAMPLE_STORAGE: StorageSummarySnapshot = {
  available: true,
  liveAvailable: true,
  totalBytes: 4_812_450_000,
  byPrefix: {
    vaultspec_rag_main: 2_310_000_000,
    vaultspec_rag_frontend: 1_180_000_000,
    vaultspec_rag_indexing_fix: 412_450_000,
    vaultspec_core_main: 910_000_000,
  },
  byRoot: {},
  byPrefixDetail: {
    vaultspec_rag_main: {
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
    vaultspec_rag_frontend: {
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
    vaultspec_rag_indexing_fix: {
      prefix: "vaultspec_rag_indexing_fix",
      root: "X:/code/workspaces/main/indexing-fix",
      status: "live",
      collections: ["vaultspec_rag_indexing_fix_codebase_docs"],
      points: 0,
      vaultPoints: 0,
      codePoints: 0,
      documentPoints: 0,
      pointsVerified: true,
      footprintBytes: 412_450_000,
      models: {
        vaultspec_rag_indexing_fix_codebase_docs: "Qwen/Qwen3-Embedding-0.6B",
      },
    },
    vaultspec_core_main: {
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
  },
  byRootDetail: {},
};

function StatusPagePreview() {
  const [status, setStatus] = useState<ServiceStatusSnapshot>(SAMPLE_STATUS);
  const [repos, setRepos] = useState<RepositoryRecord[]>(() => [
    ...SAMPLE_REPOSITORIES,
  ]);
  const [addError, setAddError] = useState<string | null>(null);

  return (
    <AppShell
      title="Vaultspec RAG"
      sections={SECTIONS}
      activeSectionId="status"
      onSelectSection={() => {}}
      headerAccessory={<HeaderStatusBar status={status} />}
    >
      <div className="status-page">
        <div className="status-page-inner">
          <ServiceOverviewCard
            status={status}
            totalStorageBytes={SAMPLE_STORAGE.totalBytes}
            activeProjectCount={repos.filter((r) => r.enrolled).length}
            onServiceAction={(action) => {
              if (action === "pause") {
                setStatus((prev) => ({
                  ...prev,
                  runState: "paused",
                  serving: false,
                }));
              } else if (action === "resume" || action === "start") {
                setStatus((prev) => ({
                  ...prev,
                  runState: "running",
                  serving: true,
                }));
              }
            }}
            onRefresh={() => {}}
          />

          <AddWorkspaceRow
            existingRoots={repos.filter((r) => r.enrolled).map((r) => r.root)}
            error={addError}
            onClearError={() => setAddError(null)}
            onAdd={async (path) => {
              setRepos((prev) => [
                ...prev,
                {
                  root: path,
                  prefix: `custom_${prev.length}`,
                  enrolled: true,
                  status: "live",
                  repository_root: path,
                  git_common_dir: `${path}/.git`,
                  is_worktree: false,
                  watching: true,
                  resident: null,
                  last_indexed: new Date().toISOString(),
                  declared_collections: ["code", "vault"],
                },
              ]);
              return true;
            }}
          />

          <RepositoryStatusList
            repositories={repos}
            storage={SAMPLE_STORAGE}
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
            onUpdate={() => {}}
            onRebuild={() => {}}
            onRemove={(record) => {
              setRepos((prev) =>
                prev.filter((item) => item.root !== record.root),
              );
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
        </div>
      </div>
    </AppShell>
  );
}

const meta: Meta<typeof StatusPagePreview> = {
  title: "Pages/StatusPage",
  component: StatusPagePreview,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Desktop: Story = {};

export const Mobile: Story = {
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
