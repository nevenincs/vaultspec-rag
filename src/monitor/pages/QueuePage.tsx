import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import {
  fetchJobsSnapshot,
  getJobTitle,
  runJobAction,
  type JobActionKind,
  type JobRecord,
  type JobsSnapshot,
} from "../api/jobs";
import type { ServiceStatusSnapshot } from "../api/status";
import { QueueList } from "../components/QueueList";

export interface QueuePageProps {
  serviceStatus: ServiceStatusSnapshot;
  onRefreshServiceStatus: () => void;
}

const EMPTY_SNAPSHOT: JobsSnapshot = {
  jobs: [],
  summary: {
    total: 0,
    active: 0,
    working: 0,
    waiting: 0,
    paused: 0,
    completed: 0,
    failed: 0,
  },
  total: 0,
  hasMore: false,
  updatedAt: 0,
};

export function QueuePage({
  serviceStatus,
  onRefreshServiceStatus,
}: QueuePageProps) {
  const [snapshot, setSnapshot] = useState<JobsSnapshot>(EMPTY_SNAPSHOT);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busyJobId, setBusyJobId] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const loadedOnceRef = useRef(false);

  const hasActiveWork = snapshot.summary.active > 0;
  const pollIntervalMs = hasActiveWork ? 2500 : 8000;

  const triggerReload = useCallback((showSpinner = false) => {
    if (showSpinner) setRefreshing(true);
    setError(null);
    setReloadTick((prev) => prev + 1);
  }, []);

  useEffect(() => {
    let active = true;
    let controller: AbortController | null = null;

    const load = (initial: boolean) => {
      controller?.abort();
      controller = new AbortController();
      const { signal } = controller;

      if (initial && !loadedOnceRef.current) {
        setLoading(true);
      }

      fetchJobsSnapshot(signal)
        .then((next) => {
          if (!active || signal.aborted) return;
          setSnapshot(next);
          setError(null);
          loadedOnceRef.current = true;
          setLoading(false);
          setRefreshing(false);
        })
        .catch((err: unknown) => {
          if (!active || signal.aborted) return;
          const message =
            err instanceof Error ? err.message : "Could not load queue.";
          setError(message);
          setLoading(false);
          setRefreshing(false);
        });
    };

    load(true);
    const interval = window.setInterval(() => load(false), pollIntervalMs);
    const onHashChange = () => {
      if (window.location.hash.startsWith("#capability=")) {
        load(false);
      }
    };
    window.addEventListener("hashchange", onHashChange);

    return () => {
      active = false;
      window.clearInterval(interval);
      window.removeEventListener("hashchange", onHashChange);
      controller?.abort();
    };
  }, [pollIntervalMs, reloadTick]);

  const handleRefresh = useCallback(() => {
    onRefreshServiceStatus();
    triggerReload(true);
  }, [onRefreshServiceStatus, triggerReload]);

  const handleJobAction = useCallback(
    async (job: JobRecord, action: JobActionKind) => {
      const name = getJobTitle(job);
      setBusyJobId(job.id);
      try {
        const result = await runJobAction(job, action);
        if (result.ok) {
          toast.success(
            action === "delete"
              ? `Removed ${name} from queue`
              : `${name}: ${result.message}`,
          );
        } else {
          toast.error(`Could not ${action} ${name}`, {
            description: result.message,
            duration: 7000,
          });
        }
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Queue action failed.";
        toast.error(`Could not ${action} ${name}`, {
          description: message,
          duration: 7000,
        });
      } finally {
        setBusyJobId(null);
        onRefreshServiceStatus();
        triggerReload(false);
      }
    },
    [onRefreshServiceStatus, triggerReload],
  );

  return (
    <div className="queue-page">
      <div className="queue-page-inner">
        <QueueList
          jobs={snapshot.jobs}
          summary={snapshot.summary}
          serviceStatus={serviceStatus}
          loading={loading}
          refreshing={refreshing}
          error={error}
          busyJobId={busyJobId}
          onRefresh={handleRefresh}
          onJobAction={(job, action) => void handleJobAction(job, action)}
        />
      </div>
    </div>
  );
}
