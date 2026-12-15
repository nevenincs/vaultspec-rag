import { useId, useMemo, useState } from "react";
import {
  filterRepositoryGroups,
  formatBytes,
  formatRelativeTime,
  groupRepositories,
  normalizeRootKey,
  pathBasename,
  projectDisplayName,
  resolveRepositoryDataState,
  type RepositoryDataStateInfo,
  type RepositoryRecord,
  type RepositoryWarningKind,
} from "../api/repositories";
import type {
  ServiceStatusSnapshot,
  StorageSummarySnapshot,
} from "../api/status";
import { Button } from "./Button";
import { DATA_STATE_ICONS, STATUS_ICONS, WORKSPACE_ICONS } from "./iconography";
import { Modal } from "./Modal";
import { Select, type SelectOption } from "./Select";
import { Text } from "./Text";
import { TextInput } from "./TextInput";

export type RepositoryStatusFilter =
  | "all"
  | "ready"
  | "live"
  | "warnings"
  | "missing_files"
  | "empty"
  | "unsupported_format"
  | "not_added";

export interface RepositoryStatusListProps {
  repositories: ReadonlyArray<RepositoryRecord>;
  storage: StorageSummarySnapshot;
  serviceStatus?: ServiceStatusSnapshot;
  activeJobRoots?: ReadonlySet<string>;
  busyRoot?: string | null;
  loading?: boolean;
  error?: string | null;
  defaultCollapsedGroupIds?: ReadonlyArray<string>;
  onRetry?: () => void;
  onAddDetected?: (record: RepositoryRecord) => void;
  onUpdate: (record: RepositoryRecord) => void;
  onRebuild: (record: RepositoryRecord) => void;
  onRemove: (record: RepositoryRecord) => void;
  onToggleLiveUpdates: (record: RepositoryRecord, enabled: boolean) => void;
}

type PendingConfirmation =
  | { kind: "rebuild"; record: RepositoryRecord }
  | { kind: "remove"; record: RepositoryRecord }
  | null;

function matchesStatusFilter(
  record: RepositoryRecord,
  info: RepositoryDataStateInfo,
  filter: RepositoryStatusFilter,
): boolean {
  switch (filter) {
    case "all":
      return true;
    case "ready":
      return info.primaryState === "ready";
    case "live":
      return record.watching === true;
    case "warnings":
      return info.hasWarning;
    case "missing_files":
      return info.warnings.some((item) => item.kind === "missing_files");
    case "empty":
      return info.warnings.some((item) => item.kind === "empty");
    case "unsupported_format":
      return info.warnings.some((item) => item.kind === "unsupported_format");
    case "not_added":
      return (
        !record.enrolled &&
        !info.warnings.some((item) => item.kind === "missing_files")
      );
  }
}

export function RepositoryStatusList({
  repositories,
  storage,
  serviceStatus,
  activeJobRoots,
  busyRoot = null,
  loading = false,
  error = null,
  defaultCollapsedGroupIds = [],
  onRetry,
  onAddDetected,
  onUpdate,
  onRebuild,
  onRemove,
  onToggleLiveUpdates,
}: RepositoryStatusListProps) {
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] =
    useState<RepositoryStatusFilter>("all");
  const [collapsedGroupIds, setCollapsedGroupIds] = useState<Set<string>>(
    () => new Set(defaultCollapsedGroupIds),
  );
  const [confirming, setConfirming] = useState<PendingConfirmation>(null);
  const idPrefix = useId();

  const dataStateByRoot = useMemo(() => {
    const map = new Map<string, RepositoryDataStateInfo>();
    for (const record of repositories) {
      const rootKey = normalizeRootKey(record.root);
      const isJobActive = activeJobRoots?.has(rootKey) ?? false;
      map.set(
        rootKey,
        resolveRepositoryDataState(record, {
          storage,
          serviceStatus,
          isJobActive,
        }),
      );
    }
    return map;
  }, [repositories, storage, serviceStatus, activeJobRoots]);

  const filterCounts = useMemo(() => {
    const counts: Record<RepositoryStatusFilter, number> = {
      all: repositories.length,
      ready: 0,
      live: 0,
      warnings: 0,
      missing_files: 0,
      empty: 0,
      unsupported_format: 0,
      not_added: 0,
    };
    for (const record of repositories) {
      const info = dataStateByRoot.get(normalizeRootKey(record.root));
      if (!info) continue;
      if (info.primaryState === "ready") counts.ready += 1;
      if (record.watching === true) counts.live += 1;
      if (info.hasWarning) counts.warnings += 1;
      if (info.warnings.some((w) => w.kind === "missing_files")) {
        counts.missing_files += 1;
      }
      if (info.warnings.some((w) => w.kind === "empty")) counts.empty += 1;
      if (info.warnings.some((w) => w.kind === "unsupported_format")) {
        counts.unsupported_format += 1;
      }
      if (
        !record.enrolled &&
        !info.warnings.some((w) => w.kind === "missing_files")
      ) {
        counts.not_added += 1;
      }
    }
    return counts;
  }, [repositories, dataStateByRoot]);

  const statusOptions = useMemo<ReadonlyArray<SelectOption>>(
    () => [
      {
        value: "all",
        label: `All (${filterCounts.all})`,
        description: "Show every project and worktree",
        icon: WORKSPACE_ICONS.allRepositories,
      },
      {
        value: "ready",
        label: `Ready (${filterCounts.ready})`,
        description: "Added, populated, and healthy",
        icon: DATA_STATE_ICONS.ready,
      },
      {
        value: "live",
        label: `Live (${filterCounts.live})`,
        description: "Live updates currently turned on",
        icon: STATUS_ICONS.liveUpdates,
      },
      {
        value: "warnings",
        label: `Warnings (${filterCounts.warnings})`,
        description: "Missing files, empty, or old format",
        icon: STATUS_ICONS.warning,
      },
      {
        value: "missing_files",
        label: `No files (${filterCounts.missing_files})`,
        description: "Folder or worktree missing on disk",
        icon: DATA_STATE_ICONS.missingFiles,
      },
      {
        value: "empty",
        label: `Empty (${filterCounts.empty})`,
        description: "Stored collection has no indexed items",
        icon: DATA_STATE_ICONS.emptyCollection,
      },
      {
        value: "unsupported_format",
        label: `Old format (${filterCounts.unsupported_format})`,
        description: "Older collection format needing rebuild",
        icon: DATA_STATE_ICONS.unsupportedFormat,
      },
      {
        value: "not_added",
        label: `Not added (${filterCounts.not_added})`,
        description: "Detected worktrees not yet added",
        icon: DATA_STATE_ICONS.notAdded,
      },
    ],
    [filterCounts],
  );

  const groups = useMemo(() => groupRepositories(repositories), [repositories]);
  const filteredGroups = useMemo(
    () =>
      filterRepositoryGroups(groups, search, (record) => {
        if (statusFilter === "all") return true;
        const info = dataStateByRoot.get(normalizeRootKey(record.root));
        return info ? matchesStatusFilter(record, info, statusFilter) : true;
      }),
    [groups, search, statusFilter, dataStateByRoot],
  );

  const visibleCount = useMemo(
    () =>
      filteredGroups.reduce(
        (sum, group) => sum + (group.primary ? 1 : 0) + group.worktrees.length,
        0,
      ),
    [filteredGroups],
  );

  const isFiltering = Boolean(search.trim()) || statusFilter !== "all";
  const collapsibleGroupIds = useMemo(
    () =>
      filteredGroups
        .filter((group) => (group.primary ? 1 : 0) + group.worktrees.length > 1)
        .map((group) => group.id),
    [filteredGroups],
  );
  const allCollapsibleCollapsed =
    collapsibleGroupIds.length > 0 &&
    collapsibleGroupIds.every((id) => collapsedGroupIds.has(id));

  const toggleGroupCollapsed = (groupId: string) => {
    setCollapsedGroupIds((prev) => {
      const next = new Set(prev);
      if (next.has(groupId)) {
        next.delete(groupId);
      } else {
        next.add(groupId);
      }
      return next;
    });
  };

  const toggleAllCollapsible = () => {
    if (allCollapsibleCollapsed) {
      setCollapsedGroupIds(new Set());
    } else {
      setCollapsedGroupIds(new Set(collapsibleGroupIds));
    }
  };

  const SearchIcon = STATUS_ICONS.search;
  const StorageIcon = STATUS_ICONS.storage;
  const LiveIcon = STATUS_ICONS.liveUpdates;
  const UpdateIcon = STATUS_ICONS.update;
  const RebuildIcon = STATUS_ICONS.rebuild;
  const RemoveIcon = STATUS_ICONS.remove;
  const ExpandIcon = STATUS_ICONS.expand;
  const CollapseIcon = STATUS_ICONS.collapse;
  const AddIcon = STATUS_ICONS.add;
  const ProjectIcon = WORKSPACE_ICONS.project;
  const WorktreeIcon = WORKSPACE_ICONS.worktree;

  const renderRow = (record: RepositoryRecord, isWorktree: boolean) => {
    const label = isWorktree
      ? pathBasename(record.root)
      : (groupTitleFor(record) ?? pathBasename(record.root));
    const rootKey = normalizeRootKey(record.root);
    const info =
      dataStateByRoot.get(rootKey) ??
      resolveRepositoryDataState(record, { storage, serviceStatus });
    const missingFiles = info.warnings.some(
      (item) => item.kind === "missing_files",
    );
    const hasOldFormat = info.warnings.some(
      (item) => item.kind === "unsupported_format",
    );
    const isEmptyCollection = info.warnings.some(
      (item) => item.kind === "empty",
    );
    const hasIconWarning = missingFiles || hasOldFormat;
    const isWatching = record.watching === true;
    const isBusy = busyRoot !== null && normalizeRootKey(busyRoot) === rootKey;
    const isJobActive = activeJobRoots?.has(rootKey) ?? false;
    const storageBytes = info.storageBytes;
    const isDetected = !record.enrolled && !missingFiles;
    const showStoragePill =
      !isDetected || (storageBytes !== null && storageBytes > 0);
    const storageLabel = isEmptyCollection
      ? "0 B"
      : storageBytes === null
        ? "—"
        : formatBytes(storageBytes);

    const WorkspaceIcon = isWorktree ? WorktreeIcon : ProjectIcon;
    const EmptyWarningIcon = DATA_STATE_ICONS.emptyCollection;
    const FolderWarningIcon = hasOldFormat
      ? DATA_STATE_ICONS.unsupportedFormat
      : DATA_STATE_ICONS.missingFiles;
    const UpdatingIcon = DATA_STATE_ICONS.updating;

    const itemCount = info.namespace?.points;
    const readyMetaText =
      typeof itemCount === "number" && itemCount > 0
        ? `${formatRelativeTime(record.last_indexed)} · ${itemCount.toLocaleString()} items`
        : formatRelativeTime(record.last_indexed);

    const iconTooltip = info.warnings
      .filter((item) => item.kind !== "empty")
      .map((item) => item.detail)
      .join(" ");
    const storageTooltip = isEmptyCollection
      ? (info.warnings.find((item) => item.kind === "empty")?.detail ??
        "Empty collection (0 items)")
      : "Disk space used by this project's search index";
    const showMetaLine =
      !isDetected &&
      !isEmptyCollection &&
      !missingFiles &&
      !hasOldFormat &&
      (isJobActive ||
        Boolean(record.last_indexed) ||
        typeof itemCount === "number");

    return (
      <div
        key={record.root}
        className={`repo-status-row${isWorktree ? " repo-status-row--worktree" : ""}${isDetected ? " repo-status-row--detected" : ""}`}
      >
        <div className="repo-status-info">
          {isDetected ? (
            <Button
              variant="ghost"
              size="sm"
              iconOnly
              leadingIcon={AddIcon}
              className="repo-add-circle-btn"
              aria-label={`Add ${label}`}
              title={`Add ${label}`}
              disabled={isBusy}
              onClick={() => onAddDetected?.(record)}
            />
          ) : hasIconWarning ? (
            <span
              className={`repo-status-icon ${hasOldFormat ? "repo-status-icon--danger" : "repo-status-icon--warn"}`}
              title={iconTooltip}
            >
              <FolderWarningIcon size="1rem" weight="fill" aria-hidden="true" />
            </span>
          ) : isJobActive ? (
            <span className="repo-status-icon" title="Updating search index">
              <UpdatingIcon
                size="1rem"
                weight="bold"
                className="repo-status-spin"
                aria-hidden="true"
              />
            </span>
          ) : (
            <WorkspaceIcon
              size="1rem"
              weight="fill"
              className="repo-status-icon"
              aria-hidden="true"
            />
          )}

          <div className="repo-status-text">
            <div className="repo-status-title-line">
              <span className="repo-status-row-title">{label}</span>

              {showStoragePill ? (
                <span
                  className={`storage-pill${isEmptyCollection ? " storage-pill--warn" : storageBytes === null ? " storage-pill--muted" : ""}`}
                  title={storageTooltip}
                >
                  {isEmptyCollection ? (
                    <EmptyWarningIcon
                      size="0.75rem"
                      weight="fill"
                      aria-hidden="true"
                    />
                  ) : (
                    <StorageIcon
                      size="0.75rem"
                      weight="regular"
                      aria-hidden="true"
                    />
                  )}
                  <span>{storageLabel}</span>
                </span>
              ) : null}
            </div>

            <span className="repo-status-row-path" title={record.root}>
              {record.root}
            </span>

            {showMetaLine ? (
              <div className="repo-status-meta-line">
                {isJobActive ? (
                  <Text variant="caption" tone="secondary">
                    Updating…
                  </Text>
                ) : (
                  <Text variant="caption" tone="muted">
                    {readyMetaText}
                  </Text>
                )}
              </div>
            ) : null}
          </div>
        </div>

        <div className="repo-status-actions">
          <Button
            variant="secondary"
            size="sm"
            role="switch"
            aria-checked={isWatching}
            aria-label={`Live updates for ${label}`}
            active={isWatching}
            leadingIcon={isDetected ? undefined : LiveIcon}
            iconWeight={isWatching ? "fill" : "regular"}
            className="repo-live-toggle"
            disabled={isDetected || missingFiles || isBusy}
            onClick={() => onToggleLiveUpdates(record, !isWatching)}
          >
            {isWatching ? "Live" : "Live off"}
          </Button>

          <Button
            variant="secondary"
            size="sm"
            leadingIcon={isDetected ? undefined : UpdateIcon}
            disabled={isDetected || missingFiles || isBusy || isJobActive}
            onClick={() => onUpdate(record)}
          >
            {isJobActive ? "Updating…" : "Update"}
          </Button>

          <Button
            variant={hasOldFormat ? "primary" : "secondary"}
            size="sm"
            leadingIcon={isDetected ? undefined : RebuildIcon}
            disabled={isDetected || missingFiles || isBusy || isJobActive}
            onClick={() => setConfirming({ kind: "rebuild", record })}
          >
            Rebuild
          </Button>

          <Button
            variant="ghost"
            size="sm"
            leadingIcon={isDetected ? undefined : RemoveIcon}
            disabled={
              isDetected ||
              isBusy ||
              isJobActive ||
              (!record.enrolled &&
                (storageBytes === null || storageBytes === 0))
            }
            aria-label={`Remove ${label}`}
            onClick={() => setConfirming({ kind: "remove", record })}
          >
            Remove
          </Button>
        </div>
      </div>
    );
  };

  const confirmRecord = confirming?.record ?? null;
  const confirmBytes = confirmRecord
    ? (dataStateByRoot.get(normalizeRootKey(confirmRecord.root))
        ?.storageBytes ?? null)
    : null;

  return (
    <section className="status-card" aria-label="Projects and worktrees">
      <div className="repo-status-header">
        <div className="repo-status-header-text">
          <Text as="h2" variant="heading-sm" weight="semibold">
            Projects &amp; worktrees
          </Text>
          <Text variant="caption" tone="muted">
            {isFiltering
              ? `${visibleCount} of ${repositories.length}`
              : repositories.length}
          </Text>
        </div>

        {collapsibleGroupIds.length > 0 && !isFiltering ? (
          <Button
            variant="ghost"
            size="sm"
            leadingIcon={allCollapsibleCollapsed ? ExpandIcon : CollapseIcon}
            onClick={toggleAllCollapsible}
          >
            {allCollapsibleCollapsed ? "Expand all" : "Collapse all"}
          </Button>
        ) : null}
      </div>

      <div className="repo-status-toolbar">
        <TextInput
          size="md"
          leadingIcon={SearchIcon}
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          onClear={() => setSearch("")}
          clearLabel="Clear search"
          placeholder="Search projects, worktrees, or paths…"
          aria-label="Search projects, worktrees, or paths"
          containerClassName="repo-status-search"
        />

        <Select
          label="Status filter"
          value={statusFilter}
          options={statusOptions}
          onChange={(next) => setStatusFilter(next as RepositoryStatusFilter)}
          className="repo-status-filter-select"
        />
      </div>

      <span className="sr-only" role="status" aria-live="polite">
        {isFiltering
          ? visibleCount === 0
            ? "No matching projects or worktrees."
            : `${visibleCount} matching ${visibleCount === 1 ? "repository" : "repositories"}.`
          : ""}
      </span>

      <div className="repo-status-list">
        {loading ? (
          <div className="repo-menu-state">
            <Text variant="body-sm" tone="muted">
              Loading projects and worktrees…
            </Text>
          </div>
        ) : error ? (
          <div className="repo-menu-state">
            <Text variant="body-sm" tone="secondary">
              {error}
            </Text>
            {onRetry ? (
              <Button
                variant="secondary"
                size="sm"
                leadingIcon={UpdateIcon}
                onClick={onRetry}
              >
                Retry
              </Button>
            ) : null}
          </div>
        ) : filteredGroups.length === 0 ? (
          <div className="repo-menu-state">
            <Text variant="body-sm" tone="muted">
              {repositories.length === 0
                ? "No projects added yet. Use the control above to add one."
                : "No matching projects or worktrees."}
            </Text>
            {isFiltering ? (
              <Button
                variant="secondary"
                size="sm"
                onClick={() => {
                  setSearch("");
                  setStatusFilter("all");
                }}
              >
                Reset filters
              </Button>
            ) : null}
          </div>
        ) : (
          filteredGroups.map((group, groupIndex) => {
            const groupHeadingId = `${idPrefix}-group-${groupIndex}`;
            const groupPanelId = `${idPrefix}-panel-${groupIndex}`;
            const groupEntries = [
              ...(group.primary ? [group.primary] : []),
              ...group.worktrees,
            ];
            const isCollapsible = groupEntries.length > 1;
            const isCollapsed =
              isCollapsible && !isFiltering && collapsedGroupIds.has(group.id);

            if (!isCollapsible) {
              return group.primary
                ? renderRow(group.primary, false)
                : group.worktrees.map((wt) => renderRow(wt, true));
            }

            let groupTotalBytes: number | null = storage.available ? 0 : null;
            let groupLiveCount = 0;
            let groupEnrolledCount = 0;
            let groupDetectedCount = 0;
            const groupWarningCounts: Record<RepositoryWarningKind, number> = {
              missing_files: 0,
              empty: 0,
              unsupported_format: 0,
            };

            for (const entry of groupEntries) {
              const entryInfo = dataStateByRoot.get(
                normalizeRootKey(entry.root),
              );
              if (entry.watching === true) groupLiveCount += 1;
              if (entry.enrolled) {
                groupEnrolledCount += 1;
              } else if (entry.status !== "orphaned") {
                groupDetectedCount += 1;
              }
              if (entryInfo) {
                if (
                  groupTotalBytes !== null &&
                  entryInfo.storageBytes !== null
                ) {
                  groupTotalBytes += entryInfo.storageBytes;
                }
                for (const warning of entryInfo.warnings) {
                  groupWarningCounts[warning.kind] += 1;
                }
              }
            }

            const hasGroupDanger = groupWarningCounts.unsupported_format > 0;
            const hasGroupFolderWarning =
              groupWarningCounts.missing_files > 0 ||
              groupWarningCounts.unsupported_format > 0;
            const hasGroupEmptyWarning = groupWarningCounts.empty > 0;
            const ToggleIcon = isCollapsed ? ExpandIcon : CollapseIcon;
            const GroupWarnIcon = STATUS_ICONS.warning;

            const summaryParts: string[] = [];
            if (groupDetectedCount > 0) {
              summaryParts.push(
                `${groupEnrolledCount} added · ${groupDetectedCount} detected`,
              );
            } else {
              summaryParts.push(
                `${groupEntries.length} ${groupEntries.length === 1 ? "checkout" : "checkouts"}`,
              );
            }
            if (groupLiveCount > 0) {
              summaryParts.push(`${groupLiveCount} live`);
            }
            const summaryLabel = summaryParts.join(" · ");

            return (
              <div
                key={group.id}
                role="group"
                aria-labelledby={groupHeadingId}
                className="repo-status-group"
              >
                <button
                  type="button"
                  className={`repo-status-group-toggle${isCollapsed ? " is-collapsed" : ""}`}
                  aria-expanded={!isCollapsed}
                  aria-controls={groupPanelId}
                  onClick={() => toggleGroupCollapsed(group.id)}
                >
                  <span className="repo-status-group-main">
                    <ToggleIcon
                      size="0.875rem"
                      weight="bold"
                      className="repo-status-group-caret"
                      aria-hidden="true"
                    />
                    {hasGroupFolderWarning ? (
                      <GroupWarnIcon
                        size="1rem"
                        weight="fill"
                        className={`repo-status-group-icon ${hasGroupDanger ? "repo-status-icon--danger" : "repo-status-icon--warn"}`}
                        aria-hidden="true"
                      />
                    ) : (
                      <ProjectIcon
                        size="1rem"
                        weight="fill"
                        className="repo-status-group-icon"
                        aria-hidden="true"
                      />
                    )}
                    <span className="repo-status-group-titles">
                      <Text
                        as="span"
                        id={groupHeadingId}
                        variant="body-sm"
                        weight="semibold"
                      >
                        {group.name}
                      </Text>
                      <Text as="span" variant="caption" tone="muted">
                        {summaryLabel}
                      </Text>
                    </span>
                  </span>

                  <span className="repo-status-group-meta">
                    {groupTotalBytes !== null ? (
                      <span
                        className={`storage-pill${hasGroupEmptyWarning && groupTotalBytes === 0 ? " storage-pill--warn" : ""}`}
                      >
                        {hasGroupEmptyWarning ? (
                          <GroupWarnIcon
                            size="0.75rem"
                            weight="fill"
                            aria-hidden="true"
                          />
                        ) : (
                          <StorageIcon
                            size="0.75rem"
                            weight="regular"
                            aria-hidden="true"
                          />
                        )}
                        <span>{formatBytes(groupTotalBytes)}</span>
                      </span>
                    ) : null}
                  </span>
                </button>

                {!isCollapsed ? (
                  <div id={groupPanelId} className="repo-status-group-body">
                    {group.primary ? renderRow(group.primary, false) : null}
                    {group.worktrees.map((wt) => renderRow(wt, true))}
                  </div>
                ) : null}
              </div>
            );
          })
        )}
      </div>

      <Modal
        open={confirming !== null}
        onClose={() => setConfirming(null)}
        title={
          confirming?.kind === "rebuild"
            ? "Rebuild search index?"
            : "Remove from search?"
        }
        size="sm"
      >
        {confirming ? (
          <div className="repo-confirm-body">
            <Text variant="body-sm" tone="secondary">
              {confirming.kind === "rebuild"
                ? `This clears the current search index for ${pathBasename(confirming.record.root)} and rebuilds it from scratch.`
                : `This turns off live updates and deletes the stored search index${confirmBytes && confirmBytes > 0 ? ` (${formatBytes(confirmBytes)})` : ""} for ${pathBasename(confirming.record.root)}. Your files on disk will not be touched.`}
            </Text>
            <div className="repo-confirm-path">{confirming.record.root}</div>
            <div className="repo-confirm-actions">
              <Button
                variant="secondary"
                size="md"
                onClick={() => setConfirming(null)}
              >
                Cancel
              </Button>
              <Button
                variant={confirming.kind === "remove" ? "danger" : "primary"}
                size="md"
                onClick={() => {
                  const pending = confirming;
                  setConfirming(null);
                  if (pending.kind === "rebuild") {
                    onRebuild(pending.record);
                  } else {
                    onRemove(pending.record);
                  }
                }}
              >
                {confirming.kind === "rebuild" ? "Rebuild" : "Remove"}
              </Button>
            </div>
          </div>
        ) : null}
      </Modal>
    </section>
  );
}

function groupTitleFor(record: RepositoryRecord): string | null {
  return projectDisplayName(record.repository_root ?? record.root);
}
