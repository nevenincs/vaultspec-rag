import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";
import {
  filterAndSortJobs,
  formatDurationSeconds,
  formatEpochClock,
  formatEpochRelative,
  formatJobResultSummary,
  getJobOperationLabel,
  getJobProgressPresentation,
  getJobSourceLabel,
  getJobStatusPresentation,
  getJobSubtitle,
  getJobTitle,
  getJobTriggerLabel,
  type JobActionKind,
  type JobFilterCategory,
  type JobProgressPresentation,
  type JobRecord,
  type JobSortOption,
  type JobStatusPresentation,
  type JobStatusTone,
  type JobsSummary,
} from "../api/jobs";
import type { ServiceStatusSnapshot } from "../api/status";
import { Button } from "./Button";
import {
  DATA_STATE_ICONS,
  QUEUE_ICONS,
  STATUS_ICONS,
  WORKSPACE_ICONS,
} from "./iconography";
import { Modal } from "./Modal";
import { Select, type SelectOption } from "./Select";
import { Text } from "./Text";
import { TextInput } from "./TextInput";

export interface QueueListProps {
  jobs: ReadonlyArray<JobRecord>;
  summary: JobsSummary;
  serviceStatus?: ServiceStatusSnapshot;
  loading?: boolean;
  refreshing?: boolean;
  error?: string | null;
  busyJobId?: string | null;
  onRefresh?: () => void;
  onJobAction: (job: JobRecord, action: JobActionKind) => void;
}

function statusDotClass(tone: JobStatusTone): string {
  switch (tone) {
    case "ok":
      return "status-dot status-dot--ok";
    case "warn":
      return "status-dot status-dot--warn";
    case "error":
      return "status-dot status-dot--error";
    case "muted":
      return "status-dot status-dot--muted";
  }
}

function resolveRowIcon(job: JobRecord, status: JobStatusPresentation) {
  if (status.spinning) return DATA_STATE_ICONS.updating;
  if (job.state === "paused") return QUEUE_ICONS.paused;
  if (status.category === "waiting") return QUEUE_ICONS.waiting;
  if (status.category === "failed") return STATUS_ICONS.error;
  if (job.state === "cancelled" || job.phase === "superseded") {
    return QUEUE_ICONS.cancelled;
  }
  if (status.category === "completed") return STATUS_ICONS.healthy;
  return WORKSPACE_ICONS.project;
}

function headerStatusSummary(
  summary: JobsSummary,
  serviceStatus?: ServiceStatusSnapshot,
): { dot: "ok" | "warn" | "error" | "muted"; text: string } {
  if (serviceStatus?.runState === "stopped") {
    return { dot: "error", text: "Service offline" };
  }
  if (serviceStatus?.runState === "paused") {
    return { dot: "warn", text: "Paused" };
  }
  if (serviceStatus?.runState === "starting") {
    return { dot: "warn", text: "Starting up…" };
  }
  if (summary.working > 0 && summary.waiting > 0) {
    return {
      dot: "ok",
      text: `${summary.working} running · ${summary.waiting} waiting`,
    };
  }
  if (summary.working > 0) {
    return {
      dot: "ok",
      text:
        summary.working === 1
          ? "1 update running"
          : `${summary.working} updates running`,
    };
  }
  if (summary.waiting > 0) {
    return {
      dot: "warn",
      text:
        summary.waiting === 1
          ? "1 update waiting"
          : `${summary.waiting} updates waiting`,
    };
  }
  if (summary.paused > 0) {
    return {
      dot: "warn",
      text:
        summary.paused === 1
          ? "1 update paused"
          : `${summary.paused} updates paused`,
    };
  }
  if (summary.failed > 0) {
    return {
      dot: "error",
      text:
        summary.failed === 1
          ? "1 update needs attention"
          : `${summary.failed} updates need attention`,
    };
  }
  if (summary.total === 0) {
    return { dot: "muted", text: "No recent jobs" };
  }
  return { dot: "ok", text: "All caught up" };
}

function ProgressBar({
  progress,
  large = false,
}: {
  progress: JobProgressPresentation;
  large?: boolean;
}) {
  const fillStyle =
    !progress.indeterminate && progress.percent !== null
      ? { width: `${progress.percent}%` }
      : undefined;

  return (
    <div
      className={`queue-progress-track${large ? " queue-progress-track--lg" : ""}`}
      role="progressbar"
      aria-label={progress.stageLabel ?? "Progress"}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={
        !progress.indeterminate && progress.percent !== null
          ? progress.percent
          : undefined
      }
      aria-valuetext={progress.label}
    >
      <div
        className={`queue-progress-fill queue-progress-fill--${progress.tone}${progress.indeterminate ? " is-indeterminate" : ""}`}
        style={fillStyle}
      />
    </div>
  );
}

interface JobActionItem {
  kind: JobActionKind;
  label: string;
  danger?: boolean;
  icon: typeof QUEUE_ICONS.pause;
}

function availableActions(job: JobRecord): JobActionItem[] {
  const actions: JobActionItem[] = [];
  if (job.capabilities.pausable) {
    actions.push({ kind: "pause", label: "Pause", icon: QUEUE_ICONS.pause });
  }
  if (job.capabilities.resumable) {
    actions.push({
      kind: "resume",
      label: "Resume",
      icon: QUEUE_ICONS.resume,
    });
  }
  if (job.capabilities.cancellable) {
    actions.push({
      kind: "cancel",
      label: "Cancel",
      danger: true,
      icon: QUEUE_ICONS.cancel,
    });
  }
  if (job.capabilities.retryable) {
    actions.push({
      kind: "retry",
      label: "Retry",
      icon: QUEUE_ICONS.retry,
    });
  }
  if (job.capabilities.deletable) {
    actions.push({
      kind: "delete",
      label: "Remove",
      danger: true,
      icon: STATUS_ICONS.remove,
    });
  }
  return actions;
}

function JobRowMenu({
  job,
  busy,
  placement,
  onOpenDetails,
  onAction,
}: {
  job: JobRecord;
  busy: boolean;
  placement: "bottom-end" | "top-end";
  onOpenDetails: () => void;
  onAction: (action: JobActionKind) => void;
}) {
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuId = useId();
  const actions = useMemo(() => availableActions(job), [job]);
  const title = getJobTitle(job);

  const getMenuItems = (): HTMLButtonElement[] => {
    if (!menuRef.current) return [];
    return Array.from(
      menuRef.current.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'),
    ).filter((item) => !item.disabled);
  };

  useEffect(() => {
    if (!open) return;

    const frame = window.requestAnimationFrame(() => {
      const items = getMenuItems();
      if (items.length > 0) {
        items[0].focus();
      }
    });

    const onPointerDown = (event: MouseEvent) => {
      if (
        containerRef.current &&
        !containerRef.current.contains(event.target as Node)
      ) {
        setOpen(false);
      }
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };

    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const handleMenuKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const items = getMenuItems();
    if (items.length === 0) return;

    const currentIndex = items.findIndex(
      (item) => item === document.activeElement,
    );

    if (event.key === "ArrowDown") {
      event.preventDefault();
      items[(currentIndex + 1 + items.length) % items.length].focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      items[(currentIndex - 1 + items.length) % items.length].focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      items[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      items[items.length - 1].focus();
    } else if (event.key === "Tab") {
      setOpen(false);
    }
  };

  const MenuIcon = QUEUE_ICONS.menu;
  const DetailsIcon = QUEUE_ICONS.details;

  return (
    <div className="header-menu queue-row-actions" ref={containerRef}>
      <Button
        ref={triggerRef}
        variant="ghost"
        size="sm"
        iconOnly
        leadingIcon={MenuIcon}
        iconWeight="bold"
        disabled={busy}
        aria-label={`Options for ${title}`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={() => setOpen((prev) => !prev)}
      />

      {open ? (
        <div
          ref={menuRef}
          id={menuId}
          role="menu"
          aria-label={`Options for ${title}`}
          className={`header-menu-popover header-menu-popover--${placement} queue-row-dropdown`}
          onKeyDown={handleMenuKeyDown}
        >
          <Button
            variant="ghost"
            size="md"
            fullWidth
            leadingIcon={DetailsIcon}
            role="menuitem"
            tabIndex={-1}
            className="header-menu-item"
            onClick={() => {
              setOpen(false);
              onOpenDetails();
            }}
          >
            <span className="header-menu-item-label">View details</span>
          </Button>

          {actions.length > 0 ? (
            <>
              <div className="header-menu-divider" role="separator" />
              {actions.map((item) => (
                <Button
                  key={item.kind}
                  variant="ghost"
                  size="md"
                  fullWidth
                  leadingIcon={item.icon}
                  role="menuitem"
                  tabIndex={-1}
                  disabled={busy}
                  className={`header-menu-item${item.danger ? " queue-row-dropdown-item--danger" : ""}`}
                  onClick={() => {
                    setOpen(false);
                    onAction(item.kind);
                  }}
                >
                  <span className="header-menu-item-label">{item.label}</span>
                </Button>
              ))}
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export function QueueList({
  jobs,
  summary,
  serviceStatus,
  loading = false,
  refreshing = false,
  error = null,
  busyJobId = null,
  onRefresh,
  onJobAction,
}: QueueListProps) {
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<JobFilterCategory>("all");
  const [sort, setSort] = useState<JobSortOption>("priority");
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [selectedFallback, setSelectedFallback] = useState<JobRecord | null>(
    null,
  );
  const [moreOpen, setMoreOpen] = useState(false);
  const morePanelId = useId();

  const visibleJobs = useMemo(
    () => filterAndSortJobs(jobs, { search, filter, sort }),
    [jobs, search, filter, sort],
  );

  const selectedJob = useMemo(() => {
    if (!selectedJobId) return null;
    return jobs.find((item) => item.id === selectedJobId) ?? selectedFallback;
  }, [jobs, selectedJobId, selectedFallback]);

  const filterOptions = useMemo<ReadonlyArray<SelectOption>>(
    () => [
      {
        value: "all",
        label: `All (${summary.total})`,
        description: "Show every item in the queue",
        icon: QUEUE_ICONS.nav,
      },
      {
        value: "active",
        label: `Active (${summary.active})`,
        description: "Currently running or waiting to run",
        icon: DATA_STATE_ICONS.updating,
      },
      {
        value: "waiting",
        label: `Waiting (${summary.waiting})`,
        description: "Queued or waiting for an open slot",
        icon: QUEUE_ICONS.waiting,
      },
      {
        value: "paused",
        label: `Paused (${summary.paused})`,
        description: "Paused until resumed",
        icon: QUEUE_ICONS.paused,
      },
      {
        value: "completed",
        label: `Completed (${summary.completed})`,
        description: "Finished or cancelled updates",
        icon: STATUS_ICONS.healthy,
      },
      {
        value: "failed",
        label: `Failed (${summary.failed})`,
        description: "Updates that stopped with an error",
        icon: STATUS_ICONS.error,
      },
    ],
    [summary],
  );

  const sortOptions = useMemo<ReadonlyArray<SelectOption>>(
    () => [
      {
        value: "priority",
        label: "Priority",
        description: "Active and waiting updates first",
      },
      {
        value: "newest",
        label: "Newest",
        description: "Most recently started or queued",
      },
      {
        value: "updated",
        label: "Last updated",
        description: "Most recent progress change first",
      },
      {
        value: "project",
        label: "Project (A–Z)",
        description: "Alphabetical by project name",
      },
      {
        value: "status",
        label: "Status",
        description: "Grouped alphabetically by status",
      },
    ],
    [],
  );

  const openDetails = (job: JobRecord) => {
    setSelectedJobId(job.id);
    setSelectedFallback(job);
    setMoreOpen(false);
  };

  const closeDetails = () => {
    setSelectedJobId(null);
    setSelectedFallback(null);
  };

  const overview = headerStatusSummary(summary, serviceStatus);
  const isFiltering = Boolean(search.trim()) || filter !== "all";
  const SearchIcon = STATUS_ICONS.search;
  const RefreshIcon = STATUS_ICONS.update;
  const ExpandIcon = STATUS_ICONS.expand;
  const CollapseIcon = STATUS_ICONS.collapse;

  const selectedStatus = selectedJob
    ? getJobStatusPresentation(selectedJob)
    : null;
  const selectedProgress = selectedJob
    ? getJobProgressPresentation(selectedJob)
    : null;
  const selectedResult = selectedJob
    ? formatJobResultSummary(selectedJob)
    : null;
  const selectedActions = selectedJob ? availableActions(selectedJob) : [];

  const moreDetailEntries = useMemo(() => {
    if (!selectedJob) return [];
    const entries: Array<{ label: string; value: string | null }> = [
      { label: "Folder", value: selectedJob.projectRoot },
      { label: "Started at", value: formatEpochClock(selectedJob.startedAt) },
      { label: "Finished at", value: formatEpochClock(selectedJob.finishedAt) },
      {
        label: "Attempt",
        value: selectedJob.attempt > 1 ? String(selectedJob.attempt) : null,
      },
      { label: "Reference", value: selectedJob.id },
    ];
    return entries.filter((entry): entry is { label: string; value: string } =>
      Boolean(entry.value),
    );
  }, [selectedJob]);

  return (
    <section className="status-card" aria-label="Indexing queue">
      <div className="queue-header">
        <div className="queue-header-identity">
          <div className="queue-header-title-row">
            <Text as="h2" variant="heading-sm" weight="semibold">
              Queue
            </Text>
            <Text variant="caption" tone="muted">
              {isFiltering
                ? `${visibleJobs.length} of ${jobs.length}`
                : jobs.length}
            </Text>
          </div>

          <div className="queue-header-summary">
            <span
              className={`status-dot status-dot--${overview.dot}`}
              aria-hidden="true"
            />
            <Text variant="body-sm" tone="secondary">
              {overview.text}
            </Text>
          </div>
        </div>

        {onRefresh ? (
          <div className="queue-header-actions">
            <Button
              variant="ghost"
              size="sm"
              leadingIcon={RefreshIcon}
              disabled={refreshing}
              onClick={onRefresh}
            >
              {refreshing ? "Refreshing…" : "Refresh"}
            </Button>
          </div>
        ) : null}
      </div>

      {/* First row: filter, sort, search bar */}
      <div className="queue-toolbar">
        <div className="queue-toolbar-controls">
          <Select
            label="Filter queue"
            value={filter}
            options={filterOptions}
            leadingIcon={QUEUE_ICONS.filter}
            onChange={(next) => setFilter(next as JobFilterCategory)}
          />
          <Select
            label="Sort queue"
            value={sort}
            options={sortOptions}
            leadingIcon={QUEUE_ICONS.sort}
            onChange={(next) => setSort(next as JobSortOption)}
          />
        </div>

        <TextInput
          size="md"
          leadingIcon={SearchIcon}
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          onClear={() => setSearch("")}
          clearLabel="Clear search"
          placeholder="Search by project, type, or status…"
          aria-label="Search queue by project, type, or status"
          containerClassName="queue-toolbar-search"
        />
      </div>

      <span className="sr-only" role="status" aria-live="polite">
        {isFiltering
          ? visibleJobs.length === 0
            ? "No matching queue items."
            : `${visibleJobs.length} matching ${visibleJobs.length === 1 ? "item" : "items"}.`
          : ""}
      </span>

      {loading ? (
        <div className="repo-menu-state">
          <Text variant="body-sm" tone="muted">
            Loading queue…
          </Text>
        </div>
      ) : error ? (
        <div className="repo-menu-state">
          <Text variant="body-sm" tone="secondary">
            {error}
          </Text>
          {onRefresh ? (
            <Button
              variant="secondary"
              size="sm"
              leadingIcon={RefreshIcon}
              onClick={onRefresh}
            >
              Retry
            </Button>
          ) : null}
        </div>
      ) : visibleJobs.length === 0 ? (
        <div className="repo-menu-state">
          <Text variant="body-sm" tone="muted">
            {jobs.length === 0
              ? "Nothing in the queue yet. Updates appear here when projects are indexed."
              : "No updates match the current filter."}
          </Text>
          {isFiltering ? (
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                setSearch("");
                setFilter("all");
              }}
            >
              Reset filters
            </Button>
          ) : null}
        </div>
      ) : (
        <ol className="queue-list">
          {visibleJobs.map((job, index) => {
            const title = getJobTitle(job);
            const subtitle = getJobSubtitle(job);
            const status = getJobStatusPresentation(job);
            const progress = getJobProgressPresentation(job);
            const RowIcon = resolveRowIcon(job, status);
            const whenLabel = formatEpochRelative(
              job.finishedAt ?? job.startedAt ?? job.createdAt,
            );
            const rowBusy = busyJobId === job.id;
            const menuPlacement =
              visibleJobs.length > 2 && index >= visibleJobs.length - 2
                ? "top-end"
                : "bottom-end";

            return (
              <li key={job.id} className="queue-row">
                <button
                  type="button"
                  className="queue-row-open-btn"
                  aria-label={`${title}, ${subtitle}, ${status.label}, ${progress.label}. View details`}
                  onClick={() => openDetails(job)}
                >
                  <RowIcon
                    size="1.0625rem"
                    weight={status.spinning ? "bold" : "fill"}
                    className={`queue-row-icon queue-row-icon--${status.tone}${status.spinning ? " repo-status-spin" : ""}`}
                    aria-hidden="true"
                  />
                  <span className="queue-row-text">
                    <span className="queue-row-title">{title}</span>
                    <span className="queue-row-subtitle">
                      {whenLabel ? `${subtitle} · ${whenLabel}` : subtitle}
                    </span>
                  </span>
                </button>

                <div className="queue-row-status">
                  <span
                    className={`queue-status-pill queue-status-pill--${status.tone}`}
                  >
                    <span
                      className={statusDotClass(status.tone)}
                      aria-hidden="true"
                    />
                    <span>{status.label}</span>
                  </span>
                </div>

                <div className="queue-progress">
                  <div className="queue-progress-header">
                    {progress.stageLabel ? (
                      <span className="queue-progress-stage">
                        {progress.stageLabel}
                      </span>
                    ) : null}
                    <span className="queue-progress-value">
                      {progress.label}
                    </span>
                  </div>
                  <ProgressBar progress={progress} />
                </div>

                <JobRowMenu
                  job={job}
                  busy={rowBusy}
                  placement={menuPlacement}
                  onOpenDetails={() => openDetails(job)}
                  onAction={(action) => onJobAction(job, action)}
                />
              </li>
            );
          })}
        </ol>
      )}

      <Modal
        open={selectedJob !== null}
        onClose={closeDetails}
        title={selectedJob ? getJobTitle(selectedJob) : ""}
        description={selectedJob ? getJobSubtitle(selectedJob) : undefined}
        headerMeta={
          selectedJob && selectedStatus ? (
            <>
              <span
                className={`queue-status-pill queue-status-pill--${selectedStatus.tone}`}
              >
                <span
                  className={statusDotClass(selectedStatus.tone)}
                  aria-hidden="true"
                />
                <span>{selectedStatus.label}</span>
              </span>
              {selectedJob.attempt > 1 ? (
                <Text variant="caption" tone="muted">
                  Attempt {selectedJob.attempt}
                </Text>
              ) : null}
            </>
          ) : undefined
        }
        size="md"
      >
        {selectedJob && selectedStatus && selectedProgress ? (
          <div className="queue-detail-body">
            <div className="queue-detail-progress">
              <div className="queue-detail-progress-top">
                <Text variant="body-sm" weight="medium">
                  {selectedProgress.stageLabel ?? selectedStatus.label}
                </Text>
                <Text variant="caption" tone="secondary">
                  {selectedProgress.label}
                </Text>
              </div>
              <ProgressBar progress={selectedProgress} large />
              {selectedJob.estimatedRemainingSeconds !== null &&
              selectedJob.state === "running" &&
              selectedJob.waitingOn === null ? (
                <Text variant="caption" tone="muted">
                  About{" "}
                  {formatDurationSeconds(selectedJob.estimatedRemainingSeconds)}{" "}
                  remaining
                </Text>
              ) : selectedStatus.hint ? (
                <Text variant="caption" tone="muted">
                  {selectedStatus.hint}
                </Text>
              ) : null}
            </div>

            {selectedResult ? (
              <div
                className={`queue-detail-notice${selectedStatus.tone === "error" ? " queue-detail-notice--error" : selectedStatus.tone === "ok" ? " queue-detail-notice--ok" : ""}`}
              >
                <Text variant="body-sm" weight="medium">
                  {selectedStatus.tone === "error"
                    ? "What happened"
                    : "Outcome"}
                </Text>
                <Text variant="body-sm">{selectedResult}</Text>
              </div>
            ) : null}

            <dl className="status-modal-grid">
              <div className="status-modal-row">
                <dt className="status-modal-label">Status</dt>
                <dd className="status-modal-value">
                  <span
                    className={statusDotClass(selectedStatus.tone)}
                    aria-hidden="true"
                  />
                  <Text as="span" variant="body-sm" weight="semibold">
                    {selectedStatus.label}
                  </Text>
                </dd>
              </div>

              <div className="status-modal-row">
                <dt className="status-modal-label">Type</dt>
                <dd className="status-modal-value">
                  <Text as="span" variant="body-sm" weight="medium">
                    {getJobSourceLabel(selectedJob)} ·{" "}
                    {getJobOperationLabel(selectedJob)}
                  </Text>
                </dd>
              </div>

              <div className="status-modal-row">
                <dt className="status-modal-label">Started by</dt>
                <dd className="status-modal-value">
                  <Text as="span" variant="body-sm" weight="medium">
                    {getJobTriggerLabel(selectedJob)}
                  </Text>
                </dd>
              </div>

              {selectedJob.runtimeSeconds !== null ? (
                <div className="status-modal-row">
                  <dt className="status-modal-label">Duration</dt>
                  <dd className="status-modal-value">
                    <Text as="span" variant="body-sm" weight="medium">
                      {formatDurationSeconds(selectedJob.runtimeSeconds)}
                    </Text>
                  </dd>
                </div>
              ) : null}

              {selectedJob.finishedAt !== null ? (
                <div className="status-modal-row">
                  <dt className="status-modal-label">Finished</dt>
                  <dd
                    className="status-modal-value"
                    title={
                      formatEpochClock(selectedJob.finishedAt) ?? undefined
                    }
                  >
                    <Text as="span" variant="body-sm" weight="medium">
                      {formatEpochRelative(selectedJob.finishedAt)}
                    </Text>
                  </dd>
                </div>
              ) : selectedJob.startedAt !== null ? (
                <div className="status-modal-row">
                  <dt className="status-modal-label">Started</dt>
                  <dd
                    className="status-modal-value"
                    title={formatEpochClock(selectedJob.startedAt) ?? undefined}
                  >
                    <Text as="span" variant="body-sm" weight="medium">
                      {formatEpochRelative(selectedJob.startedAt)}
                    </Text>
                  </dd>
                </div>
              ) : null}
            </dl>

            {moreDetailEntries.length > 0 ? (
              <div className="queue-detail-more">
                <Button
                  variant="ghost"
                  size="sm"
                  fullWidth
                  leadingIcon={moreOpen ? CollapseIcon : ExpandIcon}
                  className="chunk-detail-toggle"
                  aria-expanded={moreOpen}
                  aria-controls={morePanelId}
                  onClick={() => setMoreOpen((prev) => !prev)}
                >
                  <span className="chunk-detail-toggle-label">
                    More details
                  </span>
                  <span className="chunk-detail-toggle-count">
                    {moreDetailEntries.length}
                  </span>
                </Button>

                {moreOpen ? (
                  <dl id={morePanelId} className="chunk-detail-list">
                    {moreDetailEntries.map((entry) => (
                      <div key={entry.label} className="chunk-detail-row">
                        <dt className="chunk-detail-label">{entry.label}</dt>
                        <dd className="chunk-detail-value">{entry.value}</dd>
                      </div>
                    ))}
                  </dl>
                ) : null}
              </div>
            ) : null}

            {selectedActions.length > 0 ? (
              <div className="queue-detail-actions">
                {selectedActions.map((item) => (
                  <Button
                    key={item.kind}
                    variant={
                      item.danger
                        ? "danger"
                        : item.kind === "retry" || item.kind === "resume"
                          ? "primary"
                          : "secondary"
                    }
                    size="md"
                    leadingIcon={item.icon}
                    disabled={busyJobId === selectedJob.id}
                    onClick={() => {
                      onJobAction(selectedJob, item.kind);
                      if (item.kind === "delete") {
                        closeDetails();
                      }
                    }}
                  >
                    {item.label}
                  </Button>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}
      </Modal>
    </section>
  );
}
