import { useState } from "react";
import type { ServiceStatusSnapshot } from "../api/status";
import { Button } from "./Button";
import { STATUS_ICONS } from "./iconography";
import { Modal } from "./Modal";
import { Text } from "./Text";

export interface HeaderStatusBarProps {
  status: ServiceStatusSnapshot;
}

function runLabel(status: ServiceStatusSnapshot): string {
  switch (status.runState) {
    case "loading":
      return "Checking";
    case "running":
      return "Running";
    case "paused":
      return "Paused";
    case "starting":
      return "Starting";
    case "stopped":
      return "Stopped";
  }
}

function servingLabel(status: ServiceStatusSnapshot): string {
  if (status.runState === "loading") return "—";
  if (status.runState === "stopped") return "Offline";
  return status.serving ? "Serving" : "Not serving";
}

function statusSummary(status: ServiceStatusSnapshot): string {
  if (status.runState === "loading") return "Checking…";
  if (status.runState === "stopped") return "Stopped";
  if (status.runState === "paused") return "Paused";
  if (status.runState === "starting") return "Starting";
  return status.serving ? "Serving" : "Running · Not serving";
}

function dotTone(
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

function formatCount(value: number | null, hasMore = false): string {
  if (value === null) return "—";
  return hasMore ? `${value}+` : String(value);
}

export function HeaderStatusBar({ status }: HeaderStatusBarProps) {
  const [open, setOpen] = useState(false);

  const tone = dotTone(status);
  const serviceText = runLabel(status);
  const servingText = servingLabel(status);
  const summaryText = statusSummary(status);
  const hasErrors = status.errorCount > 0;
  const errorText = hasErrors
    ? `${status.errorCount} ${status.errorCount === 1 ? "error" : "errors"}`
    : "No errors";

  const indexedText = formatCount(status.indexing24h);
  const searchesText = formatCount(
    status.searches24h,
    status.searches24hHasMore,
  );

  const HealthyIcon = STATUS_ICONS.healthy;
  const ErrorIcon = STATUS_ICONS.error;
  const IndexingIcon = STATUS_ICONS.indexing;
  const SearchIcon = STATUS_ICONS.search;

  return (
    <>
      <Button
        variant="ghost"
        size="sm"
        className="status-bar"
        aria-label={`Service status: ${serviceText}, ${servingText}, ${errorText}, ${indexedText} indexed and ${searchesText} searches in the last 24 hours`}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
      >
        <span className="status-bar-group">
          <span
            className={`status-dot status-dot--${tone}`}
            aria-hidden="true"
          />
          <span className="status-bar-state">{summaryText}</span>
        </span>

        <span className="status-bar-group status-bar-telemetry">
          <span
            className={`status-bar-item status-bar-health${hasErrors ? " has-errors" : ""}`}
            title={errorText}
          >
            {hasErrors ? (
              <ErrorIcon size="0.9375rem" weight="fill" aria-hidden="true" />
            ) : (
              <HealthyIcon
                size="0.9375rem"
                weight="regular"
                aria-hidden="true"
              />
            )}
            <span className={hasErrors ? undefined : "status-bar-desktop-only"}>
              {hasErrors ? errorText : "No errors"}
            </span>
          </span>

          <span
            className="status-bar-item"
            title="Indexing jobs in the last 24 hours"
          >
            <IndexingIcon
              size="0.9375rem"
              weight="regular"
              aria-hidden="true"
            />
            <span className="status-bar-num">{indexedText}</span>
            <span className="status-bar-label status-bar-desktop-only">
              indexed
            </span>
          </span>

          <span
            className="status-bar-item"
            title="Searches in the last 24 hours"
          >
            <SearchIcon size="0.9375rem" weight="regular" aria-hidden="true" />
            <span className="status-bar-num">{searchesText}</span>
            <span className="status-bar-label status-bar-desktop-only">
              searches
            </span>
          </span>

          <span className="status-bar-window status-bar-desktop-only">24h</span>
        </span>
      </Button>

      <Modal
        open={open}
        onClose={() => setOpen(false)}
        title="Service overview"
        description="Live summary of service availability, health, and 24-hour activity."
        size="sm"
      >
        <dl className="status-modal-grid">
          <div className="status-modal-row">
            <dt className="status-modal-label">Service</dt>
            <dd className="status-modal-value">
              <span
                className={`status-dot status-dot--${tone}`}
                aria-hidden="true"
              />
              <Text as="span" variant="body-sm" weight="semibold">
                {serviceText}
              </Text>
            </dd>
          </div>

          <div className="status-modal-row">
            <dt className="status-modal-label">Serving</dt>
            <dd className="status-modal-value">
              <Text as="span" variant="body-sm" weight="semibold">
                {servingText}
              </Text>
            </dd>
          </div>

          <div className="status-modal-row">
            <dt className="status-modal-label">Errors</dt>
            <dd className="status-modal-value">
              <Text
                as="span"
                variant="body-sm"
                weight="semibold"
                tone={hasErrors ? "danger" : "primary"}
              >
                {errorText}
              </Text>
            </dd>
          </div>

          <div className="status-modal-row">
            <dt className="status-modal-label">Indexing jobs (24h)</dt>
            <dd className="status-modal-value">
              <Text as="span" variant="body-sm" weight="semibold">
                {indexedText}
              </Text>
            </dd>
          </div>

          <div className="status-modal-row">
            <dt className="status-modal-label">Searches (24h)</dt>
            <dd className="status-modal-value">
              <Text as="span" variant="body-sm" weight="semibold">
                {searchesText}
              </Text>
            </dd>
          </div>
        </dl>
      </Modal>
    </>
  );
}
