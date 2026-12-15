import type { Meta, StoryObj } from "@storybook/react-vite";
import {
  DATA_STATE_ICONS,
  DOC_TYPE_ICONS,
  OPERATOR_ICONS,
  SCOPE_ICONS,
  SOURCE_ICONS,
  STATUS_ICONS,
  WORKSPACE_ICONS,
  type MonitorIcon,
} from "./iconography";
import { Text } from "./Text";

interface IconGroup {
  title: string;
  entries: Array<{ key: string; label: string; icon: MonitorIcon }>;
}

const GROUPS: ReadonlyArray<IconGroup> = [
  {
    title: "Document & Source Types",
    entries: [
      { key: "combined", label: "All types", icon: SOURCE_ICONS.combined },
      { key: "code", label: "Codebase", icon: SOURCE_ICONS.code },
      { key: "vault", label: "Vault", icon: SOURCE_ICONS.vault },
      { key: "document", label: "Documents", icon: SOURCE_ICONS.document },
    ],
  },
  {
    title: "Vault Record Types",
    entries: [
      { key: "adr", label: "ADR", icon: DOC_TYPE_ICONS.adr },
      { key: "plan", label: "Plan", icon: DOC_TYPE_ICONS.plan },
      { key: "research", label: "Research", icon: DOC_TYPE_ICONS.research },
      { key: "reference", label: "Reference", icon: DOC_TYPE_ICONS.reference },
      { key: "audit", label: "Audit", icon: DOC_TYPE_ICONS.audit },
      { key: "exec", label: "Execution ledger", icon: DOC_TYPE_ICONS.exec },
    ],
  },
  {
    title: "Inclusion, Exclusion & Query Operators",
    entries: [
      { key: "only:", label: "Only domains", icon: OPERATOR_ICONS.only },
      {
        key: "include:",
        label: "Include domains",
        icon: OPERATOR_ICONS.include,
      },
      {
        key: "exclude:",
        label: "Exclude domains",
        icon: OPERATOR_ICONS.exclude,
      },
      { key: "field:", label: "Field filter", icon: OPERATOR_ICONS.filter },
      { key: "meta.*=", label: "Metadata / tag", icon: OPERATOR_ICONS.meta },
    ],
  },
  {
    title: "Code & Document Scopes",
    entries: [
      {
        key: "module_path",
        label: "Module / package",
        icon: SCOPE_ICONS.module,
      },
      { key: "class_name", label: "Class / struct", icon: SCOPE_ICONS.class },
      {
        key: "function_name",
        label: "Function / method",
        icon: SCOPE_ICONS.function,
      },
      { key: "section", label: "Heading / section", icon: SCOPE_ICONS.section },
    ],
  },
  {
    title: "Workspace & Repositories",
    entries: [
      {
        key: "allRepositories",
        label: "All repositories",
        icon: WORKSPACE_ICONS.allRepositories,
      },
      { key: "project", label: "Project root", icon: WORKSPACE_ICONS.project },
      {
        key: "worktree",
        label: "Git worktree",
        icon: WORKSPACE_ICONS.worktree,
      },
      { key: "watching", label: "Watching", icon: WORKSPACE_ICONS.watching },
    ],
  },
  {
    title: "Data & Collection States",
    entries: [
      { key: "ready", label: "Ready", icon: DATA_STATE_ICONS.ready },
      { key: "updating", label: "Updating", icon: DATA_STATE_ICONS.updating },
      { key: "notAdded", label: "Not added", icon: DATA_STATE_ICONS.notAdded },
      {
        key: "missingFiles",
        label: "No files on disk",
        icon: DATA_STATE_ICONS.missingFiles,
      },
      {
        key: "emptyCollection",
        label: "Empty collection",
        icon: DATA_STATE_ICONS.emptyCollection,
      },
      {
        key: "unsupportedFormat",
        label: "Old format",
        icon: DATA_STATE_ICONS.unsupportedFormat,
      },
    ],
  },
  {
    title: "Status & Actions",
    entries: [
      { key: "healthy", label: "Healthy", icon: STATUS_ICONS.healthy },
      { key: "warning", label: "Warning", icon: STATUS_ICONS.warning },
      { key: "error", label: "Error", icon: STATUS_ICONS.error },
      { key: "indexing", label: "Indexing jobs", icon: STATUS_ICONS.indexing },
      { key: "search", label: "Search", icon: STATUS_ICONS.search },
      { key: "storage", label: "Storage used", icon: STATUS_ICONS.storage },
      {
        key: "liveUpdates",
        label: "Live updates",
        icon: STATUS_ICONS.liveUpdates,
      },
      { key: "update", label: "Update", icon: STATUS_ICONS.update },
      { key: "rebuild", label: "Rebuild", icon: STATUS_ICONS.rebuild },
      { key: "remove", label: "Remove", icon: STATUS_ICONS.remove },
      { key: "add", label: "Add worktree", icon: STATUS_ICONS.add },
      {
        key: "maxResults",
        label: "Max results",
        icon: STATUS_ICONS.maxResults,
      },
      { key: "copyPath", label: "Copy path", icon: STATUS_ICONS.copyPath },
      {
        key: "copyContent",
        label: "Copy content",
        icon: STATUS_ICONS.copyContent,
      },
    ],
  },
];

function IconographyGallery() {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: "var(--space-6)",
        padding: "var(--space-6)",
        backgroundColor: "var(--surface-canvas)",
        minHeight: "100dvh",
      }}
    >
      <div>
        <Text variant="heading-lg">Iconography</Text>
        <Text variant="body-sm" tone="secondary">
          Standardized Phosphor icons centrally defined in iconography.ts and
          reused across search results, filters, modals, and status indicators.
        </Text>
      </div>

      {GROUPS.map((group) => (
        <section
          key={group.title}
          style={{
            display: "flex",
            flexDirection: "column",
            gap: "var(--space-3)",
          }}
        >
          <Text variant="label" tone="muted">
            {group.title}
          </Text>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(11.25rem, 1fr))",
              gap: "var(--space-3)",
            }}
          >
            {group.entries.map((entry) => {
              const Icon = entry.icon;
              return (
                <div
                  key={entry.key}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    gap: "var(--space-3)",
                    padding: "var(--space-3)",
                    borderRadius: "var(--radius-control)",
                    border: "var(--border-width) solid var(--border-subtle)",
                    backgroundColor: "var(--surface-primary)",
                  }}
                >
                  <Icon
                    size="1.25rem"
                    weight="regular"
                    style={{ color: "var(--accent-primary-text)" }}
                    aria-hidden="true"
                  />
                  <div
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      gap: "var(--space-0-5)",
                      minWidth: 0,
                    }}
                  >
                    <Text as="span" variant="body-sm" weight="semibold">
                      {entry.label}
                    </Text>
                    <Text as="code" variant="caption" tone="muted">
                      {entry.key}
                    </Text>
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      ))}
    </div>
  );
}

const meta: Meta<typeof IconographyGallery> = {
  title: "Foundations/Iconography",
  component: IconographyGallery,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const AllIcons: Story = {};
