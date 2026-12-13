import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import type { RepositoryRecord } from "../api/repositories";
import {
  ALL_REPOSITORIES_VALUE,
  RepositoryFilterMenu,
} from "./RepositoryFilterMenu";

export const SAMPLE_REPOSITORIES: ReadonlyArray<RepositoryRecord> = [
  {
    root: "X:/code/vaultspec-rag",
    prefix: "vaultspec_rag_main",
    enrolled: true,
    status: "active",
    repository_root: "X:/code/vaultspec-rag",
    git_common_dir: "X:/code/vaultspec-rag/.git",
    is_worktree: false,
    watching: true,
    resident: { ref_count: 1, idle_seconds: 12 },
    last_indexed: "2026-12-13T08:15:00Z",
    declared_collections: ["code", "vault"],
  },
  {
    root: "X:/code/workspaces/main/frontend",
    prefix: "vaultspec_rag_frontend",
    enrolled: true,
    status: "active",
    repository_root: "X:/code/vaultspec-rag",
    git_common_dir: "X:/code/vaultspec-rag/.git",
    is_worktree: true,
    watching: true,
    resident: { ref_count: 1, idle_seconds: 3 },
    last_indexed: "2026-12-13T08:40:00Z",
    declared_collections: ["code", "vault"],
  },
  {
    root: "X:/code/workspaces/main/indexing-fix",
    prefix: "vaultspec_rag_indexing_fix",
    enrolled: true,
    status: "active",
    repository_root: "X:/code/vaultspec-rag",
    git_common_dir: "X:/code/vaultspec-rag/.git",
    is_worktree: true,
    watching: false,
    resident: null,
    last_indexed: "2026-12-12T19:00:00Z",
    declared_collections: ["code"],
  },
  {
    root: "X:/code/vaultspec-core",
    prefix: "vaultspec_core_main",
    enrolled: true,
    status: "active",
    repository_root: "X:/code/vaultspec-core",
    git_common_dir: "X:/code/vaultspec-core/.git",
    is_worktree: false,
    watching: true,
    resident: null,
    last_indexed: "2026-12-13T07:30:00Z",
    declared_collections: ["code", "vault"],
  },
  {
    root: "X:/code/workspaces/core/schema-v3",
    prefix: "vaultspec_core_schema_v3",
    enrolled: false,
    status: "active",
    repository_root: "X:/code/vaultspec-core",
    git_common_dir: "X:/code/vaultspec-core/.git",
    is_worktree: true,
    watching: false,
    resident: null,
    last_indexed: null,
    declared_collections: [],
  },
];

function InteractiveRepoMenu({
  loading = false,
  error = null,
}: {
  loading?: boolean;
  error?: string | null;
}) {
  const [value, setValue] = useState(ALL_REPOSITORIES_VALUE);
  return (
    <RepositoryFilterMenu
      value={value}
      repositories={loading || error ? [] : SAMPLE_REPOSITORIES}
      loading={loading}
      error={error}
      onRetry={() => {}}
      onChange={setValue}
    />
  );
}

const meta: Meta<typeof InteractiveRepoMenu> = {
  title: "Search/RepositoryFilterMenu",
  component: InteractiveRepoMenu,
  excludeStories: ["SAMPLE_REPOSITORIES"],
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const ProjectsAndWorktrees: Story = {};

export const Loading: Story = {
  args: {
    loading: true,
  },
};

export const ServiceUnavailable: Story = {
  args: {
    error:
      "No local service is recorded. Start vaultspec-rag to see live work.",
  },
};

export const Mobile: Story = {
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
