import { authHeaders, pathBasename, projectDisplayName } from "./repositories";

export type JobFilterCategory =
  "all" | "active" | "waiting" | "paused" | "completed" | "failed";

export type JobSortOption =
  "priority" | "newest" | "updated" | "project" | "status";

export type JobActionKind = "pause" | "resume" | "cancel" | "retry" | "delete";

export type JobStatusTone = "ok" | "warn" | "error" | "muted";

export interface JobCapabilities {
  pausable: boolean;
  resumable: boolean;
  cancellable: boolean;
  retryable: boolean;
  deletable: boolean;
}

export interface JobProgress {
  step: string | null;
  completed: number | null;
  total: number | null;
  lastUpdated: number | null;
}

export interface JobConfirmedChunkProgress {
  completed: number | null;
  lastUpdated: number | null;
}

export interface JobRecord {
  id: string;
  revision: number | null;
  state: string;
  phase: string;
  desiredState: string | null;
  source: string;
  kind: string | null;
  trigger: string;
  projectRoot: string | null;
  requestedMode: string | null;
  effectiveMode: string | null;
  waitingOn: "admission" | "writer" | null;
  queuePosition: number | null;
  stalled: boolean;
  degradation: "healthy" | "degraded" | "stalled" | null;
  capabilities: JobCapabilities;
  progress: JobProgress | null;
  confirmedChunkProgress: JobConfirmedChunkProgress | null;
  estimatedRemainingSeconds: number | null;
  runtimeSeconds: number | null;
  createdAt: number | null;
  startedAt: number | null;
  finishedAt: number | null;
  stateChangedAt: number | null;
  result: string | null;
  errorKind: string | null;
  remediation: string | null;
  attempt: number;
}

export interface JobsSummary {
  total: number;
  active: number;
  working: number;
  waiting: number;
  paused: number;
  completed: number;
  failed: number;
}

export interface JobsSnapshot {
  jobs: JobRecord[];
  summary: JobsSummary;
  total: number;
  hasMore: boolean;
  updatedAt: number;
}

export interface JobStatusPresentation {
  category: Exclude<JobFilterCategory, "all">;
  label: string;
  tone: JobStatusTone;
  spinning: boolean;
  hint: string | null;
}

export interface JobProgressPresentation {
  percent: number | null;
  indeterminate: boolean;
  tone: JobStatusTone;
  label: string;
  stageLabel: string | null;
}

function asObject(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function parseJobRecord(raw: unknown): JobRecord | null {
  const obj = asObject(raw);
  const id = asString(obj.id);
  if (!id) return null;

  const spec = asObject(obj.spec);
  const initiator = asObject(obj.initiator);
  const capabilitiesRaw = asObject(obj.capabilities);
  const progressRaw = obj.progress ? asObject(obj.progress) : null;
  const confirmedRaw = obj.confirmed_chunk_progress
    ? asObject(obj.confirmed_chunk_progress)
    : null;
  const resilience = asObject(obj.resilience);

  const state = (asString(obj.state) ?? "unknown").toLowerCase();
  const phase = (asString(obj.phase) ?? state).toLowerCase();
  const waitingRaw = asString(obj.waiting_on)?.toLowerCase();
  const waitingOn =
    waitingRaw === "admission" || waitingRaw === "writer" ? waitingRaw : null;
  const degradationRaw = asString(obj.degradation)?.toLowerCase();
  const degradation =
    degradationRaw === "healthy" ||
    degradationRaw === "degraded" ||
    degradationRaw === "stalled"
      ? degradationRaw
      : null;

  return {
    id,
    revision: asNumber(obj.revision),
    state,
    phase,
    desiredState: asString(obj.desired_state)?.toLowerCase() ?? null,
    source: (
      asString(spec.source) ??
      asString(obj.source) ??
      "index"
    ).toLowerCase(),
    kind:
      (asString(spec.operation) ?? asString(obj.kind) ?? null)?.toLowerCase() ??
      null,
    trigger: (
      asString(obj.trigger) ??
      asString(initiator.kind) ??
      "manual"
    ).toLowerCase(),
    projectRoot:
      asString(spec.project_root) ??
      asString(obj.project_root) ??
      asString(initiator.project_root),
    requestedMode:
      asString(spec.requested_mode)?.toLowerCase() ??
      asString(spec.mode)?.toLowerCase() ??
      null,
    effectiveMode:
      asString(spec.effective_mode)?.toLowerCase() ??
      asString(spec.mode)?.toLowerCase() ??
      null,
    waitingOn,
    queuePosition: asNumber(obj.queue_position),
    stalled: obj.stalled === true,
    degradation,
    capabilities: {
      pausable: capabilitiesRaw.pausable === true,
      resumable: capabilitiesRaw.resumable === true,
      cancellable: capabilitiesRaw.cancellable === true,
      retryable: capabilitiesRaw.retryable === true,
      deletable: capabilitiesRaw.deletable === true,
    },
    progress: progressRaw
      ? {
          step: asString(progressRaw.step)?.toLowerCase() ?? null,
          completed: asNumber(progressRaw.completed),
          total: asNumber(progressRaw.total),
          lastUpdated: asNumber(progressRaw.last_updated),
        }
      : null,
    confirmedChunkProgress: confirmedRaw
      ? {
          completed: asNumber(confirmedRaw.completed),
          lastUpdated: asNumber(confirmedRaw.last_updated),
        }
      : null,
    estimatedRemainingSeconds: asNumber(obj.estimated_remaining_seconds),
    runtimeSeconds: asNumber(obj.runtime_seconds),
    createdAt: asNumber(obj.created_at),
    startedAt: asNumber(obj.started_at),
    finishedAt: asNumber(obj.finished_at),
    stateChangedAt: asNumber(obj.state_changed_at),
    result: asString(obj.result),
    errorKind: asString(obj.error_kind),
    remediation: asString(resilience.remediation),
    attempt: asNumber(obj.attempt) ?? 1,
  };
}

export function computeJobsSummary(
  jobs: ReadonlyArray<JobRecord>,
): JobsSummary {
  let active = 0;
  let working = 0;
  let waiting = 0;
  let paused = 0;
  let completed = 0;
  let failed = 0;

  for (const job of jobs) {
    const status = getJobStatusPresentation(job);
    switch (status.category) {
      case "active":
        active += 1;
        working += 1;
        break;
      case "waiting":
        active += 1;
        waiting += 1;
        break;
      case "paused":
        paused += 1;
        break;
      case "completed":
        completed += 1;
        break;
      case "failed":
        failed += 1;
        break;
    }
  }

  return {
    total: jobs.length,
    active,
    working,
    waiting,
    paused,
    completed,
    failed,
  };
}

export async function fetchJobsSnapshot(
  signal?: AbortSignal,
): Promise<JobsSnapshot> {
  const response = await fetch("/api/monitor/jobs?limit=200", {
    headers: authHeaders(),
    signal,
  });

  if (!response.ok) {
    let message = `Could not load queue (${response.status}).`;
    try {
      const body = asObject(await response.json());
      const detail = asString(body.message) ?? asString(body.detail);
      if (detail) message = detail;
    } catch {
      // Non-JSON error body.
    }
    throw new Error(message);
  }

  const payload = asObject(await response.json());
  const rawJobs = Array.isArray(payload.jobs) ? payload.jobs : [];
  const jobs = rawJobs
    .map(parseJobRecord)
    .filter((item): item is JobRecord => item !== null);

  return {
    jobs,
    summary: computeJobsSummary(jobs),
    total: asNumber(payload.total) ?? jobs.length,
    hasMore: payload.has_more === true,
    updatedAt: Date.now(),
  };
}

export async function runJobAction(
  job: JobRecord,
  action: JobActionKind,
): Promise<{ ok: boolean; message: string }> {
  const encodedId = encodeURIComponent(job.id);
  let url: string;
  let method: "PUT" | "POST" | "DELETE";
  let body: string | undefined;

  if (action === "pause" || action === "resume" || action === "cancel") {
    url = `/api/monitor/jobs/${encodedId}/desired-state`;
    method = "PUT";
    body = JSON.stringify({
      state:
        action === "pause"
          ? "paused"
          : action === "resume"
            ? "running"
            : "cancelled",
      mode: "graceful",
      ...(job.revision !== null ? { expected_revision: job.revision } : {}),
    });
  } else if (action === "retry") {
    url = `/api/monitor/jobs/${encodedId}/retry`;
    method = "POST";
    body = JSON.stringify({
      initiator: { kind: "monitor", command: "monitor_retry" },
    });
  } else {
    url = `/api/monitor/jobs/${encodedId}`;
    method = "DELETE";
    body = undefined;
  }

  const response = await fetch(url, {
    method,
    headers: authHeaders(body !== undefined),
    body,
  });

  let payload: Record<string, unknown> = {};
  try {
    payload = asObject(await response.json());
  } catch {
    // Non-JSON error body.
  }

  const fallbackMessage =
    action === "pause"
      ? "Update paused."
      : action === "resume"
        ? "Update resumed."
        : action === "cancel"
          ? "Cancellation requested."
          : action === "retry"
            ? "Retry started."
            : "Removed from queue.";

  const message =
    asString(payload.message) ??
    asString(asObject(payload.data).message) ??
    (response.ok ? fallbackMessage : `Action failed (${response.status}).`);

  if (!response.ok || payload.ok === false) {
    return { ok: false, message };
  }

  return { ok: true, message };
}

export function getJobTitle(job: JobRecord): string {
  if (job.projectRoot) {
    return projectDisplayName(job.projectRoot) || pathBasename(job.projectRoot);
  }
  if (job.source === "maintenance" || job.kind === "maintenance") {
    return "Storage cleanup";
  }
  return "Index update";
}

export function getJobSourceLabel(job: JobRecord): string {
  switch (job.source) {
    case "code":
    case "codebase":
      return "Code";
    case "vault":
      return "Vault";
    case "document":
      return "Documents";
    case "maintenance":
      return "Storage";
    default:
      return "Index";
  }
}

export function getJobOperationLabel(job: JobRecord): string {
  if (job.source === "maintenance" || job.kind === "maintenance") {
    return "Cleanup";
  }
  if (job.effectiveMode === "rebuild" || job.requestedMode === "rebuild") {
    return "Full rebuild";
  }
  if (job.trigger === "watcher") {
    return "Automatic update";
  }
  if (job.trigger === "schedule") {
    return "Scheduled update";
  }
  return "Update";
}

export function getJobTriggerLabel(job: JobRecord): string {
  switch (job.trigger) {
    case "watcher":
      return "Automatic";
    case "schedule":
      return "Scheduled";
    default:
      return "Manual";
  }
}

export function getJobSubtitle(job: JobRecord): string {
  return `${getJobSourceLabel(job)} · ${getJobOperationLabel(job)}`;
}

export function getJobStatusPresentation(
  job: JobRecord,
): JobStatusPresentation {
  if (job.state === "running") {
    if (job.waitingOn === "admission") {
      return {
        category: "waiting",
        label:
          job.queuePosition !== null
            ? `Waiting (#${job.queuePosition})`
            : "Waiting",
        tone: "warn",
        spinning: false,
        hint: "Waiting for an open processing slot.",
      };
    }
    if (job.waitingOn === "writer") {
      return {
        category: "waiting",
        label: "Waiting to save",
        tone: "warn",
        spinning: false,
        hint: "Waiting for another update on this project to finish saving.",
      };
    }
    if (job.stalled || job.degradation === "stalled") {
      return {
        category: "active",
        label: "Not responding",
        tone: "error",
        spinning: false,
        hint: "No recent progress has been reported.",
      };
    }
    if (job.degradation === "degraded") {
      return {
        category: "active",
        label: "Running slowly",
        tone: "warn",
        spinning: true,
        hint: "Processing is taking longer than usual.",
      };
    }
    return {
      category: "active",
      label: "Running",
      tone: "ok",
      spinning: true,
      hint: null,
    };
  }

  if (job.state === "queued") {
    return {
      category: "waiting",
      label: "Queued",
      tone: "muted",
      spinning: false,
      hint: "Ready to run next.",
    };
  }

  if (job.state === "pausing") {
    return {
      category: "paused",
      label: "Pausing…",
      tone: "warn",
      spinning: true,
      hint: "Finishing the current batch before pausing.",
    };
  }

  if (job.state === "paused") {
    return {
      category: "paused",
      label: "Paused",
      tone: "warn",
      spinning: false,
      hint: "Paused until resumed.",
    };
  }

  if (job.state === "cancelling") {
    return {
      category: "active",
      label: "Stopping…",
      tone: "warn",
      spinning: true,
      hint: "Stopping safely.",
    };
  }

  if (job.state === "succeeded") {
    if (job.phase === "skipped") {
      return {
        category: "completed",
        label: "Up to date",
        tone: "ok",
        spinning: false,
        hint: "Everything was already up to date.",
      };
    }
    if (job.phase === "superseded") {
      return {
        category: "completed",
        label: "Replaced",
        tone: "muted",
        spinning: false,
        hint: "Replaced by a newer update.",
      };
    }
    return {
      category: "completed",
      label: "Completed",
      tone: "ok",
      spinning: false,
      hint: null,
    };
  }

  if (job.state === "failed") {
    return {
      category: "failed",
      label: "Failed",
      tone: "error",
      spinning: false,
      hint: job.remediation ?? "The update could not finish.",
    };
  }

  if (job.state === "interrupted") {
    return {
      category: "failed",
      label: "Interrupted",
      tone: "error",
      spinning: false,
      hint: "Stopped before finishing.",
    };
  }

  if (job.state === "cancelled") {
    return {
      category: "completed",
      label: "Cancelled",
      tone: "muted",
      spinning: false,
      hint: "Stopped before finishing.",
    };
  }

  return {
    category: "completed",
    label: "Finished",
    tone: "muted",
    spinning: false,
    hint: null,
  };
}

function humanizeStepLabel(step: string | null, source: string): string | null {
  if (!step) return null;
  const noun =
    source === "code" || source === "codebase"
      ? "code"
      : source === "vault"
        ? "notes"
        : source === "document"
          ? "documents"
          : "files";

  switch (step) {
    case "queued":
      return "Waiting in line";
    case "discover":
      return "Scanning files";
    case "chunk":
      return "Reading files";
    case "delete removed":
      return "Removing old entries";
    case "embed":
    case "chunk + embed":
    case "embed + upsert chunks":
    case "embed + upsert documents":
      return `Indexing ${noun}`;
    case "index":
    case "upsert":
      return "Saving index";
    default:
      return "Updating";
  }
}

export function getJobProgressPresentation(
  job: JobRecord,
): JobProgressPresentation {
  const status = getJobStatusPresentation(job);
  const completed = job.progress?.completed ?? null;
  const total = job.progress?.total ?? null;
  const stageLabel = humanizeStepLabel(job.progress?.step ?? null, job.source);

  const ratioPercent =
    completed !== null && total !== null && total > 0
      ? Math.min(100, Math.max(0, Math.round((completed / total) * 100)))
      : null;

  if (job.state === "succeeded") {
    return {
      percent: 100,
      indeterminate: false,
      tone: job.phase === "superseded" ? "muted" : "ok",
      label: job.phase === "skipped" ? "Up to date" : "100%",
      stageLabel:
        job.phase === "skipped"
          ? "No changes needed"
          : job.phase === "superseded"
            ? "Replaced by newer update"
            : "Finished",
    };
  }

  if (job.state === "queued" || job.waitingOn !== null) {
    return {
      percent: 0,
      indeterminate: false,
      tone: status.tone,
      label:
        job.queuePosition !== null
          ? `#${job.queuePosition} in line`
          : "Waiting",
      stageLabel: status.hint ?? "Waiting to start",
    };
  }

  if (job.state === "paused" || job.state === "pausing") {
    const label =
      ratioPercent !== null
        ? `${ratioPercent}%`
        : completed !== null
          ? `${completed.toLocaleString()} done`
          : "Paused";
    return {
      percent: ratioPercent ?? 0,
      indeterminate: false,
      tone: "warn",
      label,
      stageLabel: stageLabel ?? "Paused",
    };
  }

  if (job.state === "failed" || job.state === "interrupted") {
    return {
      percent: ratioPercent ?? 100,
      indeterminate: false,
      tone: "error",
      label: ratioPercent !== null ? `${ratioPercent}%` : status.label,
      stageLabel: stageLabel ?? status.label,
    };
  }

  if (job.state === "cancelled") {
    return {
      percent: ratioPercent ?? 0,
      indeterminate: false,
      tone: "muted",
      label: ratioPercent !== null ? `${ratioPercent}%` : "Cancelled",
      stageLabel: "Cancelled",
    };
  }

  if (ratioPercent !== null) {
    return {
      percent: ratioPercent,
      indeterminate: false,
      tone: status.tone,
      label: `${ratioPercent}%`,
      stageLabel:
        completed !== null && total !== null
          ? `${stageLabel ?? "Updating"} · ${completed.toLocaleString()} of ${total.toLocaleString()}`
          : stageLabel,
    };
  }

  const confirmedCount = job.confirmedChunkProgress?.completed ?? null;
  const count =
    confirmedCount && confirmedCount > 0 ? confirmedCount : completed;
  return {
    percent: null,
    indeterminate: true,
    tone: status.tone,
    label:
      count !== null && count > 0
        ? `${count.toLocaleString()} items`
        : (stageLabel ?? "In progress"),
    stageLabel: stageLabel ?? "In progress",
  };
}

const RESULT_SUMMARY_RE =
  /^\+(?<added>\d+)\s+\/(?<updated>\d+)\s+-(?<removed>\d+)(?:\s+\((?<durationMs>\d+)ms\))?(?:\s+~(?<skipped>\d+))?$/;

export function formatJobResultSummary(job: JobRecord): string | null {
  if (job.state === "succeeded" && job.phase === "skipped") {
    return "No changes since the last update.";
  }
  if (job.state === "succeeded" && job.phase === "superseded") {
    return "Completed by a newer update.";
  }
  if (!job.result) return null;

  const match = RESULT_SUMMARY_RE.exec(job.result.trim());
  if (match?.groups) {
    const added = Number(match.groups.added);
    const updated = Number(match.groups.updated);
    const removed = Number(match.groups.removed);
    const parts: string[] = [];
    if (added > 0) parts.push(`${added.toLocaleString()} added`);
    if (updated > 0) parts.push(`${updated.toLocaleString()} updated`);
    if (removed > 0) parts.push(`${removed.toLocaleString()} removed`);
    if (parts.length === 0) return "No changes needed.";
    return parts.join(", ");
  }

  return job.result;
}

export function formatDurationSeconds(seconds: number | null): string | null {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) {
    return null;
  }
  if (seconds < 1) return "< 1s";
  const rounded = Math.round(seconds);
  if (rounded < 60) return `${rounded}s`;
  const mins = Math.floor(rounded / 60);
  const secs = rounded % 60;
  if (mins < 60) return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`;
}

export function formatEpochRelative(
  epochSeconds: number | null,
): string | null {
  if (epochSeconds === null || !Number.isFinite(epochSeconds)) {
    return null;
  }
  const diffSeconds = Math.max(0, Math.floor(Date.now() / 1000 - epochSeconds));
  if (diffSeconds < 45) return "Just now";
  const minutes = Math.floor(diffSeconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

export function formatEpochClock(epochSeconds: number | null): string | null {
  if (epochSeconds === null || !Number.isFinite(epochSeconds)) {
    return null;
  }
  return new Date(epochSeconds * 1000).toLocaleString();
}

export function jobUpdatedTimestamp(job: JobRecord): number {
  return (
    job.progress?.lastUpdated ??
    job.stateChangedAt ??
    job.finishedAt ??
    job.startedAt ??
    job.createdAt ??
    0
  );
}

function jobPriorityRank(job: JobRecord): number {
  if (job.state === "pausing" || job.state === "cancelling") return 0;
  if (job.state === "running" && job.waitingOn === null) return 1;
  if (job.state === "running" && job.waitingOn !== null) return 2;
  if (job.state === "queued") return 3;
  if (job.state === "paused") return 4;
  if (job.state === "failed" || job.state === "interrupted") return 5;
  if (job.state === "cancelled") return 6;
  return 7;
}

export function matchesJobFilter(
  job: JobRecord,
  filter: JobFilterCategory,
): boolean {
  if (filter === "all") return true;
  const presentation = getJobStatusPresentation(job);
  if (filter === "active") {
    return (
      presentation.category === "active" || presentation.category === "waiting"
    );
  }
  return presentation.category === filter;
}

export function filterAndSortJobs(
  jobs: ReadonlyArray<JobRecord>,
  options: {
    search: string;
    filter: JobFilterCategory;
    sort: JobSortOption;
  },
): JobRecord[] {
  const needle = options.search.trim().toLowerCase();

  const filtered = jobs.filter((job) => {
    if (!matchesJobFilter(job, options.filter)) return false;
    if (!needle) return true;
    const status = getJobStatusPresentation(job);
    const haystack = [
      getJobTitle(job),
      getJobSubtitle(job),
      status.label,
      job.projectRoot ?? "",
      job.id,
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(needle);
  });

  const sorted = [...filtered];
  sorted.sort((a, b) => {
    switch (options.sort) {
      case "priority": {
        const rankDiff = jobPriorityRank(a) - jobPriorityRank(b);
        if (rankDiff !== 0) return rankDiff;
        return jobUpdatedTimestamp(b) - jobUpdatedTimestamp(a);
      }
      case "newest": {
        const aTime = a.createdAt ?? a.startedAt ?? 0;
        const bTime = b.createdAt ?? b.startedAt ?? 0;
        return bTime - aTime;
      }
      case "updated":
        return jobUpdatedTimestamp(b) - jobUpdatedTimestamp(a);
      case "project": {
        const titleDiff = getJobTitle(a).localeCompare(getJobTitle(b));
        if (titleDiff !== 0) return titleDiff;
        return jobUpdatedTimestamp(b) - jobUpdatedTimestamp(a);
      }
      case "status": {
        const statusDiff = getJobStatusPresentation(a).label.localeCompare(
          getJobStatusPresentation(b).label,
        );
        if (statusDiff !== 0) return statusDiff;
        return jobUpdatedTimestamp(b) - jobUpdatedTimestamp(a);
      }
    }
  });

  return sorted;
}
