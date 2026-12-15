import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import type { DirectoryBrowseResult } from "../api/repositories";
import { AddWorkspaceRow } from "./AddWorkspaceRow";

const MOCK_TREE: Record<string, DirectoryBrowseResult> = {
  "X:\\code": {
    current_path: "X:\\code",
    parent_path: "X:\\",
    drives: ["C:\\", "X:\\"],
    shortcuts: ["X:\\code\\workspaces", "X:\\code"],
    current_has_vault: false,
    current_has_git: false,
    current_is_worktree: false,
    entries: [
      {
        name: "workspaces",
        path: "X:\\code\\workspaces",
        has_vault: false,
        has_git: false,
        is_worktree: false,
      },
    ],
  },
  "X:\\code\\workspaces": {
    current_path: "X:\\code\\workspaces",
    parent_path: "X:\\code",
    drives: ["C:\\", "X:\\"],
    shortcuts: ["X:\\code\\workspaces", "X:\\code"],
    current_has_vault: false,
    current_has_git: false,
    current_is_worktree: false,
    entries: [
      {
        name: "main",
        path: "X:\\code\\workspaces\\main",
        has_vault: false,
        has_git: false,
        is_worktree: false,
      },
      {
        name: "docs-site",
        path: "X:\\code\\workspaces\\docs-site",
        has_vault: false,
        has_git: true,
        is_worktree: false,
      },
    ],
  },
  "X:\\code\\workspaces\\main": {
    current_path: "X:\\code\\workspaces\\main",
    parent_path: "X:\\code\\workspaces",
    drives: ["C:\\", "X:\\"],
    shortcuts: ["X:\\code\\workspaces", "X:\\code"],
    current_has_vault: false,
    current_has_git: false,
    current_is_worktree: false,
    entries: [
      {
        name: "frontend",
        path: "X:\\code\\workspaces\\main\\frontend",
        has_vault: true,
        has_git: true,
        is_worktree: true,
      },
      {
        name: "new-feature",
        path: "X:\\code\\workspaces\\main\\new-feature",
        has_vault: true,
        has_git: true,
        is_worktree: true,
      },
      {
        name: "scratch-folder",
        path: "X:\\code\\workspaces\\main\\scratch-folder",
        has_vault: false,
        has_git: false,
        is_worktree: false,
      },
    ],
  },
  "X:\\code\\workspaces\\main\\new-feature": {
    current_path: "X:\\code\\workspaces\\main\\new-feature",
    parent_path: "X:\\code\\workspaces\\main",
    drives: ["C:\\", "X:\\"],
    shortcuts: ["X:\\code\\workspaces", "X:\\code"],
    current_has_vault: true,
    current_has_git: true,
    current_is_worktree: true,
    entries: [],
  },
};

function InteractiveAddWorkspace({
  initialError = null,
}: {
  initialError?: string | null;
}) {
  const [error, setError] = useState<string | null>(initialError);
  const [added, setAdded] = useState<string[]>([
    "X:\\code\\workspaces\\main\\frontend",
  ]);

  return (
    <AddWorkspaceRow
      existingRoots={added}
      error={error}
      onClearError={() => setError(null)}
      onBrowse={async (path) => {
        const key =
          path?.replace(/[\\/]+$/, "") || "X:\\code\\workspaces\\main";
        const found = Object.entries(MOCK_TREE).find(
          ([entryPath]) =>
            entryPath.replace(/[\\/]+$/, "").toLowerCase() ===
            key.toLowerCase(),
        );
        if (!found) {
          throw new Error(`Folder does not exist: ${path}`);
        }
        return found[1];
      }}
      onAdd={async (path) => {
        if (path.includes("scratch")) {
          setError(
            "This folder is not set up for Vaultspec (no .vault folder found). Choose a Vaultspec project or worktree.",
          );
          return false;
        }
        setAdded((prev) => [...prev, path]);
        setError(null);
        return true;
      }}
    />
  );
}

const meta: Meta<typeof InteractiveAddWorkspace> = {
  title: "Status/AddWorkspaceRow",
  component: InteractiveAddWorkspace,
  parameters: {
    layout: "padded",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};

export const ValidationError: Story = {
  args: {
    initialError:
      "This folder is not set up for Vaultspec (no .vault folder found). Choose a Vaultspec project or worktree.",
  },
};

export const Mobile: Story = {
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
