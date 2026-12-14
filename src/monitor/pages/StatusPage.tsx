import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import {
  enrollRepository,
  fetchRepositories,
  normalizeRootKey,
  pathBasename,
  removeRepository,
  setRepositoryLiveUpdates,
  updateRepository,
  type RepositoryRecord,
} from "../api/repositories";
import {
  fetchActiveJobRoots,
  fetchStorageSummary,
  runServiceAction,
  type ServiceControlAction,
  type ServiceStatusSnapshot,
  type StorageSummarySnapshot,
} from "../api/status";
import { AddWorkspaceRow } from "../components/AddWorkspaceRow";
import { RepositoryStatusList } from "../components/RepositoryStatusList";
import { ServiceOverviewCard } from "../components/ServiceOverviewCard";

export interface StatusPageProps {
  serviceStatus: ServiceStatusSnapshot;
  onRefreshServiceStatus: () => void;
}

const EMPTY_STORAGE: StorageSummarySnapshot = {
  available: false,
  totalBytes: null,
  byPrefix: {},
  byRoot: {},
};

export function StatusPage({
  serviceStatus,
  onRefreshServiceStatus,
}: StatusPageProps) {
  const [repositories, setRepositories] = useState<RepositoryRecord[]>([]);
  const [storage, setStorage] = useState<StorageSummarySnapshot>(EMPTY_STORAGE);
  const [activeJobRoots, setActiveJobRoots] = useState<Set<string>>(
    () => new Set(),
  );
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [repoError, setRepoError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  const [busyServiceAction, setBusyServiceAction] =
    useState<ServiceControlAction | null>(null);
  const [addingWorkspace, setAddingWorkspace] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);
  const [busyRoot, setBusyRoot] = useState<string | null>(null);
  const loadedOnceRef = useRef(false);
  const freshStorageRef = useRef(false);

  const triggerReload = useCallback(
    (showSpinner = false, freshStorage = false) => {
      if (showSpinner) setRefreshing(true);
      if (freshStorage) freshStorageRef.current = true;
      setRepoError(null);
      setReloadTick((prev) => prev + 1);
    },
    [],
  );

  useEffect(() => {
    let active = true;
    let controller: AbortController | null = null;

    const loadAll = (initialLoad: boolean) => {
      controller?.abort();
      controller = new AbortController();
      const { signal } = controller;
      const fresh = initialLoad && freshStorageRef.current;
      if (initialLoad) {
        freshStorageRef.current = false;
        if (!loadedOnceRef.current) {
          setLoading(true);
        }
      }

      Promise.allSettled([
        fetchRepositories(signal),
        fetchStorageSummary(signal, fresh),
        fetchActiveJobRoots(signal),
      ])
        .then(([repoOutcome, storageOutcome, jobsOutcome]) => {
          if (!active || signal.aborted) return;

          if (repoOutcome.status === "fulfilled") {
            setRepositories(repoOutcome.value);
            setRepoError(null);
            loadedOnceRef.current = true;
          } else {
            const reason =
              repoOutcome.reason instanceof Error
                ? repoOutcome.reason.message
                : "Could not load projects.";
            setRepoError(reason);
          }

          if (storageOutcome.status === "fulfilled") {
            setStorage(storageOutcome.value);
          }

          if (jobsOutcome.status === "fulfilled") {
            setActiveJobRoots(jobsOutcome.value);
          }

          setLoading(false);
          setRefreshing(false);
        })
        .catch(() => {
          // Ignore aborted polls.
        });
    };

    loadAll(true);
    const interval = window.setInterval(() => loadAll(false), 10000);
    const onHashChange = () => {
      if (window.location.hash.startsWith("#capability=")) {
        loadAll(false);
      }
    };
    window.addEventListener("hashchange", onHashChange);

    return () => {
      active = false;
      window.clearInterval(interval);
      window.removeEventListener("hashchange", onHashChange);
      controller?.abort();
    };
  }, [reloadTick]);

  const mergedRepositories = useMemo(() => {
    const knownKeys = new Set(
      repositories.map((item) => normalizeRootKey(item.root)),
    );
    const extras: RepositoryRecord[] = [];
    for (const ns of storage.namespaces ?? []) {
      if (
        (ns.status === "orphaned" || ns.status === "unverifiable") &&
        ns.root &&
        !knownKeys.has(normalizeRootKey(ns.root))
      ) {
        knownKeys.add(normalizeRootKey(ns.root));
        extras.push({
          root: ns.root,
          prefix: ns.prefix,
          enrolled: true,
          status: ns.status,
          files_missing: true,
          repository_root: null,
          git_common_dir: null,
          is_worktree: null,
          watching: false,
          resident: null,
          last_indexed: null,
          declared_collections: ns.collections,
        });
      }
    }
    return extras.length > 0 ? [...repositories, ...extras] : repositories;
  }, [repositories, storage.namespaces]);

  const existingRoots = useMemo(
    () =>
      mergedRepositories
        .filter((item) => item.enrolled)
        .map((item) => item.root),
    [mergedRepositories],
  );

  const activeProjectCount = useMemo(
    () =>
      mergedRepositories.filter(
        (item) =>
          item.enrolled &&
          item.status !== "orphaned" &&
          item.files_missing !== true,
      ).length,
    [mergedRepositories],
  );

  const handleServiceAction = useCallback(
    async (action: ServiceControlAction) => {
      setBusyServiceAction(action);
      try {
        const result = await runServiceAction(action);
        if (result.ok) {
          toast.success(result.message);
        } else {
          toast.error("Service action did not complete", {
            description: result.message,
            duration: 7000,
          });
        }
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Service request failed.";
        toast.error("Service action failed", {
          description: message,
          duration: 7000,
        });
      } finally {
        setBusyServiceAction(null);
        onRefreshServiceStatus();
        triggerReload(false);
      }
    },
    [onRefreshServiceStatus, triggerReload],
  );

  const handleRefreshAll = useCallback(() => {
    onRefreshServiceStatus();
    triggerReload(true, true);
  }, [onRefreshServiceStatus, triggerReload]);

  const handleAddWorkspace = useCallback(
    async (folderPath: string): Promise<boolean> => {
      setAddingWorkspace(true);
      setAddError(null);
      try {
        const outcome = await enrollRepository(folderPath, true);
        const name = pathBasename(outcome.root || folderPath);
        toast.success(
          outcome.status === "already_enrolled"
            ? `${name} is already added`
            : `Added ${name}`,
          {
            description:
              outcome.status === "already_enrolled"
                ? undefined
                : "Included in search with live updates on.",
          },
        );
        triggerReload(false, true);
        return true;
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Could not add folder.";
        setAddError(message);
        toast.error("Could not add folder", {
          description: message,
          duration: 7000,
        });
        return false;
      } finally {
        setAddingWorkspace(false);
      }
    },
    [triggerReload],
  );

  const handleAddDetected = useCallback(
    async (record: RepositoryRecord) => {
      const name = pathBasename(record.root);
      setBusyRoot(record.root);
      try {
        const outcome = await enrollRepository(record.root, true);
        toast.success(
          outcome.status === "already_enrolled"
            ? `${name} is already added`
            : `Added ${name}`,
          {
            description: "Included in search with live updates on.",
          },
        );
        onRefreshServiceStatus();
        triggerReload(false, true);
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Could not add worktree.";
        toast.error("Could not add worktree", {
          description: message,
          duration: 7000,
        });
      } finally {
        setBusyRoot(null);
      }
    },
    [onRefreshServiceStatus, triggerReload],
  );

  const handleUpdate = useCallback(
    async (record: RepositoryRecord, rebuild = false) => {
      const name = pathBasename(record.root);
      setBusyRoot(record.root);
      try {
        if (!record.enrolled) {
          await enrollRepository(record.root, false);
        }
        const outcome = await updateRepository(record.root, rebuild);
        if (outcome.partial) {
          toast.warning(`${name}: partially started`, {
            description:
              "Some parts could not update automatically. Try Rebuild if a full refresh is needed.",
            duration: 7000,
          });
        } else {
          toast.success(
            rebuild
              ? `Rebuild started for ${name}`
              : `Update started for ${name}`,
          );
        }
        onRefreshServiceStatus();
        triggerReload(false, true);
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Could not start update.";
        toast.error(rebuild ? "Rebuild failed" : "Update failed", {
          description: message,
          duration: 7000,
        });
      } finally {
        setBusyRoot(null);
      }
    },
    [onRefreshServiceStatus, triggerReload],
  );

  const handleRemove = useCallback(
    async (record: RepositoryRecord) => {
      const name = pathBasename(record.root);
      setBusyRoot(record.root);
      try {
        await removeRepository(record.root);
        toast.success(`Removed ${name}`);
        onRefreshServiceStatus();
        triggerReload(false, true);
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Could not remove folder.";
        toast.error("Remove failed", {
          description: message,
          duration: 7000,
        });
      } finally {
        setBusyRoot(null);
      }
    },
    [onRefreshServiceStatus, triggerReload],
  );

  const handleToggleLiveUpdates = useCallback(
    async (record: RepositoryRecord, enabled: boolean) => {
      const name = pathBasename(record.root);
      setBusyRoot(record.root);
      try {
        if (!record.enrolled && enabled) {
          await enrollRepository(record.root, true);
        } else {
          await setRepositoryLiveUpdates(record.root, enabled);
        }
        toast.success(
          enabled
            ? `Live updates on for ${name}`
            : `Live updates off for ${name}`,
        );
        triggerReload(false);
      } catch (err: unknown) {
        const message =
          err instanceof Error ? err.message : "Could not change live updates.";
        toast.error("Live updates failed", {
          description: message,
          duration: 7000,
        });
      } finally {
        setBusyRoot(null);
      }
    },
    [triggerReload],
  );

  return (
    <div className="status-page">
      <div className="status-page-inner">
        <ServiceOverviewCard
          status={serviceStatus}
          totalStorageBytes={storage.totalBytes}
          activeProjectCount={activeProjectCount}
          busyAction={busyServiceAction}
          refreshing={refreshing}
          onServiceAction={handleServiceAction}
          onRefresh={handleRefreshAll}
        />

        <AddWorkspaceRow
          existingRoots={existingRoots}
          submitting={addingWorkspace}
          error={addError}
          onClearError={() => setAddError(null)}
          onAdd={handleAddWorkspace}
        />

        <RepositoryStatusList
          repositories={mergedRepositories}
          storage={storage}
          serviceStatus={serviceStatus}
          activeJobRoots={activeJobRoots}
          busyRoot={busyRoot}
          loading={loading}
          error={repoError}
          onRetry={() => triggerReload(true, true)}
          onAddDetected={(record) => void handleAddDetected(record)}
          onUpdate={(record) => void handleUpdate(record, false)}
          onRebuild={(record) => void handleUpdate(record, true)}
          onRemove={(record) => void handleRemove(record)}
          onToggleLiveUpdates={(record, enabled) =>
            void handleToggleLiveUpdates(record, enabled)
          }
        />
      </div>
    </div>
  );
}
