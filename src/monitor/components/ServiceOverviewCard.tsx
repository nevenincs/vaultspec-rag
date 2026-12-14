import { ArrowsClockwise, Pause, Play } from "@phosphor-icons/react";
import { formatBytes } from "../api/repositories";
import type {
  ServiceControlAction,
  ServiceStatusSnapshot,
} from "../api/status";
import { Button } from "./Button";
import { STATUS_ICONS } from "./iconography";
import { Text } from "./Text";

export interface ServiceOverviewCardProps {
  status: ServiceStatusSnapshot;
  totalStorageBytes: number | null;
  activeProjectCount: number;
  busyAction?: ServiceControlAction | null;
  refreshing?: boolean;
  onServiceAction: (action: ServiceControlAction) => void;
  onRefresh: () => void;
}

function statusHeading(status: ServiceStatusSnapshot): string {
  switch (status.runState) {
    case "loading":
      return "Checking service";
    case "running":
      return status.serving ? "Running" : "Getting ready";
    case "paused":
      return "Paused";
    case "starting":
      return "Starting";
    case "stopped":
      return "Offline";
  }
}

function statusDescription(status: ServiceStatusSnapshot): string {
  switch (status.runState) {
    case "loading":
      return "Checking availability and recent activity.";
    case "running":
      return status.serving
        ? "Ready to search and keep your projects up to date."
        : "Preparing search models. Searches may take a moment.";
    case "paused":
      return "Search and live updates are paused until resumed.";
    case "starting":
      return "Starting up and loading search models.";
    case "stopped":
      return "The search service is not running right now.";
  }
}

function statusTone(
  status: ServiceStatusSnapshot,
): "ok" | "warn" | "error" | "muted" {
  if (status.runState === "loading") return "muted";
  if (status.runState === "stopped") return "error";
  if (status.errorCount > 0) return "error";
  if (
    !status.serving ||
    status.runState === "paused" ||
    status.runState === "starting"
  ) {
    return "warn";
  }
  return "ok";
}

function searchReadyLabel(status: ServiceStatusSnapshot): string {
  if (status.runState === "loading") return "—";
  if (status.runState === "stopped") return "Offline";
  if (status.runState === "paused") return "Paused";
  if (status.runState === "starting") return "Starting";
  return status.serving ? "Ready" : "Warming up";
}

function formatMetricCount(value: number | null, hasMore = false): string {
  if (value === null) return "—";
  return hasMore ? `${value}+` : String(value);
}

export function ServiceOverviewCard({
  status,
  totalStorageBytes,
  activeProjectCount,
  busyAction = null,
  refreshing = false,
  onServiceAction,
  onRefresh,
}: ServiceOverviewCardProps) {
  const tone = statusTone(status);
  const hasIssues = status.errorCount > 0;
  const issueText = hasIssues
    ? `${status.errorCount} ${status.errorCount === 1 ? "issue" : "issues"}`
    : "Healthy";

  const HealthyIcon = STATUS_ICONS.healthy;
  const ErrorIcon = STATUS_ICONS.error;
  const StorageIcon = STATUS_ICONS.storage;
  const busy = busyAction !== null;

  return (
    <section className="status-card" aria-label="Service overview">
      <div className="status-overview-header">
        <div className="status-overview-identity">
          <div className="status-overview-title-row">
            <span
              className={`status-dot status-dot--${tone}`}
              aria-hidden="true"
            />
            <Text as="h2" variant="heading-md" weight="semibold">
              {statusHeading(status)}
            </Text>
          </div>
          <Text variant="body-sm" tone="secondary">
            {statusDescription(status)}
          </Text>
        </div>

        <div className="status-overview-actions">
          {status.runState === "stopped" ? (
            <Button
              variant="primary"
              size="sm"
              leadingIcon={Play}
              disabled={busy}
              onClick={() => onServiceAction("start")}
            >
              {busyAction === "start" ? "Starting…" : "Start"}
            </Button>
          ) : null}

          {status.runState === "paused" ? (
            <Button
              variant="primary"
              size="sm"
              leadingIcon={Play}
              disabled={busy}
              onClick={() => onServiceAction("resume")}
            >
              {busyAction === "resume" ? "Resuming…" : "Resume"}
            </Button>
          ) : null}

          {status.runState === "running" || status.runState === "starting" ? (
            <Button
              variant="secondary"
              size="sm"
              leadingIcon={Pause}
              disabled={busy}
              onClick={() => onServiceAction("pause")}
            >
              {busyAction === "pause" ? "Pausing…" : "Pause"}
            </Button>
          ) : null}

          {status.runState !== "stopped" && status.runState !== "loading" ? (
            <Button
              variant="secondary"
              size="sm"
              leadingIcon={ArrowsClockwise}
              disabled={busy}
              onClick={() => onServiceAction("restart")}
            >
              {busyAction === "restart" ? "Restarting…" : "Restart"}
            </Button>
          ) : null}

          <Button
            variant="ghost"
            size="sm"
            leadingIcon={ArrowsClockwise}
            disabled={refreshing || busy}
            onClick={onRefresh}
          >
            {refreshing ? "Refreshing…" : "Refresh"}
          </Button>
        </div>
      </div>

      <div className="status-overview-metrics">
        <div className="status-metric">
          <Text variant="caption" tone="muted">
            Search
          </Text>
          <Text
            variant="body-sm"
            weight="semibold"
            className="status-metric-value"
          >
            {searchReadyLabel(status)}
          </Text>
        </div>

        <div className="status-metric">
          <Text variant="caption" tone="muted">
            Projects
          </Text>
          <Text
            variant="body-sm"
            weight="semibold"
            className="status-metric-value"
          >
            {activeProjectCount}
          </Text>
        </div>

        <div className="status-metric">
          <Text variant="caption" tone="muted">
            Updates (24h)
          </Text>
          <Text
            variant="body-sm"
            weight="semibold"
            className="status-metric-value"
          >
            {formatMetricCount(status.indexing24h)}
          </Text>
        </div>

        <div className="status-metric">
          <Text variant="caption" tone="muted">
            Searches (24h)
          </Text>
          <Text
            variant="body-sm"
            weight="semibold"
            className="status-metric-value"
          >
            {formatMetricCount(status.searches24h, status.searches24hHasMore)}
          </Text>
        </div>

        <div className="status-metric">
          <Text variant="caption" tone="muted">
            Health
          </Text>
          <Text
            variant="body-sm"
            weight="semibold"
            tone={hasIssues ? "danger" : "primary"}
            className="status-metric-value"
          >
            {hasIssues ? (
              <ErrorIcon size="0.9375rem" weight="fill" aria-hidden="true" />
            ) : (
              <HealthyIcon
                size="0.9375rem"
                weight="regular"
                aria-hidden="true"
              />
            )}
            <span>{issueText}</span>
          </Text>
        </div>

        <div className="status-metric">
          <Text variant="caption" tone="muted">
            Storage used
          </Text>
          <div className="status-metric-value">
            <span
              className={`storage-pill${totalStorageBytes === null ? " storage-pill--muted" : ""}`}
            >
              <StorageIcon
                size="0.8125rem"
                weight="regular"
                aria-hidden="true"
              />
              <span>{formatBytes(totalStorageBytes)}</span>
            </span>
          </div>
        </div>
      </div>
    </section>
  );
}
